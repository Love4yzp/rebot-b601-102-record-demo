"""Core tests for standby-first state machine, all-mode safety, auto-online,
flock ownership, and threaded HTTP/WebSocket end-to-end flows.
"""
from __future__ import annotations

import fcntl
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import build_app
from backend.config import Config
from backend.controller import Controller, ControllerError
from backend.pipermate import JOINT_RAD_LIMITS
from backend.storage import ActionLibrary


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
        hardware_probe_interval_s=0.05,
        mode_lock_path=None,
        recordings_dir=tmp_path,
        return_time_s=0.08,
        transition_time_s=0.05,
        follow_transition_time_s=0.06,
        queue_blend_time_s=0.04,
        loop_blend_time_s=0.04,
        end_hold_time_s=0.02,
        home_disable_time_s=0.05,
        record_filter_alpha=0.35,
        min_record_interval_s=0.01,
        min_joint_change_rad=0.001,
        safety_default_enabled=True,
        max_joint_vel_rad_s=4.0,
        transition_max_vel_rad_s=2.0,
        spike_threshold_rad=1.5,
        recover_blend_time_s=0.05,
        auto_play_action=None,
        auto_play_delay_s=1.0,
        ws_push_hz=25,
    )
    base.update(overrides)
    return Config(**base)


def _pose(j1: float = 0.0, j2: float = -0.2, j3: float = -0.2) -> dict[str, float]:
    return {
        "joint1": j1, "joint2": j2, "joint3": j3,
        "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0,
    }


def _make_action(lib: ActionLibrary, name: str, target_j1: float = 0.2, duration: float = 0.08):
    frames = [
        {"t": 0.0, "joint_states": _pose(0.0)},
        {"t": duration / 2, "joint_states": _pose(target_j1, -0.3, -0.3)},
        {"t": duration, "joint_states": _pose(target_j1, -0.3, -0.3)},
    ]
    return lib.create(frames=frames, name=name)


def _step_until(ctrl: Controller, predicate, timeout_s: float = 2.0, dt: float = 0.015) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        ctrl._tick_autoplay()
        mode = ctrl.mode
        if mode == "transition":
            js, should_disable = ctrl._update_transition()
            if js:
                ctrl._send_safely(js, dt, source="transition")
            if should_disable:
                ctrl._finish_home_and_disable()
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


def test_offline_startup_and_slave_auto_online(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    ctrl = Controller(_make_cfg(tmp_path, mock_slave=False, mock_master=False), lib)
    ctrl.probe_hardware_once()
    assert ctrl.mode == "offline"

    ctrl.set_mock_hardware(slave=True, master=False)
    snap = ctrl.snapshot()
    assert snap["mode"] == "standby"
    assert snap["slave_connected"] is True
    assert snap["master_connected"] is False


def test_slave_only_sequence_adaptive_transition_and_single_frame(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    a1 = _make_action(lib, "part1", target_j1=0.25)
    a2 = lib.create(frames=[{"t": 0.0, "joint_states": _pose(0.1)}], name="single_frame")
    far = lib.create(
        frames=[{"t": 0.0, "joint_states": _pose(1.8)}, {"t": 0.1, "joint_states": _pose(1.8)}],
        name="far_start",
    )

    ctrl = Controller(_make_cfg(tmp_path, transition_time_s=0.05, transition_max_vel_rad_s=0.9), lib)
    ctrl.probe_hardware_once()

    # Master-dependent modes rejected without master
    with pytest.raises(ControllerError):
        ctrl.enter_follow()
    with pytest.raises(ControllerError):
        ctrl.start_record("x")

    # Adaptive transition slows down when far from start pose (1.8 / 0.9 = 2.0s)
    ctrl.start_playback(far.id, mode="once")
    assert ctrl.transition_duration_s >= 1.99
    ctrl.enter_standby()

    # Multi-action sequence (including 1-frame tail) runs without master and returns to standby
    ctrl.start_playback_queue([a1.id, a2.id], mode="once")
    saw_second = False

    def done():
        nonlocal saw_second
        if ctrl.play_queue_index == 1:
            saw_second = True
        return saw_second and ctrl.mode == "standby"

    assert _step_until(ctrl, done, timeout_s=2.5)
    assert ctrl.master is None


@pytest.mark.parametrize(
    "bad_j1,expected_err",
    [
        (9.9, "安全熔断"),           # huge spike + out-of-range
        (float("nan"), "缺失或含非法值"),  # NaN must pause, never slam to 0.0
    ],
)
def test_playback_safety_gate_pauses_and_never_slams(tmp_path: Path, bad_j1: float, expected_err: str):
    lib = ActionLibrary(tmp_path)
    bad = lib.create(
        frames=[
            {"t": 0.0, "joint_states": _pose(0.4)},
            {"t": 0.03, "joint_states": _pose(bad_j1)},
            {"t": 0.1, "joint_states": _pose(0.4)},
        ],
        name="bad_action",
    )
    ctrl = Controller(_make_cfg(tmp_path, spike_threshold_rad=1.0), lib)
    ctrl.probe_hardware_once()
    start = _pose(0.4)
    ctrl.last_output_joint_states = dict(start)
    ctrl.slaves[0].send_joint_states(start)

    ctrl.start_playback(bad.id, mode="once")
    assert _step_until(ctrl, lambda: ctrl.mode == "paused", timeout_s=2.0)
    assert ctrl.last_error and expected_err in ctrl.last_error

    j1 = ctrl.slaves[0].get_measured_joint_states()["joint1"]
    lo, hi = JOINT_RAD_LIMITS["joint1"]
    assert lo <= j1 <= hi
    if not (bad_j1 == bad_j1):  # NaN case: must stay near 0.4, not zero
        assert j1 > 0.3


def test_master_hot_unplug_and_follow_return_semantics(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    act = _make_action(lib, "dance", duration=0.08)
    ctrl = Controller(_make_cfg(tmp_path, mock_slave=True, mock_master=True), lib)
    ctrl.probe_hardware_once()

    # 1. From standby: unplugging master during playback never interrupts playback
    ctrl.start_playback(act.id, mode="loop")
    assert _step_until(ctrl, lambda: ctrl.mode == "playback", timeout_s=1.0)
    ctrl.set_mock_hardware(master=False)
    assert ctrl.mode == "playback"

    # 2. From follow: playback(once) smoothly returns to follow
    ctrl.enter_standby()
    ctrl.set_mock_hardware(master=True)
    ctrl.enter_follow()
    assert _step_until(ctrl, lambda: ctrl.mode == "follow", timeout_s=1.5)
    ctrl.start_playback(act.id, mode="once")
    saw_return = False

    def returned():
        nonlocal saw_return
        if ctrl.mode == "return_to_follow":
            saw_return = True
        return saw_return and ctrl.mode == "follow"

    assert _step_until(ctrl, returned, timeout_s=2.5)

    # 3. Unplugging master during follow safely drops back to standby
    ctrl.set_mock_hardware(master=False)
    assert ctrl.mode == "standby"


def test_home_disable_and_recover_safety_guards(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    act = _make_action(lib, "wave")
    ctrl = Controller(_make_cfg(tmp_path, recover_blend_time_s=0.4), lib)
    ctrl.probe_hardware_once()

    # Home & disable → torque off; next play auto re-enables smoothly
    ctrl.home_and_disable()
    assert _step_until(ctrl, lambda: ctrl.mode == "standby" and not ctrl.slaves[0].torque_enabled, timeout_s=1.5)
    ctrl.start_playback(act.id, mode="once")
    assert ctrl.snapshot()["slave_torque_enabled"] is True
    ctrl.enter_standby()

    # Recover blocks new motion and pause() aborts Phase 1 cleanly
    ctrl.last_output_joint_states = _pose(1.0, -1.0, -1.0)
    t = threading.Thread(target=ctrl.recover)
    t.start()
    time.sleep(0.04)
    assert ctrl.snapshot()["recovering"] is True
    with pytest.raises(ControllerError):
        ctrl.start_playback(act.id, mode="once")
    ctrl.pause()
    t.join(timeout=1.0)
    assert not t.is_alive()
    assert ctrl.mode == "paused"
    assert ctrl.snapshot()["recovering"] is False


def test_emergency_stop_requires_explicit_resume(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    action = _make_action(lib, "wave")
    ctrl = Controller(_make_cfg(tmp_path, mock_master=True), lib)
    ctrl.probe_hardware_once()
    ctrl.pause()

    for command in (
        lambda: ctrl.start_playback(action.id, mode="once"),
        ctrl.enter_follow,
        ctrl.start_record,
        ctrl.home_and_disable,
        ctrl.enter_standby,
        ctrl.release_hardware,
    ):
        with pytest.raises(ControllerError, match="锁定"):
            command()
        assert ctrl.mode == "paused"

    ctrl.set_mock_hardware(slave=False)
    ctrl.set_mock_hardware(slave=True)
    assert ctrl.mode == "paused"
    ctrl.resume()
    ctrl.start_playback(action.id, mode="once")
    assert ctrl.mode == "transition"


def test_home_disable_requires_measured_position(tmp_path: Path, monkeypatch):
    ctrl = Controller(_make_cfg(tmp_path), ActionLibrary(tmp_path))
    ctrl.probe_hardware_once()
    slave = ctrl.slaves[0]
    monkeypatch.setattr(
        slave, "refresh_and_get_measured_joint_states",
        lambda **kwargs: _pose(0.5, 0.0, 0.0),
    )
    ctrl.home_and_disable()
    assert _step_until(ctrl, lambda: ctrl.mode == "paused", timeout_s=1.0)
    assert slave.torque_enabled
    assert ctrl.last_error and "回零" in ctrl.last_error


def test_failed_release_keeps_hardware_owned(tmp_path: Path, monkeypatch):
    ctrl = Controller(_make_cfg(tmp_path), ActionLibrary(tmp_path))
    ctrl.probe_hardware_once()
    slave = ctrl.slaves[0]

    def fail_to_home(**kwargs):
        raise RuntimeError("未确认从臂回零到位")

    monkeypatch.setattr(slave, "safe_shutdown", fail_to_home)
    with pytest.raises(ControllerError, match="让权失败"):
        ctrl.release_hardware()
    assert ctrl.mode == "paused"
    assert ctrl.slaves == [slave]
    assert slave.torque_enabled


def test_release_concurrent_claim_and_external_flock(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    ctrl = Controller(_make_cfg(tmp_path, mock_slave=True, mock_master=True), lib)
    ctrl.probe_hardware_once()

    snap = ctrl.release_hardware()
    assert snap["mode"] == "released" and not snap["slave_connected"]
    ctrl.probe_hardware_once()
    assert ctrl.mode == "released"

    # Concurrent claim + probe must serialize without double-attaching
    t1 = threading.Thread(target=ctrl.claim_hardware)
    t2 = threading.Thread(target=ctrl.probe_hardware_once)
    t1.start()
    t2.start()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert ctrl.mode == "standby" and len(ctrl.slaves) == 1

    # Cross-process flock prevents hardware takeover while external demo holds lock
    lock_file = tmp_path / "arm.lock"
    ctrl_lock = Controller(_make_cfg(tmp_path, mock=False, mode_lock_path=str(lock_file)), lib)
    ext = open(lock_file, "a+", encoding="utf-8")
    fcntl.flock(ext.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert ctrl_lock._acquire_mode_lock() is False
    finally:
        fcntl.flock(ext.fileno(), fcntl.LOCK_UN)
        ext.close()
    assert ctrl_lock._acquire_mode_lock() is True
    ctrl_lock.release_hardware()
    ext2 = open(lock_file, "a+", encoding="utf-8")
    try:
        fcntl.flock(ext2.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        fcntl.flock(ext2.fileno(), fcntl.LOCK_UN)
        ext2.close()


def test_boot_autoplay_cold_boot_once_and_deleted_action_safe(tmp_path: Path):
    lib = ActionLibrary(tmp_path)
    act = _make_action(lib, "跳舞")
    lib.update_settings(auto_play_enabled=True, auto_play_action_ids=[act.id], auto_play_delay_s=1.0)

    # Normal cold boot triggers once (fast-forward deadline to avoid sleeping 1s)
    ctrl = Controller(_make_cfg(tmp_path, auto_play_delay_s=1.0), lib)
    ctrl.probe_hardware_once()
    assert ctrl.snapshot()["auto_play_countdown_s"] is not None
    ctrl._autoplay_deadline = time.monotonic() - 0.05
    ctrl._tick_autoplay()
    assert ctrl.mode in ("transition", "playback")

    # Pause & resume must never re-arm auto-play
    ctrl.pause()
    ctrl.resume()
    assert ctrl.mode == "standby" and ctrl.snapshot()["auto_play_countdown_s"] is None

    # Deleting action during countdown skips cleanly without setting last_error
    ctrl2 = Controller(_make_cfg(tmp_path, auto_play_delay_s=1.0), lib)
    ctrl2.probe_hardware_once()
    lib.delete(act.id)
    ctrl2._autoplay_deadline = time.monotonic() - 0.05
    ctrl2._tick_autoplay()
    assert ctrl2.mode == "standby" and ctrl2.last_error is None


def test_threaded_http_and_websocket_e2e(tmp_path: Path):
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=True)
    app = build_app(cfg)

    with TestClient(app) as client:
        deadline = time.monotonic() + 2.0
        st: dict = {}
        while time.monotonic() < deadline:
            st = client.get("/api/state").json()
            if st["slave_connected"] and st["master_connected"]:
                break
            time.sleep(0.03)
        assert st["mode"] == "standby"

        # Record directly from standby (smooth align → record → save)
        assert client.post("/api/actions/record/start", json={"name": "rec_e2e"}).status_code == 200
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            st = client.get("/api/state").json()
            if st["mode"] == "record" and (st["recording_frames"] or 0) >= 2:
                break
            time.sleep(0.03)
        assert st["mode"] == "record"
        a1 = client.post("/api/actions/record/stop").json()
        assert a1["name"] == "rec_e2e"

        # Drop to standby, unplug master → teleop rejected, WS loop playback succeeds
        assert client.post("/api/standby").json()["mode"] == "standby"
        assert client.post("/api/mock/hardware", json={"master": False}).json()["master_connected"] is False
        assert client.post("/api/follow").status_code == 409

        with client.websocket_connect("/ws") as ws:
            assert ws.receive_json()["mode"] == "standby"
            assert client.post("/api/actions/play", json={"action_ids": [a1["id"]], "mode": "loop"}).status_code == 200
            seen: set[str] = set()
            end = time.monotonic() + 2.0
            while time.monotonic() < end and "playback" not in seen:
                seen.add(ws.receive_json()["mode"])
            assert "playback" in seen

        assert client.post("/api/pause").json()["mode"] == "paused"
        assert client.post("/api/resume").json()["mode"] == "standby"
