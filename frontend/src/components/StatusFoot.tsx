import { useState } from "react";
import { api } from "../api";
import type { StateSnapshot } from "../types";
import { useToast } from "./Toaster";

interface Props {
  connected: boolean;
  snapshot: StateSnapshot | null;
}

export function StatusFoot({ connected, snapshot }: Props) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const wsClass = connected ? "foot-bar__dot--ok" : "foot-bar__dot--warn";
  const slaveOn = snapshot?.slave_connected ?? false;
  const masterOn = snapshot?.master_connected ?? false;
  const safety = snapshot?.safety_enabled ?? true;
  const isReleased = snapshot?.mode === "released";

  const toggleSafety = async () => {
    if (busy || !snapshot) return;
    setBusy(true);
    try {
      await api.setSafety(!safety);
    } catch (e) {
      toast.push("err", `切换安全保护失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const canRecover =
    snapshot != null &&
    slaveOn &&
    !snapshot.recovering &&
    (snapshot.mode === "standby" || snapshot.mode === "paused");

  const triggerRecover = async () => {
    if (busy || !canRecover) return;
    if (!window.confirm("复位将慢速回零、重新使能所有电机并同步软件位姿。继续？")) return;
    setBusy(true);
    try {
      await api.recover();
    } catch (e) {
      toast.push("err", `复位失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const toggleHardwareOwnership = async () => {
    if (busy || !snapshot) return;
    if (!isReleased) {
      if (!window.confirm("让出硬件会先让从臂慢速回零失能并关闭串口（供语音抓取/手眼标定使用）。继续？")) {
        return;
      }
    }
    setBusy(true);
    try {
      if (isReleased) {
        await api.claimHardware();
        toast.push("ok", "已收回硬件控制权");
      } else {
        await api.releaseHardware();
        toast.push("info", "硬件串口已让出");
      }
    } catch (e) {
      toast.push("err", `${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const toggleMock = async (which: "slave" | "master") => {
    if (busy || !snapshot?.mock_mode) return;
    setBusy(true);
    try {
      await api.setMockHardware(
        which === "slave" ? { slave: !slaveOn } : { master: !masterOn },
      );
    } catch (e) {
      toast.push("err", `Mock 切换失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const footStyle = !safety
    ? { background: "var(--accent-rec)", color: "#fff" }
    : undefined;

  return (
    <div className="foot-bar" style={footStyle}>
      <div className="foot-bar__item">
        <span className={`foot-bar__dot ${wsClass}`} />
        <span>{connected ? "WS" : "重连中"}</span>
      </div>
      <div className="foot-bar__item" title={snapshot?.slave_port ?? "未连接"}>
        <span className={`foot-bar__dot ${slaveOn ? "foot-bar__dot--ok" : "foot-bar__dot--off"}`} />
        <span>从臂 {slaveOn ? (snapshot?.slave_port ?? "OK") : "离线"}</span>
      </div>
      <div className="foot-bar__item" title={snapshot?.master_port ?? "未连接"}>
        <span className={`foot-bar__dot ${masterOn ? "foot-bar__dot--ok" : "foot-bar__dot--off"}`} />
        <span>主臂 {masterOn ? (snapshot?.master_port ?? "OK") : "离线"}</span>
      </div>
      {snapshot ? (
        <div className="foot-bar__item">{snapshot.frame_count.toLocaleString()} ticks</div>
      ) : null}
      <div className="foot-bar__spacer" />
      {snapshot?.last_error ? (
        <div className="foot-bar__item" style={{ color: safety ? "var(--accent-rec)" : "#fff" }}>
          ⚠ {snapshot.last_error}
        </div>
      ) : null}
      {snapshot?.mock_mode && (
        <>
          <button
            type="button"
            className="foot-bar__toggle"
            onClick={() => void toggleMock("slave")}
            disabled={busy}
            title="Mock 模式：模拟热插拔从臂"
          >
            Mock 从臂: {slaveOn ? "开" : "关"}
          </button>
          <button
            type="button"
            className="foot-bar__toggle"
            onClick={() => void toggleMock("master")}
            disabled={busy}
            title="Mock 模式：模拟热插拔主臂"
          >
            Mock 主臂: {masterOn ? "开" : "关"}
          </button>
        </>
      )}
      <button
        type="button"
        className="foot-bar__toggle"
        onClick={() => void toggleHardwareOwnership()}
        disabled={busy || !snapshot}
        title={isReleased ? "收回串口并自动重连" : "安全回零失能并释放串口给外部程序"}
      >
        {isReleased ? "🔌 收回硬件" : "🔌 让出硬件"}
      </button>
      <button
        type="button"
        className="foot-bar__toggle"
        onClick={() => void triggerRecover()}
        disabled={busy || !canRecover}
        title="仅在待机或急停锁定态可用：慢速回零 → 重新握手 → 同步软件位姿"
      >
        🔧 复位
      </button>
      <button
        type="button"
        className="foot-bar__toggle"
        onClick={() => void toggleSafety()}
        disabled={busy || !snapshot}
        title={
          safety
            ? "全模式安全保护开启：7 轴限位 + 限速 + 突变急停"
            : "⚠ 限速与突变急停已关闭（仍保留 7 轴软限位）"
        }
      >
        {safety ? "🛡 安全保护" : "⚠ 限速已关"}
      </button>
    </div>
  );
}
