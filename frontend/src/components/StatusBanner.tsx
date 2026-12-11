import { MODE_STYLE } from "../modeStyle";
import type { ActionMeta, StateSnapshot } from "../types";

interface Props {
  connected: boolean;
  snapshot: StateSnapshot | null;
  modeStartTs: number | null;
  actions: ActionMeta[];
  onPause: () => void;
  onResume: () => void;
  onCancelAutoPlay: () => void;
}

function fmtClock(s: number): string {
  if (!isFinite(s) || s < 0) s = 0;
  const m = Math.floor(s / 60);
  const r = Math.floor(s - m * 60);
  return `${m}:${String(r).padStart(2, "0")}`;
}

function HardwarePills({
  snapshot,
  inverted = false,
}: {
  snapshot: StateSnapshot | null;
  inverted?: boolean;
}) {
  const slaveOn = snapshot?.slave_connected ?? false;
  const masterOn = snapshot?.master_connected ?? false;
  return (
    <div className={`hw-pills${inverted ? " hw-pills--inverted" : ""}`}>
      <span
        className={`hw-pill ${slaveOn ? "hw-pill--on" : "hw-pill--off"}`}
        title={slaveOn ? `从臂已连接 (${snapshot?.slave_port ?? ""})` : "从臂未连接"}
      >
        <span className="hw-pill__dot" />
        从臂
      </span>
      <span
        className={`hw-pill ${masterOn ? "hw-pill--on" : "hw-pill--off"}`}
        title={masterOn ? `主臂已连接 (${snapshot?.master_port ?? ""})` : "主臂未连接（动作回放不受影响）"}
      >
        <span className="hw-pill__dot" />
        主臂
      </span>
    </div>
  );
}

function EstopButton({
  mode,
  recovering,
  onPause,
  onResume,
  disabled,
}: {
  mode: StateSnapshot["mode"] | null;
  recovering: boolean;
  onPause: () => void;
  onResume: () => void;
  disabled?: boolean;
}) {
  if (recovering) {
    return (
      <button
        type="button"
        className="estop-btn"
        onClick={onPause}
        disabled={disabled}
        title="紧急中止当前复位动作（快捷键 Esc）"
      >
        ■ 中止复位
      </button>
    );
  }
  if (mode === "paused") {
    return (
      <button
        type="button"
        className="estop-btn estop-btn--resume"
        onClick={onResume}
        disabled={disabled}
        title="解除锁定，安全回到待机"
      >
        ▶ 回到待机
      </button>
    );
  }
  const canPause = mode != null && mode !== "offline" && mode !== "released";
  return (
    <button
      type="button"
      className="estop-btn"
      onClick={onPause}
      disabled={disabled || !canPause}
      title="紧急停止（快捷键 Esc）：切断指令，从臂原地保持"
    >
      ■ 急停
    </button>
  );
}

export function StatusBanner({
  connected,
  snapshot,
  modeStartTs,
  actions,
  onPause,
  onResume,
  onCancelAutoPlay,
}: Props) {
  if (!snapshot) {
    return (
      <div className="status-banner--idle">
        <span className="brand">rebot 控制台</span>
        <span className="status-banner__center">{connected ? "同步状态中..." : "离线"}</span>
        <span className="status-banner__action">
          <EstopButton mode={null} recovering={false} onPause={onPause} onResume={onResume} disabled />
        </span>
      </div>
    );
  }

  // Calm header for standby & offline & released
  if (snapshot.mode === "standby" || snapshot.mode === "offline" || snapshot.mode === "released") {
    const countdown = snapshot.auto_play_countdown_s;
    const centerText =
      countdown != null
        ? `${countdown.toFixed(1)}s 后自动开始循环展示`
        : snapshot.mode === "offline"
          ? "等待从臂自动上线..."
          : snapshot.mode === "released"
            ? "串口已让出给外部程序"
            : snapshot.slave_torque_enabled
              ? "待机就绪 · 可直接执行动作"
              : "待机（从臂已回零卸力）";

    return (
      <div className="status-banner--idle">
        <div className="status-banner__left">
          <span className="brand">rebot 控制台</span>
          <HardwarePills snapshot={snapshot} />
        </div>
        <span className="status-banner__center">
          <span>{centerText}</span>
          {countdown != null && (
            <button
              type="button"
              className="banner-inline-btn"
              onClick={onCancelAutoPlay}
            >
              取消自动播放
            </button>
          )}
        </span>
        <span className="status-banner__action">
          <EstopButton mode={snapshot.mode} recovering={snapshot.recovering} onPause={onPause} onResume={onResume} />
        </span>
      </div>
    );
  }

  const style = MODE_STYLE[snapshot.mode];
  const elapsed = modeStartTs != null ? Math.max(0, snapshot.ts - modeStartTs) : 0;

  let detail = "";
  if (snapshot.mode === "follow") {
    detail = "主臂 → 从臂 实时跟随";
  } else if (snapshot.mode === "record") {
    const frames = snapshot.recording_frames ?? 0;
    detail = `${fmtClock(elapsed)} · ${frames}f`;
  } else if (snapshot.mode === "playback" || snapshot.mode === "transition") {
    const action = actions.find((a) => a.id === snapshot.active_action_id);
    const name = action?.name ?? snapshot.active_action_id ?? "";
    const qLen = snapshot.active_queue_ids.length;
    const qTag = qLen > 1 ? ` [${snapshot.active_queue_index + 1}/${qLen}]` : "";
    if (snapshot.mode === "transition") {
      if (snapshot.transition_kind === "to_follow") detail = "平滑对齐主臂...";
      else if (snapshot.transition_kind === "to_record") detail = "平滑对齐主臂准备录制...";
      else if (snapshot.transition_kind === "to_home") detail = "慢速回零并失能...";
      else detail = `准备执行：${name}${qTag}`;
    } else if (action) {
      const isLoop = snapshot.active_play_mode === "loop";
      const dur = action.duration_s;
      const e = Math.min(elapsed, dur);
      detail = `${name}${qTag} · ${e.toFixed(1)}s / ${dur.toFixed(1)}s${isLoop ? " · 循环" : ""}`;
    } else {
      detail = `${name}${qTag}`;
    }
  } else if (snapshot.mode === "return_to_follow") {
    detail = `${elapsed.toFixed(1)}s`;
  } else if (snapshot.mode === "paused") {
    detail = snapshot.last_error || "从臂已锁定在当前位姿";
  }

  return (
    <div
      className="status-banner"
      style={{ background: style.accent, color: "#000" }}
    >
      <span
        className={`status-banner__dot${style.pulse ? " status-banner__dot--pulse" : ""}`}
        style={{ background: "#000" }}
      />
      <span className="status-banner__label">{style.label}</span>
      {detail ? <span className="status-banner__detail">{detail}</span> : null}
      <HardwarePills snapshot={snapshot} inverted />
      <span className="status-banner__action">
        <EstopButton mode={snapshot.mode} recovering={snapshot.recovering} onPause={onPause} onResume={onResume} />
      </span>
    </div>
  );
}
