"""
Overnight queue router: AI work to do while nobody is there.

    GET    /api/ai-queue               → the entries with their results, and the run
    POST   /api/ai-queue/items         → add an entry
    DELETE /api/ai-queue/items/{id}    → remove one
    POST   /api/ai-queue/items/{id}/again → run a finished one again
    POST   /api/ai-queue/clear         → remove the finished ones
    POST   /api/ai-queue/start         → run now, or at a time
    POST   /api/ai-queue/stop
    POST   /api/ai-queue/report        → write the results to a Markdown file
"""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from Application_Logic import Logic_AI_Queue as q

from .. import ai_queue
from ..deps import get_jobs, get_state
from ..jobs import JobManager
from ..security import require_token
from ..state import AppState, ProjectError

router = APIRouter(prefix="/api/ai-queue", tags=["ai-queue"], dependencies=[Depends(require_token)])


def _guard(fn):
    try:
        return fn()
    except (ProjectError, ValueError, OSError) as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


def _view(state: AppState) -> dict:
    data = ai_queue.view(state)
    return {**data, "can_edit": bool(state.can_edit)}


def _changed(state: AppState) -> dict:
    state.bus.publish("ai-queue", {})
    return _view(state)


@router.get("")
def get_queue(state: AppState = Depends(get_state)) -> dict:
    return _guard(lambda: _view(state))


class ItemBody(BaseModel):
    kind: Literal["generate", "target", "target_run"]
    title: str
    params: dict


_NEEDS = {"generate": ("provider_id", "model", "hlt_path", "test_case_ids"),
          "target": ("provider_id", "model", "prompt"), "target_run": ("test_ids",)}


@router.post("/items")
def add_item(body: ItemBody, state: AppState = Depends(get_state)) -> dict:
    def go():
        db = state.require_open()
        missing = [n for n in _NEEDS[body.kind] if not body.params.get(n)]
        if missing:
            raise ProjectError(f"Missing: {', '.join(missing)}")
        params = dict(body.params)
        # The release and model it was asked about, whatever is active at night.
        release = "current_release_id" if body.kind == "generate" else "release_id"
        if params.get(release) is None:
            params[release] = db.get_active_release_id()
        if body.kind == "target" and params.get("model_id") is None and state.arch_manager is not None:
            params["model_id"] = state.arch_manager.active_model_id
        ai_queue.queue_for(state).add(body.kind, body.title, params)
        return _changed(state)
    return _guard(go)


@router.delete("/items/{item_id}")
def remove_item(item_id: str, state: AppState = Depends(get_state)) -> dict:
    def go():
        ai_queue.queue_for(state).remove(item_id)
        return _changed(state)
    return _guard(go)


@router.post("/items/{item_id}/again")
def again(item_id: str, state: AppState = Depends(get_state)) -> dict:
    def go():
        ai_queue.queue_for(state).again(item_id)
        return _changed(state)
    return _guard(go)


@router.post("/clear")
def clear(state: AppState = Depends(get_state)) -> dict:
    def go():
        ai_queue.queue_for(state).remove()
        return _changed(state)
    return _guard(go)


class StartBody(BaseModel):
    start_at: Optional[str] = None       # "HH:MM"; None = now
    stop_at: Optional[str] = None
    max_credits: Optional[float] = None


@router.post("/start")
def start(body: StartBody, state: AppState = Depends(get_state),
          jobs: JobManager = Depends(get_jobs)) -> dict:
    def go():
        queue = ai_queue.queue_for(state)
        if "ai_queue" in jobs.running_kinds():
            raise ProjectError("The queue is already running.")
        begins, stops = q.run_window(body.start_at, body.stop_at, q.now())
        queue.begin(begins, stops, body.max_credits or None)
        state.hold_open = "The overnight queue is running or waiting to start. Stop it first."
        job = jobs.start("ai_queue", {"start_at": q.iso(begins), "stop_at": q.iso(stops),
                                      "max_credits": body.max_credits or None})
        state.queue_job = job.id
        return _changed(state)
    return _guard(go)


@router.post("/stop")
def stop(state: AppState = Depends(get_state), jobs: JobManager = Depends(get_jobs)) -> dict:
    def go():
        if "ai_queue" not in jobs.running_kinds() or not jobs.cancel(state.queue_job):
            raise ProjectError("The queue isn't running in this window.")
        return _changed(state)
    return _guard(go)


@router.post("/report")
def report(state: AppState = Depends(get_state)) -> dict:
    def go():
        try:
            return {"path": ai_queue.save_report(state)}
        except OSError as e:
            raise ProjectError(f"The report can't be written: {e}") from e
    return _guard(go)
