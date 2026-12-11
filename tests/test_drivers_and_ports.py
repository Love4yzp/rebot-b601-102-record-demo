"""Unit tests for SlaveArm, PiPER_MateAgilex, probe_master_port, and port detection.

Uses lightweight fake serial/SDK doubles to exercise the REAL driver code paths
that MockSlave/MockMaster cannot cover (CAN response verification, NaN rejection,
serial I/O locking, per-servo multi-turn reset, cache invalidation on 12V loss,
dual-CH340 disambiguation with backoff, and CH343 slave detection).
"""
from __future__ import annotations

import math
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import serial

from backend.controller import (
    ALL_JOINTS,
    SlaveArm,
    detect_master_port,
    detect_slave_port,
)
from backend.pipermate import PiPER_MateAgilex, probe_master_port


# ---------------------------------------------------------------------------
# SlaveArm real driver safety tests (with fake MotorControl & serial)
# ---------------------------------------------------------------------------

class _FakeSerial:
    def __init__(self, port, baudrate, timeout=0.5):
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.is_open = True

    def open(self):
        self.is_open = True

    def close(self):
        self.is_open = False


class _FakeMotorControl:
    def __init__(self, ser, *, respond_ids=None, switch_ok=True, io_delay=0.0):
        self.serial_ = ser
        self.motors = []
        self.respond_ids = set(range(1, 8)) if respond_ids is None else set(respond_ids)
        self.switch_ok = switch_ok
        self.io_delay = io_delay
        self.in_flight = 0
        self.max_concurrent = 0
        self.disabled_ids = []
        self.sent_positions = []

    def _track_enter(self):
        self.in_flight += 1
        self.max_concurrent = max(self.max_concurrent, self.in_flight)
        if self.io_delay:
            time.sleep(self.io_delay)

    def _track_exit(self):
        self.in_flight -= 1

    def addMotor(self, m):
        self.motors.append(m)

    def disable(self, m):
        self._track_enter()
        self.disabled_ids.append(m.SlaveID)
        self._track_exit()

    def switchControlMode(self, m, mode):
        self._track_enter()
        self._track_exit()
        return self.switch_ok

    def enable(self, m):
        self._track_enter()
        self._track_exit()

    def refresh_motor_status(self, m):
        self._track_enter()
        if m.SlaveID in self.respond_ids:
            # Simulate non-zero real physical pose
            m.state_q = -0.1 * m.SlaveID
        self._track_exit()

    def recv(self):
        return

    def control_Pos_Vel(self, m, pos, vel):
        self._track_enter()
        self.sent_positions.append((m.SlaveID, pos, vel))
        self._track_exit()

    def control_pos_force(self, m, pos, vel, force):
        self._track_enter()
        self.sent_positions.append((m.SlaveID, pos, vel, force))
        self._track_exit()


def test_slave_setup_rejects_unpowered_motors_no_fake_zero():
    """P0-1: USB-CAN adapter plugged in but 24V power OFF → must raise, never return fake 0.0."""
    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch(
            "backend.controller.MotorControl",
            lambda ser: _FakeMotorControl(ser, respond_ids=[]),
        ),
    ):
        arm = SlaveArm("/dev/ttyACM0")
        with pytest.raises(RuntimeError, match="24V"):
            arm.setup()


def test_slave_setup_rejects_switch_control_mode_failure():
    """P0-1: switchControlMode returning False on any arm joint must abort setup."""
    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch(
            "backend.controller.MotorControl",
            lambda ser: _FakeMotorControl(ser, respond_ids=range(1, 8), switch_ok=False),
        ),
    ):
        arm = SlaveArm("/dev/ttyACM0")
        with pytest.raises(RuntimeError, match="切换控制模式失败"):
            arm.setup()


def test_slave_setup_returns_real_measured_pose_and_rejects_incomplete_send():
    """P0-1 & P0-2: setup reads real non-zero pose; send_joint_states rejects missing/NaN."""
    fake_mc = None

    def make_mc(ser):
        nonlocal fake_mc
        fake_mc = _FakeMotorControl(ser, respond_ids=range(1, 8))
        return fake_mc

    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch("backend.controller.MotorControl", make_mc),
    ):
        arm = SlaveArm("/dev/ttyACM0")
        measured = arm.setup()
        assert math.isclose(measured["joint1"], -0.1, abs_tol=1e-6)
        assert math.isclose(measured["joint3"], -0.3, abs_tol=1e-6)

        # Missing key must raise ValueError (never fallback to 0.0)
        with pytest.raises(ValueError):
            arm.send_joint_states({"joint1": 0.0})

        # NaN value must raise ValueError
        bad = {k: 0.0 for k in ALL_JOINTS}
        bad["joint2"] = float("nan")
        with pytest.raises(ValueError):
            arm.send_joint_states(bad)
        assert fake_mc.sent_positions == []


def test_slave_io_lock_serializes_concurrent_send_and_recover():
    """P0-3: Concurrent send_joint_states and recover must never overlap on the serial bus."""
    fake_mc = None

    def make_mc(ser):
        nonlocal fake_mc
        fake_mc = _FakeMotorControl(ser, respond_ids=range(1, 8), io_delay=0.002)
        return fake_mc

    with (
        patch("backend.controller.serial.Serial", _FakeSerial),
        patch("backend.controller.MotorControl", make_mc),
    ):
        arm = SlaveArm("/dev/ttyACM0")
        arm.setup()
        pose = {k: 0.0 for k in ALL_JOINTS}

        errors: list[Exception] = []

        def sender():
            try:
                for _ in range(5):
                    arm.send_joint_states(pose)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        def recoverer():
            try:
                arm.recover()
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        t1 = threading.Thread(target=sender)
        t2 = threading.Thread(target=recoverer)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not errors
        assert fake_mc.max_concurrent == 1


# ---------------------------------------------------------------------------
# PiPER_MateAgilex & probe_master_port tests (real SDK behavior)
# ---------------------------------------------------------------------------

class _FakeServoInfo:
    def __init__(self, angle=None):
        self.angle_monitor = angle


class _FakeStaraiHandler:
    """Simulates fashionstar_uart_sdk PortHandler including stale cache behavior."""

    def __init__(self, port, baud, *, online_servos=None, fail_after_reads=None):
        self.port = port
        self.baud = baud
        self.uart = SimpleNamespace(dtr=True, rts=True)
        self.opened = False
        self.closed = False
        self.unlocked_ids = []
        self.reset_ids = []
        self.online_servos = set(range(7)) if online_servos is None else set(online_servos)
        self.fail_after_reads = fail_after_reads
        self.read_calls = 0
        self.servos = {i: _FakeServoInfo(0.0) for i in range(7)}

        self.write = {"Stop_On_Control_Mode": self._stop_on_control}
        self.sync_read = {"Monitor": self._sync_monitor}

    def openPort(self):
        self.opened = True

    def closePort(self):
        self.closed = True

    def _stop_on_control(self, sid, mode, power):
        self.unlocked_ids.append((sid, mode))

    def reset_multi_turn_angle(self, sid):
        self.reset_ids.append(sid)

    def _sync_monitor(self, servos_id):
        self.read_calls += 1
        powered = self.fail_after_reads is None or self.read_calls <= self.fail_after_reads
        out = {}
        for name, sid in servos_id.items():
            if powered and sid in self.online_servos:
                self.servos[sid].angle_monitor = 10.0 + sid
            # Notice: like the real SDK, if not powered we DO NOT update angle_monitor,
            # so unless caller cleared angle_monitor to None beforehand, stale data leaks!
            out[name] = SimpleNamespace(current_position=self.servos[sid].angle_monitor)
        return out


def test_probe_master_port_is_readonly_and_disables_dtr_rts():
    created: list[_FakeStaraiHandler] = []

    def factory(port, baud):
        h = _FakeStaraiHandler(port, baud, online_servos={0})
        created.append(h)
        return h

    with patch("backend.pipermate.StaraiPortHandler", factory):
        assert probe_master_port("/dev/ttyUSB1") is True
        h = created[0]
        assert h.opened and h.closed
        assert h.uart.dtr is False and h.uart.rts is False
        # Strictly read-only: no torque unlock, no multi-turn reset
        assert h.unlocked_ids == []
        assert h.reset_ids == []


def test_pipermate_uses_per_servo_reset_and_detects_12v_power_loss():
    """P1-1: Never broadcast 0xFF; clear angle_monitor cache so 12V loss raises immediately."""
    created: list[_FakeStaraiHandler] = []

    def factory(port, baud):
        # Succeeds on init read (call 1) and first live read (call 2), then 12V power drops
        h = _FakeStaraiHandler(port, baud, online_servos=range(7), fail_after_reads=2)
        created.append(h)
        return h

    with patch("backend.pipermate.StaraiPortHandler", factory):
        master = PiPER_MateAgilex("/dev/ttyUSB1", gripper_exist=True)
        h = created[0]
        assert 0xFF not in h.reset_ids
        assert h.reset_ids == [0, 1, 2, 3, 4, 5, 6]

        # Call 2: still powered → valid dict
        js = master.get_fashionstar_joint_states()
        assert len(js) == 7

        # Call 3: 12V dropped → cache was cleared so SDK returns None → raises SerialException
        with pytest.raises(serial.SerialException):
            master.get_fashionstar_joint_states()


# ---------------------------------------------------------------------------
# Dual-CH340 master port disambiguation & CH343 slave detection
# ---------------------------------------------------------------------------

def test_detect_master_port_disambiguates_dual_ch340_and_applies_cooldown():
    fake_ports = [
        SimpleNamespace(device="/dev/ttyUSB0", vid=0x1A86, pid=0x7523, manufacturer="QinHeng", product="CH340"),
        SimpleNamespace(device="/dev/ttyUSB1", vid=0x1A86, pid=0x7523, manufacturer="QinHeng", product="CH340"),
    ]
    probed: list[str] = []

    def fake_probe(dev: str) -> bool:
        probed.append(dev)
        return dev == "/dev/ttyUSB1"

    cooldowns: dict[str, float] = {}
    with (
        patch("backend.controller.serial.tools.list_ports.comports", return_value=fake_ports),
        patch("backend.controller.probe_master_port", side_effect=fake_probe),
    ):
        found = detect_master_port(probe=True, failed_cooldowns=cooldowns)
        assert found == "/dev/ttyUSB1"
        assert probed == ["/dev/ttyUSB0", "/dev/ttyUSB1"]
        assert "/dev/ttyUSB0" in cooldowns

        # Second scan skips /dev/ttyUSB0 because it's on cooldown
        probed.clear()
        found2 = detect_master_port(probe=True, failed_cooldowns=cooldowns)
        assert found2 == "/dev/ttyUSB1"
        assert probed == ["/dev/ttyUSB1"]


def test_detect_slave_port_supports_hdsc_and_ch343():
    hdsc_ports = [
        SimpleNamespace(device="/dev/ttyACM0", vid=0x2E88, pid=0x4603, manufacturer="HDSC", product="CDC Device"),
    ]
    ch343_ports = [
        SimpleNamespace(device="/dev/ttyCH343USB0", vid=0x1A86, pid=0x55D3, manufacturer="WCH", product="USB Single Serial"),
    ]
    with patch("backend.controller.serial.tools.list_ports.comports", return_value=hdsc_ports):
        assert detect_slave_port() == "/dev/ttyACM0"
    with patch("backend.controller.serial.tools.list_ports.comports", return_value=ch343_ports):
        assert detect_slave_port() == "/dev/ttyCH343USB0"
