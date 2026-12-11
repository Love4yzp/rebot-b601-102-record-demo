"""Automated tests for v2 standby-first state machine, auto-online, and all-mode safety."""
from __future__ import annotations

import math
import time
from pathlib import Path

import pytest

from backend.config import Config
from backend.controller import Controller, ControllerError
from backend.pipermate import JOINT_RAD_LIMITS, unwrap_angle_deg
from backend.storage import ActionLibrary
from scripts.import_lerobot_recordings import convert_frame_action


def _make_cfg(tmp_path: Path, **overrides) -> Config:
    base = dict(
        master_port=None,
        slave_port=None,
        baudrate=921600,
        update_rate_hz=50,
        gripper_exist=True,
        mock=True,
        mock_slave=True,
        mock_master=False,
        hardware_probe_interval_s=0.1,
        mode_lock_path=None,
        recordings_dir=tmp_path,
        return_time_s=0.1,
        transition_time_s=0.05,
        follow_transition_time_s=0.08,
        queue_blend_time_s=0.05,
        loop_blend_time_s=0.05,
        end_hold_time_s=0.02,
        home_disable_time_s=0.05,
        record_filter_alpha=0.35,
        min_record_interval_s=0.01,
        min_joint_change_rad=0.003,
        safety_default_enabled=True,
        max_joint_vel_rad_s=4.0,
        transition_max_vel_rad_s=2.0,
        spike_threshold_rad=1.5,
        recover_blend_time_s=0.05,
        auto_play_action=None,
        auto_play_delay_s=0.15,
        ws_push_hz=20,
    )
    base.update(overrides)
    return Config(**base)


def _make_action(lib: ActionLibrary, name: str, target_j1: float = 0.2, duration: float = 0.12):
    frames = [
        {"t": 0.0, "joint_states": {"joint1": 0.0, "joint2": -0.2, "joint3": -0.2, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
        {"t": duration / 2, "joint_states": {"joint1": target_j1, "joint2": -0.3, "joint3": -0.3, "joint4": 0.1, "joint5": 0.0, "joint6": 0.0, "gripper": -0.2}},
        {"t": duration, "joint_states": {"joint1": target_j1, "joint2": -0.3, "joint3": -0.3, "joint4": 0.1, "joint5": 0.0, "joint6": 0.0, "gripper": -0.2}},
    ]
    return lib.create(frames=frames, name=name)


def _step_until(ctrl: Controller, predicate, timeout_s: float = 2.0, dt: float = 0.02):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        ctrl._tick_autoplay()
        mode = ctrl.mode
        if mode == "transition":
            js, should_disable = ctrl._update_transition()
            if js:
                ctrl._send_safely(js, dt, source="transition")
            if should_disable:
                for s in list(ctrl.slaves):
                    s.disable_all()
        elif mode == "playback":
            js = ctrl._update_playback()
            if js:
                ctrl._send_safely(js, dt, source="playback")
        elif mode in ("follow", "record"):
            js = ctrl._read_master_live()
            if js:
                ctrl._send_safely(js, dt, source=mode)
        elif mode == "return_to_follow":
            js = ctrl._update_return_to_follow()
            if js:
                ctrl._send_safely(js, dt, source="return_to_follow")
        if predicate():
            return True
        time.sleep(dt)
    return predicate()


def test_offline_without_hardware_stays_alive(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    cfg = _make_cfg(tmp_path, mock_slave=False, mock_master=False)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()
    snap = ctrl.snapshot()
    assert snap["mode"] == "offline"
    assert snap["slave_connected"] is False
    assert snap["master_connected"] is False

    # Hot-plug slave only → auto-online to standby
    ctrl.set_mock_hardware(slave=True, master=False)
    snap = ctrl.snapshot()
    assert snap["mode"] == "standby"
    assert snap["slave_connected"] is True
    assert snap["master_connected"] is False


def test_slave_only_sequence_playback_without_master(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    a1 = _make_action(lib, "dance_part_1", target_j1=0.25, duration=0.1)
    a2 = _make_action(lib, "dance_part_2", target_j1=-0.25, duration=0.1)

    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()

    assert ctrl.mode == "standby"
    # Teleop & record must be rejected when master is absent
    with pytest.raises(ControllerError):
        ctrl.enter_follow()
    with pytest.raises(ControllerError):
        ctrl.start_record("test")

    # Sequence playback works WITHOUT master and finishes safely in standby
    ctrl.start_playback_queue([a1.id, a2.id], mode="once")
    assert ctrl.mode == "transition"
    assert ctrl.transition_kind == "to_action"

    saw_second = False
    def check_done():
        nonlocal saw_second
        if ctrl.play_queue_index == 1:
            saw_second = True
        return saw_second and ctrl.mode == "standby"

    assert _step_until(ctrl, check_done, timeout_s=3.0)
    assert ctrl.mode == "standby"
    assert ctrl.master is None


def test_playback_safety_clamps_limits_and_pauses_on_spike(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    # Action with out-of-range joint1 and a massive mid-action spike (2.2 rad jump in 1 frame)
    bad_frames = [
        {"t": 0.0, "joint_states": {"joint1": 0.0, "joint2": 0.0, "joint3": 0.0, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
        {"t": 0.02, "joint_states": {"joint1": 9.9, "joint2": 0.0, "joint3": 0.0, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
        {"t": 0.1, "joint_states": {"joint1": 9.9, "joint2": 0.0, "joint3": 0.0, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
    ]
    bad = lib.create(frames=bad_frames, name="corrupt_spike")

    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False, spike_threshold_rad=1.0)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()

    ctrl.start_playback(bad.id, mode="once")
    assert _step_until(ctrl, lambda: ctrl.mode == "paused", timeout_s=2.0)
    assert ctrl.last_error and "安全熔断" in ctrl.last_error
    # Slave must never have received an unclamped command
    lo, hi = JOINT_RAD_LIMITS["joint1"]
    assert lo <= ctrl.slaves[0].get_measured_joint_states()["joint1"] <= hi


def test_adaptive_transition_slows_down_for_far_start_pose(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    far_frames = [
        {"t": 0.0, "joint_states": {"joint1": 1.8, "joint2": 0.0, "joint3": 0.0, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
        {"t": 0.2, "joint_states": {"joint1": 1.8, "joint2": 0.0, "joint3": 0.0, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
    ]
    far = lib.create(frames=far_frames, name="far_start")
    cfg = _make_cfg(tmp_path, transition_time_s=0.6, transition_max_vel_rad_s=0.9)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()
    ctrl.start_playback(far.id, mode="once")
    # 1.8 rad / 0.9 rad/s = 2.0s > 0.6s base transition time
    assert ctrl.transition_duration_s >= 1.99


def test_hot_unplug_master_does_not_interrupt_playback_but_stops_follow(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    act = _make_action(lib, "dance", duration=0.5)
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=True)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()

    # Start playback from standby, then unplug master → playback continues undisturbed
    ctrl.start_playback(act.id, mode="loop")
    assert _step_until(ctrl, lambda: ctrl.mode == "playback", timeout_s=1.0)
    ctrl.set_mock_hardware(master=False)
    assert ctrl.mode == "playback"
    assert ctrl.master is None

    # Replug master, enter follow, then unplug master → safely drops to standby
    ctrl.enter_standby()
    ctrl.set_mock_hardware(master=True)
    ctrl.enter_follow()
    assert _step_until(ctrl, lambda: ctrl.mode == "follow", timeout_s=1.5)
    ctrl.set_mock_hardware(master=False)
    assert ctrl.mode == "standby"


def test_home_disable_and_auto_reenable_on_next_play(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    act = _make_action(lib, "wave")
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()

    ctrl.home_and_disable()
    assert _step_until(ctrl, lambda: ctrl.mode == "standby" and not ctrl.slaves[0].torque_enabled, timeout_s=1.5)
    assert ctrl.snapshot()["slave_torque_enabled"] is False

    # Playing again automatically re-enables torque and transitions smoothly
    ctrl.start_playback(act.id, mode="once")
    assert ctrl.snapshot()["slave_torque_enabled"] is True
    assert ctrl.mode == "transition"


def test_hardware_release_and_claim(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=True)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()
    assert ctrl.mode == "standby"

    snap = ctrl.release_hardware()
    assert snap["mode"] == "released"
    assert snap["slave_connected"] is False
    assert snap["master_connected"] is False

    # Probing while released must remain released
    ctrl.probe_hardware_once()
    assert ctrl.mode == "released"

    snap = ctrl.claim_hardware()
    assert snap["mode"] == "standby"
    assert snap["slave_connected"] is True


def test_boot_autoplay_triggers_once_on_cold_boot_only(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    act = _make_action(lib, "跳舞")
    # Settings enforce minimum 1.0s safety countdown
    saved = lib.update_settings(auto_play_enabled=True, auto_play_action_ids=[act.id], auto_play_delay_s=1.0)
    assert saved.auto_play_delay_s == 1.0

    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False, auto_play_delay_s=1.0)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()
    assert ctrl.snapshot()["auto_play_countdown_s"] is not None

    assert _step_until(ctrl, lambda: ctrl.mode in ("transition", "playback"), timeout_s=2.0)
    # Pause and resume must NOT re-arm auto-play
    ctrl.pause()
    ctrl.resume()
    assert ctrl.mode == "standby"
    assert ctrl.snapshot()["auto_play_countdown_s"] is None


def test_fastapi_http_endpoints_slave_only(tmp_path: Path):
    from fastapi.testclient import TestClient
    from backend.app import build_app

    lib = ActionLibrary(tmp_path)
    act = _make_action(lib, "跳舞")
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False)
    app = build_app(cfg)

    with TestClient(app) as client:
        # Wait briefly for supervisor thread to bring mock slave online
        deadline = time.monotonic() + 2.0
        state = {}
        while time.monotonic() < deadline:
            state = client.get("/api/state").json()
            if state["slave_connected"]:
                break
            time.sleep(0.05)
        assert state["mode"] == "standby"
        assert state["slave_connected"] is True
        assert state["master_connected"] is False

        # Teleop rejected without master
        r = client.post("/api/follow")
        assert r.status_code == 409

        # Sequence playback succeeds without master
        r = client.post("/api/actions/play", json={"action_ids": [act.id], "mode": "once"})
        assert r.status_code == 200
        assert r.json()["mode"] == "transition"

        # Emergency stop locks in paused, resume returns to standby
        assert client.post("/api/pause").json()["mode"] == "paused"
        assert client.post("/api/resume").json()["mode"] == "standby"

        # Release & claim hardware
        assert client.post("/api/hardware/release").json()["mode"] == "released"
        assert client.post("/api/hardware/claim").json()["mode"] == "standby"


def test_lerobot_conversion_and_angle_unwrap():
    assert abs(unwrap_angle_deg(365.0, -145.0, 145.0) - 5.0) < 1e-6
    assert abs(unwrap_angle_deg(-350.0, -145.0, 145.0) - 10.0) < 1e-6

    converted = convert_frame_action({
        "shoulder_pan.pos": 30.0,
        "shoulder_lift.pos": 60.0,
        "elbow_flex.pos": -45.0,
        "wrist_flex.pos": 20.0,
        "wrist_yaw.pos": 15.0,
        "wrist_roll.pos": 10.0,
        "gripper.pos": 30.0,
    })
    assert math.isclose(converted["joint1"], math.radians(-30.0), rel_tol=1e-4)
    assert math.isclose(converted["joint2"], math.radians(-60.0), rel_tol=1e-4)
    assert math.isclose(converted["joint3"], math.radians(-45.0), rel_tol=1e-4)
    assert math.isclose(converted["joint6"], math.radians(-10.0), rel_tol=1e-4)
    assert math.isclose(converted["gripper"], math.radians(-180.0), rel_tol=1e-4)

    # Multi-turn unwrap (365 deg → 5 deg → -5 deg after joint1 direction flip)
    wrapped = convert_frame_action({
        "shoulder_pan.pos": 365.0,
        "shoulder_lift.pos": 0.0,
        "elbow_flex.pos": 0.0,
        "wrist_flex.pos": 0.0,
        "wrist_yaw.pos": 0.0,
        "wrist_roll.pos": 0.0,
        "gripper.pos": 0.0,
    })
    assert math.isclose(wrapped["joint1"], math.radians(-5.0), rel_tol=1e-4)

    # Reject NaN and missing keys
    with pytest.raises(ValueError):
        convert_frame_action({"shoulder_pan.pos": float("nan")})
    with pytest.raises(ValueError):
        convert_frame_action({"shoulder_pan.pos": 0.0})


def test_p0_missing_or_nan_joint_triggers_safety_pause_never_zero(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    corrupt = lib.create(
        frames=[
            {"t": 0.0, "joint_states": {"joint1": 0.4, "joint2": -0.5, "joint3": -0.5, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
            {"t": 0.04, "joint_states": {"joint1": float("nan"), "joint2": -0.5, "joint3": -0.5, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
            {"t": 0.1, "joint_states": {"joint1": 0.4, "joint2": -0.5, "joint3": -0.5, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
        ],
        name="nan_frame",
    )
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()
    ctrl.last_output_joint_states = {
        "joint1": 0.4, "joint2": -0.5, "joint3": -0.5,
        "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0,
    }
    ctrl.slaves[0].send_joint_states(ctrl.last_output_joint_states)

    ctrl.start_playback(corrupt.id, mode="once")
    assert _step_until(ctrl, lambda: ctrl.mode == "paused", timeout_s=2.0)
    assert ctrl.last_error and "缺失或含非法值" in ctrl.last_error
    # Joint1 must stay near 0.4, never slammed to 0.0
    assert ctrl.slaves[0].get_measured_joint_states()["joint1"] > 0.3


def test_p0_safe_shutdown_adaptive_duration_for_large_pose(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()
    slave = ctrl.slaves[0]
    ctrl.last_output_joint_states = {
        "joint1": 0.0, "joint2": -2.5, "joint3": -3.0,
        "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0,
    }
    ctrl.release_hardware()
    # 3.0 rad / 0.6 rad/s = 5.0s (> fixed 2.0s)
    assert slave.last_shutdown_duration_s >= 4.99


def test_p0_recover_blocks_motion_and_pause_aborts(tmp_path: Path):
    import threading

    lib = ActionLibrary(tmp_path)
    act = _make_action(lib, "dance")
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False, recover_blend_time_s=0.6)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()
    ctrl.last_output_joint_states = {
        "joint1": 1.0, "joint2": -1.0, "joint3": -1.0,
        "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0,
    }

    t = threading.Thread(target=ctrl.recover)
    t.start()
    time.sleep(0.05)
    assert ctrl.snapshot()["recovering"] is True

    # Starting motion during recover must be rejected
    with pytest.raises(ControllerError):
        ctrl.start_playback(act.id, mode="once")

    # Emergency stop aborts recover quickly
    ctrl.pause()
    t.join(timeout=1.0)
    assert not t.is_alive()
    assert ctrl.mode == "paused"
    assert ctrl.snapshot()["recovering"] is False


def test_p0_claim_hardware_concurrent_no_double_attach(tmp_path: Path):
    import threading

    lib = ActionLibrary(tmp_path)
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=True)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()
    ctrl.release_hardware()

    t1 = threading.Thread(target=ctrl.claim_hardware)
    t2 = threading.Thread(target=ctrl.probe_hardware_once)
    t1.start()
    t2.start()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

    assert ctrl.mode == "standby"
    assert len(ctrl.slaves) == 1
    assert ctrl.master is not None


def test_p1_single_frame_action_finishes_cleanly(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    one = lib.create(
        frames=[{"t": 0.0, "joint_states": {"joint1": 0.1, "joint2": -0.1, "joint3": -0.1, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}}],
        name="single_pose",
    )
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()
    ctrl.start_playback(one.id, mode="once")
    assert _step_until(ctrl, lambda: ctrl.mode == "standby", timeout_s=2.0)


def test_p1_follow_to_playback_once_returns_to_follow(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    act = _make_action(lib, "nod", duration=0.08)
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=True)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()

    ctrl.enter_follow()
    assert _step_until(ctrl, lambda: ctrl.mode == "follow", timeout_s=2.0)

    ctrl.start_playback(act.id, mode="once")
    saw_return = False
    def done():
        nonlocal saw_return
        if ctrl.mode == "return_to_follow":
            saw_return = True
        return saw_return and ctrl.mode == "follow"

    assert _step_until(ctrl, done, timeout_s=3.0)
