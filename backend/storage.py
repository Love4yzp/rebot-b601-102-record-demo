"""Action library and persisted settings: file-backed with atomic writes.

Layout:
    recordings/
        actions/
            <id>.json    # one file per action, name lives inside JSON
        settings.json    # persisted exhibition settings (e.g. boot auto-play)
        slot_*.json      # legacy 5-slot files (preserved, optionally imported)
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .models import Action, PlayMode, SettingsState

log = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class ActionLibrary:
    """Thread-safe action library + settings store, file-backed, atomic writes."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.actions_dir = self.root / "actions"
        self.actions_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.root / "settings.json"
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Disk I/O
    # ------------------------------------------------------------------
    def _path(self, action_id: str) -> Path:
        return self.actions_dir / f"{action_id}.json"

    def _atomic_write(self, path: Path, payload: dict) -> None:
        tmp = path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        tmp.replace(path)

    def _read(self, path: Path) -> Action:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return Action(
            id=data["id"],
            name=data.get("name", data["id"]),
            created_at=data.get("created_at", _now_iso()),
            updated_at=data.get("updated_at", data.get("created_at", _now_iso())),
            default_play_mode=data.get("default_play_mode", "once"),
            duration_s=float(data.get("duration_s", 0.0)),
            frames=data.get("frames", []),
        )

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------
    def list(self) -> list[Action]:
        with self._lock:
            actions: list[Action] = []
            for path in sorted(self.actions_dir.glob("*.json")):
                if path.name.endswith(".json.tmp"):
                    continue
                try:
                    actions.append(self._read(path))
                except Exception as e:  # noqa: BLE001
                    log.warning("Failed to load %s: %s", path, e)
            actions.sort(key=lambda a: a.created_at)
            return actions

    def get(self, action_id: str) -> Action:
        with self._lock:
            return self._read(self._path(action_id))

    def exists(self, action_id: str) -> bool:
        return self._path(action_id).exists()

    def find_by_id_or_name(self, ref: str) -> Action | None:
        with self._lock:
            if self.exists(ref):
                return self.get(ref)
            for action in self.list():
                if action.name == ref:
                    return action
            return None

    def create(
        self,
        frames: list[dict],
        name: str | None = None,
        default_play_mode: PlayMode = "once",
    ) -> Action:
        with self._lock:
            action_id = uuid.uuid4().hex
            now = _now_iso()
            duration = float(frames[-1]["t"]) if frames else 0.0
            action = Action(
                id=action_id,
                name=name or f"Action {len(self.list()) + 1}",
                created_at=now,
                updated_at=now,
                default_play_mode=default_play_mode,
                duration_s=duration,
                frames=frames,
            )
            self._atomic_write(self._path(action_id), action.full_dict())
            log.info(
                "Created action %s (%s, %d frames, %.2fs)",
                action.id, action.name, len(frames), duration,
            )
            return action

    def update(
        self,
        action_id: str,
        name: str | None = None,
        default_play_mode: PlayMode | None = None,
    ) -> Action:
        with self._lock:
            action = self._read(self._path(action_id))
            if name is not None:
                action.name = name
            if default_play_mode is not None:
                action.default_play_mode = default_play_mode
            action.updated_at = _now_iso()
            self._atomic_write(self._path(action_id), action.full_dict())
            return action

    def delete(self, action_id: str) -> None:
        with self._lock:
            path = self._path(action_id)
            if path.exists():
                path.unlink()
                log.info("Deleted action %s", action_id)
            settings = self.get_settings()
            if action_id in settings.auto_play_action_ids:
                next_ids = [aid for aid in settings.auto_play_action_ids if aid != action_id]
                self.update_settings(
                    auto_play_action_ids=next_ids,
                    auto_play_enabled=settings.auto_play_enabled and bool(next_ids),
                )

    # ------------------------------------------------------------------
    # Persisted settings (auto-play on boot)
    # ------------------------------------------------------------------
    def get_settings(self, default_delay_s: float = 3.0) -> SettingsState:
        with self._lock:
            if not self.settings_path.exists():
                return SettingsState(auto_play_delay_s=default_delay_s)
            try:
                with open(self.settings_path, encoding="utf-8") as f:
                    data = json.load(f)
                ids = [aid for aid in data.get("auto_play_action_ids", []) if self.exists(aid)]
                delay = max(1.0, min(30.0, float(data.get("auto_play_delay_s", default_delay_s))))
                enabled = bool(data.get("auto_play_enabled", False)) and bool(ids)
                return SettingsState(
                    auto_play_enabled=enabled,
                    auto_play_action_ids=ids,
                    auto_play_delay_s=delay,
                )
            except Exception as e:  # noqa: BLE001
                log.warning("Failed to load settings.json: %s", e)
                return SettingsState(auto_play_delay_s=default_delay_s)

    def update_settings(
        self,
        auto_play_enabled: bool | None = None,
        auto_play_action_ids: list[str] | None = None,
        auto_play_delay_s: float | None = None,
    ) -> SettingsState:
        with self._lock:
            cur = self.get_settings()
            next_ids = cur.auto_play_action_ids
            if auto_play_action_ids is not None:
                seen: set[str] = set()
                cleaned: list[str] = []
                for aid in auto_play_action_ids:
                    if aid not in seen and self.exists(aid):
                        seen.add(aid)
                        cleaned.append(aid)
                next_ids = cleaned
            next_delay = cur.auto_play_delay_s
            if auto_play_delay_s is not None:
                next_delay = max(1.0, min(30.0, float(auto_play_delay_s)))
            next_enabled = cur.auto_play_enabled if auto_play_enabled is None else bool(auto_play_enabled)
            if not next_ids:
                next_enabled = False
            state = SettingsState(
                auto_play_enabled=next_enabled,
                auto_play_action_ids=next_ids,
                auto_play_delay_s=next_delay,
            )
            self._atomic_write(self.settings_path, state.model_dump())
            return state

    # ------------------------------------------------------------------
    # Legacy migration
    # ------------------------------------------------------------------
    def migrate_legacy_slots(self) -> int:
        """If actions/ is empty and slot_<N>.json files exist, import them.

        Old slot files are NOT deleted — operator can clean up manually.
        Returns number of imported actions. Idempotent.
        """
        with self._lock:
            if any(self.actions_dir.glob("*.json")):
                return 0
            legacy = sorted(self.root.glob("slot_*.json"))
            if not legacy:
                return 0
            imported = 0
            for path in legacy:
                try:
                    with open(path, encoding="utf-8") as f:
                        data = json.load(f)
                    frames = data.get("frames", [])
                    if not frames:
                        continue
                    slot_n = path.stem.replace("slot_", "")
                    self.create(
                        frames=frames,
                        name=f"slot_{slot_n} (imported)",
                        default_play_mode="loop",
                    )
                    imported += 1
                except Exception as e:  # noqa: BLE001
                    log.warning("Failed to import %s: %s", path, e)
            log.info("Imported %d legacy slot file(s) to action library", imported)
            return imported
