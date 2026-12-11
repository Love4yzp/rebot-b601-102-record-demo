"""End-to-end tests for threaded Controller.run(), WebSocket streaming,
recording workflow, loop sequences, mode flock coordination, and LeRobot import edge cases.
"""
from __future__ import annotations

import fcntl
import json
import math
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import build_app
from backend.config import Config
from backend.controller import Controller
from backend.storage import ActionLibrary
from scripts.import_lerobot_recordings import convert_lerobot_file, main as import_main


def _make_cfg(tmp_path: Path, **overrides) -> Config:
    base = dict(
        master_port=None,
        slave_port=None,
        baudrate=921600,
        update_rate_hz=40,
        gripper_exist=True,
        mock=True,
        mock_slave=True,
        mock_master=True,
        hardware_probe_interval_s=0.05,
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
        min_joint_change_rad=0.001,
        safety_default_enabled=True,
        max_joint_vel_rad_s=4.0,
        transition_max_vel_rad_s=2.5,
        spike_threshold_rad=1.5,
        recover_blend_time_s=0.05,
        auto_play_action=None,
        auto_play_delay_s=1.0,
        ws_push_hz=25,
    )
    base.update(overrides)
    return Config(**base)


def _wait_state(client: TestClient, predicate, timeout_s: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last: dict = {}
    while time.monotonic() < deadline:
        last = client.get("/api/state").json()
        if predicate(last):
            return last
        time.sleep(0.03)
    return last


def test_full_record_and_queue_loop_via_real_threads_and_ws(tmp_path: Path):
    """Exercise real Controller.run() + hardware-supervisor + WS + record + loop queue."""
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=True)
    app = build_app(cfg)

    with TestClient(app) as client:
        st = _wait_state(client, lambda s: s["slave_connected"] and s["master_connected"])
        assert st["mode"] == "standby"

        # 1. Start recording directly from standby → smooth to_record → record
        r = client.post("/api/actions/record/start", json={"name": "demo_rec_1"})
        assert r.status_code == 200
        assert r.json()["mode"] == "transition"
        assert r.json()["transition_kind"] == "to_record"

        st = _wait_state(client, lambda s: s["mode"] == "record" and (s["recording_frames"] or 0) >= 3)
        assert st["mode"] == "record"

        # Stop recording → saved and returns to follow
        saved = client.post("/api/actions/record/stop")
        assert saved.status_code == 200
        a1 = saved.json()
        assert a1["name"] == "demo_rec_1"
        assert a1["frame_count"] >= 3

        # Exit to standby and unplug master to prove pure slave-only loop playback
        assert client.post("/api/standby").json()["mode"] == "standby"
        st = client.post("/api/mock/hardware", json={"master": False}).json()
        assert st["master_connected"] is False
        assert st["slave_connected"] is True

        # 2. Subscribe to WebSocket and start loop playback of the recorded action
        with client.websocket_connect("/ws") as ws:
            first = ws.receive_json()
            assert first["mode"] == "standby"

            r = client.post("/api/actions/play", json={"action_ids": [a1["id"]], "mode": "loop"})
            assert r.status_code == 200

            seen_modes: set[str] = set()
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and "playback" not in seen_modes:
                msg = ws.receive_json()
                seen_modes.add(msg["mode"])
            assert "playback" in seen_modes

        # Stop playback → returns safely to standby (not follow, since master is unplugged)
        stopped = client.post("/api/actions/stop").json()
        assert stopped["mode"] == "standby"


def test_autoplay_deleted_action_during_countdown_does_not_error(tmp_path: Path):
    """P2-2: Deleting the scheduled auto-play action during countdown skips cleanly."""
    lib = ActionLibrary(tmp_path)
    act = lib.create(
        frames=[
            {"t": 0.0, "joint_states": {"joint1": 0.0, "joint2": 0.0, "joint3": 0.0, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
            {"t": 0.1, "joint_states": {"joint1": 0.1, "joint2": 0.0, "joint3": 0.0, "joint4": 0.0, "joint5": 0.0, "joint6": 0.0, "gripper": 0.0}},
        ],
        name="ephemeral",
    )
    lib.update_settings(auto_play_enabled=True, auto_play_action_ids=[act.id], auto_play_delay_s=1.0)
    cfg = _make_cfg(tmp_path, mock_slave=True, mock_master=False, auto_play_delay_s=1.0)
    ctrl = Controller(cfg, lib)
    ctrl.probe_hardware_once()
    assert ctrl.snapshot()["auto_play_countdown_s"] is not None

    # Delete action while countdown is armed, then expire countdown
    lib.delete(act.id)
    ctrl._autoplay_deadline = time.monotonic() - 0.1
    ctrl._tick_autoplay()
    snap = ctrl.snapshot()
    assert snap["mode"] == "standby"
    assert snap["last_error"] is None


def test_mode_lock_path_blocks_when_external_holds_flock(tmp_path: Path):
    """Cross-process mode flock: external lock prevents probe; release frees lock."""
    lock_file = tmp_path / "arm.lock"
    lib = ActionLibrary(tmp_path)
    cfg = _make_cfg(tmp_path, mock=False, mode_lock_path=str(lock_file))
    ctrl = Controller(cfg, lib)

    # External process holds exclusive lock
    ext = open(lock_file, "a+", encoding="utf-8")
    fcntl.flock(ext.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert ctrl._acquire_mode_lock() is False
    finally:
        fcntl.flock(ext.fileno(), fcntl.LOCK_UN)
        ext.close()

    # Now controller can acquire, and release_hardware frees it for external process
    assert ctrl._acquire_mode_lock() is True
    ctrl.release_hardware()
    ext2 = open(lock_file, "a+", encoding="utf-8")
    try:
        fcntl.flock(ext2.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        fcntl.flock(ext2.fileno(), fcntl.LOCK_UN)
        ext2.close()


def test_import_script_edge_cases_and_batch_resilience(tmp_path: Path, monkeypatch):
    """P1-9: Invalid leading frame skipped, non-monotonic rejected, batch continues past bad file."""
    src_dir = tmp_path / "src"
    dest_dir = tmp_path / "dest"
    src_dir.mkdir()

    valid_act = {
        "shoulder_pan.pos": 10.0,
        "shoulder_lift.pos": 20.0,
        "elbow_flex.pos": -30.0,
        "wrist_flex.pos": 5.0,
        "wrist_yaw.pos": 0.0,
        "wrist_roll.pos": 10.0,
        "gripper.pos": 5.0,
    }
    # 1. Leading metadata-only frame without "action" should be skipped cleanly
    good_file = src_dir / "a_good.json"
    good_file.write_text(
        json.dumps({
            "name": "good_dance",
            "frames": [
                {"t": 99.0, "meta": "ignore"},
                {"t": 10.0, "action": valid_act},
                {"t": 10.5, "action": valid_act},
            ],
        }),
        encoding="utf-8",
    )
    name, frames, stats = convert_lerobot_file(good_file)
    assert name == "good_dance"
    assert frames[0]["t"] == 0.0
    assert math.isclose(stats["duration_s"], 0.65, abs_tol=1e-3)

    # 2. Non-monotonic timestamps must raise
    bad_ts = src_dir / "b_bad_ts.json"
    bad_ts.write_text(
        json.dumps({
            "name": "bad_ts",
            "frames": [
                {"t": 1.0, "action": valid_act},
                {"t": 0.5, "action": valid_act},
            ],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="non-monotonic"):
        convert_lerobot_file(bad_ts)

    # 3. Duplicate name in same batch should be skipped (not imported twice),
    # and bad_ts should not abort importing good_dance
    dup_file = src_dir / "c_dup.json"
    dup_file.write_text(good_file.read_text(encoding="utf-8"), encoding="utf-8")

    monkeypatch.setattr(
        "sys.argv",
        ["import_lerobot_recordings.py", str(src_dir), "--dest", str(dest_dir)],
    )
    rc = import_main()
    assert rc == 1  # reported error for b_bad_ts.json
    lib = ActionLibrary(dest_dir)
    imported = lib.list()
    assert len(imported) == 1
    assert imported[0].name == "good_dance"
