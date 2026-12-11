"""Headless teleop / record / playback controller with standby-first state machine,
independent master/slave auto-online supervision, and all-mode motion safety.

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


# ---------------------------------------------------------------------------
# Port detection (supports stable symlinks, by-path, and CH340 read-only probe)
# ---------------------------------------------------------------------------

def _realpath_or_raw(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def detect_slave_port(preferred_slave: Optional[str] = None) -> Optional[str]:
    """Find the B601-DM slave serial port (HDSC CDC / DM CAN bridge)."""
    if preferred_slave and os.path.exists(preferred_slave):
        return preferred_slave

    ports = list(serial.tools.list_ports.comports())
    candidates = [
        p.device
        for p in ports
        if (p.manufacturer or "").upper() == "HDSC"
        or (p.product or "").upper().startswith("CDC")
        or (p.vid == 0x2E88 and p.pid == 0x4603)
    ]
    if not candidates:
        return None
    if len(candidates) > 1:
        log.warning("Slave: %d HDSC CDC candidates found, picking %s", len(candidates), candidates[0])
    return candidates[0]


def detect_master_port(
    preferred_master: Optional[str] = None,
    exclude_port: Optional[str] = None,
    probe: bool = True,
) -> Optional[str]:
    """Find the reBot Arm 102 leader port (CH340), disambiguating multiple CH340s
    via read-only FashionStar servo probing.
    """
    exclude_real = _realpath_or_raw(exclude_port)

    if preferred_master and os.path.exists(preferred_master):
        if _realpath_or_raw(preferred_master) != exclude_real:
            if not probe or probe_master_port(preferred_master):
                return preferred_master
            log.debug("Preferred MASTER_PORT %s did not respond to master probe", preferred_master)
            return None

    ports = list(serial.tools.list_ports.comports())
    candidates = [
        p.device
        for p in ports
        if p.vid == 0x1A86
        and p.pid == 0x7523
        and _realpath_or_raw(p.device) != exclude_real
    ]
    if not candidates:
        return None

    if not probe:
        return candidates[0]

    for dev in candidates:
        if probe_master_port(dev):
            return dev
    return None


# ---------------------------------------------------------------------------
# Slave arm wrapper
# ---------------------------------------------------------------------------

class SlaveArm:
    def __init__(self, port: str, baudrate: int = 921600, name: str = "slave_1"):
        self.port = port
        self.baudrate = baudrate
        self.name = name
        self.serial_device: Optional[serial.Serial] = None
        self.motor_control: Optional[MotorControl] = None
        self.motors: list[Motor] = []
        self.torque_enabled: bool = False

    def setup(self) -> dict[str, float]:
        """Open CAN bridge, enable all 7 motors, and return measured initial pose."""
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

        self.enable_all()
        measured = self.refresh_and_get_measured_joint_states()
        log.info("[%s] initialized on %s (measured=%s)", self.name, self.port, measured)
        return measured

    def enable_all(self) -> None:
        if not self.motor_control or not self.motors:
            return
        for idx, motor in enumerate(self.motors):
            self.motor_control.disable(motor)
            mode = Control_Type.Torque_Pos if idx == 6 else Control_Type.POS_VEL
            self.motor_control.switchControlMode(motor, mode)
            self.motor_control.enable(motor)
            time.sleep(0.002)
        self.torque_enabled = True

    def disable_all(self) -> None:
        if not self.motor_control or not self.motors:
            return
        for motor in self.motors:
            try:
                self.motor_control.disable(motor)
                time.sleep(0.002)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] disable id=%d failed: %s", self.name, motor.SlaveID, e)
        self.torque_enabled = False

    def refresh_and_get_measured_joint_states(self) -> dict[str, float]:
        if self.motor_control and self.motors:
            for motor in self.motors:
                try:
                    self.motor_control.refresh_motor_status(motor)
                    time.sleep(0.002)
                except Exception as e:  # noqa: BLE001
                    log.debug("[%s] refresh id=%d failed: %s", self.name, motor.SlaveID, e)
        return self.get_measured_joint_states()

    def send_joint_states(self, js: dict[str, float]) -> None:
        if not self.motor_control or len(self.motors) < 7:
            return
        self.motor_control.control_Pos_Vel(self.motors[0], js.get("joint1", 0.0), 15)
        time.sleep(0.0005)
        self.motor_control.control_Pos_Vel(self.motors[1], js.get("joint2", 0.0), 15)
        time.sleep(0.0005)
        self.motor_control.control_Pos_Vel(self.motors[2], js.get("joint3", 0.0), 15)
        time.sleep(0.0005)
        self.motor_control.control_Pos_Vel(self.motors[3], js.get("joint4", 0.0), 15)
        time.sleep(0.0005)
        self.motor_control.control_Pos_Vel(self.motors[4], js.get("joint5", 0.0), 15)
        time.sleep(0.0005)
        self.motor_control.control_Pos_Vel(self.motors[5], js.get("joint6", 0.0), 15)
        time.sleep(0.0005)
        self.motor_control.control_pos_force(self.motors[6], js.get("gripper", 0.0), 2000, 350)

    def recover(self) -> None:
        """Re-handshake all motors after a single CAN/power line was reconnected."""
        if not self.motor_control or not self.motors:
            return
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
        self.refresh_and_get_measured_joint_states()
        log.info("[%s] recover done", self.name)

    def get_measured_joint_states(self) -> dict[str, float]:
        if not self.motors:
            return {}
        out: dict[str, float] = {}
        for i in range(min(6, len(self.motors))):
            val = getattr(self.motors[i], "state_q", None)
            out[f"joint{i + 1}"] = float(val) if isinstance(val, (int, float)) and math.isfinite(val) else 0.0
        if len(self.motors) > 6:
            val = getattr(self.motors[6], "state_q", None)
            out["gripper"] = float(val) if isinstance(val, (int, float)) and math.isfinite(val) else 0.0
        return clamp_joint_states_rad(out)

    def safe_shutdown(
        self,
        from_js: Optional[dict[str, float]] = None,
        duration: float = 2.0,
        steps: int = 20,
    ) -> None:
        if not self.motor_control or not self.motors:
            return
        try:
            if not self.torque_enabled:
                self.disable_all()
                return
            log.info("[%s] safe shutdown: slow zero → disable", self.name)
            measured = from_js or self.get_measured_joint_states()
            current = [float(measured.get(k, 0.0)) for k in ALL_JOINTS]
            target = [0.0] * 7
            dt = duration / steps if steps > 0 else 0.02

            for step in range(1, steps + 1):
                a = step / steps
                a = a * a * (3 - 2 * a)
                for i in range(6):
                    pos = current[i] + a * (target[i] - current[i])
                    self.motor_control.control_Pos_Vel(self.motors[i], pos, 0.8)
                    time.sleep(0.002)
                grip = current[6] + a * (target[6] - current[6])
                self.motor_control.control_pos_force(self.motors[6], grip, 1000, 200)
                time.sleep(dt)

            self.disable_all()
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] safe_shutdown error: %s", self.name, e)

    def close(self) -> None:
        try:
            if self.serial_device is not None and self.serial_device.is_open:
                self.serial_device.close()
                log.info("[%s] serial closed", self.name)
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] close failed: %s", self.name, e)


# ---------------------------------------------------------------------------
# Mock master / slave — for laptop & automated testing without hardware
# ---------------------------------------------------------------------------

_MOCK_JOINT_WAVES = {
    "joint1": (0.7, 8.0, 0.0),
    "joint2": (0.45, 6.5, 1.0),
    "joint3": (0.5, 5.5, 2.0),
    "joint4": (0.5, 7.0, 0.5),
    "joint5": (0.4, 4.5, 1.5),
    "joint6": (0.4, 5.0, 2.5),
}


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
    """Stand-in for SlaveArm that remembers its last commanded pose."""

    def __init__(self, name: str = "mock_slave_1"):
        self.name = name
        self.port = "<mock-slave>"
        self.torque_enabled: bool = False
        self._pose: dict[str, float] = {k: 0.0 for k in ALL_JOINTS}

    def setup(self) -> dict[str, float]:
        self.torque_enabled = True
        log.info("[%s] mock slave initialized (no serial I/O)", self.name)
        return dict(self._pose)

    def enable_all(self) -> None:
        self.torque_enabled = True

    def disable_all(self) -> None:
        self.torque_enabled = False

    def refresh_and_get_measured_joint_states(self) -> dict[str, float]:
        return dict(self._pose)

    def send_joint_states(self, js: dict[str, float]) -> None:
        self._pose = clamp_joint_states_rad({**self._pose, **js})

    def recover(self) -> None:
        self.torque_enabled = True

    def get_measured_joint_states(self) -> dict[str, float]:
        return dict(self._pose)

    def safe_shutdown(
        self,
        from_js: Optional[dict[str, float]] = None,
        duration: float = 2.0,
        steps: int = 20,
    ) -> None:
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
        self.running = True
        self.mode: ControllerMode = "offline"
        self.safety_enabled: bool = cfg.safety_default_enabled
        self._recovering: bool = False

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
        self.transition_from_js: Optional[dict] = None
        self.transition_to_js: Optional[dict] = None
        self.transition_target_action: Optional[Action] = None
        self.transition_target_mode: Optional[PlayMode] = None
        self._transition_disable_on_finish: bool = False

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

        # Hardware (managed dynamically by hardware supervisor)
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
    # Hardware supervisor (auto-online + hot-plug without killing web server)
    # ------------------------------------------------------------------
    def start_hardware_supervisor(self) -> None:
        """Start background auto-online thread and trigger an immediate probe."""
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
        """Run one synchronous hardware discovery/attach cycle (also used in tests)."""
        with self.lock:
            if not self.running or self.mode == "released" or self._recovering:
                return
            is_mock = self.cfg.mock
            want_mock_slave = self._mock_want_slave
            want_mock_master = self._mock_want_master
            need_slave = not bool(self.slaves)
            need_master = self.master is None
            cur_slave_port = self.slave_port

        if is_mock:
            self._sync_mock_hardware(want_mock_slave, want_mock_master)
            return

        if not self._acquire_mode_lock():
            return

        # 1. Probe & attach slave arm if offline
        if need_slave:
            port = detect_slave_port(self.cfg.slave_port)
            if port:
                slave = SlaveArm(port, self.cfg.baudrate, "slave_1")
                try:
                    measured = slave.setup()
                except Exception as e:  # noqa: BLE001
                    log.warning("Slave setup failed on %s: %s", port, e)
                    slave.close()
                    with self.lock:
                        self.last_error = f"从臂连接失败 ({port}): {e}"
                else:
                    self._attach_slave(slave, port, measured)
                    cur_slave_port = port

        # 2. Probe & attach master arm independently (never blocks playback)
        if need_master:
            port = detect_master_port(
                preferred_master=self.cfg.master_port,
                exclude_port=cur_slave_port,
                probe=True,
            )
            if port:
                try:
                    master = PiPER_MateAgilex(
                        fashionstar_port=port,
                        gripper_exist=self.cfg.gripper_exist,
                    )
                except Exception as e:  # noqa: BLE001
                    log.warning("Master setup failed on %s: %s", port, e)
                else:
                    self._attach_master(master, port)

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
    ) -> None:
        with self.lock:
            if not self.running or self.mode == "released":
                slave.close()
                return
            self.slaves = [slave]
            self.slave_port = port
            self.last_output_joint_states = clamp_joint_states_rad(
                measured or {k: 0.0 for k in ALL_JOINTS}
            )
            if self.mode == "offline":
                self.mode = "standby"
                self.last_error = None
                self._maybe_arm_boot_autoplay_locked()
            log.info("Slave online on %s → mode=%s", port, self.mode)

    def _attach_master(self, master: PiPER_MateAgilex | MockMaster, port: str) -> None:
        with self.lock:
            if not self.running or self.mode == "released":
                master.close()
                return
            self.master = master
            self.master_port = port
            log.info("Master online on %s", port)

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
                log.warning("Master lost during %s; fell back to %s", reason, self.mode)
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
            self._boot_autoplay_consumed = True  # never auto-play after mid-run drop
            self._stop_active_locked()
            if self.mode != "released":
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
        self._probe_wakeup.set()
        with self.lock:
            master = self.master
            slaves = list(self.slaves)
            last_out = deepcopy(self.last_output_joint_states)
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
        self._probe_wakeup.set()

    def add_listener(self, fn) -> None:
        """Register fn(snapshot_dict). Called from the control thread."""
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
            try:
                log.info("Starting cold-boot auto-play queue: %s", action_ids)
                self.start_playback_queue(action_ids, mode="loop")
            except ControllerError as e:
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
        return {k: js0[k] + a * (js1[k] - js0[k]) for k in js0}

    @staticmethod
    def _blend(js_from: dict, js_to: dict, alpha: float) -> dict:
        a = max(0.0, min(1.0, alpha))
        a = a * a * (3 - 2 * a)
        out: dict[str, float] = {}
        for k in js_to:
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
        for slave in self.slaves:
            measured = slave.get_measured_joint_states()
            if measured:
                self.last_output_joint_states = deepcopy(measured)
                return deepcopy(measured)
        return {k: 0.0 for k in ALL_JOINTS}

    def _ensure_slave_torque_locked(self) -> dict[str, float]:
        """Re-enable slave torque if disabled (e.g. after home-disable) and refresh baseline pose."""
        if not self.slaves:
            raise ControllerError("从臂未连接")
        need_enable = any(not getattr(s, "torque_enabled", True) for s in self.slaves)
        if need_enable:
            for s in self.slaves:
                s.enable_all()
                measured = s.refresh_and_get_measured_joint_states()
                if measured:
                    self.last_output_joint_states = deepcopy(measured)
        return self._current_output_js()

    def _apply_safety(self, js: dict[str, float], dt: float, source: str) -> Optional[dict[str, float]]:
        """Universal motion safety gate applied to EVERY mode (follow, playback, transition, etc.):
        1. Always enforce hard 7-axis joint radian limits (even if slew-limit toggle is off).
        2. When safety_enabled=True, enforce per-tick spike auto-pause and velocity slew limit.
        """
        clamped = clamp_joint_states_rad(js)
        if not self.safety_enabled:
            return clamped

        last = self.last_output_joint_states
        if last is None:
            return clamped

        spike = self.cfg.spike_threshold_rad
        for k in ARM_JOINTS:
            if k not in clamped or k not in last:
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
        for k, v in clamped.items():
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
        safe_js = clamp_joint_states_rad(js)
        for slave in self.slaves:
            slave.send_joint_states(safe_js)
        self.last_output_joint_states = deepcopy(safe_js)

    # ------------------------------------------------------------------
    # Public commands (called by REST handlers)
    # ------------------------------------------------------------------
    def enter_standby(self) -> None:
        """Stop any active motion/teleop/pause/autoplay and settle safely in standby."""
        with self.lock:
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先点击「收回硬件」")
            self._stop_active_locked()
            self.mode = "standby" if self.slaves else "offline"
            log.info("Entered %s", self.mode)

    def enter_follow(self) -> None:
        """Smoothly blend slave to live master pose (≥1.5s), then enter follow."""
        with self.lock:
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先收回硬件")
            if not self.slaves:
                raise ControllerError("从臂未连接")
            if self.master is None:
                raise ControllerError("主臂未连接，无法开启遥操（动作回放不受影响）")
            if self.mode == "follow":
                return
            self._stop_active_locked()
            from_js = self._ensure_slave_torque_locked()
            self.transition_kind = "to_follow"
            self.transition_start_time = time.monotonic()
            self.transition_duration_s = self.cfg.follow_transition_time_s
            self.transition_from_js = from_js
            self.transition_to_js = None  # tracked live from master each tick
            self.mode = "transition"
            self.last_error = None
            log.info("Smooth transition → follow (min %.2fs)", self.transition_duration_s)

    def force_follow(self) -> None:
        """Backwards-compatible alias for enter_follow (always uses smooth alignment)."""
        self.enter_follow()

    def start_record(self, name: Optional[str] = None) -> None:
        with self.lock:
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

            # Smoothly align slave to live master before recording starts
            self._stop_active_locked()
            from_js = self._ensure_slave_torque_locked()
            self._pending_record_name = name
            self.transition_kind = "to_record"
            self.transition_start_time = time.monotonic()
            self.transition_duration_s = self.cfg.follow_transition_time_s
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
            self._cancel_autoplay_locked()
            if self.mode == "released":
                raise ControllerError("硬件已让出，请先收回硬件")
            if not self.slaves:
                raise ControllerError("从臂未连接，无法执行动作")
            origin = "follow" if self.mode == "follow" else "standby"
            self._stop_active_locked()
            from_js = self._ensure_slave_torque_locked()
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
        """Slowly move slave to zero pose, then disable torque and remain in standby."""
        with self.lock:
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
            self.transition_from_js = from_js
            self.transition_to_js = home_js
            self._transition_disable_on_finish = True
            self.mode = "transition"
            self.last_error = None
            log.info("Smooth home-and-disable started (%.2fs)", duration)

    def pause(self) -> None:
        """Emergency stop: immediately halt all commands; slave holds current pose."""
        with self.lock:
            self._cancel_autoplay_locked()
            self._boot_autoplay_consumed = True
            if self.mode in ("paused", "offline", "released"):
                return
            self._stop_active_locked()
            self.mode = "paused"
            log.warning("Paused (emergency stop; slave holding current pose)")

    def resume(self) -> None:
        """Leave paused mode safely into standby (never jumps straight into follow)."""
        with self.lock:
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
        with self.lock:
            self._cancel_autoplay_locked()
            self._boot_autoplay_consumed = True
            self._stop_active_locked()
            self.mode = "released"
            master = self.master
            slaves = list(self.slaves)
            last_out = deepcopy(self.last_output_joint_states)
            self.master = None
            self.master_port = None
            self.slaves = []
            self.slave_port = None
            self.last_error = None
        if master is not None:
            try:
                master.close()
            except Exception as e:  # noqa: BLE001
                log.warning("Release master close failed: %s", e)
        for s in slaves:
            try:
                s.safe_shutdown(from_js=last_out)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] release safe_shutdown failed: %s", s.name, e)
            try:
                s.close()
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] release close failed: %s", s.name, e)
        self._release_mode_lock()
        log.info("Hardware released to external programs")
        return self.snapshot()

    def claim_hardware(self) -> dict:
        """Reclaim hardware ownership and resume background auto-online probing."""
        with self.lock:
            if self.mode != "released":
                return self.snapshot()
            self._boot_autoplay_consumed = True
            self.mode = "offline"
            self.last_error = None
        self.trigger_hardware_probe()
        self.probe_hardware_once()
        return self.snapshot()

    def set_mock_hardware(self, slave: Optional[bool] = None, master: Optional[bool] = None) -> dict:
        """Toggle simulated slave/master presence when REBOT_MOCK=1."""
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
        """Two-phase recovery from a single DM motor CAN/power drop."""
        with self.lock:
            if self._recovering:
                return self.snapshot()
            if not self.slaves:
                raise ControllerError("从臂未连接，无法复位")
            self._cancel_autoplay_locked()
            self._boot_autoplay_consumed = True
            self._recovering = True
            self._stop_active_locked()
            self.mode = "paused"
            self.last_error = None
            from_js = deepcopy(self._current_output_js())
        log.warning("Recover requested")

        try:
            aborted = False
            if from_js:
                home_js = {k: 0.0 for k in from_js}
                if "gripper" in from_js:
                    home_js["gripper"] = from_js["gripper"]
                aborted = not self._blend_slave_during_recover(from_js, home_js)

            if not aborted:
                errors: list[str] = []
                for slave in list(self.slaves):
                    try:
                        slave.recover()
                    except Exception as e:  # noqa: BLE001
                        log.exception("[%s] recover failed", slave.name)
                        errors.append(f"{slave.name}: {e}")

                measured: dict[str, float] = {}
                for slave in list(self.slaves):
                    try:
                        m = slave.get_measured_joint_states()
                        if m:
                            measured = m
                            break
                    except Exception as e:  # noqa: BLE001
                        log.warning("get_measured failed: %s", e)

                with self.lock:
                    base = dict(self.last_output_joint_states or {})
                    for k, v in measured.items():
                        if k != "gripper":
                            base[k] = v
                    if base:
                        self.last_output_joint_states = clamp_joint_states_rad(base)
                    if errors:
                        self.last_error = "recover: " + "; ".join(errors)
        finally:
            with self.lock:
                self._recovering = False
        return self.snapshot()

    def _blend_slave_during_recover(self, from_js: dict, to_js: dict) -> bool:
        duration = self.cfg.recover_blend_time_s
        if duration <= 0 or not self.slaves:
            return True
        steps = max(1, int(duration * self.cfg.update_rate_hz))
        dt = duration / steps
        for step in range(1, steps + 1):
            with self.lock:
                if self.mode != "paused":
                    return False
            a = step / steps
            a = a * a * (3 - 2 * a)
            js = clamp_joint_states_rad(
                {k: from_js[k] + a * (to_js[k] - from_js[k]) for k in from_js}
            )
            for slave in list(self.slaves):
                try:
                    slave.send_joint_states(js)
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] recover blend send failed: %s", slave.name, e)
            with self.lock:
                self.last_output_joint_states = deepcopy(js)
            time.sleep(dt)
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
        self.transition_from_js = None
        self.transition_to_js = None
        self.transition_target_action = None
        self.transition_target_mode = None
        self._transition_disable_on_finish = False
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
        to_js = clamp_joint_states_rad(deepcopy(action.frames[0]["joint_states"]))
        duration = self._adaptive_duration(from_js, to_js, min_duration_s)
        self.transition_kind = "to_action"
        self.transition_start_time = time.monotonic()
        self.transition_duration_s = duration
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

    def _update_transition(self) -> Optional[dict[str, float]]:
        with self.lock:
            if self.mode != "transition":
                return None
            kind = self.transition_kind

        live_master_js: Optional[dict[str, float]] = None
        if kind in ("to_follow", "to_record"):
            live_master_js = self._read_master_live()
            if live_master_js is None and self.master is None:
                return None

        with self.lock:
            if self.mode != "transition" or self.transition_start_time is None:
                return None
            from_js = self.transition_from_js
            if from_js is None:
                self._stop_active_locked()
                self.mode = "standby" if self.slaves else "offline"
                return None

            if kind in ("to_follow", "to_record"):
                if live_master_js is None:
                    return deepcopy(self.last_output_joint_states or from_js)
                to_js = clamp_joint_states_rad(live_master_js)
                # Extend duration adaptively on first master read if far away
                needed = self._adaptive_duration(from_js, to_js, self.cfg.follow_transition_time_s)
                if needed > self.transition_duration_s:
                    self.transition_duration_s = needed
            else:
                to_js = self.transition_to_js
                if to_js is None:
                    self._stop_active_locked()
                    self.mode = "standby" if self.slaves else "offline"
                    return None

            elapsed = time.monotonic() - self.transition_start_time
            T = max(1e-6, self.transition_duration_s)
            alpha = elapsed / T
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
                        return deepcopy(to_js)
                    self.mode = "standby"
                    return deepcopy(to_js)

                if kind == "to_follow":
                    self._stop_active_locked()
                    self.mode = "follow"
                    return deepcopy(to_js)

                if kind == "to_record":
                    pending_name = self._pending_record_name
                    self._begin_record_locked(pending_name)
                    return deepcopy(to_js)

                if kind == "to_home":
                    disable_after = self._transition_disable_on_finish
                    self._stop_active_locked()
                    self.mode = "standby"
                    if disable_after:
                        for s in self.slaves:
                            s.disable_all()
                        log.info("Home reached; slave torque disabled")
                    return None

            return self._blend(from_js, to_js, alpha)

    def _update_playback(self) -> Optional[dict[str, float]]:
        with self.lock:
            if self.mode != "playback" or self.current_action is None:
                return None
            seq = self.current_action.frames
            if not seq:
                self._stop_active_locked()
                self.mode = "standby"
                return None
            if len(seq) == 1:
                return deepcopy(seq[0]["joint_states"])

            elapsed = time.monotonic() - (self.play_start_time or time.monotonic())
            total = seq[-1]["t"]
            if total <= 1e-9:
                return deepcopy(seq[-1]["joint_states"])

            if elapsed >= total:
                last_pose = deepcopy(seq[-1]["joint_states"])
                has_next = self.play_queue_index + 1 < len(self.play_queue)
                if has_next:
                    self.play_queue_index += 1
                    next_action = self.play_queue[self.play_queue_index]
                    self._begin_transition_to_action_locked(
                        from_js=last_pose,
                        action=next_action,
                        play_mode=self.current_play_mode or "once",
                        min_duration_s=self.cfg.queue_blend_time_s,
                    )
                    return last_pose

                if self.current_play_mode == "loop" and self.play_queue:
                    self.play_queue_index = 0
                    first_action = self.play_queue[0]
                    self._begin_transition_to_action_locked(
                        from_js=last_pose,
                        action=first_action,
                        play_mode="loop",
                        min_duration_s=self.cfg.loop_blend_time_s,
                    )
                    return last_pose

                # "once" finished
                origin = self.playback_origin
                if origin == "follow" and self.master is not None:
                    self._begin_return_to_follow_locked()
                else:
                    self._stop_active_locked()
                    self.mode = "standby"
                    log.info("Once playback completed → standby")
                return last_pose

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
            return "等待从臂上线（请检查从臂电源与 USB 连接）"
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
    # Main control loop (run in dedicated thread; never kills process on USB unplug)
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
                        js = self._update_transition()
                        if js:
                            sent = self._send_safely(js, update_interval, source="transition")
                            if sent is not None:
                                self.frame_count += 1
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
                        # Safe idle states: never drive slave.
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
