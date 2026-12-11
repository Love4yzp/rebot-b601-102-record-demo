import type { ActionMeta, PlayMode, SettingsState, StateSnapshot } from "./types";

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!res.ok) {
    let detail = "";
    try {
      const data = (await res.json()) as { detail?: string };
      detail = data.detail || "";
    } catch {
      detail = await res.text().catch(() => "");
    }
    throw new Error(detail || `${res.status} ${res.statusText}`);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export const api = {
  listActions: () => req<ActionMeta[]>("/api/actions"),
  startRecord: (name?: string) =>
    req<StateSnapshot>("/api/actions/record/start", {
      method: "POST",
      body: JSON.stringify({ name: name ?? null }),
    }),
  stopRecord: () => req<ActionMeta>("/api/actions/record/stop", { method: "POST" }),
  play: (id: string, mode: PlayMode) =>
    req<StateSnapshot>(`/api/actions/${id}/play`, {
      method: "POST",
      body: JSON.stringify({ mode }),
    }),
  playQueue: (actionIds: string[], mode: PlayMode) =>
    req<StateSnapshot>("/api/actions/play", {
      method: "POST",
      body: JSON.stringify({ action_ids: actionIds, mode }),
    }),
  stopPlay: () => req<StateSnapshot>("/api/actions/stop", { method: "POST" }),
  standby: () => req<StateSnapshot>("/api/standby", { method: "POST" }),
  follow: () => req<StateSnapshot>("/api/follow", { method: "POST" }),
  homeDisable: () => req<StateSnapshot>("/api/arm/home-disable", { method: "POST" }),
  pause: () => req<StateSnapshot>("/api/pause", { method: "POST" }),
  resume: () => req<StateSnapshot>("/api/resume", { method: "POST" }),
  setSafety: (enabled: boolean) =>
    req<StateSnapshot>("/api/safety", {
      method: "POST",
      body: JSON.stringify({ enabled }),
    }),
  recover: () => req<StateSnapshot>("/api/recover", { method: "POST" }),
  releaseHardware: () => req<StateSnapshot>("/api/hardware/release", { method: "POST" }),
  claimHardware: () => req<StateSnapshot>("/api/hardware/claim", { method: "POST" }),
  getSettings: () => req<SettingsState>("/api/settings"),
  updateSettings: (patch: Partial<SettingsState>) =>
    req<SettingsState>("/api/settings", {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  setMockHardware: (patch: { slave?: boolean; master?: boolean }) =>
    req<StateSnapshot>("/api/mock/hardware", {
      method: "POST",
      body: JSON.stringify(patch),
    }),
  rename: (id: string, name: string) =>
    req<ActionMeta>(`/api/actions/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ name }),
    }),
  setDefaultMode: (id: string, mode: PlayMode) =>
    req<ActionMeta>(`/api/actions/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ default_play_mode: mode }),
    }),
  remove: (id: string) =>
    req(`/api/actions/${id}`, { method: "DELETE" }),
};
