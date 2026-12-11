import { useState } from "react";
import { api } from "../api";
import type { ActionMeta, PlayMode, SettingsState, StateSnapshot } from "../types";
import { RecordingRow } from "./RecordingRow";
import { useToast } from "./Toaster";

interface Props {
  snapshot: StateSnapshot;
  modeStartTs: number | null;
  actions: ActionMeta[];
  settings: SettingsState;
  selectedIds: string[];
  playDisabled: boolean;
  onToggleSelect: (id: string) => void;
  onClearSelection: () => void;
  onChange: () => void;
  onSettingsChange: (next: SettingsState) => void;
  onToggleAutoPlay: (actionId: string) => void;
  onOpenPicker: () => void;
}

const RECENT_LIMIT = 8;

export function StageMain({
  snapshot,
  modeStartTs,
  actions,
  settings,
  selectedIds,
  playDisabled,
  onToggleSelect,
  onClearSelection,
  onChange,
  onSettingsChange,
  onToggleAutoPlay,
  onOpenPicker,
}: Props) {
  const toast = useToast();
  const elapsed = modeStartTs != null ? Math.max(0, snapshot.ts - modeStartTs) : 0;

  if (snapshot.mode === "standby" || snapshot.mode === "follow" || snapshot.mode === "offline") {
    return (
      <WorkspaceStage
        snapshot={snapshot}
        actions={actions}
        settings={settings}
        selectedIds={selectedIds}
        playDisabled={playDisabled}
        onToggleSelect={onToggleSelect}
        onClearSelection={onClearSelection}
        onChange={onChange}
        onSettingsChange={onSettingsChange}
        onToggleAutoPlay={onToggleAutoPlay}
        onOpenPicker={onOpenPicker}
      />
    );
  }

  if (snapshot.mode === "record") {
    return (
      <div className="stage-panel stage-panel--center">
        <div className="mode-indicator">
          <div className="mode-indicator__title" style={{ color: "var(--accent-rec)" }}>
            录制中
          </div>
          <div className="mode-indicator__subtitle">主臂 → 从臂 同步存档</div>
        </div>
        <div className="big-stat">
          <div className="big-stat__main" style={{ color: "var(--accent-rec)" }}>
            {elapsed.toFixed(1)}
            <span className="big-stat__unit">s</span>
          </div>
          <div className="big-stat__sub">{snapshot.recording_frames ?? 0} 帧</div>
        </div>
        <button
          type="button"
          className="stop-btn"
          aria-label="停止录制"
          onClick={async () => {
            try {
              const a = await api.stopRecord();
              toast.push("ok", `已保存「${a.name}」(${a.frame_count} 帧 / ${a.duration_s.toFixed(1)}s)`);
              onChange();
            } catch (e) {
              toast.push("err", `停止失败：${e instanceof Error ? e.message : String(e)}`);
            }
          }}
        >
          <div className="stop-btn__square" />
        </button>
      </div>
    );
  }

  if (snapshot.mode === "transition") {
    const target = actions.find((a) => a.id === snapshot.active_action_id);
    const kind = snapshot.transition_kind;
    const title =
      kind === "to_follow"
        ? "平滑对齐主臂"
        : kind === "to_record"
          ? "对齐主臂准备录制"
          : kind === "to_home"
            ? "慢速回零并失能"
            : "平滑起步";
    const sub =
      kind === "to_action"
        ? `${target?.name ?? "—"}${
            snapshot.active_queue_ids.length > 1
              ? ` · 第 ${snapshot.active_queue_index + 1} / ${snapshot.active_queue_ids.length} 段`
              : ""
          }`
        : "安全限速过渡中，可随时取消";

    return (
      <div className="stage-panel stage-panel--center">
        <div className="mode-indicator">
          <div className="mode-indicator__title" style={{ color: "var(--accent-trans)" }}>
            {title}
          </div>
          <div className="mode-indicator__subtitle">{sub}</div>
        </div>
        <button
          type="button"
          className="stop-btn"
          aria-label="取消"
          onClick={async () => {
            try {
              await api.standby();
              toast.push("info", "已取消并回到待机");
            } catch (e) {
              toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
            }
          }}
        >
          <div className="stop-btn__square" />
        </button>
      </div>
    );
  }

  if (snapshot.mode === "playback") {
    const action = actions.find((a) => a.id === snapshot.active_action_id);
    const dur = action?.duration_s ?? 0;
    const isLoop = snapshot.active_play_mode === "loop";
    const e = dur > 0 ? Math.min(elapsed, dur) : elapsed;
    const progress = dur > 0 ? Math.min(1, e / dur) : 0;
    const qLen = snapshot.active_queue_ids.length;
    return (
      <div className="stage-panel stage-panel--center">
        <div className="mode-indicator">
          <div className="mode-indicator__title" style={{ color: "var(--accent-play)" }}>
            执行中{snapshot.safety_enabled ? " · 安全保护开启" : " · ⚠ 限速已关"}
          </div>
          <div className="mode-indicator__subtitle">
            {action?.name ?? snapshot.active_action_id ?? "—"}
            {qLen > 1 ? ` · 第 ${snapshot.active_queue_index + 1} / ${qLen} 段` : ""}
            {isLoop ? " · 循环" : ""}
            {!snapshot.master_connected ? " · 纯从臂模式" : ""}
          </div>
        </div>
        <div className="big-stat">
          <div className="big-stat__main" style={{ color: "var(--accent-play)" }}>
            {e.toFixed(1)}
            <span className="big-stat__unit">s</span>
          </div>
          <div className="big-stat__sub">/ {dur.toFixed(1)}s</div>
        </div>
        <div className="progress-bar">
          <div className="progress-bar__fill" style={{ width: `${progress * 100}%` }} />
        </div>
        <button
          type="button"
          className="stop-btn"
          aria-label="停止执行"
          onClick={async () => {
            try {
              await api.stopPlay();
              toast.push("info", "已停止执行");
            } catch (e) {
              toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
            }
          }}
        >
          <div className="stop-btn__square" />
        </button>
      </div>
    );
  }

  if (snapshot.mode === "paused") {
    const recovering = snapshot.recovering;
    return (
      <div className="stage-panel stage-panel--center">
        <div className="paused-stage">
          <div className="paused-stage__title">
            {recovering ? "复位中..." : "急停已锁定"}
          </div>
          <div className="paused-stage__hint">
            {recovering ? (
              <>
                正在慢速回到零位，完成后自动重新握手所有电机。
                <br />
                误按可点 <b>回到待机</b> 中止。
              </>
            ) : (
              <>
                从臂已停止接收运动指令并保持在当前位姿。
                <br />
                {snapshot.last_error ? (
                  <span style={{ color: "var(--accent-rec)" }}>{snapshot.last_error}</span>
                ) : (
                  "确认周围安全后，点击「回到待机」即可继续操作。"
                )}
              </>
            )}
          </div>
          <div className="paused-stage__actions">
            <button
              type="button"
              className="paused-stage__resume"
              onClick={async () => {
                try {
                  await api.resume();
                  toast.push("ok", recovering ? "复位已中止，回到待机" : "已解除锁定，回到待机");
                } catch (e) {
                  toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
                }
              }}
            >
              {recovering ? "✕ 中止复位" : "▶ 回到待机"}
            </button>
            {!recovering && snapshot.slave_connected && (
              <button
                type="button"
                className="paused-stage__recover"
                onClick={async () => {
                  try {
                    toast.push("info", "开始慢速回零并重新握手电机...");
                    const after = await api.recover();
                    if (after.mode === "paused" && !after.last_error?.includes("中止")) {
                      toast.push("ok", "复位完成，请确认安全后回到待机");
                    }
                  } catch (e) {
                    toast.push("err", `复位失败：${e instanceof Error ? e.message : String(e)}`);
                  }
                }}
              >
                🔧 复位回零
              </button>
            )}
          </div>
        </div>
      </div>
    );
  }

  if (snapshot.mode === "released") {
    return (
      <div className="stage-panel stage-panel--center">
        <div className="paused-stage">
          <div className="paused-stage__title" style={{ color: "var(--accent-released)" }}>
            硬件串口已让出
          </div>
          <div className="paused-stage__hint">
            从臂已慢速回零失能，串口已释放，后台自动探测已暂停。
            <br />
            现在可以启动外部 Demo（如语音抓取、手眼标定）；用完后点下方收回控制权。
          </div>
          <div className="paused-stage__actions">
            <button
              type="button"
              className="paused-stage__resume"
              onClick={async () => {
                try {
                  await api.claimHardware();
                  toast.push("ok", "已收回控制权，正在自动重连机械臂");
                } catch (e) {
                  toast.push("err", `收回失败：${e instanceof Error ? e.message : String(e)}`);
                }
              }}
            >
              ▶ 收回硬件控制权
            </button>
          </div>
        </div>
      </div>
    );
  }

  // return_to_follow
  return (
    <div className="stage-panel stage-panel--center">
      <div className="mode-indicator">
        <div className="mode-indicator__title" style={{ color: "var(--accent-return)" }}>
          平滑回到遥操
        </div>
        <div className="mode-indicator__subtitle">正在追随主臂当前位姿...</div>
      </div>
      <div className="big-stat">
        <div className="big-stat__main" style={{ color: "var(--accent-return)" }}>
          {elapsed.toFixed(1)}
          <span className="big-stat__unit">s</span>
        </div>
      </div>
      <button
        type="button"
        className="stop-btn"
        aria-label="停止并回待机"
        onClick={async () => {
          try {
            await api.standby();
            toast.push("info", "已回到待机");
          } catch (e) {
            toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
          }
        }}
      >
        <div className="stop-btn__square" />
      </button>
    </div>
  );
}

function WorkspaceStage({
  snapshot,
  actions,
  settings,
  selectedIds,
  playDisabled,
  onToggleSelect,
  onClearSelection,
  onChange,
  onSettingsChange,
  onToggleAutoPlay,
  onOpenPicker,
}: {
  snapshot: StateSnapshot;
  actions: ActionMeta[];
  settings: SettingsState;
  selectedIds: string[];
  playDisabled: boolean;
  onToggleSelect: (id: string) => void;
  onClearSelection: () => void;
  onChange: () => void;
  onSettingsChange: (next: SettingsState) => void;
  onToggleAutoPlay: (actionId: string) => void;
  onOpenPicker: () => void;
}) {
  const toast = useToast();
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);

  const isFollow = snapshot.mode === "follow";
  const isOffline = snapshot.mode === "offline";
  const canTeleop = snapshot.slave_connected && snapshot.master_connected;

  const recent = actions
    .slice()
    .sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""))
    .slice(0, RECENT_LIMIT);

  const validSelected = selectedIds.filter((id) => actions.some((a) => a.id === id));

  async function handlePlayQueue(mode: PlayMode) {
    if (validSelected.length === 0 || playDisabled) return;
    setBusy(true);
    try {
      await api.playQueue(validSelected, mode);
      toast.push(
        "ok",
        `平滑启动串联序列（${validSelected.length} 个动作${mode === "loop" ? " · 循环" : ""}）`,
      );
    } catch (e) {
      toast.push("err", `串联执行失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleStartRecord() {
    if (!canTeleop) return;
    setBusy(true);
    try {
      await api.startRecord(name.trim() || undefined);
      setName("");
      toast.push("info", isFollow ? "开始录制" : "平滑对齐主臂后自动开始录制...");
    } catch (e) {
      toast.push("err", `录制失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleTeleop() {
    setBusy(true);
    try {
      if (isFollow) {
        await api.standby();
        toast.push("info", "已退出遥操，回到待机");
      } else {
        await api.follow();
        toast.push("ok", "正在平滑对齐主臂进入遥操...");
      }
    } catch (e) {
      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleHomeDisable() {
    if (!snapshot.slave_connected) return;
    if (!window.confirm("从臂将慢速回到零位并失能卸力，确认周围无障碍？")) return;
    setBusy(true);
    try {
      await api.homeDisable();
      toast.push("info", "正在慢速回零并失能...");
    } catch (e) {
      toast.push("err", `回零失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleAutoPlayMaster() {
    try {
      const next = await api.updateSettings({
        auto_play_enabled: !settings.auto_play_enabled,
      });
      onSettingsChange(next);
      toast.push("ok", next.auto_play_enabled ? "已开启冷启动自动巡展" : "已关闭开机自动巡展");
    } catch (e) {
      toast.push("err", `设置失败：${e instanceof Error ? e.message : String(e)}`);
    }
  }

  return (
    <div className="stage-panel stage-panel--follow">
      <div className="follow-hero">
        <div className="mode-indicator">
          <div
            className="mode-indicator__title"
            style={{
              color: isFollow
                ? "var(--accent-idle)"
                : isOffline
                  ? "var(--accent-return)"
                  : "var(--accent-standby)",
            }}
          >
            {isFollow ? "遥操跟随中" : isOffline ? "等待从臂上线" : "待机就绪"}
          </div>
          <div className="mode-indicator__subtitle">
            {isFollow
              ? "主臂 → 从臂 30Hz 实时跟随"
              : isOffline
                ? "后台每 1.5s 自动扫描 USB 串口"
                : snapshot.master_connected
                  ? "双臂在线 · 可直接播动作或开启遥操"
                  : "纯从臂就绪 · 无需主臂即可安全播动作"}
          </div>
        </div>

        <div className="control-stack">
          <button
            type="button"
            className={`ctrl-btn ${isFollow ? "ctrl-btn--active" : "ctrl-btn--primary"}`}
            disabled={busy || (!isFollow && !canTeleop)}
            onClick={() => void handleToggleTeleop()}
            title={
              isFollow
                ? "停止主从跟随，安全回到待机"
                : canTeleop
                  ? "先 1.5s 平滑对齐主臂再进入遥操"
                  : "需要同时连接主臂和从臂才能开启遥操"
            }
          >
            {isFollow ? "退出遥操（回到待机）" : "开启遥操（平滑对齐）"}
          </button>

          <button
            type="button"
            className="ctrl-btn ctrl-btn--ghost"
            disabled={busy || !snapshot.slave_connected || !snapshot.slave_torque_enabled}
            onClick={() => void handleHomeDisable()}
            title="慢速回零并解除电机力矩（收工防发热）"
          >
            {snapshot.slave_torque_enabled ? "慢速回零并失能" : "从臂已卸力（点动作自动使能）"}
          </button>
        </div>

        <div className="entry-group">
          <input
            className="entry-btn__name-input"
            placeholder={canTeleop ? "新动作名称（可选）" : "连接主臂后可录制新动作"}
            value={name}
            disabled={!canTeleop || busy}
            onChange={(e) => setName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && canTeleop) {
                e.preventDefault();
                void handleStartRecord();
              }
            }}
          />
          <button
            type="button"
            className="entry-btn"
            disabled={!canTeleop || busy}
            onClick={() => void handleStartRecord()}
          >
            <span className="entry-btn__icon--rec" />
            <span className="entry-btn__label">
              {canTeleop ? "开始录制" : "录制（需连接主臂）"}
            </span>
          </button>
        </div>

        {snapshot.hardware_status_hint ? (
          <div className="follow-hero__hint">{snapshot.hardware_status_hint}</div>
        ) : (
          <div className="follow-hero__hint">
            所有动作回放均启用 7 轴限位、平滑起步与异常跳变急停保护。
          </div>
        )}
      </div>

      <div className="quick-library">
        <div className="quick-library__header">
          <div>
            <div className="quick-library__eyebrow">
              动作序列 · 无需主臂即可执行
            </div>
            <div className="quick-library__title">动作库 · {actions.length}</div>
          </div>
          <div className="quick-library__header-actions">
            {settings.auto_play_action_ids.length > 0 && (
              <button
                type="button"
                className={`quick-library__more${settings.auto_play_enabled ? " is-autoplay-on" : ""}`}
                onClick={() => void handleToggleAutoPlayMaster()}
                title="冷启动首次从臂上线后自动倒计时循环指定动作"
              >
                {settings.auto_play_enabled ? "★ 开机自播: 开" : "☆ 开机自播: 关"}
              </button>
            )}
            <button type="button" className="quick-library__more" onClick={onOpenPicker}>
              搜索全部
            </button>
          </div>
        </div>

        {validSelected.length > 0 && (
          <div className="queue-bar">
            <span className="queue-bar__label">
              已选 {validSelected.length} 个动作按序号串联
            </span>
            <div className="queue-bar__actions">
              <button
                type="button"
                className="rec-row__btn rec-row__btn--ghost"
                onClick={onClearSelection}
              >
                清空
              </button>
              <button
                type="button"
                className="rec-row__btn rec-row__btn--loop"
                disabled={playDisabled || busy}
                onClick={() => void handlePlayQueue("loop")}
              >
                串联循环
              </button>
              <button
                type="button"
                className="rec-row__btn rec-row__btn--play"
                disabled={playDisabled || busy}
                onClick={() => void handlePlayQueue("once")}
              >
                串联执行
              </button>
            </div>
          </div>
        )}

        {recent.length === 0 ? (
          <div className="quick-library__empty">
            还没有录制动作。接上主臂录一段，或用脚本导入已有 LeRobot 录制。
          </div>
        ) : (
          <div className="quick-library__list">
            {recent.map((a) => {
              const idx = validSelected.indexOf(a.id);
              return (
                <RecordingRow
                  key={a.id}
                  action={a}
                  variant="quick"
                  playDisabled={playDisabled}
                  showDelete
                  selectable
                  selected={idx >= 0}
                  queueOrder={idx >= 0 ? idx + 1 : undefined}
                  onToggleSelect={onToggleSelect}
                  isAutoPlay={settings.auto_play_action_ids.includes(a.id)}
                  onToggleAutoPlay={onToggleAutoPlay}
                  onChange={onChange}
                />
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
