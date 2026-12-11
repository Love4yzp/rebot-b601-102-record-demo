"""Headless teleop / record / playback controller with standby-first state machine,
independent master/slave auto-online supervision, serialized hardware I/O, and
all-mode motion safety.

Modes:
    offline             waiting for slave arm; web/WS stays online
    standby             default ready state (slave only required); safe to play actions
    transition          adaptive S-curve blend (to_action / to_follow / to_record / to_home)
    playback            playing single action or multi-action queue (loop or once)
    follow              master → slave 30Hz teleop (requires master + slave)
    record              follow + filtered sampling into action library
    return_to_follow    after "once" playback from follow: slow blend → live master pose
    paused              emergency stop / spike lockout; slave holds pose
    released            serial ports cleanly released for external programs
"""
from __future__ import annotations

import fcntl
import logging
import math
import os
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Optional

import serial
import serial.tools.list_ports

from .config import Config
from .models import Action, ControllerMode, PlayMode, TransitionKind
from .pipermate import (
    PiPER_MateAgilex,
    clamp_joint_states_rad,
    probe_master_port,
)
from .storage import ActionLibrary
from .u2can.DM_CAN import (
    Control_Type,
    DM_Motor_Type,
    Motor,
    MotorControl,
)

log = logging.getLogger(__name__)

ARM_JOINTS = ("joint1", "joint2", "joint3", "joint4", "joint5", "joint6")
ALL_JOINTS = (*ARM_JOINTS, "gripper")
# 0.08 rad (~4.6°) tolerates minor gravity sag on J2/J3 while proving arm is at home.
# Gripper (0x07, low-torque force control, -6x ratio) is excluded so a missing or
# mechanically stopped gripper never blocks arm torque disable.
HOME_POSITION_TOLERANCE_RAD = 0.08
_ACTIVE_MOTION_WINDOW_S = 0.25
_SLAVE_FEEDBACK_TIMEOUT_S = 1.0


def _require_home_pose(measured: dict[str, float]) -> None:
    bad = [
        f"{joint}={measured.get(joint, math.nan):.3f}"
        for joint in ARM_JOINTS
        if not math.isfinite(measured.get(joint, math.nan))
        or abs(measured[joint]) > HOME_POSITION_TOLERANCE_RAD
    ]
    if bad:
        raise RuntimeError(f"未确认从臂回零到位，保持使能 ({', '.join(bad)})")

# Cooldown before re-probing a CH340 port that did not answer as a FashionStar leader
_MASTER_PROBE_COOLDOWN_S = 15.0


# ---------------------------------------------------------------------------
# Port detection (supports stable symlinks, by-path, CH343, and CH340 probe)
# ---------------------------------------------------------------------------

def _realpath_or_raw(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def detect_slave_port(preferred_slave: Optional[str] = None) -> Optional[str]:
    """Find the B601-DM slave serial port (HDSC CDC or CH343 on ReTerminal DM)."""
    if preferred_slave and os.path.exists(preferred_slave):
        return preferred_slave

    ports = list(serial.tools.list_ports.comports())
    candidates = [
        p.device
        for p in ports
        if (p.manufacturer or "").upper() == "HDSC"
        or (p.product or "").upper().startswith("CDC")
        or (p.vid == 0x2E88 and p.pid == 0x4603)
        or "CH343" in (p.device or "").upper()
        or "CH343" in (p.product or "").upper()
    ]
    if not candidates:
        return None
    if len(candidates) > 1:
        log.warning("Slave: %d candidates found, picking %s", len(candidates), candidates[0])
    return candidates[0]


def detect_master_port(
    preferred_master: Optional[str] = None,
    exclude_port: Optional[str] = None,
    probe: bool = True,
    failed_cooldowns: Optional[dict[str, float]] = None,
    baudrate: Optional[int] = None,
) -> Optional[tuple[str, int]]:
    """Find the reBot Arm 102 leader port (CH340), disambiguating multiple CH340s
    via read-only FashionStar servo probing with failure backoff.
    """
    exclude_real = _realpath_or_raw(exclude_port)
    now = time.monotonic()
    baudrates = (baudrate,) if baudrate else (1_000_000, 115_200)

    def _detect_baud(dev: str) -> Optional[int]:
        for candidate_baud in baudrates:
            if not probe or probe_master_port(dev, candidate_baud):
                return candidate_baud
        return None

    def _on_cooldown(dev: str) -> bool:
        if failed_cooldowns is None:
            return False
        until = failed_cooldowns.get(dev)
        return until is not None and now < until

    def _mark_failed(dev: str) -> None:
        if failed_cooldowns is not None:
            failed_cooldowns[dev] = now + _MASTER_PROBE_COOLDOWN_S

    if preferred_master and os.path.exists(preferred_master):
        if _realpath_or_raw(preferred_master) != exclude_real:
            if _on_cooldown(preferred_master):
                return None
            matched_baud = _detect_baud(preferred_master)
            if matched_baud is not None:
                if failed_cooldowns is not None:
                    failed_cooldowns.pop(preferred_master, None)
                return preferred_master, matched_baud
            _mark_failed(preferred_master)
            return None

    ports = list(serial.tools.list_ports.comports())
    candidates = [
        p.device
        for p in ports
        if p.vid == 0x1A86
        and p.pid == 0x7523
        and _realpath_or_raw(p.device) != exclude_real
    ]
    # Drop stale cooldown entries for ports that were unplugged so replug probes immediately
    if failed_cooldowns is not None:
        present = set(candidates)
        for stale in [k for k in list(failed_cooldowns) if k not in present and k != preferred_master]:
            failed_cooldowns.pop(stale, None)

    if not candidates:
        return None

    for dev in candidates:
        if _on_cooldown(dev):
            continue
        matched_baud = _detect_baud(dev)
        if matched_baud is not None:
            if failed_cooldowns is not None:
                failed_cooldowns.pop(dev, None)
            return dev, matched_baud
        _mark_failed(dev)
    return None


# ---------------------------------------------------------------------------
# Slave arm wrapper (thread-safe serialized serial I/O + response verification)
# ---------------------------------------------------------------------------

class SlaveArm:
    def __init__(
        self,
        port: str,
        baudrate: int = 921600,
        name: str = "slave_1",
        gripper_force: int = 350,
    ):
        self.port = port
        self.baudrate = baudrate
        self.name = name
        self.gripper_force = max(50, min(5000, int(gripper_force)))
        self._io_lock = threading.RLock()
        self.serial_device: Optional[serial.Serial] = None
        self.motor_control: Optional[MotorControl] = None
        self.motors: list[Motor] = []
        self.torque_enabled: bool = False
        self._closed: bool = False
        self._last_send_ts: float = 0.0
        self._last_feedback_ts: list[float] = [0.0] * 7

    def setup(self) -> dict[str, float]:
        """Open CAN bridge, verify real motor responses, enable all 7 motors,
        and return measured initial pose (never fabricated all-zeros).
        """
        with self._io_lock:
            self._closed = False
            self.serial_device = serial.Serial(self.port, self.baudrate, timeout=0.5)
            motors = [
                Motor(DM_Motor_Type.DM4340, 0x01, 0x11),
                Motor(DM_Motor_Type.DM4340, 0x02, 0x12),
                Motor(DM_Motor_Type.DM4340, 0x03, 0x13),
                Motor(DM_Motor_Type.DM4310, 0x04, 0x14),
                Motor(DM_Motor_Type.DM4310, 0x05, 0x15),
                Motor(DM_Motor_Type.DM4310, 0x06, 0x16),
                Motor(DM_Motor_Type.DM4310, 0x07, 0x17),
            ]
            self.motor_control = MotorControl(self.serial_device)
            for m in motors:
                self.motor_control.addMotor(m)
            self.motors = motors

            # Verify real motor responses BEFORE enabling torque (guards against
            # 24V power-off / disconnected CAN bus where USB bridge still enumerates).
            measured = self._refresh_and_verify_locked(require_arm_joints=True)
            self.enable_all()
            # Re-read fresh pose after enable
            measured = self._refresh_and_verify_locked(require_arm_joints=True)
            log.info("[%s] initialized & verified on %s (measured=%s)", self.name, self.port, measured)
            return measured

    def _refresh_and_verify_locked(self, require_arm_joints: bool) -> dict[str, float]:
        if not self.motor_control or len(self.motors) < 7:
            raise RuntimeError("Slave motors not initialized")

        # Mark state_q with NaN sentinel so we can distinguish genuine CAN replies
        # from Motor.__init__'s default 0.0.
        for m in self.motors:
            m.state_q = float("nan")

        for _attempt in range(3):
            for m in self.motors:
                if math.isfinite(m.state_q):
                    continue
                self.motor_control.refresh_motor_status(m)
                time.sleep(0.01)
                self.motor_control.recv()
            if all(math.isfinite(self.motors[i].state_q) for i in range(6)):
                break
            time.sleep(0.02)
            self.motor_control.recv()

        missing_arm = [
            f"joint{i + 1}(id=0x{self.motors[i].SlaveID:02x})"
            for i in range(6)
            if not math.isfinite(self.motors[i].state_q)
        ]
        if require_arm_joints and missing_arm:
            raise RuntimeError(
                f"从臂电机无响应（请检查 24V 供电与 CAN 线）: {', '.join(missing_arm)}"
            )

        now = time.monotonic()
        out: dict[str, float] = {}
        for i in range(6):
            q = self.motors[i].state_q
            if math.isfinite(q):
                out[f"joint{i + 1}"] = float(q)
                self._last_feedback_ts[i] = now
        grip_q = self.motors[6].state_q
        if math.isfinite(grip_q):
            out["gripper"] = float(grip_q)
            self._last_feedback_ts[6] = now
        else:
            log.warning("[%s] gripper (id=0x07) did not respond during refresh; defaulting to 0.0", self.name)
            out["gripper"] = 0.0
        return clamp_joint_states_rad(out)

    def enable_all(self) -> None:
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                return
            for idx, motor in enumerate(self.motors):
                self.motor_control.disable(motor)
                mode = Control_Type.Torque_Pos if idx == 6 else Control_Type.POS_VEL
                ok = self.motor_control.switchControlMode(motor, mode)
                if not ok and idx < 6:
                    raise RuntimeError(
                        f"电机 joint{idx + 1} (id=0x{motor.SlaveID:02x}) 切换控制模式失败，请检查供电"
                    )
                self.motor_control.enable(motor)
                time.sleep(0.002)
            self.torque_enabled = True

    def disable_all(self) -> None:
        with self._io_lock:
            if self._closed or not self.motor_control or not self.motors:
                self.torque_enabled = False
                return
            for motor in self.motors:
                try:
                    self.motor_control.disable(motor)
                    time.sleep(0.002)
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] disable id=%d failed: %s", self.name, motor.SlaveID, e)
            self.torque_enabled = False

    def refresh_and_get_measured_joint_states(self, require_arm_joints: bool = False) -> dict[str, float]:
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                return {}
            return self._refresh_and_verify_locked(require_arm_joints=require_arm_joints)

    def check_health(
        self,
        active_window_s: float = _ACTIVE_MOTION_WINDOW_S,
        feedback_timeout_s: float = _SLAVE_FEEDBACK_TIMEOUT_S,
    ) -> None:
        """Verify slave motor liveness without stalling active motion.

        During active motion (`send_joint_states` running within `active_window_s`),
        each `control_Pos_Vel` already triggers `recv()` on the CAN bus; verify those
        passive feedback timestamps instead of holding `_io_lock` for 70-270 ms.
        When idle, actively poll `refresh_motor_status` to catch 24V power loss.
        """
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                raise RuntimeError("从臂未初始化或已关闭")
            now = time.monotonic()
            if self._last_send_ts > 0.0 and (now - self._last_send_ts) <= active_window_s:
                stale = [
                    f"joint{i + 1}(id=0x{self.motors[i].SlaveID:02x})"
                    for i in range(6)
                    if (now - self._last_feedback_ts[i]) > feedback_timeout_s
                ]
                if stale:
                    raise RuntimeError(
                        f"从臂运动中电机反馈超时（请检查 24V 供电与 CAN 线）: {', '.join(stale)}"
                    )
                return
            measured = self._refresh_and_verify_locked(require_arm_joints=True)
            if not all(joint in measured for joint in ARM_JOINTS):
                raise RuntimeError("从臂电机反馈不完整")

    def disable_at_home(self) -> None:
        with self._io_lock:
            if self._closed:
                raise RuntimeError("从臂已断开，无法确认回零")
            measured = self._refresh_and_verify_locked(require_arm_joints=True)
            _require_home_pose(measured)
            self.disable_all()

    def send_joint_states(self, js: dict[str, float]) -> None:
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                return
            # Hard invariant: never substitute 0.0 for missing/non-finite joints.
            for k in ALL_JOINTS:
                v = js.get(k)
                if not isinstance(v, (int, float)) or not math.isfinite(v):
                    raise ValueError(f"Refusing to send incomplete/non-finite joint {k!r}: {v!r}")
            prev_q = [self.motors[i].state_q for i in range(6)]
            for i in range(6):
                self.motors[i].state_q = float("nan")
            self.motor_control.control_Pos_Vel(self.motors[0], js["joint1"], 15)
            time.sleep(0.0005)
            self.motor_control.control_Pos_Vel(self.motors[1], js["joint2"], 15)
            time.sleep(0.0005)
            self.motor_control.control_Pos_Vel(self.motors[2], js["joint3"], 15)
            time.sleep(0.0005)
            self.motor_control.control_Pos_Vel(self.motors[3], js["joint4"], 15)
            time.sleep(0.0005)
            self.motor_control.control_Pos_Vel(self.motors[4], js["joint5"], 15)
            time.sleep(0.0005)
            self.motor_control.control_Pos_Vel(self.motors[5], js["joint6"], 15)
            time.sleep(0.0005)
            self.motor_control.control_pos_force(self.motors[6], js["gripper"], 2000, self.gripper_force)
            now = time.monotonic()
            self._last_send_ts = now
            for i in range(6):
                if math.isfinite(self.motors[i].state_q):
                    self._last_feedback_ts[i] = now
                else:
                    self.motors[i].state_q = prev_q[i]

    def recover(self) -> dict[str, float]:
        """Re-handshake all motors after a single CAN/power line was reconnected."""
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                return {}
            log.warning("[%s] recover: re-enabling all motors", self.name)
            for motor in self.motors:
                try:
                    self.motor_control.disable(motor)
                    time.sleep(0.005)
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] disable id=%d failed: %s", self.name, motor.SlaveID, e)
            for idx, motor in enumerate(self.motors):
                try:
                    mode = Control_Type.Torque_Pos if idx == 6 else Control_Type.POS_VEL
                    self.motor_control.switchControlMode(motor, mode)
                    self.motor_control.enable(motor)
                    time.sleep(0.005)
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] re-enable id=%d failed: %s", self.name, motor.SlaveID, e)
            self.torque_enabled = True
            measured = self._refresh_and_verify_locked(require_arm_joints=False)
            log.info("[%s] recover done (measured=%s)", self.name, measured)
            return measured

    def get_measured_joint_states(self) -> dict[str, float]:
        with self._io_lock:
            if not self.motors:
                return {}
            out: dict[str, float] = {}
            for i in range(min(6, len(self.motors))):
                val = getattr(self.motors[i], "state_q", None)
                if isinstance(val, (int, float)) and math.isfinite(val):
                    out[f"joint{i + 1}"] = float(val)
            if len(self.motors) > 6:
                val = getattr(self.motors[6], "state_q", None)
                if isinstance(val, (int, float)) and math.isfinite(val):
                    out["gripper"] = float(val)
            return clamp_joint_states_rad(out)

    def safe_shutdown(
        self,
        from_js: Optional[dict[str, float]] = None,
        min_duration: float = 2.0,
        max_vel_rad_s: float = 0.6,
        settle_s: float = 0.35,
    ) -> None:
        """Adaptive slow return to zero pose + settle wait before disabling torque."""
        with self._io_lock:
            if self._closed or not self.motor_control or len(self.motors) < 7:
                return
            try:
                if not self.torque_enabled:
                    self.disable_all()
                    return
                measured = from_js or self.get_measured_joint_states()
                current = [float(measured.get(k, 0.0)) for k in ALL_JOINTS]
                max_delta = max(abs(current[i]) for i in range(6))
                duration = max(min_duration, max_delta / max(0.1, max_vel_rad_s))
                steps = max(20, int(duration * 25))
                dt = duration / steps
                log.info(
                    "[%s] safe shutdown: slow zero over %.2fs (max_delta=%.2f rad) → settle %.2fs → disable",
                    self.name, duration, max_delta, settle_s,
                )

                for step in range(1, steps + 1):
                    a = step / steps
                    a = a * a * (3 - 2 * a)
                    for i in range(6):
                        pos = current[i] * (1.0 - a)
                        self.motor_control.control_Pos_Vel(self.motors[i], pos, 0.8)
                        time.sleep(0.001)
                    grip = current[6] * (1.0 - a)
                    self.motor_control.control_pos_force(self.motors[6], grip, 1000, 200)
                    time.sleep(dt)

                if settle_s > 0:
                    time.sleep(settle_s)
                self.disable_at_home()
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] safe_shutdown error: %s", self.name, e)
                raise

    def close(self) -> None:
        with self._io_lock:
            self._closed = True
            try:
                if self.serial_device is not None and self.serial_device.is_open:
                    self.serial_device.close()
                    log.info("[%s] serial closed", self.name)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] close failed: %s", self.name, e)


# ---------------------------------------------------------------------------
# Mock master / slave — mirrors real SlaveArm invariants faithfully
# ---------------------------------------------------------------------------

class MockMaster:
    """Stand-in for PiPER_MateAgilex. Returns a deterministic, clamped wave."""

    def __init__(self, gripper_exist: bool = True):
        self.port = "<mock-master>"
        self.gripper_exist = gripper_exist
        self._t0 = time.monotonic()

    def get_fashionstar_joint_states(self) -> dict[str, float]:
        t = time.monotonic() - self._t0
        js: dict[str, float] = {
            "joint1": 0.7 * math.sin(2 * math.pi * t / 8.0),
            "joint2": -0.6 + 0.45 * math.sin(2 * math.pi * t / 6.5 + 1.0),
            "joint3": -0.7 + 0.5 * math.sin(2 * math.pi * t / 5.5 + 2.0),
            "joint4": 0.5 * math.sin(2 * math.pi * t / 7.0 + 0.5),
            "joint5": 0.4 * math.sin(2 * math.pi * t / 4.5 + 1.5),
            "joint6": 0.4 * math.sin(2 * math.pi * t / 5.0 + 2.5),
            "gripper": -0.8 + 0.5 * math.sin(2 * math.pi * t / 9.0),
        }
        return clamp_joint_states_rad(js)

    def close(self) -> None:
        pass


class MockSlave:
    """Stand-in for SlaveArm enforcing the same 7-axis completeness check."""

    def __init__(self, name: str = "mock_slave_1"):
        self.name = name
        self.port = "<mock-slave>"
        self._io_lock = threading.RLock()
        self.torque_enabled: bool = False
        self._pose: dict[str, float] = {k: 0.0 for k in ALL_JOINTS}

    def setup(self) -> dict[str, float]:
        with self._io_lock:
            self.torque_enabled = True
            log.info("[%s] mock slave initialized (no serial I/O)", self.name)
            return dict(self._pose)

    def enable_all(self) -> None:
        with self._io_lock:
            self.torque_enabled = True

    def disable_all(self) -> None:
        with self._io_lock:
            self.torque_enabled = False

    def refresh_and_get_measured_joint_states(self, require_arm_joints: bool = False) -> dict[str, float]:
        with self._io_lock:
            return dict(self._pose)

    def check_health(self, **_kwargs) -> None:
        return None

    def disable_at_home(self) -> None:
        with self._io_lock:
            _require_home_pose(self.refresh_and_get_measured_joint_states(require_arm_joints=True))
            self.disable_all()

    def send_joint_states(self, js: dict[str, float]) -> None:
        with self._io_lock:
            for k in ALL_JOINTS:
                v = js.get(k)
                if not isinstance(v, (int, float)) or not math.isfinite(v):
                    raise ValueError(f"MockSlave rejecting incomplete/non-finite {k!r}: {v!r}")
            self._pose = clamp_joint_states_rad(dict(js))

    def recover(self) -> dict[str, float]:
        with self._io_lock:
            self.torque_enabled = True
            return dict(self._pose)

    def get_measured_joint_states(self) -> dict[str, float]:
        with self._io_lock:
            return dict(self._pose)

    def safe_shutdown(
        self,
        from_js: Optional[dict[str, float]] = None,
        min_duration: float = 2.0,
        max_vel_rad_s: float = 0.6,
        settle_s: float = 0.35,
    ) -> None:
        with self._io_lock:
            self._pose = {k: 0.0 for k in ALL_JOINTS}
            self.torque_enabled = False

    def close(self) -> None:
        return


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------

class ControllerError(Exception):
    """Raised when a command is invalid in the current mode or hardware state."""


class Controller:
    def __init__(self, cfg: Config, library: ActionLibrary):
        self.cfg = cfg
        self.library = library

        # ---- runtime state (all guarded by self.lock) ----
        self.lock = threading.RLock()
        # Serializes hardware discovery, release, and claim to prevent double-open races
        self._probe_lock = threading.RLock()
        self.running = True
        self.mode: ControllerMode = "offline"
        self.safety_enabled: bool = cfg.safety_default_enabled
        self._recovering: bool = False
        self._recover_phase2: bool = False
        self._recover_abort = threading.Event()
        self._failed_master_probes: dict[str, float] = {}

        # Mock topology toggles (only honored when cfg.mock=True)
        self._mock_want_slave: bool = cfg.mock_slave
        self._mock_want_master: bool = cfg.mock_master

        # Recording
        self.record_buffer: list[dict] = []
        self.record_action_name: Optional[str] = None
        self.record_start_time: Optional[float] = None
        self.last_recorded_time: Optional[float] = None
        self.last_recorded_joint_states: Optional[dict] = None
        self._pending_record_name: Optional[str] = None

        # Playback (supports single action or multi-action sequence queue)
        self.play_queue: list[Action] = []
        self.play_queue_index: int = 0
        self.current_action: Optional[Action] = None
        self.current_play_mode: Optional[PlayMode] = None
        self.playback_origin: str = "standby"   # "standby" | "follow"
        self.play_start_time: Optional[float] = None
        self.play_index: int = 0

        # Transition (adaptive S-curve blend)
        self.transition_kind: Optional[TransitionKind] = None
        self.transition_start_time: Optional[float] = None
        self.transition_duration_s: float = cfg.transition_time_s
        self._transition_duration_locked: bool = False
        self.transition_from_js: Optional[dict] = None
        self.transition_to_js: Optional[dict] = None
        self.transition_target_action: Optional[Action] = None
        self.transition_target_mode: Optional[PlayMode] = None
        self._transition_disable_on_finish: bool = False
        self._home_settle_until: Optional[float] = None

        # Return-to-follow (current_output → live master)
        self.return_start_time: Optional[float] = None
        self.return_from_js: Optional[dict] = None

        # Boot auto-play (exhibition unattended mode; cold-boot only)
        self._boot_autoplay_consumed: bool = False
        self._autoplay_deadline: Optional[float] = None
        self._autoplay_action_ids: list[str] = []

        # Master/slave shared state
        self.last_joint_states: Optional[dict] = None        # last master read
        self.last_output_joint_states: Optional[dict] = None # last slave write / measured base
        self.frame_count: int = 0
        self.last_error: Optional[str] = None

        # Hardware (managed dynamically by hardware supervisor under _probe_lock)
        self.master: Optional[PiPER_MateAgilex | MockMaster] = None
        self.master_port: Optional[str] = None
        self.slaves: list[SlaveArm | MockSlave] = []
        self.slave_port: Optional[str] = None
        self._mode_lock_file = None

        self._probe_wakeup = threading.Event()
        self._supervisor_thread: Optional[threading.Thread] = None

        # Snapshot listeners (e.g., WS broadcaster)
        self._listeners: list = []

    # ------------------------------------------------------------------
    # Optional cross-process hardware lock (e.g., /run/lock/lerobot-arm-demo.lock)
    # ------------------------------------------------------------------
    def _acquire_mode_lock(self) -> bool:
        if not self.cfg.mode_lock_path:
            return True
        if self._mode_lock_file is not None:
            return True
        try:
            lock_path = Path(self.cfg.mode_lock_path)
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            f = open(lock_path, "a+", encoding="utf-8")
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            f.seek(0)
            f.truncate()
            f.write(f"rebot-record pid={os.getpid()} acquired={time.time():.3f}\n")
            f.flush()
            self._mode_lock_file = f
            return True
        except OSError as e:
            log.debug("Mode lock %s busy: %s", self.cfg.mode_lock_path, e)
            return False

    def _release_mode_lock(self) -> None:
        if self._mode_lock_file is None:
            return
        try:
            fcntl.flock(self._mode_lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._mode_lock_file.close()
        except OSError:
            pass
        self._mode_lock_file = None

    # ------------------------------------------------------------------
    # Hardware supervisor (auto-online + passive unplug detection)
    # ------------------------------------------------------------------
    def start_hardware_supervisor(self) -> None:
        if self._supervisor_thread is not None and self._supervisor_thread.is_alive():
            return
        self._probe_wakeup.set()
        self._supervisor_thread = threading.Thread(
            target=self._hardware_supervisor_loop,
            daemon=True,
            name="hardware-supervisor",
        )
        self._supervisor_thread.start()

    def trigger_hardware_probe(self) -> None:
        self._probe_wakeup.set()

    def probe_hardware_once(self) -> None:
        """Run one serialized hardware discovery / presence-check cycle."""
        with self._probe_lock:
            with self.lock:
                if not self.running or self.mode == "released" or self._recovering:
                    return
                is_mock = self.cfg.mock
                want_mock_slave = self._mock_want_slave
                want_mock_master = self._mock_want_master
                cur_slave_port = self.slave_port
                cur_master_port = self.master_port
                slaves = list(self.slaves)

            if is_mock:
                self._sync_mock_hardware(want_mock_slave, want_mock_master)
                return

            # Passive unplug detection for idle states (standby/paused/playback)
            if cur_slave_port and not os.path.exists(cur_slave_port):
                self._handle_slave_disconnect(f"设备已移除 ({cur_slave_port})")
                cur_slave_port = None
            elif cur_slave_port:
                for slave in slaves:
                    try:
                        slave.check_health()
                    except Exception as e:  # noqa: BLE001
                        self._handle_slave_disconnect(str(e))
                        return
            if cur_master_port and not os.path.exists(cur_master_port):
                self._handle_master_disconnect(f"设备已移除 ({cur_master_port})")
                cur_master_port = None

            with self.lock:
                if not self.running or self.mode == "released" or self._recovering:
                    return
                need_slave = not bool(self.slaves)
                need_master = self.master is None

            if not need_slave and not need_master:
                return

            if not self._acquire_mode_lock():
                return

            # 1. Probe & attach slave arm if offline
            if need_slave:
                port = detect_slave_port(self.cfg.slave_port)
                if port:
                    slave = SlaveArm(
                        port,
                        self.cfg.baudrate,
                        "slave_1",
                        gripper_force=self.cfg.gripper_force,
                    )
                    try:
                        measured = slave.setup()
                    except Exception as e:  # noqa: BLE001
                        log.warning("Slave setup failed on %s: %s", port, e)
                        slave.close()
                        with self.lock:
                            self.last_error = f"从臂未就绪 ({port}): {e}"
                    else:
                        if self._attach_slave(slave, port, measured):
                            cur_slave_port = port

            # 2. Probe & attach master arm independently (never blocks playback)
            if need_master:
                detected = detect_master_port(
                    preferred_master=self.cfg.master_port,
                    exclude_port=cur_slave_port,
                    probe=True,
                    failed_cooldowns=self._failed_master_probes,
                    baudrate=self.cfg.master_baudrate,
                )
                if detected:
                    port, baudrate = detected
                    try:
                        master = PiPER_MateAgilex(
                            fashionstar_port=port,
                            gripper_exist=self.cfg.gripper_exist,
                            fashionstar_baud=baudrate,
                        )
                    except Exception as e:  # noqa: BLE001
                        log.warning("Master setup failed on %s: %s", port, e)
                        self._failed_master_probes[port] = time.monotonic() + _MASTER_PROBE_COOLDOWN_S
                    else:
                        self._attach_master(master, port)

            # If released concurrently while probing and nothing stayed attached, free lock file
            with self.lock:
                if self.mode == "released" and not self.slaves and self.master is None:
                    self._release_mode_lock()

    def _sync_mock_hardware(self, want_slave: bool, want_master: bool) -> None:
        with self.lock:
            has_slave = bool(self.slaves)
            has_master = self.master is not None

        if want_slave and not has_slave:
            slave = MockSlave("mock_slave_1")
            measured = slave.setup()
            self._attach_slave(slave, slave.port, measured)
        elif not want_slave and has_slave:
            self._handle_slave_disconnect("mock slave unplugged")

        if want_master and not has_master:
            master = MockMaster(gripper_exist=self.cfg.gripper_exist)
            self._attach_master(master, master.port)
        elif not want_master and has_master:
            self._handle_master_disconnect("mock master unplugged")

    def _attach_slave(
        self,
        slave: SlaveArm | MockSlave,
        port: str,
        measured: dict[str, float],
    ) -> bool:
        with self.lock:
            if not self.running or self.mode == "released" or self.slaves:
                drop = True
            else:
                drop = False
                self.slaves = [slave]
                self.slave_port = port
                full_base = {k: float(measured.get(k, 0.0)) for k in ALL_JOINTS}
                self.last_output_joint_states = clamp_joint_states_rad(full_base)
                if self.mode == "offline":
                    self.mode = "standby"
                    self.last_error = None
                    self._maybe_arm_boot_autoplay_locked()
                log.info("Slave online on %s → mode=%s", port, self.mode)
        if drop:
            slave.disable_all()
            slave.close()
            return False
        return True

    def _attach_master(self, master: PiPER_MateAgilex | MockMaster, port: str) -> bool:
        with self.lock:
            if not self.running or self.mode == "released" or self.master is not None:
                drop = True
            else:
                drop = False
                self.master = master
                self.master_port = port
                log.info("Master online on %s", port)
        if drop:
            master.close()
            return False
        return True

    def _hardware_supervisor_loop(self) -> None:
        interval = max(0.2, self.cfg.hardware_probe_interval_s)
        while self.running:
            self._probe_wakeup.wait(timeout=interval)
            self._probe_wakeup.clear()
            if not self.running:
                break
            try:
                self.probe_hardware_once()
            except Exception as e:  # noqa: BLE001
                log.exception("Hardware supervisor probe error: %s", e)

    def _handle_master_disconnect(self, reason: str) -> None:
        with self.lock:
            old = self.master
            self.master = None
            self.master_port = None
            need_fallback = self.mode in ("follow", "record", "return_to_follow") or (
                self.mode == "transition" and self.transition_kind in ("to_follow", "to_record")
            )
            if need_fallback:
                self._stop_active_locked()
                self.mode = "standby" if self.slaves else "offline"
                self.last_error = f"主臂已断开（{reason}），已安全退回待机"
                log.warning("Master lost (%s); fell back to %s", reason, self.mode)
            else:
                log.info("Master disconnected during %s (no impact on playback/standby)", self.mode)
        if old is not None:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass

    def _handle_slave_disconnect(self, reason: str) -> None:
        with self.lock:
            old_slaves = list(self.slaves)
            self.slaves = []
            self.slave_port = None
            self._cancel_autoplay_locked()
            self._boot_autoplay_consumed = True
            self._stop_active_locked()
            if self.mode not in ("released", "paused"):
                self.mode = "offline"
            self.last_error = f"从臂已断开（{reason}）"
            log.warning("Slave disconnected: %s → mode=%s", reason, self.mode)
        for s in old_slaves:
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass

    def cleanup(self) -> None:
        log.info("Cleaning up hardware...")
        self.running = False
        self._recover_abort.set()
        self._probe_wakeup.set()
        with self._probe_lock:
            with self.lock:
                master = self.master
                slaves = list(self.slaves)
                last_out = deepcopy(self.last_output_joint_states)
                paused = self.mode == "paused"
                self.master = None
                self.master_port = None
                self.slaves = []
                self.slave_port = None
            if master is not None:
                try:
                    master.close()
                except Exception as e:  # noqa: BLE001
                    log.warning("Master close failed: %s", e)
            for s in slaves:
                try:
                    if not paused:
                        s.safe_shutdown(from_js=last_out)
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] safe_shutdown failed: %s", s.name, e)
                try:
                    s.close()
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] close failed: %s", s.name, e)
            self._release_mode_lock()
        log.info("Cleanup complete.")

    def request_shutdown(self) -> None:
        log.info("Shutdown requested")
        self.running = False
        self._recover_abort.set()
        self._probe_wakeup.set()

    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    # ------------------------------------------------------------------
    # Boot auto-play (cold-boot only, with safety countdown & cancel)
    # ------------------------------------------------------------------
    def _resolve_boot_autoplay_ids_locked(self) -> tuple[list[str], float]:
        if self.cfg.auto_play_action:
            refs = [r.strip() for r in self.cfg.auto_play_action.split(",") if r.strip()]
            ids: list[str] = []
            for ref in refs:
                action = self.library.find_by_id_or_name(ref)
                if action is not None:
                    ids.append(action.id)
            if ids:
                return ids, max(1.0, self.cfg.auto_play_delay_s)
        settings = self.library.get_settings(default_delay_s=self.cfg.auto_play_delay_s)
        if settings.auto_play_enabled and settings.auto_play_action_ids:
            return list(settings.auto_play_action_ids), settings.auto_play_delay_s
        return [], self.cfg.auto_play_delay_s

    def _maybe_arm_boot_autoplay_locked(self) -> None:
        if self._boot_autoplay_consumed:
            return
        ids, delay_s = self._resolve_boot_autoplay_ids_locked()
        self._boot_autoplay_consumed = True
        if not ids:
            return
        self._autoplay_action_ids = ids
        self._autoplay_deadline = time.monotonic() + delay_s
        log.info("Cold-boot auto-play armed: %s in %.1fs", ids, delay_s)

    def _cancel_autoplay_locked(self) -> None:
        self._autoplay_deadline = None
        self._autoplay_action_ids = []

    def _tick_autoplay(self) -> None:
        action_ids: list[str] = []
        with self.lock:
            if self._autoplay_deadline is None:
                return
            if self.mode != "standby" or not self.slaves:
                self._cancel_autoplay_locked()
                return
            if time.monotonic() < self._autoplay_deadline:
                return
            action_ids = list(self._autoplay_action_ids)
            self._cancel_autoplay_locked()
        if action_ids:
            valid_ids = [aid for aid in action_ids if self.library.exists(aid)]
            if not valid_ids:
                log.info("Cold-boot auto-play skipped: configured action(s) no longer exist")
                return
            try:
                log.info("Starting cold-boot auto-play queue: %s", valid_ids)
                self.start_playback_queue(valid_ids, mode="loop")
            except (ControllerError, FileNotFoundError) as e:
                log.warning("Cold-boot auto-play skipped: %s", e)

    # ------------------------------------------------------------------
    # Math & universal safety gate
    # ------------------------------------------------------------------
    @staticmethod
    def _filter(new_js: dict, last: Optional[dict], alpha: float) -> dict:
        if last is None:
            return deepcopy(new_js)
        return {k: last[k] + alpha * (new_js[k] - last[k]) for k in new_js}

    @staticmethod
    def _changed_enough(a: Optional[dict], b: Optional[dict], threshold: float) -> bool:
        if a is None or b is None:
            return True
        return any(abs(a[k] - b[k]) > threshold for k in a)

    @staticmethod
    def _interpolate(frame_a: dict, frame_b: dict, t_now: float) -> dict:
        t0, t1 = frame_a["t"], frame_b["t"]
        js0, js1 = frame_a["joint_states"], frame_b["joint_states"]
        if abs(t1 - t0) < 1e-9:
            return deepcopy(js0)
        a = max(0.0, min(1.0, (t_now - t0) / (t1 - t0)))
        a = a * a * (3 - 2 * a)
        return {k: js0[k] + a * (js1[k] - js0[k]) for k in js0 if k in js1}

    @staticmethod
    def _blend(js_from: dict, js_to: dict, alpha: float) -> dict:
        a = max(0.0, min(1.0, alpha))
        a = a * a * (3 - 2 * a)
        out: dict[str, float] = {}
        for k in ALL_JOINTS:
            if k not in js_to:
                continue
            start = float(js_from.get(k, js_to[k]))
            out[k] = start + a * (float(js_to[k]) - start)
        return out

    def _adaptive_duration(
        self,
        from_js: dict[str, float],
        to_js: dict[str, float],
        min_duration_s: float,
        max_vel_rad_s: Optional[float] = None,
    ) -> float:
        vel = max(0.1, max_vel_rad_s or self.cfg.transition_max_vel_rad_s)
        max_delta = 0.0
        for k in ARM_JOINTS:
            if k in from_js and k in to_js:
                max_delta = max(max_delta, abs(float(to_js[k]) - float(from_js[k])))
        return max(min_duration_s, max_delta / vel)

    def _current_output_js(self) -> dict[str, float]:
        if self.last_output_joint_states is not None:
            return deepcopy(self.last_output_joint_states)
        for slave in list(self.slaves):
            measured = slave.get_measured_joint_states()
            if len(measured) >= 6:
                full = {k: float(measured.get(k, 0.0)) for k in ALL_JOINTS}
                self.last_output_joint_states = clamp_joint_states_rad(full)
                return deepcopy(self.last_output_joint_states)
        return {k: 0.0 for k in ALL_JOINTS}

    def _ensure_slave_torque(self) -> dict[str, float]:
        """Re-enable slave torque if disabled (outside self.lock so WS/HTTP stay live)."""
        with self.lock:
            slaves = list(self.slaves)
            if not slaves:
                raise ControllerError("从臂未连接")
            need_enable = any(not getattr(s, "torque_enabled", True) for s in slaves)

        if need_enable:
            measured_pose: Optional[dict[str, float]] = None
            for s in slaves:
                try:
                    s.enable_all()
                    m = s.refresh_and_get_measured_joint_states(require_arm_joints=not self.cfg.mock)
                    if m:
                        measured_pose = m
                except Exception as e:  # noqa: BLE001
                    raise ControllerError(f"从臂重新使能失败: {e}") from e
            with self.lock:
                if measured_pose:
                    full = {k: float(measured_pose.get(k, self._current_output_js().get(k, 0.0))) for k in ALL_JOINTS}
                    self.last_output_joint_states = clamp_joint_states_rad(full)

        with self.lock:
            return self._current_output_js()

    def _apply_safety(self, js: dict[str, float], dt: float, source: str) -> Optional[dict[str, float]]:
        """Universal motion safety gate applied to EVERY motion mode.

        1. Reject missing or non-finite arm joints (never fall back to 0.0!).
        2. Always enforce hard 7-axis joint radian limits.
        3. When safety_enabled=True, enforce spike auto-pause and velocity slew limit.
        """
        last = self.last_output_joint_states

        # Step 1: completeness & finiteness check for all 6 arm joints
        missing_or_bad = [
            k for k in ARM_JOINTS
            if k not in js or not isinstance(js[k], (int, float)) or not math.isfinite(js[k])
        ]
        if missing_or_bad:
            msg = f"安全熔断({source}): 帧数据缺失或含非法值 ({', '.join(missing_or_bad)})"
            log.error(msg)
            self.last_error = msg
            return None

        # Gripper: if missing/non-finite, hold previous gripper instead of jumping to 0.0
        raw_complete: dict[str, float] = {k: float(js[k]) for k in ARM_JOINTS}
        g = js.get("gripper")
        if isinstance(g, (int, float)) and math.isfinite(g):
            raw_complete["gripper"] = float(g)
        elif last is not None and "gripper" in last:
            raw_complete["gripper"] = float(last["gripper"])
        else:
            raw_complete["gripper"] = 0.0

        # Step 2: hard 7-axis radian limits (always enforced)
        clamped = clamp_joint_states_rad(raw_complete)
        if not self.safety_enabled or last is None:
            return clamped

        # Step 3: spike auto-pause & velocity slew-rate limiter
        spike = self.cfg.spike_threshold_rad
        for k in ARM_JOINTS:
            if k not in last:
                continue
            delta = clamped[k] - last[k]
            if abs(delta) > spike:
                log.warning(
                    "Safety spike in %s on %s (Δ=%.3f rad > %.3f rad), pausing",
                    source, k, delta, spike,
                )
                self.last_error = f"安全熔断({source}): {k} 跳变过大 (Δ={delta:.2f} rad)"
                return None

        max_step = self.cfg.max_joint_vel_rad_s * max(dt, 1e-3)
        max_grip_step = max_step * 6.0
        out: dict[str, float] = {}
        for k in ALL_JOINTS:
            v = clamped[k]
            if k not in last:
                out[k] = v
                continue
            limit = max_grip_step if k == "gripper" else max_step
            delta = v - last[k]
            if delta > limit:
                out[k] = last[k] + limit
            elif delta < -limit:
                out[k] = last[k] - limit
            else:
                out[k] = v
        return out

    def _broadcast_to_slaves(self, js: dict[str, float]) -> None:
        with self.lock:
            slaves = list(self.slaves)
            if not slaves or self.mode in ("paused", "offline", "released") or self._recovering:
                return
        safe_js = clamp_joint_states_rad(js)
        for slave in slaves:
            slave.send_joint_states(safe_js)
        with self.lock:
            self.last_output_joint_states = deepcopy(safe_js)

    # ------------------------------------------------------------------
    # Public commands (called by REST handlers)
    # ------------------------------------------------------------------
    def _reject_if_motion_locked(self) -> None:
        if self._recovering:
            raise ControllerError("正在复位中，请等待完成或按急停中止")
        if self.mode == "paused":
            raise ControllerError("急停已锁定，请先解除锁定")

    def enter_standby(self) -> None:
        with self.lock:
            self._reject_if_motion_locked()
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先点击「收回硬件」")
            self._stop_active_locked()
            self.mode = "standby" if self.slaves else "offline"
            log.info("Entered %s", self.mode)

    def enter_follow(self) -> None:
        with self.lock:
            self._reject_if_motion_locked()
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先收回硬件")
            if not self.slaves:
                raise ControllerError("从臂未连接")
            if self.master is None:
                raise ControllerError("主臂未连接，无法开启遥操（动作回放不受影响）")
            if self.mode == "follow":
                return

        from_js = self._ensure_slave_torque()
        with self.lock:
            self._reject_if_motion_locked()
            if not self.slaves or self.master is None or self.mode == "released":
                raise ControllerError("硬件状态已变化，请重试")
            self._stop_active_locked()
            self.transition_kind = "to_follow"
            self.transition_start_time = time.monotonic()
            self.transition_duration_s = self.cfg.follow_transition_time_s
            self._transition_duration_locked = False
            self.transition_from_js = from_js
            self.transition_to_js = None
            self.mode = "transition"
            self.last_error = None
            log.info("Smooth transition → follow (min %.2fs)", self.transition_duration_s)

    def force_follow(self) -> None:
        self.enter_follow()

    def start_record(self, name: Optional[str] = None) -> None:
        with self.lock:
            self._reject_if_motion_locked()
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先收回硬件")
            if not self.slaves:
                raise ControllerError("从臂未连接")
            if self.master is None:
                raise ControllerError("主臂未连接，无法录制动作")
            if self.mode == "record":
                raise ControllerError("正在录制中")
            if self.mode == "follow":
                self._begin_record_locked(name)
                return

        from_js = self._ensure_slave_torque()
        with self.lock:
            self._reject_if_motion_locked()
            if not self.slaves or self.master is None or self.mode == "released":
                raise ControllerError("硬件状态已变化，请重试")
            self._stop_active_locked()
            self._pending_record_name = name
            self.transition_kind = "to_record"
            self.transition_start_time = time.monotonic()
            self.transition_duration_s = self.cfg.follow_transition_time_s
            self._transition_duration_locked = False
            self.transition_from_js = from_js
            self.transition_to_js = None
            self.mode = "transition"
            self.last_error = None
            log.info("Smooth transition → record (name=%s)", name)

    def stop_record(self) -> Action:
        with self.lock:
            if self.mode != "record":
                raise ControllerError("当前未在录制")
            frames = self.record_buffer
            if frames:
                last = deepcopy(frames[-1])
                frames.append({
                    "t": last["t"] + self.cfg.end_hold_time_s,
                    "joint_states": deepcopy(last["joint_states"]),
                })
            name = self.record_action_name
            self.record_buffer = []
            self.record_action_name = None
            self.record_start_time = None
            self.last_recorded_time = None
            self.last_recorded_joint_states = None
            self.mode = "follow" if self.master is not None else "standby"
            if not frames:
                log.warning("Recording stopped with no frames; nothing saved")
                raise ControllerError("未采集到有效动作帧")
            action = self.library.create(frames=frames, name=name)
            log.info("Recording saved as action %s (%s)", action.id, action.name)
            return action

    def start_playback(self, action_id: str, mode: PlayMode) -> Action:
        actions = self.start_playback_queue([action_id], mode)
        return actions[0]

    def start_playback_queue(self, action_ids: list[str], mode: PlayMode) -> list[Action]:
        """Play one or more actions in sequence. Requires ONLY slave arm (master optional)."""
        if not action_ids:
            raise ControllerError("请至少选择一个动作")
        actions: list[Action] = []
        for aid in action_ids:
            action = self.library.get(aid)
            if not action.frames:
                raise ControllerError(f"动作「{action.name}」没有有效帧")
            actions.append(action)

        with self.lock:
            self._reject_if_motion_locked()
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先收回硬件")
            if not self.slaves:
                raise ControllerError("从臂未连接，无法执行动作")
            origin = "follow" if self.mode == "follow" else "standby"

        from_js = self._ensure_slave_torque()
        with self.lock:
            self._reject_if_motion_locked()
            if not self.slaves or self.mode == "released":
                raise ControllerError("从臂状态已变化，无法执行动作")
            self._stop_active_locked()
            self.play_queue = actions
            self.play_queue_index = 0
            self.current_play_mode = mode
            self.playback_origin = origin
            self.last_error = None
            self._begin_transition_to_action_locked(
                from_js=from_js,
                action=actions[0],
                play_mode=mode,
                min_duration_s=self.cfg.transition_time_s,
            )
            return actions

    def stop_playback(self) -> None:
        with self.lock:
            self._cancel_autoplay_locked()
            if self.mode in ("playback", "transition", "return_to_follow"):
                origin = self.playback_origin
                self._stop_active_locked()
                if not self.slaves:
                    self.mode = "offline"
                elif origin == "follow" and self.master is not None:
                    self._begin_return_to_follow_locked()
                else:
                    self.mode = "standby"

    def home_and_disable(self) -> None:
        """Slowly move slave to zero pose, settle, then disable torque and stay in standby."""
        with self.lock:
            self._reject_if_motion_locked()
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出")
            if not self.slaves:
                raise ControllerError("从臂未连接")
            self._stop_active_locked()
            if not any(getattr(s, "torque_enabled", True) for s in self.slaves):
                self.mode = "standby"
                return
            from_js = self._current_output_js()
            home_js = {k: 0.0 for k in ALL_JOINTS}
            duration = self._adaptive_duration(
                from_js, home_js, self.cfg.home_disable_time_s, max_vel_rad_s=0.6
            )
            self.transition_kind = "to_home"
            self.transition_start_time = time.monotonic()
            self.transition_duration_s = duration
            self._transition_duration_locked = True
            self.transition_from_js = from_js
            self.transition_to_js = home_js
            self._transition_disable_on_finish = True
            self._home_settle_until = None
            self.mode = "transition"
            self.last_error = None
            log.info("Smooth home-and-disable started (%.2fs)", duration)

    def pause(self) -> None:
        """Emergency stop: halt all commands (also aborts Phase-1 recover motion)."""
        with self.lock:
            self._cancel_autoplay_locked()
            self._boot_autoplay_consumed = True
            if self._recovering:
                self._recover_abort.set()
                self.last_error = "已中止复位（急停）"
                log.warning("Emergency stop aborted ongoing recover")
                return
            if self.mode in ("paused", "offline", "released"):
                return
            self._stop_active_locked()
            self.mode = "paused"
            log.warning("Paused (emergency stop; slave holding current pose)")

    def resume(self) -> None:
        """Leave paused mode safely into standby (aborts recover Phase 1 if active)."""
        with self.lock:
            if self._recovering:
                if self._recover_phase2:
                    raise ControllerError("电机正在重新握手，请稍候片刻再解除锁定")
                self._recover_abort.set()
                self.mode = "standby" if self.slaves else "offline"
                self.last_error = None
                log.info("Recover Phase 1 aborted by resume → %s", self.mode)
                return
            if self.mode != "paused":
                return
            self.mode = "standby" if self.slaves else "offline"
            self.last_error = None
            log.info("Unlocked from paused → %s", self.mode)

    def set_safety(self, enabled: bool) -> None:
        with self.lock:
            self.safety_enabled = bool(enabled)
            log.warning("Safety mode %s", "ENABLED" if enabled else "DISABLED")
            if not enabled:
                self.last_error = None

    def release_hardware(self) -> dict:
        """Safely home/disable slave, close all serial ports, and pause auto-online."""
        with self._probe_lock:
            with self.lock:
                self._reject_if_motion_locked()
                self._cancel_autoplay_locked()
                self._boot_autoplay_consumed = True
                self._stop_active_locked()
                self.mode = "released"
                master = self.master
                slaves = list(self.slaves)
                last_out = deepcopy(self.last_output_joint_states)
                self.last_error = None

            try:
                for slave in slaves:
                    slave.safe_shutdown(from_js=last_out)
            except Exception as e:  # noqa: BLE001
                with self.lock:
                    self.mode = "paused"
                    self.last_error = f"硬件让权失败: {e}"
                raise ControllerError(self.last_error) from e

            with self.lock:
                self.master = None
                self.master_port = None
                self.slaves = []
                self.slave_port = None

            if master is not None:
                try:
                    master.close()
                except Exception as e:  # noqa: BLE001
                    log.warning("Release master close failed: %s", e)
            for s in slaves:
                try:
                    s.close()
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] release close failed: %s", s.name, e)
            self._release_mode_lock()
            log.info("Hardware released to external programs")
        return self.snapshot()

    def claim_hardware(self) -> dict:
        """Reclaim hardware ownership and run a single serialized probe."""
        with self._probe_lock:
            with self.lock:
                if self.mode != "released":
                    return self.snapshot()
                self._boot_autoplay_consumed = True
                self._failed_master_probes.clear()
                self.mode = "offline"
                self.last_error = None
            self.probe_hardware_once()
        return self.snapshot()

    def set_mock_hardware(self, slave: Optional[bool] = None, master: Optional[bool] = None) -> dict:
        if not self.cfg.mock:
            raise ControllerError("仅 REBOT_MOCK=1 模式下支持模拟热插拔")
        with self.lock:
            if slave is not None:
                self._mock_want_slave = bool(slave)
            if master is not None:
                self._mock_want_master = bool(master)
        self.probe_hardware_once()
        return self.snapshot()

    def recover(self) -> dict:
        """Two-phase recovery from a single DM motor CAN/power drop.

        Serialized with control thread via SlaveArm._io_lock and self._recovering.
        """
        with self.lock:
            if self._recovering:
                return self.snapshot()
            if not self.slaves:
                raise ControllerError("从臂未连接，无法复位")
            self._cancel_autoplay_locked()
            self._boot_autoplay_consumed = True
            self._recovering = True
            self._recover_phase2 = False
            self._recover_abort.clear()
            self._stop_active_locked()
            self.mode = "paused"
            self.last_error = None
            from_js = deepcopy(self._current_output_js())
            slaves = list(self.slaves)
        log.warning("Recover requested")

        try:
            aborted = False
            if from_js:
                home_js = {k: 0.0 for k in ALL_JOINTS}
                home_js["gripper"] = float(from_js.get("gripper", 0.0))
                aborted = not self._blend_slave_during_recover(slaves, from_js, home_js)

            if not aborted and not self._recover_abort.is_set():
                with self.lock:
                    self._recover_phase2 = True
                errors: list[str] = []
                measured: dict[str, float] = {}
                for slave in slaves:
                    try:
                        m = slave.recover()
                        if m and not measured:
                            measured = m
                    except Exception as e:  # noqa: BLE001
                        log.exception("[%s] recover failed", slave.name)
                        errors.append(f"{slave.name}: {e}")

                with self.lock:
                    base = dict(self.last_output_joint_states or {k: 0.0 for k in ALL_JOINTS})
                    for k, v in measured.items():
                        if k in ALL_JOINTS and math.isfinite(v):
                            base[k] = v
                    self.last_output_joint_states = clamp_joint_states_rad(base)
                    if errors:
                        self.last_error = "recover: " + "; ".join(errors)
        finally:
            with self.lock:
                self._recover_phase2 = False
                self._recovering = False
                self._recover_abort.clear()
        return self.snapshot()

    def _blend_slave_during_recover(
        self,
        slaves: list[SlaveArm | MockSlave],
        from_js: dict[str, float],
        to_js: dict[str, float],
    ) -> bool:
        duration = self._adaptive_duration(
            from_js, to_js, self.cfg.recover_blend_time_s, max_vel_rad_s=0.6
        )
        if duration <= 0 or not slaves:
            return True
        steps = max(1, int(duration * self.cfg.update_rate_hz))
        dt = duration / steps
        for step in range(1, steps + 1):
            if self._recover_abort.is_set():
                return False
            with self.lock:
                if self.mode != "paused":
                    return False
            a = step / steps
            a = a * a * (3 - 2 * a)
            js = clamp_joint_states_rad(
                {k: float(from_js.get(k, 0.0)) + a * (to_js[k] - float(from_js.get(k, 0.0))) for k in ALL_JOINTS}
            )
            for slave in slaves:
                try:
                    slave.send_joint_states(js)
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] recover blend send failed: %s", slave.name, e)
            with self.lock:
                self.last_output_joint_states = deepcopy(js)
            if self._recover_abort.wait(timeout=dt):
                return False
        return True

    # ------------------------------------------------------------------
    # Internal mode transitions
    # ------------------------------------------------------------------
    def _stop_active_locked(self) -> None:
        if self.mode == "record":
            self.record_buffer = []
            self.record_action_name = None
            self.record_start_time = None
            self.last_recorded_time = None
            self.last_recorded_joint_states = None
        self._pending_record_name = None
        self.play_queue = []
        self.play_queue_index = 0
        self.current_action = None
        self.current_play_mode = None
        self.playback_origin = "standby"
        self.play_start_time = None
        self.play_index = 0
        self.transition_kind = None
        self.transition_start_time = None
        self._transition_duration_locked = False
        self.transition_from_js = None
        self.transition_to_js = None
        self.transition_target_action = None
        self.transition_target_mode = None
        self._transition_disable_on_finish = False
        self._home_settle_until = None
        self.return_start_time = None
        self.return_from_js = None

    def _begin_record_locked(self, name: Optional[str]) -> None:
        self._stop_active_locked()
        self.record_buffer = []
        self.record_action_name = name
        self.record_start_time = time.monotonic()
        self.last_recorded_time = 0.0
        self.last_recorded_joint_states = None
        self.mode = "record"
        init = self.last_output_joint_states or self.last_joint_states
        if init is not None:
            snap = deepcopy(init)
            self.record_buffer.append({"t": 0.0, "joint_states": snap})
            self.last_recorded_joint_states = deepcopy(snap)
        log.info("Recording started (name=%s)", name)

    def _begin_transition_to_action_locked(
        self,
        from_js: dict[str, float],
        action: Action,
        play_mode: PlayMode,
        min_duration_s: float,
    ) -> None:
        raw_first = action.frames[0]["joint_states"]
        # Validate completeness of target frame up front; leave missing arm joints
        # for _apply_safety to catch cleanly rather than injecting 0.0.
        to_js = clamp_joint_states_rad(deepcopy(raw_first))
        if "gripper" not in to_js:
            to_js["gripper"] = float(from_js.get("gripper", 0.0))
        duration = self._adaptive_duration(from_js, to_js, min_duration_s)
        self.transition_kind = "to_action"
        self.transition_start_time = time.monotonic()
        self.transition_duration_s = duration
        self._transition_duration_locked = True
        self.transition_from_js = deepcopy(from_js)
        self.transition_to_js = to_js
        self.transition_target_action = action
        self.transition_target_mode = play_mode
        self.current_action = None
        self.play_start_time = None
        self.play_index = 0
        self.mode = "transition"
        log.info(
            "Transition → action %s (%s) over %.2fs (mode=%s, queue=%d/%d)",
            action.id, action.name, duration, play_mode,
            self.play_queue_index + 1, max(1, len(self.play_queue)),
        )

    def _begin_playback_locked(self, action: Action, mode: PlayMode) -> None:
        self.current_action = action
        self.current_play_mode = mode
        self.play_start_time = time.monotonic()
        self.play_index = 0
        self.mode = "playback"
        log.info(
            "Playback start: %s (%s, %.2fs, %s, queue=%d/%d)",
            action.id, action.name, action.duration_s, mode,
            self.play_queue_index + 1, max(1, len(self.play_queue)),
        )

    def _begin_return_to_follow_locked(self) -> None:
        from_js = self._current_output_js()
        self.play_queue = []
        self.play_queue_index = 0
        self.current_action = None
        self.current_play_mode = None
        self.play_start_time = None
        self.play_index = 0
        self.return_start_time = time.monotonic()
        self.return_from_js = from_js
        self.mode = "return_to_follow"
        log.info("Return-to-follow start (%.2fs)", self.cfg.return_time_s)

    # ------------------------------------------------------------------
    # Per-tick updates
    # ------------------------------------------------------------------
    def _update_recording(self, js: dict) -> None:
        with self.lock:
            if self.mode != "record" or self.record_start_time is None:
                return
            t_rel = time.monotonic() - self.record_start_time
            if (
                self.last_recorded_time is not None
                and (t_rel - self.last_recorded_time) < self.cfg.min_record_interval_s
            ):
                return
            filtered = self._filter(
                js, self.last_recorded_joint_states, alpha=self.cfg.record_filter_alpha
            )
            if not self._changed_enough(
                filtered, self.last_recorded_joint_states, threshold=self.cfg.min_joint_change_rad
            ):
                return
            self.record_buffer.append({"t": t_rel, "joint_states": deepcopy(filtered)})
            self.last_recorded_joint_states = deepcopy(filtered)
            self.last_recorded_time = t_rel

    def _read_master_live(self) -> Optional[dict[str, float]]:
        master = self.master
        if master is None:
            return None
        try:
            js = master.get_fashionstar_joint_states()
            if js:
                with self.lock:
                    self.last_joint_states = deepcopy(js)
                return js
            return None
        except (serial.SerialException, OSError) as e:
            self._handle_master_disconnect(str(e))
            return None

    def _update_transition(self) -> tuple[Optional[dict[str, float]], bool]:
        """Return (target_joint_states, should_disable_slaves_outside_lock)."""
        with self.lock:
            if self.mode != "transition":
                return None, False
            kind = self.transition_kind

        live_master_js: Optional[dict[str, float]] = None
        if kind in ("to_follow", "to_record"):
            live_master_js = self._read_master_live()
            if live_master_js is None and self.master is None:
                return None, False

        with self.lock:
            if self.mode != "transition" or self.transition_start_time is None:
                return None, False
            from_js = self.transition_from_js
            if from_js is None:
                self._stop_active_locked()
                self.mode = "standby" if self.slaves else "offline"
                return None, False

            if kind in ("to_follow", "to_record"):
                if live_master_js is None:
                    return deepcopy(self.last_output_joint_states or from_js), False
                to_js = clamp_joint_states_rad(live_master_js)
                # Lock adaptive duration ONCE on the first live master reading
                # so alpha never moves backwards while tracking a moving master.
                if not self._transition_duration_locked:
                    self.transition_duration_s = self._adaptive_duration(
                        from_js, to_js, self.cfg.follow_transition_time_s
                    )
                    self.transition_start_time = time.monotonic()
                    self._transition_duration_locked = True
            else:
                to_js = self.transition_to_js
                if to_js is None:
                    self._stop_active_locked()
                    self.mode = "standby" if self.slaves else "offline"
                    return None, False

            elapsed = time.monotonic() - self.transition_start_time
            T = max(1e-6, self.transition_duration_s)
            alpha = elapsed / T

            if kind == "to_home" and alpha >= 1.0:
                # Hold at 0.0 for 0.35s so motors physically settle before disabling torque
                if self._home_settle_until is None:
                    self._home_settle_until = time.monotonic() + 0.35
                    return deepcopy(to_js), False
                if time.monotonic() < self._home_settle_until:
                    return deepcopy(to_js), False
                disable_after = self._transition_disable_on_finish
                if disable_after:
                    return None, True
                self._stop_active_locked()
                self.mode = "standby"
                return None, False

            if alpha >= 1.0:
                if kind == "to_action":
                    action = self.transition_target_action
                    play_mode = self.transition_target_mode or "once"
                    self.transition_kind = None
                    self.transition_start_time = None
                    self.transition_from_js = None
                    self.transition_to_js = None
                    self.transition_target_action = None
                    self.transition_target_mode = None
                    if action is not None:
                        self._begin_playback_locked(action, play_mode)
                        return deepcopy(to_js), False
                    self.mode = "standby"
                    return deepcopy(to_js), False

                if kind == "to_follow":
                    self._stop_active_locked()
                    self.mode = "follow"
                    return deepcopy(to_js), False

                if kind == "to_record":
                    pending_name = self._pending_record_name
                    self._begin_record_locked(pending_name)
                    return deepcopy(to_js), False

            return self._blend(from_js, to_js, alpha), False

    def _finish_home_and_disable(self) -> None:
        with self.lock:
            if self.mode != "transition" or self.transition_kind != "to_home":
                return
            slaves = list(self.slaves)
        try:
            for slave in slaves:
                slave.disable_at_home()
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.last_error = f"回零失能失败: {e}"
                self._stop_active_locked()
                self.mode = "paused"
            return
        with self.lock:
            if self.mode == "transition" and self.transition_kind == "to_home":
                self._stop_active_locked()
                self.mode = "standby"
                log.info("Home measured; slave torque disabled")

    def _update_playback(self) -> Optional[dict[str, float]]:
        with self.lock:
            if self.mode != "playback" or self.current_action is None:
                return None
            seq = self.current_action.frames
            if not seq:
                self._stop_active_locked()
                self.mode = "standby"
                return None

            elapsed = time.monotonic() - (self.play_start_time or time.monotonic())
            total = float(seq[-1]["t"]) if len(seq) > 1 else 0.0

            if len(seq) == 1 or total <= 1e-9 or elapsed >= total:
                # Always anchor the next transition to the actual commanded slave pose
                actual_pose = self._current_output_js()
                target_end = deepcopy(seq[-1]["joint_states"])
                has_next = self.play_queue_index + 1 < len(self.play_queue)
                if has_next:
                    self.play_queue_index += 1
                    next_action = self.play_queue[self.play_queue_index]
                    self._begin_transition_to_action_locked(
                        from_js=actual_pose,
                        action=next_action,
                        play_mode=self.current_play_mode or "once",
                        min_duration_s=self.cfg.queue_blend_time_s,
                    )
                    return actual_pose

                if self.current_play_mode == "loop" and self.play_queue:
                    self.play_queue_index = 0
                    first_action = self.play_queue[0]
                    self._begin_transition_to_action_locked(
                        from_js=actual_pose,
                        action=first_action,
                        play_mode="loop",
                        min_duration_s=self.cfg.loop_blend_time_s,
                    )
                    return actual_pose

                # "once" finished
                origin = self.playback_origin
                if origin == "follow" and self.master is not None:
                    self._begin_return_to_follow_locked()
                else:
                    self._stop_active_locked()
                    self.mode = "standby"
                    log.info("Once playback completed → standby")
                return target_end

            while (
                self.play_index < len(seq) - 1
                and seq[self.play_index + 1]["t"] < elapsed
            ):
                self.play_index += 1
            while self.play_index > 0 and seq[self.play_index]["t"] > elapsed:
                self.play_index -= 1

            i = self.play_index
            if i >= len(seq) - 1:
                return deepcopy(seq[-1]["joint_states"])
            return self._interpolate(seq[i], seq[i + 1], elapsed)

    def _update_return_to_follow(self) -> Optional[dict[str, float]]:
        if self.mode != "return_to_follow":
            return None
        master_js = self._read_master_live()
        if master_js is None and self.master is None:
            return None
        with self.lock:
            if self.mode != "return_to_follow" or self.return_start_time is None:
                return None
            elapsed = time.monotonic() - self.return_start_time
            T = self.cfg.return_time_s
            alpha = min(1.0, elapsed / T) if T > 1e-9 else 1.0
            if not master_js:
                return deepcopy(self.last_output_joint_states or {})
            if alpha >= 1.0:
                self._stop_active_locked()
                self.mode = "follow"
                return master_js
            return self._blend(self.return_from_js or master_js, master_js, alpha)

    # ------------------------------------------------------------------
    # State snapshot (for /api/state and WS broadcast)
    # ------------------------------------------------------------------
    def _hardware_hint_locked(self) -> Optional[str]:
        if self.mode == "released":
            return "硬件串口已让出给外部程序"
        if not self.slaves:
            return "等待从臂上线（请检查从臂 24V 电源与 USB 连接）"
        if not any(getattr(s, "torque_enabled", True) for s in self.slaves):
            return "从臂已回零卸力（点任意动作将自动重新使能并平滑起步）"
        if self.master is None:
            return "主臂未连接（可直接执行动作回放与回零；插上主臂后自动解锁遥操与录制）"
        return None

    def snapshot(self) -> dict:
        with self.lock:
            recording_frames = len(self.record_buffer) if self.mode == "record" else None
            countdown: Optional[float] = None
            if self._autoplay_deadline is not None and self.mode == "standby":
                countdown = round(max(0.0, self._autoplay_deadline - time.monotonic()), 1)
            active_id = (
                self.current_action.id
                if self.current_action
                else (self.transition_target_action.id if self.transition_target_action else None)
            )
            torque_on = bool(self.slaves) and any(
                getattr(s, "torque_enabled", True) for s in self.slaves
            )
            return {
                "ts": time.time(),
                "mode": self.mode,
                "slave_connected": bool(self.slaves),
                "master_connected": self.master is not None,
                "slave_port": self.slave_port,
                "master_port": self.master_port,
                "slave_torque_enabled": torque_on,
                "safety_enabled": self.safety_enabled,
                "recovering": self._recovering,
                "transition_kind": self.transition_kind,
                "active_action_id": active_id,
                "active_queue_ids": [a.id for a in self.play_queue],
                "active_queue_index": self.play_queue_index if self.play_queue else 0,
                "active_play_mode": self.current_play_mode or self.transition_target_mode,
                "auto_play_countdown_s": countdown,
                "hardware_status_hint": self._hardware_hint_locked(),
                "mock_mode": self.cfg.mock,
                "frame_count": self.frame_count,
                "recording_frames": recording_frames,
                "joint_states": (
                    dict(self.last_output_joint_states)
                    if self.last_output_joint_states
                    else (dict(self.last_joint_states) if self.last_joint_states else {})
                ),
                "last_error": self.last_error,
            }

    # ------------------------------------------------------------------
    # Main control loop
    # ------------------------------------------------------------------
    def _send_safely(self, target_js: dict[str, float], dt: float, source: str) -> Optional[dict[str, float]]:
        send_js = self._apply_safety(target_js, dt, source=source)
        if send_js is None:
            self.pause()
            return None
        try:
            self._broadcast_to_slaves(send_js)
        except (serial.SerialException, OSError) as e:
            self._handle_slave_disconnect(str(e))
            return None
        return send_js

    def run(self) -> None:
        update_interval = 1.0 / max(1, self.cfg.update_rate_hz)
        push_interval = 1.0 / max(1, self.cfg.ws_push_hz)
        last_push = 0.0

        self.start_hardware_supervisor()
        log.info("Control loop @ %dHz starting (standby-first auto-online)", self.cfg.update_rate_hz)
        try:
            while self.running:
                loop_start = time.monotonic()
                try:
                    self._tick_autoplay()
                    with self.lock:
                        mode = self.mode

                    if mode in ("follow", "record"):
                        js = self._read_master_live()
                        if js:
                            sent = self._send_safely(js, update_interval, source=mode)
                            if sent is not None:
                                if mode == "record":
                                    self._update_recording(sent)
                                self.frame_count += 1
                    elif mode == "transition":
                        js, should_disable = self._update_transition()
                        if js:
                            sent = self._send_safely(js, update_interval, source="transition")
                            if sent is not None:
                                self.frame_count += 1
                        if should_disable:
                            self._finish_home_and_disable()
                    elif mode == "playback":
                        js = self._update_playback()
                        if js:
                            sent = self._send_safely(js, update_interval, source="playback")
                            if sent is not None:
                                self.frame_count += 1
                    elif mode == "return_to_follow":
                        js = self._update_return_to_follow()
                        if js:
                            sent = self._send_safely(js, update_interval, source="return_to_follow")
                            if sent is not None:
                                self.frame_count += 1
                    elif mode in ("standby", "paused", "offline", "released"):
                        pass

                    now = time.monotonic()
                    if now - last_push >= push_interval:
                        last_push = now
                        snap = self.snapshot()
                        for fn in self._listeners:
                            try:
                                fn(snap)
                            except Exception as e:  # noqa: BLE001
                                log.debug("listener error: %s", e)

                    sleep_time = max(0.0, update_interval - (time.monotonic() - loop_start))
                    time.sleep(sleep_time)

                except KeyboardInterrupt:
                    log.info("Control loop interrupted")
                    break
                except Exception as e:  # noqa: BLE001
                    log.exception("Unexpected error in control loop")
                    with self.lock:
                        self.last_error = str(e)
                    time.sleep(0.2)
        finally:
            self.cleanup()
