export type PlayMode = "loop" | "once";

export type TransitionKind = "to_action" | "to_follow" | "to_record" | "to_home";

export type ControllerMode =
  | "offline"
  | "standby"
  | "follow"
  | "record"
  | "transition"
  | "playback"
  | "return_to_follow"
  | "paused"
  | "released";

export interface StateSnapshot {
  ts: number;
  mode: ControllerMode;
  slave_connected: boolean;
  master_connected: boolean;
  slave_port: string | null;
  master_port: string | null;
  slave_torque_enabled: boolean;
  safety_enabled: boolean;
  recovering: boolean;
  transition_kind: TransitionKind | null;
  active_action_id: string | null;
  active_queue_ids: string[];
  active_queue_index: number;
  active_play_mode: PlayMode | null;
  auto_play_countdown_s: number | null;
  hardware_status_hint: string | null;
  mock_mode: boolean;
  frame_count: number;
  recording_frames: number | null;
  joint_states: Record<string, number>;
  last_error: string | null;
}

export interface ActionMeta {
  id: string;
  name: string;
  created_at: string;
  updated_at: string;
  default_play_mode: PlayMode;
  duration_s: number;
  frame_count: number;
}

export interface SettingsState {
  auto_play_enabled: boolean;
  auto_play_action_ids: string[];
  auto_play_delay_s: number;
}
