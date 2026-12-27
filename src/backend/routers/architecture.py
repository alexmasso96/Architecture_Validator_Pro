"""
Architecture / Workspace router (plan §3.2) — the must-have view's data backbone.

Models (list / create / rename / status / soft-delete / restore / activate),
the column schema, and paged port rows with single-cell edits.

Data model (from Phase 0): a model's rows are ``list[dict]`` where each row is
``{col_name: cell}`` and a cell is ``{"text": str, "widget_text"?: str,
"widget_style"?: str, "user_changed"?: bool, "is_purple"?: bool,
"last_func"?: str}``. The column schema is ``active_config`` =
``[(name, logic_key, visible, width), …]``. None of the Qt column classes are
needed here — ``logic_key`` strings carry column identity.
"""
from __future__ import annotations

import logging
from contextlib import nullcontext
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from ..deps import get_bus, get_state
from ..events import EventBus
from ..security import require_token
from ..state import AppState, ProjectError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["architecture"],
                   dependencies=[Depends(require_token)])


def _guard(fn, lock=nullcontext()):
    try:
        with lock:
            return fn()
    except ProjectError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


# ---------------------------------------------------------------------------
# Change history (ASPICE traceability log). Edits/adds/deletes append an
# append-only, tamper-evident entry keyed to the active release. The PyQt app
# exposed this as a single "View History"; the React app splits it into
# Model History (all entries) and Port History (filtered to one port).
# ---------------------------------------------------------------------------
# Shown in a history entry in place of the port name when the row has none.
UNNAMED_PORT = "(unnamed port)"


def _record_history(state: AppState, description: str, model_name: str = "",
                    model_id: Optional[int] = None) -> None:
    """Best-effort append of one history entry. Never raises — a logging failure
    must not break the edit that triggered it. ``model_id`` is what attributes
    the entry to a model; ``model_name`` is only the name it had at the time."""
    db = state.db
    if db is None or not db.is_open:
        return
    try:
        from Application_Logic.Logic_File_Locking import FileLockManager
        db.add_history_entry(
            description=description,
            model_name=model_name,
            username=FileLockManager.get_username(),
            release_id=db.get_active_release_id(),
            model_id=model_id,
        )
    except Exception:
        logger.exception("Failed to record history entry")


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class CreateModelBody(BaseModel):
    name: str
    status: str = "In Work"
    copy_from_id: Optional[int] = None


class PatchModelBody(BaseModel):
    name: Optional[str] = None
    status: Optional[str] = None
    is_deleted: Optional[bool] = None


@router.get("/models")
def list_models(include_deleted: bool = False,
                state: AppState = Depends(get_state)) -> dict:
    def go():
        mgr = state.require_arch()
        db = state.require_open()
        active = mgr.get_active_model()
        active_id = active.id if active else None
        out = []
        for m in mgr.models:
            if m.is_deleted and not include_deleted:
                continue
            out.append({
                "id": m.id, "name": m.name, "status": m.status,
                "is_deleted": m.is_deleted, "sort_order": m.sort_order,
                "is_active": m.id == active_id,
                "row_count": db.get_row_count(m.id) if m.id is not None else 0,
            })
        return {"models": out, "active_model_id": active_id}
    return _guard(go)


@router.post("/models")
def create_model(body: CreateModelBody, state: AppState = Depends(get_state),
                 bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        if body.copy_from_id is not None:
            state.require_table_edit()       # its ports would be lost with the baseline's
        else:
            state.require_edit()
        mgr = state.require_arch()
        copy_idx = state.model_index_by_id(body.copy_from_id) if body.copy_from_id is not None else None
        m = mgr.create_model(body.name, body.status, copy_from_index=copy_idx)
        bus.publish("db-changed", {"reason": "model-created", "model_id": m.id})
        return {"id": m.id, "name": m.name, "status": m.status}
    return _guard(go, state.ports_lock)


@router.patch("/models/{model_id}")
def patch_model(model_id: int, body: PatchModelBody,
                state: AppState = Depends(get_state),
                bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        state.require_edit()
        mgr = state.require_arch()
        idx = state.model_index_by_id(model_id)
        m = mgr.models[idx]
        old_name = m.name
        if body.name is not None:
            m.name = body.name
        if body.status is not None:
            m.status = body.status
        if body.is_deleted is True:
            mgr.soft_delete_model(idx)
        elif body.is_deleted is False:
            mgr.restore_model(idx)
        else:
            mgr.save_registry()
        if body.name is not None and body.name != old_name:
            # Recorded under the OLD name: this row is what links that name to
            # the model's id, so entries logged before the rename stay with it.
            _record_history(state, f"Model renamed: {old_name} -> {m.name}",
                            old_name, model_id)
        bus.publish("db-changed", {"reason": "model-updated", "model_id": model_id})
        return {"id": m.id, "name": m.name, "status": m.status, "is_deleted": m.is_deleted}
    return _guard(go)


@router.delete("/models/{model_id}")
def delete_model(model_id: int, state: AppState = Depends(get_state),
                 bus: EventBus = Depends(get_bus)) -> dict:
    """Permanently delete a model. Only empty models (no ports) may be hard
    deleted — non-empty models must use the soft-delete (PATCH is_deleted)
    path so their data can be restored."""
    def go():
        state.require_edit()
        mgr = state.require_arch()
        db = state.require_open()
        idx = state.model_index_by_id(model_id)
        m = mgr.models[idx]
        if m.id is not None and db.get_row_count(m.id) > 0:
            raise ProjectError(
                "Only empty models can be permanently deleted. "
                "Delete this model's ports first, or soft-delete it instead."
            )
        elsewhere = db.releases_with_ports_of(m.id) if m.id is not None else []
        if elsewhere:
            raise ProjectError(
                f"This model is empty here, but it has ports in {', '.join(elsewhere[:5])}. "
                "Soft-delete it instead: then nothing is lost.")
        mgr.hard_delete_model(idx)
        bus.publish("db-changed", {"reason": "model-deleted", "model_id": model_id})
        return {"id": model_id, "deleted": True}
    return _guard(go, state.ports_lock)


@router.post("/models/{model_id}/activate")
def activate_model(model_id: int, state: AppState = Depends(get_state),
                   bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        state.require_edit()
        mgr = state.require_arch()
        idx = state.model_index_by_id(model_id)
        mgr.set_active_model(idx)
        bus.publish("db-changed", {"reason": "model-activated", "model_id": model_id})
        return state.status()
    return _guard(go)


# ---------------------------------------------------------------------------
# Columns
# ---------------------------------------------------------------------------
class ColumnSpec(BaseModel):
    name: str
    type: str
    visible: Optional[bool] = True  # True=Show, False=Hide, None=Auto (Init/Cyclic)
    width: int = 100
    # CallTreeTestColumn only: {"release_id", "match_col", "strict"} for a Test
    # column created in this save (existing ones keep their stored binding).
    test_binding: Optional[dict] = None


class PutColumnsBody(BaseModel):
    columns: list[ColumnSpec]
    # Columns renamed in this save, as {old_name: new_name}. Used to migrate the
    # cell key in every model's rows (cells are keyed by column name).
    renames: dict[str, str] = {}


def _columns_payload(db) -> dict:
    return {"columns": [
        {"name": n, "type": t, "visible": v, "width": w}
        for (n, t, v, w) in db.load_column_layout()
    ]}


# Stable col_name -> release_id binding for ReleaseResultColumns. Bound by id so
# a release rename never orphans the column (the modernization over the old
# name-encoded `Release_<name>_Result`).
RESULT_BINDINGS_KEY = "release_result_columns"


def _result_bindings(db) -> dict:
    import json
    raw = db.get_meta(RESULT_BINDINGS_KEY, "{}") or "{}"
    try:
        return {k: int(v) for k, v in json.loads(raw).items()}
    except Exception:
        return {}


def _release_flags(rm, rid):
    """(release, is_active, is_baselined) for a bound release, or (None, …).
    A release is locked once it is itself a baseline or has a baseline frozen
    from it (matches the Qt ReleaseResultColumn locking rule)."""
    rel = next((r for r in rm.releases if r.id == rid), None) if rm else None
    if rel is None:
        return None, False, False
    active = rm.get_active_release()
    is_baselined = rel.is_baseline or any(
        r.is_baseline and not r.is_deleted and r.parent_release_name == rel.name
        for r in rm.releases)
    return rel, bool(active and active.id == rid), bool(is_baselined)


def _result_columns_meta(db, rm) -> list:
    """Per result column: its bound release plus the flags the UI needs to derive
    values and gate editing (active release? release baselined?)."""
    bindings = _result_bindings(db)
    layout_names = {c[0] for c in db.load_column_layout()}
    out = []
    for col_name, rid in bindings.items():
        if col_name not in layout_names:
            continue
        rel, is_active, is_baselined = _release_flags(rm, rid)
        if rel is None:
            continue
        out.append({"name": col_name, "release_id": rid, "release_name": rel.name,
                    "is_active": is_active, "is_baselined": is_baselined})
    return out


def _test_bindings(db) -> dict:
    from Application_Logic import Logic_CallTree_Test as ct
    return ct.parse_bindings(db.get_meta(ct.BINDINGS_KEY, "{}"))


def _test_columns_meta(db, rm) -> list:
    """Per call-tree Test column: binding + the flags gating Run and overrides."""
    layout_names = {c[0] for c in db.load_column_layout()}
    out = []
    for col_name, b in _test_bindings(db).items():
        if col_name not in layout_names:
            continue
        rel, is_active, is_baselined = _release_flags(rm, b["release_id"])
        out.append({"name": col_name, "release_id": b["release_id"],
                    "release_name": rel.name if rel else "(deleted release)",
                    "match_col": b["match_col"], "strict": b["strict"],
                    "is_active": is_active, "is_baselined": is_baselined})
    return out


@router.get("/columns")
def get_columns(state: AppState = Depends(get_state)) -> dict:
    def go():
        db = state.require_open()
        rm = state.release_manager
        return {**_columns_payload(db), "result_columns": _result_columns_meta(db, rm),
                "test_columns": _test_columns_meta(db, rm)}
    return _guard(go)


@router.get("/columns/editor")
def get_columns_editor(state: AppState = Depends(get_state)) -> dict:
    """Everything the column customizer needs: the layout, the locked columns
    (computed from the active model's reviewed rows), and the addable types."""
    from Application_Logic.Logic_Column_Layout import compute_locked_columns, ADDABLE_TYPES

    def go():
        db = state.require_open()
        mgr = state.require_arch()
        layout = db.load_column_layout()
        active = mgr.get_active_model()
        rows = db.get_model_rows(active.id) if active and active.id is not None else []
        return {
            **_columns_payload(db),
            "locked": sorted(compute_locked_columns(layout, rows)),
            "addable_types": ADDABLE_TYPES,
            "test_columns": _test_columns_meta(db, state.release_manager),
        }
    return _guard(go)


@router.put("/columns")
def put_columns(body: PutColumnsBody, state: AppState = Depends(get_state),
                bus: EventBus = Depends(get_bus)) -> dict:
    from Application_Logic.Logic_Column_Layout import (
        validate_layout, diff_layout,
    )

    def go():
        db = state.require_edit()
        mgr = state.require_arch()
        new_layout = [(c.name, c.type, c.visible, c.width) for c in body.columns]
        try:
            validate_layout(new_layout)
        except ValueError as e:
            raise ProjectError(str(e)) from e

        old_names = [c[0] for c in db.load_column_layout()]
        renames = {k: v for k, v in body.renames.items() if k != v}
        removed = diff_layout(old_names, [c[0] for c in new_layout], renames)

        # Column bindings keyed by name must follow renames. Validate the Test
        # column bindings BEFORE touching any rows.
        import json as _json
        from Application_Logic import Logic_CallTree_Test as ct
        rm = state.release_manager
        incoming = {c.name: c.test_binding for c in body.columns
                    if c.type == ct.TEST_COLUMN_TYPE and c.test_binding}
        try:
            test_bindings = ct.reconcile_bindings(
                _test_bindings(db), new_layout, renames, incoming,
                [r.id for r in rm.releases] if rm else [])
        except ValueError as e:
            raise ProjectError(str(e)) from e
        result_bindings = ct.rename_name_keyed_bindings(
            _result_bindings(db), renames, [c[0] for c in new_layout])

        # The layout is the project's, and cells are keyed by column name: they
        # follow in every model, release and baseline.
        db.migrate_columns(new_layout, renames, removed)
        for m in mgr.models:
            m.data_cache = None
        db.set_meta(ct.BINDINGS_KEY, ct.dump_bindings(test_bindings))
        db.set_meta(RESULT_BINDINGS_KEY, _json.dumps(result_bindings))
        db.commit()
        bus.publish("db-changed", {"reason": "columns-updated"})
        return _columns_payload(db)
    return _guard(go, state.ports_lock)


# ---------------------------------------------------------------------------
# Ports (rows)
# ---------------------------------------------------------------------------
class CellUpdate(BaseModel):
    # Each value is either a scalar (sets/merges cell["text"]) or a full cell dict.
    updates: dict[str, Any]


@router.get("/models/{model_id}/ports")
def get_ports(model_id: int,
              offset: int = Query(0, ge=0),
              limit: int = Query(200, ge=1, le=5000),
              state: AppState = Depends(get_state)) -> dict:
    def go():
        db = state.require_open()
        state.model_index_by_id(model_id)   # validates existence
        rows = db.get_model_rows(model_id)
        page = rows[offset:offset + limit]
        return {
            "model_id": model_id,
            "total": len(rows),
            "offset": offset,
            "limit": limit,
            "rows": [{"row_index": offset + i, "cells": r} for i, r in enumerate(page)],
        }
    return _guard(go, state.ports_lock)


def _model_name(state: AppState, model_id: int) -> str:
    try:
        return state.require_arch().models[state.model_index_by_id(model_id)].name
    except Exception:
        return ""


def _apply_updates(cell_row: dict, updates: dict) -> dict:
    for col, val in updates.items():
        if isinstance(val, dict):
            cell_row[col] = val
        else:
            cell = cell_row.setdefault(col, {})
            cell["text"] = val
            # Mirror into widget_text for dropdown-style cells that use it, so
            # the displayed value and the stored value stay in sync.
            if "widget_text" in cell:
                cell["widget_text"] = val
    return cell_row


@router.patch("/models/{model_id}/ports/{row_index}")
def patch_port(model_id: int, row_index: int, body: CellUpdate,
               state: AppState = Depends(get_state),
               bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        db = state.require_table_edit()
        state.model_index_by_id(model_id)
        rows = db.get_model_rows(model_id)
        if not (0 <= row_index < len(rows)):
            raise ProjectError(f"No such row: {row_index}")
        # #7: cells written by an import are locked — a manual edit must not
        # change them (the tool owns them; ASPICE IDs are stable). Unlocking
        # is the explicit /unlock action, never a side effect of editing.
        for col in body.updates:
            cell = rows[row_index].get(col)
            if isinstance(cell, dict) and cell.get("origin") == "import":
                raise ProjectError(
                    f"'{col}' was populated by an import and is locked. "
                    "Unlock the cell explicitly to edit it.")
        # Call-tree Test columns: a tester may override the verdict only while
        # the bound release is active and not baselined; the value becomes a
        # full cell keeping the tool verdict + evidence ('' = reset).
        updates = dict(body.updates)
        test_bindings = _test_bindings(db)
        for col in list(updates):
            if col not in test_bindings:
                continue
            from Application_Logic import Logic_CallTree_Test as ct
            from Application_Logic.Logic_File_Locking import FileLockManager
            import datetime as _dt
            _rel, is_active, is_baselined = _release_flags(
                state.release_manager, test_bindings[col]["release_id"])
            if not is_active or is_baselined:
                raise ProjectError(
                    f"'{col}' can only be changed while its release is active "
                    "and not baselined.")
            val = updates[col]
            val = val.get("text", "") if isinstance(val, dict) else str(val or "")
            try:
                updates[col] = ct.apply_manual_override(
                    rows[row_index].get(col), val,
                    user=FileLockManager.get_username(),
                    at=_dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"))
            except ValueError as e:
                raise ProjectError(str(e)) from e
        # Snapshot the displayed text of each touched column BEFORE applying —
        # a shallow row copy shares the inner cell dicts, so _apply_updates would
        # otherwise mutate them in place and erase the "old" value.
        from Application_Logic.Logic_Architecture_Models import _cell_text
        before_text = {col: _cell_text(rows[row_index].get(col)) for col in updates}
        updated = _apply_updates(dict(rows[row_index]), updates)
        db.upsert_model_row(model_id, row_index, updated)
        db.commit()
        # Append one history entry per column whose displayed text actually
        # changed, mirroring the PyQt log format
        # "Row N -> <port> -> <col> -> <old> -> <new>".
        _state_cols, name_col = _port_columns(db)
        port = (_cell_text(updated.get(name_col)) if name_col else "") or UNNAMED_PORT
        mname = _model_name(state, model_id)
        for col in body.updates:
            old_text = before_text[col]
            new_text = _cell_text(updated.get(col))
            if old_text == new_text:
                continue
            _record_history(
                state,
                f"Row {row_index + 1} -> {port} -> {col} -> {old_text} -> {new_text}",
                mname, model_id,
            )
        bus.publish("db-changed",
                    {"reason": "port-edited", "model_id": model_id, "row_index": row_index})
        return {"model_id": model_id, "row_index": row_index, "cells": updated}
    return _guard(go, state.ports_lock)


class UnlockBody(BaseModel):
    column: str


@router.post("/models/{model_id}/ports/{row_index}/unlock")
def unlock_port_cell(model_id: int, row_index: int, body: UnlockBody,
                     state: AppState = Depends(get_state),
                     bus: EventBus = Depends(get_bus)) -> dict:
    """#7: explicitly remove the import lock from one cell (change-logged).
    The value stays; only the provenance flag is cleared, so the cell becomes
    hand-editable again — a deliberate, audited decision."""
    def go():
        db = state.require_table_edit()
        state.model_index_by_id(model_id)
        rows = db.get_model_rows(model_id)
        if not (0 <= row_index < len(rows)):
            raise ProjectError(f"No such row: {row_index}")
        cell = rows[row_index].get(body.column)
        if not (isinstance(cell, dict) and cell.get("origin") == "import"):
            raise ProjectError(f"'{body.column}' is not a locked cell.")
        new_cell = {k: v for k, v in cell.items() if k != "origin"}
        updated = dict(rows[row_index])
        updated[body.column] = new_cell
        db.upsert_model_row(model_id, row_index, updated)
        db.commit()
        from Application_Logic.Logic_Architecture_Models import _cell_text
        _state_cols, name_col = _port_columns(db)
        port = (_cell_text(updated.get(name_col)) if name_col else "") or UNNAMED_PORT
        _record_history(
            state,
            f"Row {row_index + 1} -> {port} -> {body.column} -> "
            f"unlocked imported cell (value kept: {_cell_text(new_cell)})",
            _model_name(state, model_id), model_id,
        )
        bus.publish("db-changed",
                    {"reason": "port-edited", "model_id": model_id,
                     "row_index": row_index})
        return {"model_id": model_id, "row_index": row_index,
                "column": body.column, "unlocked": True}
    return _guard(go, state.ports_lock)


@router.post("/models/{model_id}/ports")
def add_port(model_id: int, body: Optional[CellUpdate] = None,
             state: AppState = Depends(get_state),
             bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        db = state.require_table_edit()
        state.model_index_by_id(model_id)
        rows = db.get_model_rows(model_id)
        new_row = _apply_updates({}, body.updates) if body else {}
        rows.append(new_row)
        db.save_model_rows(model_id, rows)   # re-indexes contiguously
        db.commit()
        idx = len(rows) - 1
        from Application_Logic.Logic_Architecture_Models import _cell_text
        _state_cols, name_col = _port_columns(db)
        port = (_cell_text(new_row.get(name_col)).strip() if name_col else "") or UNNAMED_PORT
        _record_history(state, f"Row {idx + 1} -> {port} -> Added port",
                        _model_name(state, model_id), model_id)
        bus.publish("db-changed", {"reason": "port-added", "model_id": model_id, "row_index": idx})
        return {"model_id": model_id, "row_index": idx, "cells": new_row, "total": len(rows)}
    return _guard(go, state.ports_lock)


class BulkAddBody(BaseModel):
    # Each row is {col_name: scalar-or-cell}; scalars become {"text": value}.
    rows: list[dict[str, Any]]


@router.post("/models/{model_id}/ports/bulk")
def add_ports_bulk(model_id: int, body: BulkAddBody,
                   state: AppState = Depends(get_state),
                   bus: EventBus = Depends(get_bus)) -> dict:
    """Append many rows at once — the efficient import primitive. A Phase-2
    import wizard composes this with /api/jobs/fuzzy_rematch."""
    def go():
        db = state.require_table_edit()
        state.model_index_by_id(model_id)
        rows = db.get_model_rows(model_id)
        first = len(rows)
        for incoming in body.rows:
            rows.append(_apply_updates({}, incoming))
        db.save_model_rows(model_id, rows)
        db.commit()
        bus.publish("db-changed",
                    {"reason": "ports-imported", "model_id": model_id, "added": len(body.rows)})
        return {"model_id": model_id, "added": len(body.rows),
                "first_row_index": first, "total": len(rows)}
    return _guard(go, state.ports_lock)


@router.delete("/models/{model_id}/ports/{row_index}")
def delete_port(model_id: int, row_index: int,
                state: AppState = Depends(get_state),
                bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        db = state.require_table_edit()
        state.model_index_by_id(model_id)
        rows = db.get_model_rows(model_id)
        if not (0 <= row_index < len(rows)):
            raise ProjectError(f"No such row: {row_index}")
        from Application_Logic.Logic_Architecture_Models import _cell_text
        _state_cols, name_col = _port_columns(db)
        port = (_cell_text(rows[row_index].get(name_col)).strip() if name_col else "") or UNNAMED_PORT
        del rows[row_index]
        db.save_model_rows(model_id, rows)   # re-indexes contiguously
        db.commit()
        _record_history(state, f"Row {row_index + 1} -> {port} -> Deleted port",
                        _model_name(state, model_id), model_id)
        bus.publish("db-changed", {"reason": "port-deleted", "model_id": model_id})
        return {"model_id": model_id, "total": len(rows)}
    return _guard(go, state.ports_lock)


# ---------------------------------------------------------------------------
# Port-state propagation (#8.2) — two-step: preview, then commit.
#
# Strict forward only: propagation fires solely on In Work → Released. Port state
# never moves backward, and a model going to a non-Released state (e.g. Retired)
# leaves its "In Work" ports untouched — only Released "pulls" In Work ports
# forward. Retired/Deleted ports are always left as-is. The cascade is NOT silent:
# the UI previews the affected ports and the user confirms/selects which ones
# follow. Core logic lives in ArchitectureManager.propagate_status_to_ports
# (kept general for the legacy app); the strict-forward gate lives here, the only
# entry point the React UI uses.
# ---------------------------------------------------------------------------
PROPAGATE_TARGET = "Released"


def _propagates(old_status: str, new_status: str) -> bool:
    """Strict-forward gate: only In Work → Released cascades onto ports."""
    return old_status == "In Work" and new_status == PROPAGATE_TARGET


class StateChangeBody(BaseModel):
    new_status: str
    selected_ports: Optional[list[str]] = None   # None = all eligible ports follow


def _port_columns(db) -> tuple[list[str], Optional[str]]:
    """(port_state_column_names, port_name_column) derived from the column schema.

    Port-state cols carry logic_key 'PortStateColumn'; the port-name col is the
    first 'Port Search', else the first 'Function Search' / 'Variable Search'
    (the same search columns the Workspace treats as the port name). Falls back
    to the conventional 'Port State' name.
    """
    layout = db.load_column_layout()
    state_cols = [n for (n, t, _v, _w) in layout if t == "PortStateColumn"] or ["Port State"]
    name_col = next((n for (n, t, _v, _w) in layout if t == "Port Search"), None)
    if name_col is None:
        name_col = next((n for (n, t, _v, _w) in layout
                         if t in ("Function Search", "Variable Search")), None)
    return state_cols, name_col


def _eligible_ports(db, model_id: int, state_cols: list[str], name_col: Optional[str]) -> list[dict]:
    from Application_Logic.Logic_Architecture_Models import _cell_text
    rows = db.get_model_rows(model_id)
    out = []
    for i, row in enumerate(rows):
        for col in state_cols:
            cell = row.get(col)
            if isinstance(cell, dict):
                cur = (cell.get("widget_text") or cell.get("text") or "").strip()
                if cur == "In Work":
                    out.append({
                        "row_index": i,
                        "port_name": _cell_text(row.get(name_col)) if name_col else "",
                        "column": col,
                    })
                    break
    return out


@router.post("/models/{model_id}/state/preview")
def preview_state_change(model_id: int, body: StateChangeBody,
                         state: AppState = Depends(get_state)) -> dict:
    def go():
        db = state.require_open()
        idx = state.model_index_by_id(model_id)
        old_status = state.require_arch().models[idx].status
        # Strict forward: only In Work → Released cascades onto ports.
        eligible = _propagates(old_status, body.new_status)
        state_cols, name_col = _port_columns(db)
        affected = _eligible_ports(db, model_id, state_cols, name_col) if eligible else []
        return {
            "model_id": model_id,
            "old_status": old_status,
            "new_status": body.new_status,
            "propagates": eligible,
            "port_state_columns": state_cols,
            "port_name_column": name_col,
            "affected_ports": affected,
        }
    return _guard(go)


@router.post("/models/{model_id}/state")
def commit_state_change(model_id: int, body: StateChangeBody,
                        state: AppState = Depends(get_state),
                        bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        db = state.require_table_edit()
        mgr = state.require_arch()
        idx = state.model_index_by_id(model_id)
        model = mgr.models[idx]
        old_status = model.status

        model.status = body.new_status
        mgr.save_registry()   # persist the status change

        # Strict forward: only In Work → Released pulls "In Work" ports along.
        if _propagates(old_status, body.new_status):
            state_cols, name_col = _port_columns(db)
            # Force a fresh load so propagation works off the DB's current rows
            # (the API edits rows directly, bypassing the in-memory data_cache).
            model.data_cache = None
            changed = mgr.propagate_status_to_ports(
                model, old_status, body.new_status,
                port_state_columns=tuple(state_cols),
                selected_ports=body.selected_ports,
                port_name_column=name_col,
            )
        else:
            changed = 0
        suffix = f" ({changed} port(s) followed)" if changed else ""
        _record_history(
            state,
            f"Model status changed: {old_status} -> {body.new_status}{suffix}",
            model.name, model_id,
        )
        bus.publish("db-changed",
                    {"reason": "model-state-changed", "model_id": model_id,
                     "new_status": body.new_status, "ports_changed": changed})
        return {
            "model_id": model_id,
            "old_status": old_status,
            "new_status": body.new_status,
            "ports_changed": changed,
        }
    return _guard(go, state.ports_lock)


# ---------------------------------------------------------------------------
# History read-back (newest-first). Model History = every entry for the active
# release; Port History = entries whose description references one port name.
# ---------------------------------------------------------------------------
@router.get("/history")
def get_history(model_id: Optional[int] = None,
                model_name: Optional[str] = None,
                port: Optional[str] = None,
                include_unattributed: bool = False,
                state: AppState = Depends(get_state)) -> dict:
    def go():
        db = state.require_open()
        rel_id = db.get_active_release_id()
        entries = db.get_history(rel_id)          # id order (oldest first)
        # Attribute every entry to a model id. Rows written before history
        # carried model_id resolve by the name they were recorded under: first
        # via names the model was logged with (incl. "renamed" rows, which carry
        # the old name), then via current names.
        mgr = state.arch_manager
        current = {m.id: m.name for m in (mgr.models if mgr else []) if m.id is not None}
        owner_by_name = {name: mid for mid, name in current.items()}
        owner_by_name.update(db.history_model_name_owners())
        for e in entries:
            if e.get("model_id") is None and e.get("model"):
                e["model_id"] = owner_by_name.get(e["model"])
            e["model_current"] = current.get(e.get("model_id"), "")
        unattributed = 0
        if model_id is not None:
            # Entries recorded under a model name nobody owns any more (a rename
            # made before renames were logged) can't be attributed; count them
            # so the UI can offer to include them.
            def orphan(e):
                return bool(e.get("model")) and e.get("model_id") is None
            unattributed = sum(1 for e in entries if orphan(e))
            entries = [e for e in entries if e.get("model_id") == model_id
                       or (include_unattributed and orphan(e))]
        elif model_name:
            entries = [e for e in entries if (e.get("model") or "") == model_name]
        if port:
            needle = port.strip().lower()
            entries = [e for e in entries
                       if needle and needle in (e.get("description") or "").lower()]
        entries.reverse()                          # newest first for display
        return {"entries": entries, "release_id": rel_id,
                "unattributed": unattributed}
    return _guard(go)


# ---------------------------------------------------------------------------
# Call-tree Test columns — per-model status (drives the Run button + the stale
# marker: a verdict recorded before the current code-map build is stale).
# ---------------------------------------------------------------------------
@router.get("/models/{model_id}/calltree-tests")
def calltree_test_status(model_id: int, state: AppState = Depends(get_state)) -> dict:
    def go():
        db = state.require_open()
        state.model_index_by_id(model_id)
        out = []
        for meta in _test_columns_meta(db, state.release_manager):
            cm = db.get_model_code_map(model_id, release_id=meta["release_id"])
            out.append({
                **meta,
                "has_code_map": bool(cm and cm.get("functions")),
                "code_map_built_at": (cm or {}).get("built_at", ""),
                "has_objects": db.has_release_objects(meta["release_id"]),
            })
        return {"model_id": model_id, "tests": out}
    return _guard(go)


# ---------------------------------------------------------------------------
# Main function(s) of a model — what a call-tree test checks reachability
# from. Stored per model (every release); the Run button asks for them when
# they are missing or none is in the Test column's release call tree.
# ---------------------------------------------------------------------------
def _model_mains(db) -> dict:
    from Application_Logic import Logic_CallTree_Test as ct
    return ct.parse_mains(db.get_meta(ct.MAINS_KEY, "{}"))


def _test_code_map_index(db, col_name: str):
    """(binding, CallIndex or None) for a Test column's release."""
    from Application_Logic import Logic_CallTree_Test as ct
    binding = _test_bindings(db).get(col_name)
    if binding is None:
        raise ProjectError(f"No call-tree Test column named {col_name!r}.")
    cm = db.get_release_code_map(binding["release_id"])
    return binding, (ct.CallIndex(cm) if cm and cm.get("functions") else None)


@router.get("/models/{model_id}/main-functions")
def get_main_functions(model_id: int, col_name: str,
                       state: AppState = Depends(get_state)) -> dict:
    """The model's main functions checked against the Test column's release:
    which resolve, which are missing, whether the Run button must ask, and
    suggestions (functions reaching most of the model's port functions)."""
    def go():
        from Application_Logic import Logic_CallTree_Test as ct
        db = state.require_open()
        state.model_index_by_id(model_id)
        binding, index = _test_code_map_index(db, col_name)
        mains = _model_mains(db).get(model_id, [])
        found = [m for m in mains if index is not None and index.resolve(m)]
        suggestions = []
        if index is not None:
            funcs = [ct.parse_match(ct.cell_text(r.get(binding["match_col"])))
                     for r in db.get_model_rows(model_id)]
            suggestions = ct.suggest_mains(index, [f for f in funcs if f])
        rel, _active, _base = _release_flags(state.release_manager,
                                             binding["release_id"])
        return {"model_id": model_id, "functions": mains, "found": found,
                "missing": [m for m in mains if m not in found],
                "has_code_map": index is not None,
                # A variable column starts from each row's function instead.
                "needs_input": (index is not None and not found and ct.variable_test_spec(
                    db.load_column_layout(), binding["match_col"]) is None),
                "release_name": getattr(rel, "name", ""),
                "suggestions": suggestions}
    return _guard(go)


class MainFunctionsBody(BaseModel):
    functions: list[str]


@router.put("/models/{model_id}/main-functions")
def set_main_functions(model_id: int, body: MainFunctionsBody,
                       state: AppState = Depends(get_state),
                       bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        from Application_Logic import Logic_CallTree_Test as ct
        db = state.require_table_edit()
        idx = state.model_index_by_id(model_id)
        model = state.require_arch().models[idx]
        mains = _model_mains(db)
        old = mains.get(model_id, [])
        new = ct.clean_mains(body.functions)
        if new:
            mains[model_id] = new
        else:
            mains.pop(model_id, None)
        db.set_meta(ct.MAINS_KEY, ct.dump_mains(mains))
        db.commit()
        if new != old:
            _record_history(state, "Main function(s) for call-tree tests: "
                            f"{', '.join(old) or '(none)'} -> {', '.join(new) or '(none)'}",
                            model.name, model_id)
            bus.publish("db-changed", {"reason": "main-functions", "model_id": model_id})
        return {"model_id": model_id, "functions": new}
    return _guard(go)


@router.get("/calltree-tests/functions")
def search_test_functions(col_name: str, q: str = "", limit: int = 30,
                          state: AppState = Depends(get_state)) -> dict:
    """Function names in a Test column's release call tree containing ``q``
    (case-insensitive; names starting with it first) — the main-function
    picker's autocomplete."""
    def go():
        db = state.require_open()
        _binding, index = _test_code_map_index(db, col_name)
        if index is None:
            return {"functions": []}
        needle = q.strip().lower()
        hits = [n for n in index.known if needle in n.lower()] if needle else []
        hits.sort(key=lambda n: (not n.lower().startswith(needle), len(n), n))
        return {"functions": hits[:max(1, min(limit, 100))]}
    return _guard(go)


class CallTreeReportBody(BaseModel):
    col_name: str
    # Where to write the .html (the native Save dialog's choice). Omitted →
    # the document comes back in the response (browser download fallback).
    output_path: Optional[str] = None


def write_calltree_report(state: AppState, col_name: str,
                          output_path: Optional[str] = None) -> dict:
    """One self-contained HTML report of a call-tree Test column: header,
    then a chapter per model with every valid result row, each linking to a
    detail view (verdict reasoning + call-tree snapshot). Read-only — works
    in view mode too. Shared by the API and the CLI."""
    import datetime as _dt
    import os
    from Application_Logic import Logic_CallTree_Report as rep
    from Application_Logic import Logic_CallTree_Test as ct
    from Application_Logic.Logic_File_Locking import FileLockManager

    db = state.require_open()
    mgr = state.require_arch()
    binding = _test_bindings(db).get(col_name)
    if binding is None:
        raise ProjectError(f"No call-tree Test column named {col_name!r}.")
    rel, is_active, _baselined = _release_flags(state.release_manager,
                                                binding["release_id"])
    if rel is None:
        raise ProjectError("The Test column's release no longer exists.")
    if not is_active:
        raise ProjectError(f"Activate release '{rel.name}' to report this Test "
                           "column (its rows are that release's ports).")
    # Each model's working rows — the same rows the Run job evaluated.
    rid = binding["release_id"]
    layout = db.load_column_layout()
    port_state_col = next((n for (n, t, _v, _w) in layout
                           if t == "PortStateColumn"), None)
    object_pairs = None
    if db.has_release_objects(rid):
        from Application_Logic.Logic_Object_Import import object_links
        object_pairs = object_links(db, rid)[0]
    mains = _model_mains(db)
    models = [(m.name, db.get_model_rows(m.id),
               db.get_model_code_map(m.id, release_id=rid), mains.get(m.id, []))
              for m in mgr.models if m.id is not None and not m.is_deleted]
    files = db.get_release_symbol_files(rid)
    now = _dt.datetime.now().astimezone()
    project = os.path.splitext(os.path.basename(state.project_path or ""))[0]
    from .prefs import read_pref
    data = rep.build_report(
        project=project, release=rel.name, col_name=col_name,
        binding=binding, author=FileLockManager.get_username(),
        operator=rep.parse_operator_fields(read_pref(rep.OPERATOR_PREF_KEY)),
        logo=read_pref(rep.LOGO_PREF_KEY),
        created_at=now.strftime("%Y-%m-%d %H:%M %Z").strip(),
        layout=layout, models=models, object_pairs=object_pairs,
        variable_test=ct.variable_test_spec(layout, binding["match_col"]) is not None,
        port_state_col=port_state_col,
        components=[f["component"] for f in files] if len(files) > 1 else None)
    doc = rep.render_html(data)
    filename = rep.report_filename(project, rel.name, col_name,
                                   now.date().isoformat())
    out = {"filename": filename, "entries": data["entry_count"],
           "models": len(data["chapters"])}
    if output_path:
        path = output_path
        if not path.lower().endswith((".html", ".htm")):
            path += ".html"
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(doc)
        except OSError as e:
            raise ProjectError(f"Could not write the report: {e}") from e
        out["path"] = path
    else:
        out["html"] = doc
    return out


@router.post("/calltree-tests/report")
def calltree_test_report(body: CallTreeReportBody,
                         state: AppState = Depends(get_state)) -> dict:
    return _guard(lambda: write_calltree_report(state, body.col_name, body.output_path))
