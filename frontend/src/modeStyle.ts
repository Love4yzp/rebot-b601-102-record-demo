import type { ControllerMode } from "./types";

/** Single source of truth for per-mode visual properties. */
export const MODE_STYLE: Record<
  ControllerMode,
  { label: string; accent: string; pulse: boolean }
> = {
  offline: { label: "等待从臂", accent: "var(--accent-return)", pulse: true },
  standby: { label: "待机就绪", accent: "var(--accent-standby)", pulse: false },
  follow: { label: "遥操跟随", accent: "var(--accent-idle)", pulse: false },
  record: { label: "录制中", accent: "var(--accent-rec)", pulse: true },
  transition: { label: "平滑过渡", accent: "var(--accent-trans)", pulse: true },
  playback: { label: "动作执行中", accent: "var(--accent-play)", pulse: false },
  return_to_follow: {
    label: "回到遥操",
    accent: "var(--accent-return)",
    pulse: true,
  },
  paused: { label: "急停锁定", accent: "var(--accent-paused)", pulse: true },
  released: { label: "硬件已让出", accent: "var(--accent-released)", pulse: false },
};
