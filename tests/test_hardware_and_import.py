"""Driver, serial port detection, and LeRobot recording import contract tests.

Exercises real SlaveArm / PiPER_MateAgilex / port-probe code paths using
minimal fake serial/SDK doubles (no real USB hardware required).
"""
from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import serial

from backend.config import Config
from backend.controller import ALL_JOINTS, Controller, MockMaster, SlaveArm, detect_master_port, detect_slave_port
from backend.pipermate import PiPER_MateAgilex, probe_master_port, unwrap_angle_deg
from backend.storage import ActionLibrary
from scripts.import_lerobot_recordings import (
    convert_frame_action,
    convert_lerobot_file,
    main as import_main,
)


# ---------------------------------------------------------------------------
# Fake serial / DM_CAN doubles
# ---------------------------------------------------------------------------

class _FakeSerial:
    def __init__(self, port, baudrate, timeout=0.5):
        self.port = port
        self.is_open = True

    def open(self):
        self.is_open = True

    def close(self):
        self.is_open = False


class _FakeMotorControl:
    def __init__(self, ser, *, respond_ids=None, switch_ok=True, io_delay=0.0):
        self.serial_ = ser
        self.respond_ids = set(range(1, 8)) if respond_ids is None else set(respond_ids)
        self.switch_ok = switch_ok
        self.io_delay = io_delay
        self.in_flight = 0
        self.max_concurrent = 0
        self.sent_positions: list[tuple] = []
        self.refresh_calls = 0
        self.positions = {sid: -0.1 * sid for sid in range(1, 8)}
        self.track_position = True

    def _enter(self):
        self.in_flight += 1
        self.max_concurrent = max(self.max_concurrent, self.in_flight)
        if self.io_delay:
            time.sleep(self.io_delay)

    def _exit(self):
        self.in_flight -= 1

    def addMotor(self, m):
        pass

    def disable(self, m):
        self._enter()
        self._exit()

    def switchControlMode(self, m, mode):
        self._enter()
        self._exit()
        return self.switch_ok

    def enable(self, m):
        self._enter()
        self._exit()

    def refresh_motor_status(self, m):
        self._enter()
        self.refresh_calls += 1
        if m.SlaveID in self.respond_ids:
            m.state_q = self.positions[m.SlaveID]
        self._exit()

    def recv(self):
        pass

    def control_Pos_Vel(self, m, pos, vel):
        self._enter()
        self.sent_positions.append((m.SlaveID, pos, vel))
        if self.track_position:
            self.positions[m.SlaveID] = pos
        if m.SlaveID in self.respond_ids:
            m.state_q = self.positions[m.SlaveID]
        self._exit()

    def control_pos_force(self, m, pos, vel, force):
        self._enter()
        self.sent_positions.append((m.SlaveID, pos, vel, force))
        if self.track_position:
            self.positions[m.SlaveID] = pos
        if m.SlaveID in self.respond_ids:
            m.state_q = self.positions[m.SlaveID]
        self._exit()


@pytest.mark.parametrize(
    "respond_ids,switch_ok,err_match",
    [
        ([], True, "24V"),                   # 24V power off → no CAN replies
        (range(1, 8), False, "切换控制模式失败"),  # mode switch rejected
    ],
)
def test_slave_setup_rejects_unpowered_or_unready_motors(respond_ids, switch_ok, err_match):
    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch(
            "backend.controller.MotorControl",
            lambda ser: _FakeMotorControl(ser, respond_ids=respond_ids, switch_ok=switch_ok),
        ),
    ):
        with pytest.raises(RuntimeError, match=err_match):
            SlaveArm("/dev/ttyACM0").setup()


def test_slave_real_pose_validation_locking_and_adaptive_shutdown():
    fake_mc: _FakeMotorControl | None = None

    def make_mc(ser):
        nonlocal fake_mc
        fake_mc = _FakeMotorControl(ser, respond_ids=range(1, 8), io_delay=0.001)
        return fake_mc

    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch("backend.controller.MotorControl", make_mc),
    ):
        arm = SlaveArm("/dev/ttyACM0")
        measured = arm.setup()
        assert math.isclose(measured["joint1"], -0.1, abs_tol=1e-6)

        # Reject missing key or NaN before touching CAN bus
        with pytest.raises(ValueError):
            arm.send_joint_states({"joint1": 0.0})
        bad = {k: 0.0 for k in ALL_JOINTS}
        bad["joint2"] = float("nan")
        with pytest.raises(ValueError):
            arm.send_joint_states(bad)
        assert fake_mc.sent_positions == []

        # Concurrent send + recover strictly serialized by _io_lock
        pose = {k: 0.0 for k in ALL_JOINTS}
        t1 = threading.Thread(target=lambda: [arm.send_joint_states(pose) for _ in range(4)])
        t2 = threading.Thread(target=arm.recover)
        t1.start()
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        assert fake_mc.max_concurrent == 1

        # Real SlaveArm.safe_shutdown adapts step count for large poses (3.0 / 0.6 = 5s → 125 steps)
        fake_mc.sent_positions.clear()
        with patch("backend.controller.time.sleep"):
            arm.safe_shutdown(from_js={**pose, "joint3": -3.0}, min_duration=2.0, max_vel_rad_s=0.6)
        assert len(fake_mc.sent_positions) >= 125 * 7
        assert arm.torque_enabled is False


def test_slave_feedback_loss_stops_active_playback_and_reconnects_idle(tmp_path: Path):
    cfg = Config.from_env()
    cfg.mock = False
    lib = ActionLibrary(tmp_path)
    action = lib.create(
        frames=[{"t": 0.0, "joint_states": dict.fromkeys(ALL_JOINTS, 0.0)}],
        name="wave",
    )
    motor_control = _FakeMotorControl(None)
    ctrl = Controller(cfg, lib)
    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch("backend.controller.MotorControl", return_value=motor_control),
        patch("backend.controller.detect_slave_port", return_value="/dev/ttyACM0"),
        patch("backend.controller.detect_master_port", return_value=None),
        patch("backend.controller.os.path.exists", return_value=True),
        patch("backend.controller.time.sleep"),
    ):
        ctrl.probe_hardware_once()
        ctrl.start_playback(action.id, mode="loop")

        motor_control.respond_ids.remove(3)
        ctrl.probe_hardware_once()
        assert ctrl.mode == "offline"
        assert not ctrl.slaves
        assert not ctrl.play_queue

        motor_control.respond_ids.add(3)
        ctrl.probe_hardware_once()
        assert ctrl.mode == "standby"
        assert not ctrl.play_queue


def test_shutdown_keeps_torque_if_home_not_confirmed():
    motor_control = _FakeMotorControl(None)
    motor_control.track_position = False
    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch("backend.controller.MotorControl", return_value=motor_control),
        patch("backend.controller.time.sleep"),
    ):
        arm = SlaveArm("/dev/ttyACM0")
        arm.setup()
        with pytest.raises(RuntimeError, match="回零"):
            arm.safe_shutdown()
        assert arm.torque_enabled


def test_active_motion_health_check_skips_blocking_refresh_and_detects_timeout():
    motor_control = _FakeMotorControl(None)
    pose = dict.fromkeys(ALL_JOINTS, 0.0)
    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch("backend.controller.MotorControl", return_value=motor_control),
        patch("backend.controller.time.sleep"),
    ):
        arm = SlaveArm("/dev/ttyACM0", gripper_force=600)
        arm.setup()
        motor_control.refresh_calls = 0

        # Active control streaming: health check must NOT call refresh_motor_status (zero stutter)
        arm.send_joint_states(pose)
        arm.check_health(active_window_s=0.5, feedback_timeout_s=1.0)
        assert motor_control.refresh_calls == 0
        # Configured gripper force propagates to motor 7
        assert motor_control.sent_positions[-1] == (7, 0.0, 2000, 600)

        # Motor 3 stops replying mid-motion → caught once feedback timeout elapses
        motor_control.respond_ids.remove(3)
        arm._last_feedback_ts[2] -= 2.0
        arm.send_joint_states(pose)
        with pytest.raises(RuntimeError, match="joint3"):
            arm.check_health(active_window_s=0.5, feedback_timeout_s=1.0)


@pytest.mark.parametrize("gripper_state", ["missing", "offset"])
def test_disable_at_home_ignores_missing_or_offset_gripper(gripper_state: str):
    respond = set(range(1, 7)) if gripper_state == "missing" else set(range(1, 8))
    motor_control = _FakeMotorControl(None, respond_ids=respond)
    for sid in range(1, 7):
        motor_control.positions[sid] = 0.02
    motor_control.positions[7] = -0.15  # mechanical closed-stop offset
    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch("backend.controller.MotorControl", return_value=motor_control),
        patch("backend.controller.time.sleep"),
    ):
        arm = SlaveArm("/dev/ttyACM0")
        arm.setup()
        arm.disable_at_home()
        assert arm.torque_enabled is False


# ---------------------------------------------------------------------------
# PiPER_MateAgilex, probe_master_port & port disambiguation
# ---------------------------------------------------------------------------

class _FakeStaraiHandler:
    def __init__(self, port, baud, *, online_servos=None, fail_after_reads=None):
        self.uart = SimpleNamespace(dtr=True, rts=True)
        self.opened = False
        self.closed = False
        self.unlocked_ids: list[int] = []
        self.reset_ids: list[int] = []
        self.online_servos = set(range(7)) if online_servos is None else set(online_servos)
        self.fail_after_reads = fail_after_reads
        self.read_calls = 0
        self.servos = {i: SimpleNamespace(angle_monitor=0.0) for i in range(7)}
        self.write = {"Stop_On_Control_Mode": lambda sid, mode, p: self.unlocked_ids.append(sid)}
        self.sync_read = {"Monitor": self._sync_monitor}

    def openPort(self):
        self.opened = True

    def closePort(self):
        self.closed = True

    def reset_multi_turn_angle(self, sid):
        self.reset_ids.append(sid)

    def _sync_monitor(self, servos_id):
        self.read_calls += 1
        powered = self.fail_after_reads is None or self.read_calls <= self.fail_after_reads
        out = {}
        for name, sid in servos_id.items():
            if powered and sid in self.online_servos:
                self.servos[sid].angle_monitor = 10.0 + sid
            out[name] = SimpleNamespace(current_position=self.servos[sid].angle_monitor)
        return out


def test_master_probe_readonly_and_power_loss_detection():
    created: list[_FakeStaraiHandler] = []

    def probe_factory(port, baud):
        h = _FakeStaraiHandler(port, baud, online_servos={0})
        created.append(h)
        return h

    with patch("backend.pipermate.StaraiPortHandler", probe_factory):
        assert probe_master_port("/dev/ttyUSB1") is True
        h = created[0]
        assert h.opened and h.closed
        assert h.uart.dtr is False and h.uart.rts is False
        assert h.unlocked_ids == [] and h.reset_ids == []

    # Full master init: per-servo reset (never 0xFF) + cache clear catches 12V drop
    created.clear()

    def master_factory(port, baud):
        h = _FakeStaraiHandler(port, baud, online_servos=range(7), fail_after_reads=2)
        created.append(h)
        return h

    with patch("backend.pipermate.StaraiPortHandler", master_factory):
        master = PiPER_MateAgilex("/dev/ttyUSB1")
        assert created[0].reset_ids == [0, 1, 2, 3, 4, 5, 6]
        assert len(master.get_fashionstar_joint_states()) == 7
        with pytest.raises(serial.SerialException):
            master.get_fashionstar_joint_states()


@pytest.mark.parametrize("working_baud,forced_baud", [(1_000_000, None), (115_200, None), (115_200, 115_200)])
def test_master_connects_at_detected_baudrate(tmp_path: Path, monkeypatch, working_baud: int, forced_baud: int | None):
    if forced_baud is None:
        monkeypatch.delenv("MASTER_BAUDRATE", raising=False)
    else:
        monkeypatch.setenv("MASTER_BAUDRATE", str(forced_baud))
    cfg = Config.from_env()
    cfg.mock = False
    ctrl = Controller(cfg, ActionLibrary(tmp_path))
    ports = [
        SimpleNamespace(device="/dev/ttyUSB0", vid=0x1A86, pid=0x7523, manufacturer="QinHeng", product="CH340"),
    ]
    with (
        patch("backend.controller.detect_slave_port", return_value=None),
        patch("backend.controller.serial.tools.list_ports.comports", return_value=ports),
        patch("backend.controller.probe_master_port", side_effect=lambda port, baud=115_200: baud == working_baud) as probe,
        patch("backend.controller.PiPER_MateAgilex", return_value=MockMaster()) as connect,
    ):
        ctrl.probe_hardware_once()
        assert ctrl.master is not None
        assert connect.call_args.kwargs["fashionstar_baud"] == working_baud
        if forced_baud is not None:
            assert probe.call_count == 1


def test_port_detection_dual_ch340_cooldown_and_ch343_slave():
    fake_ch340s = [
        SimpleNamespace(device="/dev/ttyUSB0", vid=0x1A86, pid=0x7523, manufacturer="QinHeng", product="CH340"),
        SimpleNamespace(device="/dev/ttyUSB1", vid=0x1A86, pid=0x7523, manufacturer="QinHeng", product="CH340"),
    ]
    probed: list[str] = []
    cooldowns: dict[str, float] = {}

    with (
        patch("backend.controller.serial.tools.list_ports.comports", return_value=fake_ch340s),
        patch("backend.controller.probe_master_port", side_effect=lambda port, baud: (probed.append(port), port == "/dev/ttyUSB1")[1]),
    ):
        assert detect_master_port(probe=True, failed_cooldowns=cooldowns) == ("/dev/ttyUSB1", 1_000_000)
        assert probed == ["/dev/ttyUSB0", "/dev/ttyUSB0", "/dev/ttyUSB1"]
        probed.clear()
        # Failed /dev/ttyUSB0 is skipped while on cooldown
        assert detect_master_port(probe=True, failed_cooldowns=cooldowns) == ("/dev/ttyUSB1", 1_000_000)
        assert probed == ["/dev/ttyUSB1"]

    for dev, vid, pid, mfr, prod in [
        ("/dev/ttyACM0", 0x2E88, 0x4603, "HDSC", "CDC Device"),
        ("/dev/ttyCH343USB0", 0x1A86, 0x55D3, "WCH", "USB Single Serial"),
    ]:
        ports = [SimpleNamespace(device=dev, vid=vid, pid=pid, manufacturer=mfr, product=prod)]
        with patch("backend.controller.serial.tools.list_ports.comports", return_value=ports):
            assert detect_slave_port() == dev


# ---------------------------------------------------------------------------
# LeRobot recording import contract
# ---------------------------------------------------------------------------

def test_lerobot_import_conversion_validation_and_batch(tmp_path: Path, monkeypatch):
    assert math.isclose(unwrap_angle_deg(365.0, -145.0, 145.0), 5.0, abs_tol=1e-6)
    assert math.isclose(unwrap_angle_deg(-350.0, -145.0, 145.0), 10.0, abs_tol=1e-6)

    valid_act = {
        "shoulder_pan.pos": 365.0,   # unwraps to 5° → -5° after joint1 flip
        "shoulder_lift.pos": 60.0,
        "elbow_flex.pos": -45.0,
        "wrist_flex.pos": 20.0,
        "wrist_yaw.pos": 15.0,
        "wrist_roll.pos": 10.0,
        "gripper.pos": 30.0,
    }
    conv = convert_frame_action(valid_act)
    assert math.isclose(conv["joint1"], math.radians(-5.0), rel_tol=1e-4)
    assert math.isclose(conv["joint2"], math.radians(-60.0), rel_tol=1e-4)
    assert math.isclose(conv["gripper"], math.radians(-180.0), rel_tol=1e-4)

    with pytest.raises(ValueError):
        convert_frame_action({**valid_act, "shoulder_pan.pos": float("nan")})
    with pytest.raises(ValueError):
        convert_frame_action({"shoulder_pan.pos": 0.0})

    # Batch import: skip invalid leading frame, reject bad timestamps, dedupe same name
    src_dir, dest_dir = tmp_path / "src", tmp_path / "dest"
    src_dir.mkdir()
    good = src_dir / "a_good.json"
    good.write_text(json.dumps({
        "name": "good_dance",
        "frames": [
            {"t": 99.0, "meta": "skip"},
            {"t": 10.0, "action": valid_act},
            {"t": 10.5, "action": valid_act},
        ],
    }), encoding="utf-8")
    bad_ts = src_dir / "b_bad.json"
    bad_ts.write_text(json.dumps({
        "name": "bad_ts",
        "frames": [{"t": 1.0, "action": valid_act}, {"t": 0.5, "action": valid_act}],
    }), encoding="utf-8")
    (src_dir / "c_dup.json").write_text(good.read_text(encoding="utf-8"), encoding="utf-8")

    name, frames, stats = convert_lerobot_file(good)
    assert name == "good_dance" and frames[0]["t"] == 0.0 and math.isclose(stats["duration_s"], 0.65, abs_tol=1e-3)
    with pytest.raises(ValueError, match="non-monotonic"):
        convert_lerobot_file(bad_ts)

    monkeypatch.setattr("sys.argv", ["import_lerobot_recordings.py", str(src_dir), "--dest", str(dest_dir)])
    assert import_main() == 1
    imported = ActionLibrary(dest_dir).list()
    assert len(imported) == 1 and imported[0].name == "good_dance"
