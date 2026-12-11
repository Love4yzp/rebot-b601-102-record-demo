import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import { useWs } from "./useWs";
import type { ActionMeta, SettingsState } from "./types";
import { ToastProvider, useToast } from "./components/Toaster";
import { StatusBanner } from "./components/StatusBanner";
import { JointPanel } from "./components/JointPanel";
import { StageMain } from "./components/StageMain";
import { StatusFoot } from "./components/StatusFoot";
import { ActionPicker } from "./components/ActionPicker";

const DEFAULT_SETTINGS: SettingsState = {
  auto_play_enabled: false,
  auto_play_action_ids: [],
  auto_play_delay_s: 3.0,
};

export default function App() {
  return (
    <ToastProvider>
      <AppInner />
    </ToastProvider>
  );
}

function AppInner() {
  const toast = useToast();
  const { connected, snapshot, modeStartTs } = useWs();
  const [actions, setActions] = useState<ActionMeta[]>([]);
  const [settings, setSettings] = useState<SettingsState>(DEFAULT_SETTINGS);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const lastModeRef = useRef<string | null>(null);

  const handlePause = useCallback(async () => {
    try {
      await api.pause();
      toast.push("info", "已急停 — 从臂保持当前位姿");
    } catch (e) {
      toast.push("err", `急停失败：${e instanceof Error ? e.message : String(e)}`);
    }
  }, [toast]);

  const handleResume = useCallback(async () => {
    try {
      await api.resume();
      toast.push("ok", "已解除锁定，回到待机");
    } catch (e) {
      toast.push("err", `解除失败：${e instanceof Error ? e.message : String(e)}`);
    }
  }, [toast]);

  const handleCancelAutoPlay = useCallback(async () => {
    try {
      await api.standby();
      toast.push("info", "已取消开机自动播放");
    } catch (e) {
      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
    }
  }, [toast]);

  const refresh = useCallback(async () => {
    try {
      const [list, cfg] = await Promise.all([api.listActions(), api.getSettings()]);
      setActions(list);
      setSettings(cfg);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    if (!snapshot) return;
    const prev = lastModeRef.current;
    lastModeRef.current = snapshot.mode;
    if (prev && prev !== snapshot.mode && (snapshot.mode === "standby" || snapshot.mode === "follow")) {
      void refresh();
    }
  }, [snapshot, refresh]);

  // Global Esc hotkey for emergency stop when actively moving
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.key !== "Escape" || pickerOpen) return;
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA") return;
      const m = snapshot?.mode;
      if (m === "playback" || m === "transition" || m === "follow" || m === "record" || m === "return_to_follow") {
        e.preventDefault();
        void handlePause();
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [snapshot?.mode, pickerOpen, handlePause]);

  const handleToggleAutoPlay = useCallback(
    async (actionId: string) => {
      try {
        const isCurrentlyThis =
          settings.auto_play_enabled && settings.auto_play_action_ids.includes(actionId);
        const nextIds = isCurrentlyThis
          ? settings.auto_play_action_ids.filter((id) => id !== actionId)
          : [actionId];
        const next = await api.updateSettings({
          auto_play_action_ids: nextIds,
          auto_play_enabled: nextIds.length > 0,
        });
        setSettings(next);
        const act = actions.find((a) => a.id === actionId);
        toast.push(
          "ok",
          next.auto_play_enabled
            ? `已设「${act?.name ?? actionId}」为开机自动循环`
            : "已取消开机自动循环",
        );
      } catch (e) {
        toast.push("err", `设置失败：${e instanceof Error ? e.message : String(e)}`);
      }
    },
    [settings, actions, toast],
  );

  const mode = snapshot?.mode ?? "offline";
  // Play is enabled whenever slave is online and controller is in standby or follow (master NOT required)
  const playDisabled = !(snapshot?.slave_connected && (mode === "standby" || mode === "follow"));

  return (
    <>
      {!connected && (
        <div className="conn-overlay">
          <div className="conn-card">
            <div className="conn-card__spinner" />
            <div className="conn-card__title">正在连接到机器人服务...</div>
            <div className="conn-card__hint">如果一直无法连接，请检查后端是否在运行</div>
          </div>
        </div>
      )}

      <div className="app-shell">
        <StatusBanner
          connected={connected}
          snapshot={snapshot}
          modeStartTs={modeStartTs}
          actions={actions}
          onPause={() => void handlePause()}
          onResume={() => void handleResume()}
          onCancelAutoPlay={() => void handleCancelAutoPlay()}
        />
        {error && (
          <div className="error-banner">
            <span>{error}</span>
            <button
              type="button"
              className="error-banner__close"
              onClick={() => setError(null)}
              aria-label="关闭"
            >
              ✕
            </button>
          </div>
        )}
        <JointPanel joints={snapshot?.joint_states} mode={mode} />
        <main className="main-stage">
          {snapshot ? (
            <StageMain
              snapshot={snapshot}
              modeStartTs={modeStartTs}
              actions={actions}
              settings={settings}
              playDisabled={playDisabled}
              onChange={() => void refresh()}
              onSettingsChange={setSettings}
              onToggleAutoPlay={(id) => void handleToggleAutoPlay(id)}
              onOpenPicker={() => setPickerOpen(true)}
            />
          ) : null}
        </main>
        <StatusFoot connected={connected} snapshot={snapshot} />
      </div>

      {pickerOpen && (
        <ActionPicker
          actions={actions}
          settings={settings}
          playDisabled={playDisabled}
          onClose={() => setPickerOpen(false)}
          onChange={() => void refresh()}
          onToggleAutoPlay={(id) => void handleToggleAutoPlay(id)}
        />
      )}
    </>
  );
}
