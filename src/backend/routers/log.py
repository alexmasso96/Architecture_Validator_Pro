"""
The log folder, and what happens in the window.

    GET  /api/log/config   → the folder and today's file
    PUT  /api/log/config   → set the folder ("" writes nothing)
    POST /api/log/ui       → clicks, messages, errors and freezes of the window
"""
from __future__ import annotations

import os
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from Application_Logic import Logic_App_Log as app_log
from Application_Logic.Logic_Target_Log import shorten

from ..deps import get_state
from ..security import require_token
from ..state import AppState
from .prefs import read_pref, write_pref

router = APIRouter(prefix="/api/log", tags=["log"], dependencies=[Depends(require_token)])

PREF = "log_dir"


def log_dir() -> str:
    """The folder for all logs, on this computer. "" when none is set."""
    return str(read_pref(PREF, "") or "").strip()


def start(folder: str, wait: bool = True) -> bool:
    """Log to the folder from now on, beginning with how the app is set up."""
    before = app_log.APP_LOG._writer
    if not app_log.APP_LOG.start(folder, wait):
        return False
    if app_log.APP_LOG.on and app_log.APP_LOG._writer is not before:
        try:
            _describe_setup()
        except Exception as e:  # noqa: BLE001 — never in the way of the app starting
            app_log.error("Describing the setup", e)
    return True


def _describe_setup() -> None:
    from Application_Logic import Logic_AI_Providers as providers
    from core.elf_parser import RUST_PARSER_AVAILABLE
    from .prefs import _read, app_data_dir
    ai = [f"{p.label}: {'set up' if p.is_configured() else 'not set up'}"
          + (f", {p.endpoint().get('base_url')}, tools {p.endpoint().get('supports_tools')}"
             if isinstance(p, providers.SelfHostedProvider) else "")
          for p in providers.list_providers()]
    app_log.write("SETUP", "\n".join([
        f"{os.cpu_count()} processors, native ELF parser {'found' if RUST_PARSER_AVAILABLE else 'MISSING'}",
        f"app data (crash.log, update.log, sync): {app_data_dir()}",
        *ai, "settings: " + app_log.brief(_read(), 6000)]))


def set_log_dir(folder: str) -> str:
    folder = (folder or "").strip()
    if not start(folder):
        start(log_dir())
        raise ValueError(f"Can't write to the log folder: {folder}")
    write_pref(PREF, folder)
    return folder


class ConfigBody(BaseModel):
    log_dir: str = ""


def _view() -> dict:
    return {"log_dir": log_dir(), "file": app_log.APP_LOG.path, "on": app_log.APP_LOG.on,
            "problem": app_log.APP_LOG.problem}


@router.get("/config")
def get_config() -> dict:
    return _view()


@router.put("/config")
def put_config(body: ConfigBody, state: AppState = Depends(get_state)) -> dict:
    try:
        set_log_dir(body.log_dir)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if state.is_open:
        app_log.describe_project(state.db, "Logging was switched on")
        app_log.describe_matches(state.db, "Logging was switched on")
    return _view()


class UiEntry(BaseModel):
    kind: str
    text: str
    at: Optional[str] = None             # the window's clock: entries come in batches


class UiBody(BaseModel):
    entries: list[UiEntry]


@router.post("/ui")
def ui(body: UiBody) -> dict:
    for e in body.entries[:200]:
        app_log.write("UI", f"{e.at or ''} {e.kind}: {shorten(e.text, 3000)}".strip(),
                      urgent=e.kind == "error")
    return {"on": app_log.APP_LOG.on}
