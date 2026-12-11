"""Pydantic request/response models and the internal Action dataclass."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional

from pydantic import BaseModel, Field


PlayMode = Literal["loop", "once"]
TransitionKind = Literal["to_action", "to_follow", "to_record", "to_home"]
ControllerMode = Literal[
    "offline",
    "standby",
    "follow",
    "record",
    "transition",
    "playback",
    "return_to_follow",
    "paused",
    "released",
]


# ---------------------------------------------------------------------------
# Internal storage dataclass
# ---------------------------------------------------------------------------

@dataclass
class Action:
    id: str
    name: str
    created_at: str
    updated_at: str
    default_play_mode: PlayMode
    duration_s: float
    frames: list[dict] = field(default_factory=list)

    def meta_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "default_play_mode": self.default_play_mode,
            "duration_s": self.duration_s,
            "frame_count": len(self.frames),
        }

    def full_dict(self) -> dict:
        return {**self.meta_dict(), "frames": self.frames}


# ---------------------------------------------------------------------------
# REST request models
# ---------------------------------------------------------------------------

class RecordStartRequest(BaseModel):
    name: Optional[str] = None


class PlayRequest(BaseModel):
    mode: PlayMode = "once"


class PlayQueueRequest(BaseModel):
    action_ids: list[str] = Field(default_factory=list)
    mode: PlayMode = "once"


class SafetyRequest(BaseModel):
    enabled: bool


class ActionPatch(BaseModel):
    name: Optional[str] = None
    default_play_mode: Optional[PlayMode] = None


class SettingsPatch(BaseModel):
    auto_play_enabled: Optional[bool] = None
    auto_play_action_ids: Optional[list[str]] = None
    auto_play_delay_s: Optional[float] = None


class MockHardwarePatch(BaseModel):
    slave: Optional[bool] = None
    master: Optional[bool] = None


# ---------------------------------------------------------------------------
# REST response models
# ---------------------------------------------------------------------------

class SettingsState(BaseModel):
    auto_play_enabled: bool = False
    auto_play_action_ids: list[str] = Field(default_factory=list)
    auto_play_delay_s: float = 3.0


class HealthResponse(BaseModel):
    ok: bool
    mode: ControllerMode
    master_connected: bool
    slave_connected: bool


class StateSnapshot(BaseModel):
    ts: float
    mode: ControllerMode
    slave_connected: bool = False
    master_connected: bool = False
    slave_port: Optional[str] = None
    master_port: Optional[str] = None
    slave_torque_enabled: bool = False
    safety_enabled: bool = True
    recovering: bool = False
    transition_kind: Optional[TransitionKind] = None
    active_action_id: Optional[str] = None
    active_queue_ids: list[str] = Field(default_factory=list)
    active_queue_index: int = 0
    active_play_mode: Optional[PlayMode] = None
    auto_play_countdown_s: Optional[float] = None
    hardware_status_hint: Optional[str] = None
    mock_mode: bool = False
    frame_count: int
    recording_frames: Optional[int] = None
    joint_states: dict = Field(default_factory=dict)
    last_error: Optional[str] = None


class ActionMeta(BaseModel):
    id: str
    name: str
    created_at: str
    updated_at: str
    default_play_mode: PlayMode
    duration_s: float
    frame_count: int
