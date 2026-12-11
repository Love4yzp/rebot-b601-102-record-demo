"""Environment-variable backed configuration."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_float(key: str, default: float) -> float:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "")


@dataclass
class Config:
    # --- hardware ---
    master_port: str | None
    slave_port: str | None
    baudrate: int
    update_rate_hz: int
    gripper_exist: bool
    mock: bool                         # synthesize joint data, no real serial I/O
    mock_slave: bool                   # initial slave state when mock=True
    mock_master: bool                  # initial master state when mock=True
    hardware_probe_interval_s: float   # background auto-online poll period
    mode_lock_path: str | None         # optional flock shared with external demos

    # --- recordings ---
    recordings_dir: Path

    # --- timing ---
    return_time_s: float               # slow blend from playback end → live master
    transition_time_s: float           # minimum blend from current → action[0]
    follow_transition_time_s: float    # minimum blend from standby → live master
    queue_blend_time_s: float          # minimum blend between queued actions
    loop_blend_time_s: float           # blend from action[-1] → action[0] when looping
    end_hold_time_s: float             # hold-still pad appended at end of recording
    home_disable_time_s: float         # minimum blend to home before torque disable

    # --- recording filter ---
    record_filter_alpha: float
    min_record_interval_s: float
    min_joint_change_rad: float

    # --- safety (applied across ALL motion modes) ---
    safety_default_enabled: bool
    max_joint_vel_rad_s: float         # per-joint slew limit; clipped each tick
    transition_max_vel_rad_s: float    # adaptive slow speed cap for transitions
    spike_threshold_rad: float         # per-tick |Δ| above this → auto-pause
    recover_blend_time_s: float        # slow blend to home before re-handshake

    # --- auto-play on boot (optional exhibition unattended mode) ---
    auto_play_action: str | None       # optional env override (action id or name)
    auto_play_delay_s: float           # countdown before auto-playing on first boot

    # --- web ---
    ws_push_hz: int
    master_baudrate: int | None = None
    gripper_force: int = 350

    @classmethod
    def from_env(cls) -> "Config":
        repo_root = Path(__file__).resolve().parent.parent
        recordings = Path(os.environ.get("REBOT_RECORDINGS_DIR", repo_root / "recordings"))
        return cls(
            master_port=os.environ.get("MASTER_PORT") or None,
            slave_port=os.environ.get("SLAVE_PORT") or None,
            baudrate=_env_int("REBOT_BAUDRATE", 921600),
            update_rate_hz=_env_int("REBOT_UPDATE_HZ", 30),
            gripper_exist=_env_bool("REBOT_GRIPPER", True),
            mock=_env_bool("REBOT_MOCK", False),
            mock_slave=_env_bool("REBOT_MOCK_SLAVE", True),
            mock_master=_env_bool("REBOT_MOCK_MASTER", True),
            hardware_probe_interval_s=_env_float("REBOT_PROBE_INTERVAL", 1.5),
            mode_lock_path=os.environ.get("REBOT_MODE_LOCK_PATH") or None,
            recordings_dir=recordings,
            return_time_s=_env_float("REBOT_RETURN_TIME", 2.0),
            transition_time_s=_env_float("REBOT_TRANSITION_TIME", 0.6),
            follow_transition_time_s=_env_float("REBOT_FOLLOW_TRANSITION_TIME", 1.5),
            queue_blend_time_s=_env_float("REBOT_QUEUE_BLEND_TIME", 0.6),
            loop_blend_time_s=_env_float("REBOT_LOOP_BLEND_TIME", 0.35),
            end_hold_time_s=_env_float("REBOT_END_HOLD_TIME", 0.15),
            home_disable_time_s=_env_float("REBOT_HOME_DISABLE_TIME", 2.0),
            record_filter_alpha=_env_float("REBOT_RECORD_FILTER", 0.35),
            min_record_interval_s=_env_float("REBOT_MIN_REC_INTERVAL", 0.01),
            min_joint_change_rad=_env_float("REBOT_MIN_JOINT_CHANGE", 0.003),
            safety_default_enabled=_env_bool("REBOT_SAFETY_DEFAULT", True),
            max_joint_vel_rad_s=_env_float("REBOT_MAX_JOINT_VEL", 4.0),
            transition_max_vel_rad_s=_env_float("REBOT_TRANSITION_MAX_VEL", 0.9),
            spike_threshold_rad=_env_float("REBOT_SPIKE_THRESHOLD", 1.5),
            recover_blend_time_s=_env_float("REBOT_RECOVER_BLEND_TIME", 2.0),
            auto_play_action=os.environ.get("REBOT_AUTO_PLAY_ACTION") or None,
            auto_play_delay_s=_env_float("REBOT_AUTO_PLAY_DELAY", 3.0),
            ws_push_hz=_env_int("REBOT_WS_PUSH_HZ", 10),
            master_baudrate=_env_int("MASTER_BAUDRATE", 0) or None,
            gripper_force=max(50, min(5000, _env_int("REBOT_GRIPPER_FORCE", 350))),
        )
