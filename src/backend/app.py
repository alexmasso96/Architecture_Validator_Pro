"""
FastAPI app factory + standalone entrypoint (plan §3).

``create_app()`` wires the singletons (EventBus, AppState, JobManager) onto
app.state, binds the running event loop to the bus at startup so worker-thread
publishers can reach it, and mounts the routers.

Run standalone:
    uvicorn backend.app:app --port 8765          # fixed port, dev
    python -m backend.app                         # 127.0.0.1:0, prints the URL+token
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sqlite3

from fastapi import FastAPI

from Application_Logic.Logic_Crypto import PasswordInvalid

from .events import EventBus
from .handlers import register_handlers
from .jobs import JobManager
from .security import generate_token
from Application_Logic import Logic_App_Log as app_log

from .state import AppState
from .request_log import RequestLog
from .routers import ai as ai_router
from .routers import ai_queue as ai_queue_router
from .routers import architecture as architecture_router
from .routers import baselines as baselines_router
from .routers import changelog as changelog_router
from .routers import codemap as codemap_router
from .routers import fs as fs_router
from .routers import imports as imports_router
from .routers import injection as injection_router
from .routers import jobs as jobs_router
from .routers import log as log_router
from .routers import prefs as prefs_router
from .routers import project as project_router
from .routers import releases as releases_router
from . import net
from .routers import net as net_router
from .routers import symbols as symbols_router
from .routers import sync as sync_router
from .routers import table_import as table_import_router
from .routers import target_tests as target_tests_router
from .routers import test_builds as test_builds_router
from .routers import testdesign as testdesign_router
from .routers import update as update_router

logger = logging.getLogger(__name__)

SYNC_HOLD_ALLOWED = ("/api/events", "/api/project/status", "/api/sync")


def create_app(
    token: str | None = None,
    heartbeat_interval: float | None = None,
    serve_frontend: bool = False,
) -> FastAPI:
    bus = EventBus()
    state = AppState(bus, heartbeat_interval) if heartbeat_interval is not None else AppState(bus)
    jobs = JobManager(bus)
    register_handlers(jobs, state)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        bus.bind_loop(asyncio.get_running_loop())
        logger.info("Worker ready. Session token: %s", app.state.token)
        # In the background: a log folder on a share that is gone must not stop the app.
        log_router.start(log_router.log_dir(), wait=False)
        try:
            yield
        finally:
            app_log.write("APP", f"Closing. Memory: {app_log.memory()}")
            jobs.shutdown()
            state.shutdown_project()
            app_log.APP_LOG.stop()

    app = FastAPI(title="Architecture Validator — Worker", lifespan=lifespan)
    app.state.bus = bus
    app.state.appstate = state
    app.state.jobs = jobs
    app.state.token = token or os.environ.get("ARCH_API_TOKEN") or generate_token()

    app.add_middleware(RequestLog)

    @app.middleware("http")
    async def _stop_reads_during_pull(request, call_next):
        # A pull applies in one transaction, and the UI shows who it's from until
        # it ends. Only what's needed to follow its progress stays available.
        path = request.url.path
        if (state.sync_hold is not None and path.startswith("/api/")
                and not path.startswith(SYNC_HOLD_ALLOWED)):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=503, content={"detail": {
                "code": "sync_in_progress", "by": state.sync_hold,
                "message": f"Syncing changes from {state.sync_hold}"}})
        return await call_next(request)

    @app.exception_handler(sqlite3.ProgrammingError)
    async def _closed_db_conflict(request, exc: sqlite3.ProgrammingError):
        # Request threads use the shared project connection without holding the
        # AppState lock, so closing/switching the project can race an in-flight
        # query ("Cannot operate on a closed database/cursor"). That's a stale
        # request against a project that's gone — a 409 conflict, not a server
        # bug. Only that case is mapped: every other ProgrammingError (bad SQL,
        # wrong bind count, …) is a genuine coding bug and must keep surfacing
        # as a logged 500, not a misleading "connection closed" 409.
        if "closed" not in str(exc).lower():
            raise exc
        from fastapi.responses import JSONResponse
        logger.warning("Stale request on %s after project close: %s",
                       request.url.path, exc)
        return JSONResponse(status_code=409,
                            content={"detail": f"Project connection closed: {exc}"})

    @app.exception_handler(PasswordInvalid)
    async def _corrupt_ciphertext(request, exc: PasswordInvalid):
        # The open/new endpoints catch PasswordInvalid themselves (401/403 —
        # wrong master password). Reaching THIS handler means a decrypt failed
        # mid-session, long after the canary verified the password: an
        # encrypted value on disk is corrupt (bit rot, truncation, or a foreign
        # tool touched the .arch). Without this mapping it surfaced as an
        # unexplained 500 on whichever endpoint happened to read the bad row.
        from fastapi.responses import JSONResponse
        logger.error("Decrypt failure on %s: %s (corrupt encrypted value in the "
                     "project file?)", request.url.path, exc)
        return JSONResponse(
            status_code=409,
            content={"detail": "Cannot decrypt a stored value — the project "
                               "file appears to be corrupted (the password "
                               "itself was verified at open). Restore from a "
                               "backup or re-import the affected data."})

    app.include_router(project_router.router)
    app.include_router(jobs_router.router)
    app.include_router(architecture_router.router)
    app.include_router(releases_router.router)
    app.include_router(baselines_router.router)
    app.include_router(symbols_router.router)
    app.include_router(codemap_router.router)
    app.include_router(changelog_router.router)
    app.include_router(ai_router.router)
    app.include_router(ai_queue_router.router)
    app.include_router(log_router.router)
    app.include_router(imports_router.router)
    app.include_router(fs_router.router)
    app.include_router(injection_router.router)
    app.include_router(testdesign_router.router)
    app.include_router(prefs_router.router)
    app.include_router(table_import_router.router)
    app.include_router(test_builds_router.router)
    app.include_router(target_tests_router.router)
    app.include_router(sync_router.router)
    app.include_router(update_router.router)
    app.include_router(net_router.router)

    # Export the stored outbound proxy (Preferences → Network) into this
    # worker's environment so every `requests` call — AI providers, update
    # check — inherits it. Must happen before any outbound call is possible.
    net.apply_stored_proxy()

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True}

    if serve_frontend:
        from .static import mount_frontend

        if not mount_frontend(app):
            logger.warning("serve_frontend=True but no frontend/dist build was found.")

    return app


# Module-level app for `uvicorn backend.app:app`.
app = create_app()


def main() -> None:
    """Bind 127.0.0.1:0 (OS-assigned port), print the URL + token, serve.

    The desktop shell (Phase 3) reads the port off a pipe instead; this path is
    for running the worker by hand during development.
    """
    import socket
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    print(f"Worker URL: http://127.0.0.1:{port}")
    print(f"Session token: {app.state.token}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    main()
