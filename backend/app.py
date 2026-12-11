"""FastAPI app: REST + WebSocket + static frontend.

Runs the Controller in a dedicated thread; hardware auto-online supervision
runs in a separate background thread so the HTTP/WS server stays reachable even
when no USB arms are plugged in.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .config import Config
from .controller import Controller, ControllerError
from .models import (
    ActionMeta,
    ActionPatch,
    HealthResponse,
    MockHardwarePatch,
    PlayQueueRequest,
    PlayRequest,
    RecordStartRequest,
    SafetyRequest,
    SettingsPatch,
    SettingsState,
    StateSnapshot,
)
from .storage import ActionLibrary

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Snapshot pub-sub: control thread pushes, async WS task fans out
# ---------------------------------------------------------------------------

class SnapshotHub:
    def __init__(self):
        self._loop: asyncio.AbstractEventLoop | None = None
        self._latest: dict | None = None
        self._listeners: set[asyncio.Queue] = set()

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def push_from_thread(self, snap: dict) -> None:
        self._latest = snap
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(self._fanout, snap)

    def _fanout(self, snap: dict) -> None:
        for q in list(self._listeners):
            try:
                q.put_nowait(snap)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=8)
        if self._latest is not None:
            try:
                q.put_nowait(self._latest)
            except asyncio.QueueFull:
                pass
        self._listeners.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._listeners.discard(q)


# ---------------------------------------------------------------------------
# Lifespan: start controller thread (never kills server when USB is absent)
# ---------------------------------------------------------------------------

def build_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or Config.from_env()
    library = ActionLibrary(cfg.recordings_dir)
    library.migrate_legacy_slots()
    controller = Controller(cfg, library)
    hub = SnapshotHub()
    controller.add_listener(hub.push_from_thread)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop = asyncio.get_running_loop()
        hub.attach_loop(loop)

        thread = threading.Thread(target=controller.run, daemon=True, name="controller")
        thread.start()

        try:
            yield {"controller": controller, "library": library, "hub": hub, "cfg": cfg}
        finally:
            controller.request_shutdown()
            thread.join(timeout=5.0)

    app = FastAPI(title="rebot-record", version="0.3.0", lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ----------------------------------------------------------------------
    # REST routes
    # ----------------------------------------------------------------------

    @app.get("/api/health", response_model=HealthResponse)
    async def health():
        return HealthResponse(
            ok=controller.running,
            mode=controller.mode,
            master_connected=controller.master is not None,
            slave_connected=bool(controller.slaves),
        )

    @app.get("/api/state", response_model=StateSnapshot)
    async def state():
        return StateSnapshot(**controller.snapshot())

    @app.get("/api/actions", response_model=list[ActionMeta])
    async def list_actions():
        return [ActionMeta(**a.meta_dict()) for a in library.list()]

    @app.post("/api/actions/record/start", response_model=StateSnapshot)
    async def record_start(req: RecordStartRequest):
        try:
            await run_in_threadpool(controller.start_record, req.name)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/actions/record/stop", response_model=ActionMeta)
    async def record_stop():
        try:
            action = controller.stop_record()
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return ActionMeta(**action.meta_dict())

    @app.post("/api/actions/play", response_model=StateSnapshot)
    async def play_queue(req: PlayQueueRequest):
        for aid in req.action_ids:
            if not library.exists(aid):
                raise HTTPException(status_code=404, detail=f"Action not found: {aid}")
        try:
            await run_in_threadpool(controller.start_playback_queue, req.action_ids, req.mode)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/actions/{action_id}/play", response_model=StateSnapshot)
    async def play(action_id: str, req: PlayRequest):
        if not library.exists(action_id):
            raise HTTPException(status_code=404, detail="Action not found")
        try:
            await run_in_threadpool(controller.start_playback, action_id, req.mode)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/actions/stop", response_model=StateSnapshot)
    async def stop_play():
        controller.stop_playback()
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/standby", response_model=StateSnapshot)
    async def standby():
        try:
            controller.enter_standby()
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/follow", response_model=StateSnapshot)
    async def follow():
        try:
            await run_in_threadpool(controller.enter_follow)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/arm/home-disable", response_model=StateSnapshot)
    async def home_disable():
        try:
            controller.home_and_disable()
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/pause", response_model=StateSnapshot)
    async def pause():
        controller.pause()
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/resume", response_model=StateSnapshot)
    async def resume():
        try:
            controller.resume()
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/safety", response_model=StateSnapshot)
    async def set_safety(req: SafetyRequest):
        controller.set_safety(req.enabled)
        return StateSnapshot(**controller.snapshot())

    @app.post("/api/recover", response_model=StateSnapshot)
    async def recover():
        try:
            snap = await run_in_threadpool(controller.recover)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**snap)

    @app.post("/api/hardware/release", response_model=StateSnapshot)
    async def hardware_release():
        try:
            snap = await run_in_threadpool(controller.release_hardware)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**snap)

    @app.post("/api/hardware/claim", response_model=StateSnapshot)
    async def hardware_claim():
        snap = await run_in_threadpool(controller.claim_hardware)
        return StateSnapshot(**snap)

    @app.get("/api/settings", response_model=SettingsState)
    async def get_settings():
        return library.get_settings(default_delay_s=cfg.auto_play_delay_s)

    @app.patch("/api/settings", response_model=SettingsState)
    async def patch_settings(req: SettingsPatch):
        return await run_in_threadpool(
            library.update_settings,
            req.auto_play_enabled,
            req.auto_play_action_ids,
            req.auto_play_delay_s,
        )

    @app.post("/api/mock/hardware", response_model=StateSnapshot)
    async def mock_hardware(req: MockHardwarePatch):
        try:
            snap = await run_in_threadpool(controller.set_mock_hardware, req.slave, req.master)
        except ControllerError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return StateSnapshot(**snap)

    @app.get("/api/debug/slave")
    async def debug_slave():
        out = []
        for slave in controller.slaves:
            motors = []
            for i, m in enumerate(getattr(slave, "motors", []) or []):
                def _f(x):
                    return float(x) if x is not None else None
                motors.append({
                    "idx": i,
                    "slave_id": getattr(m, "SlaveID", None),
                    "measured_pos": _f(getattr(m, "state_q", None)),
                    "measured_tau": _f(getattr(m, "state_tau", None)),
                })
            out.append({"port": getattr(slave, "port", None), "motors": motors})
        return {
            "commanded": controller.last_output_joint_states,
            "master_last": controller.last_joint_states,
            "slaves": out,
        }

    @app.patch("/api/actions/{action_id}", response_model=ActionMeta)
    async def patch_action(action_id: str, body: ActionPatch):
        if not library.exists(action_id):
            raise HTTPException(status_code=404, detail="Action not found")
        action = await run_in_threadpool(
            library.update, action_id, body.name, body.default_play_mode
        )
        return ActionMeta(**action.meta_dict())

    @app.delete("/api/actions/{action_id}")
    async def delete_action(action_id: str):
        if not library.exists(action_id):
            raise HTTPException(status_code=404, detail="Action not found")
        snap = controller.snapshot()
        if snap.get("active_action_id") == action_id or action_id in (snap.get("active_queue_ids") or []):
            controller.stop_playback()
        await run_in_threadpool(library.delete, action_id)
        return {"ok": True}

    # ----------------------------------------------------------------------
    # WebSocket
    # ----------------------------------------------------------------------

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        await socket.accept()
        try:
            await socket.send_json(controller.snapshot())
        except WebSocketDisconnect:
            return
        q = hub.subscribe()
        try:
            while True:
                snap = await q.get()
                await socket.send_json(snap)
        except WebSocketDisconnect:
            pass
        finally:
            hub.unsubscribe(q)

    # ----------------------------------------------------------------------
    # Static frontend (must mount LAST so /api and /ws routes win)
    # ----------------------------------------------------------------------

    static_dir = Path(__file__).resolve().parent.parent / "frontend" / "dist"
    if static_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="frontend")
    else:
        log.warning("Frontend dist not found at %s; serving API only", static_dir)

    return app


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    datefmt="%H:%M:%S",
)

app = build_app()
