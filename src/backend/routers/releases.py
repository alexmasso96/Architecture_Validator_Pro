"""
Releases router (plan §3.2): list / create / activate / rename / delete.

Releases are real software releases (newest first; create inserts at index 0).
Baselines are frozen snapshots — they show up in the list with ``is_baseline``
but are filtered out of the source/release pickers (``selectable``). Baseline
*creation* needs the layout + active-model snapshot and lands in a follow-up
(it maps to plan §3's ``create_baseline`` job).
"""
from __future__ import annotations

import json
from contextlib import nullcontext
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..deps import get_bus, get_jobs, get_state
from ..events import EventBus
from ..jobs import JobManager
from ..security import require_token
from ..state import AppState, ProjectError

router = APIRouter(prefix="/api/releases", tags=["releases"],
                   dependencies=[Depends(require_token)])


def _guard(fn, lock=nullcontext()):
    try:
        with lock:
            return fn()
    except ProjectError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


class CreateReleaseBody(BaseModel):
    name: str
    description: str = ""
    copy_from_active: bool = False
    baseline_previous: bool = False


class RenameReleaseBody(BaseModel):
    name: str


class BranchReleaseBody(BaseModel):
    name: str
    description: str = ""


class ImportSourceBody(BaseModel):
    source_dir: str


def _symbol_file_tags(db, r) -> list:
    """[{component, file_name}] — the compact per-release list the release
    views show as tags (the full detail is GET /{id}/symbol-files)."""
    import os
    if r.id is None:
        return []
    return [{"component": f["component"],
             "file_name": os.path.basename(f["elf_path"] or "")}
            for f in db.get_release_symbol_files(r.id)]


def _release_view(rm, db, r, active_id) -> dict:
    has_source = db.has_release_source(r.id) if r.id is not None else False
    return {
        "id": r.id,
        "name": r.name,
        "is_baseline": r.is_baseline,
        "is_deleted": r.is_deleted,
        "parent_release_name": r.parent_release_name,
        "description": r.description,
        "timestamp": r.timestamp,
        "elf_hash": r.elf_hash,
        "elf_path": r.elf_path,
        # KI-02 provenance: which backend produced this release's ELF data.
        "parser_backend": db.get_parser_backend(r.elf_hash) if r.elf_hash else None,
        "has_source": has_source,
        "symbol_files": _symbol_file_tags(db, r),
        "is_active": r.id == active_id,
        # 'selectable' = a real release offered in pickers (#2E).
        "selectable": (not r.is_baseline and not r.is_deleted),
    }


def _compute_grid(releases) -> dict:
    """Lay every release (incl. baselines AND soft-deleted ones) onto stable
    integer grid coordinates so the lineage tree never shifts when "Show Deleted"
    is toggled — deleted nodes simply leave an empty cell behind.

    Layout rules (design §2):
      * mainline successor (the first non-baseline child) continues straight up:
        ``(x, y-1)``;
      * additional release forks fan out to the right;
      * baseline children fan out to the left at the parent's row.
    Coordinates are computed over the *full* node set (order-stable), then
    normalised so the minimum x and y are both 0. Returns ``{id: (grid_x, grid_y)}``.
    """
    by_name = {r.name: r for r in releases}
    # Children keyed by parent name, in stable creation order (timestamp, id).
    children: dict = {}
    roots = []
    for r in releases:
        parent = r.parent_release_name
        if parent and parent in by_name and by_name[parent] is not r:
            children.setdefault(parent, []).append(r)
        else:
            roots.append(r)

    def _sort_key(r):
        return (r.timestamp or "", r.id if r.id is not None else 0)

    for kids in children.values():
        kids.sort(key=_sort_key)
    roots.sort(key=_sort_key)

    def _layout(node, x, y, out):
        out[node.id] = (x, y)
        kids = children.get(node.name, [])
        releases_kids = [k for k in kids if not k.is_baseline]
        baseline_kids = [k for k in kids if k.is_baseline]
        for i, k in enumerate(releases_kids):
            _layout(k, x + i, y - 1, out)     # mainline up; extra forks rightward
        for j, k in enumerate(baseline_kids):
            _layout(k, x - 1 - j, y, out)     # baselines fan to the left

    # Pack each root tree into its own horizontal band (1-column gap between trees).
    coords: dict = {}
    running = 0
    for root in roots:
        rel: dict = {}
        _layout(root, 0, 0, rel)
        if not rel:
            continue
        min_x = min(p[0] for p in rel.values())
        max_x = max(p[0] for p in rel.values())
        offset = running - min_x
        for nid, (x, y) in rel.items():
            coords[nid] = (x + offset, y)
        running = offset + max_x + 2

    if coords:
        min_y = min(y for (_x, y) in coords.values())
        for nid, (x, y) in list(coords.items()):
            coords[nid] = (x, y - min_y)
    return coords


@router.get("/lineage")
def release_lineage(state: AppState = Depends(get_state)) -> dict:
    """Parent-child DAG of all releases + baselines with stable grid coordinates.

    Always returns *every* node (including soft-deleted ones, flagged via
    ``is_deleted``) so the frontend can hide deleted nodes while preserving their
    grid cells. Read-only — works in view mode.
    """
    def go():
        rm = state.require_releases()
        db = state.require_open()
        active = rm.get_active_release()
        active_id = active.id if active else None
        grid = _compute_grid(rm.releases)
        nodes = []
        for r in rm.releases:
            gx, gy = grid.get(r.id, (0, 0))
            row_count = db.count_release_ports(r.id) if r.id is not None else 0
            nodes.append({
                "id": r.id,
                "name": r.name,
                "is_baseline": r.is_baseline,
                "is_deleted": r.is_deleted,
                "is_active": r.id == active_id,
                "parent_release_name": r.parent_release_name,
                "description": r.description,
                "timestamp": r.timestamp,
                "row_count": row_count,
                "elf_hash": r.elf_hash,
                "parser_backend": db.get_parser_backend(r.elf_hash) if r.elf_hash else None,
                "has_source": db.has_release_source(r.id) if r.id is not None else False,
                "symbol_files": _symbol_file_tags(db, r),
                "grid_x": gx,
                "grid_y": gy,
            })
        return {"active_release_id": active_id, "nodes": nodes}
    return _guard(go)


@router.get("")
def list_releases(include_deleted: bool = False,
                  state: AppState = Depends(get_state)) -> dict:
    def go():
        rm = state.require_releases()
        db = state.require_open()
        active = rm.get_active_release()
        active_id = active.id if active else None
        out = [_release_view(rm, db, r, active_id)
               for r in rm.releases if include_deleted or not r.is_deleted]
        return {"releases": out, "active_release_id": active_id}
    return _guard(go)


@router.post("")
def create_release(body: CreateReleaseBody, state: AppState = Depends(get_state),
                   bus: EventBus = Depends(get_bus), jobs: JobManager = Depends(get_jobs)) -> dict:
    def go():
        state.require_edit()
        _refuse_while_ports_change(jobs)
        rm = state.require_releases()
        try:
            r = rm.create_release(
                body.name, description=body.description,
                copy_from_active=body.copy_from_active,
                baseline_previous=body.baseline_previous,
            )
        except ValueError as e:
            raise ProjectError(str(e)) from e
        for model in state.require_arch().models:
            model.data_cache = None
        bus.publish("db-changed", {"reason": "release-created", "release_id": r.id})
        return {"id": r.id, "name": r.name}
    return _guard(go, state.ports_lock)


# Jobs that write ports into the table. One that is still running after a switch
# would write the old release's ports into the new one.
_WRITES_PORTS = {"fuzzy_rematch", "run_calltree_tests", "import_source", "import_symbols", "parse_elf"}


def _refuse_while_ports_change(jobs: JobManager) -> None:
    if _WRITES_PORTS & set(jobs.running_kinds()):
        raise ProjectError("An import, re-match or test is still changing the ports. "
                           "Wait until it's finished.")


@router.post("/{release_id}/activate")
def activate_release(release_id: int, state: AppState = Depends(get_state),
                     bus: EventBus = Depends(get_bus), jobs: JobManager = Depends(get_jobs)) -> dict:
    """Open a release or baseline. The table holds the open release's ports, so
    every model's are kept for the release that is left, and the target's are put
    in the table (ProjectDatabase.switch_release)."""
    def go():
        state.require_edit()
        _refuse_while_ports_change(jobs)
        rm = state.require_releases()
        rm.activate_release(state.release_index_by_id(release_id))
        for model in state.require_arch().models:
            model.data_cache = None            # read again from the table
        bus.publish("db-changed", {"reason": "release-activated", "release_id": release_id})
        return {**state.status(), "kept_as": rm.kept_as}
    return _guard(go, state.ports_lock)


# ---------------------------------------------------------------------------
# Ports of releases saved by older versions (Logic_Release_Rows)
# ---------------------------------------------------------------------------
@router.get("/unassigned-ports")
def unassigned_ports(state: AppState = Depends(get_state)) -> dict:
    """Releases whose ports an older version stored without saying of which model."""
    from Application_Logic.Logic_Release_Rows import unassigned
    return _guard(lambda: {"releases": unassigned(state.require_open())})


class AssignPortsBody(BaseModel):
    model_id: Optional[int] = None       # None: they aren't needed
    replace: bool = False                # in place of ports the release has of the model


@router.post("/{release_id}/assign-ports")
def assign_ports(release_id: int, body: AssignPortsBody, state: AppState = Depends(get_state),
                 bus: EventBus = Depends(get_bus)) -> dict:
    from Application_Logic.Logic_Release_Rows import assign, unassigned

    def go():
        db = state.require_edit()
        if body.model_id is not None:
            state.model_index_by_id(body.model_id)
        try:
            assign(db, release_id, body.model_id, body.replace)
        except ValueError as e:
            raise ProjectError(str(e)) from e
        bus.publish("db-changed", {"reason": "release-ports-assigned", "release_id": release_id})
        return {"releases": unassigned(db)}
    return _guard(go, state.ports_lock)


@router.patch("/{release_id}")
def rename_release(release_id: int, body: RenameReleaseBody,
                   state: AppState = Depends(get_state),
                   bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        state.require_edit()
        rm = state.require_releases()
        idx = state.release_index_by_id(release_id)
        ok, msg = rm.rename_release(idx, body.name)
        if not ok:
            raise ProjectError(msg)
        bus.publish("db-changed", {"reason": "release-renamed", "release_id": release_id})
        return {"id": release_id, "name": body.name}
    return _guard(go)


@router.delete("/{release_id}")
def delete_release(release_id: int, comment: str = "",
                   state: AppState = Depends(get_state),
                   bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        state.require_edit()
        rm = state.require_releases()
        idx = state.release_index_by_id(release_id)
        ok, msg = rm.delete_release(idx, deletion_comment=comment)
        if not ok:
            raise ProjectError(msg)
        bus.publish("db-changed", {"reason": "release-deleted", "release_id": release_id})
        return {"id": release_id, "result": msg}
    return _guard(go, state.ports_lock)


@router.post("/{release_id}/restore")
def restore_release(release_id: int, state: AppState = Depends(get_state),
                    bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        state.require_edit()
        rm = state.require_releases()
        idx = state.release_index_by_id(release_id)
        ok, msg = rm.restore_release(idx)
        if not ok:
            raise ProjectError(msg)
        bus.publish("db-changed", {"reason": "release-restored", "release_id": release_id})
        return {"id": release_id, "result": msg}
    return _guard(go)


@router.post("/{release_id}/branch")
def branch_release(release_id: int, body: BranchReleaseBody,
                   state: AppState = Depends(get_state),
                   bus: EventBus = Depends(get_bus), jobs: JobManager = Depends(get_jobs)) -> dict:
    def go():
        state.require_edit()
        _refuse_while_ports_change(jobs)
        rm = state.require_releases()
        idx = state.release_index_by_id(release_id)
        try:
            r = rm.branch_release(idx, body.name, description=body.description)
        except ValueError as e:
            raise ProjectError(str(e)) from e
        for model in state.require_arch().models:
            model.data_cache = None            # the table shows the branch now
        bus.publish("db-changed", {"reason": "release-branched",
                                   "release_id": r.id, "parent_release_id": release_id})
        return {"id": r.id, "name": r.name,
                "parent_release_name": r.parent_release_name}
    return _guard(go, state.ports_lock)


@router.post("/{release_id}/result-column")
def add_result_column(release_id: int, state: AppState = Depends(get_state),
                      bus: EventBus = Depends(get_bus)) -> dict:
    """Add a release-result column for this release (at most one per release),
    plus a single 'Last Result' column if missing. Values are derived per-row
    from model status + the port's Review/State; only recorded verdicts persist."""
    import json
    from Application_Logic.Logic_Release_Results import result_column_name
    from backend.routers.architecture import RESULT_BINDINGS_KEY, _result_bindings

    def go():
        db = state.require_edit()
        rm = state.require_releases()
        idx = state.release_index_by_id(release_id)
        rel = rm.releases[idx]

        bindings = _result_bindings(db)
        if release_id in bindings.values():
            raise ProjectError(f"A result column for '{rel.name}' already exists.")

        layout = db.load_column_layout()
        names = [c[0] for c in layout]
        col_name = result_column_name(rel.name)
        if col_name in names:
            raise ProjectError(f"A column named '{col_name}' already exists.")

        new_layout = list(layout)
        new_layout.append((col_name, "ReleaseResultColumn", True, 120))
        if not any(c[1] == "Last Result" for c in layout):
            new_layout.append(("Last Result", "Last Result", True, 110))
        db.save_column_layout(new_layout)

        bindings[col_name] = release_id
        db.set_meta(RESULT_BINDINGS_KEY, json.dumps(bindings))
        db.commit()
        bus.publish("db-changed", {"reason": "result-column-added", "release_id": release_id})
        return {"name": col_name, "release_id": release_id}
    return _guard(go)


@router.post("/{release_id}/unfreeze")
def unfreeze_release(release_id: int, state: AppState = Depends(get_state),
                     bus: EventBus = Depends(get_bus)) -> dict:
    """Convert a baseline back into an editable release (inverse of Freeze)."""
    def go():
        state.require_edit()
        rm = state.require_releases()
        idx = state.release_index_by_id(release_id)
        try:
            r = rm.unfreeze_baseline(idx)
        except ValueError as e:
            raise ProjectError(str(e)) from e
        for model in state.require_arch().models:
            model.data_cache = None
        bus.publish("db-changed", {"reason": "release-unfrozen", "release_id": release_id})
        return {"id": r.id, "name": r.name, "is_baseline": r.is_baseline}
    return _guard(go, state.ports_lock)


@router.post("/{release_id}/source")
def import_release_source(release_id: int, body: ImportSourceBody,
                          state: AppState = Depends(get_state),
                          jobs: JobManager = Depends(get_jobs)) -> dict:
    """#2E: import C/H source from a local folder into the DB for this release.

    Runs as the ``import_source`` background job (gzip-compressing each file on a
    worker thread); returns the job snapshot so the client can track progress.
    The job publishes ``db-changed`` on completion → the ✓ Source badge updates.
    """
    def go():
        state.require_edit()
        if not body.source_dir:
            raise ProjectError("source_dir is required.")
        job = jobs.start("import_source",
                         {"release_id": release_id, "source_dir": body.source_dir})
        return job.public()
    return _guard(go)


# ---------------------------------------------------------------------------
# Compare/previous release — the release to diff/ground against (the "previous
# branch revision"). Shared by the Change Log and AI Generation so both default
# to, and remember, the same selection. Stored in ui_state.
# ---------------------------------------------------------------------------
COMPARE_UI_KEY = "compare_previous_release_id"


class CompareReleaseBody(BaseModel):
    previous_release_id: Optional[int] = None


def _default_previous_release_id(rm) -> Optional[int]:
    """The active release's lineage parent (the revision it was branched from);
    falls back to the most recent other selectable release."""
    active = rm.get_active_release()
    selectable = [r for r in rm.releases if not r.is_baseline and not r.is_deleted]
    if active is not None and active.parent_release_name:
        for r in selectable:
            if r.name == active.parent_release_name:
                return r.id
    others = [r for r in selectable if active is None or r.id != active.id]
    return others[0].id if others else None


@router.get("/compare")
def get_compare_release(state: AppState = Depends(get_state)) -> dict:
    def go():
        db = state.require_open()
        rm = state.require_releases()
        default_id = _default_previous_release_id(rm)
        raw = db.get_ui_state(COMPARE_UI_KEY)
        chosen = None
        if raw is not None:
            try:
                chosen = int(raw)
            except (TypeError, ValueError):
                chosen = None
        # Drop a stale stored id (release deleted) → fall back to the default.
        valid_ids = {r.id for r in rm.releases if not r.is_baseline and not r.is_deleted}
        if chosen not in valid_ids:
            chosen = default_id
        return {"previous_release_id": chosen, "default_previous_release_id": default_id}
    return _guard(go)


@router.put("/compare")
def set_compare_release(body: CompareReleaseBody,
                        state: AppState = Depends(get_state)) -> dict:
    def go():
        db = state.require_open()
        db.set_ui_state(COMPARE_UI_KEY,
                        None if body.previous_release_id is None
                        else str(body.previous_release_id))
        return {"previous_release_id": body.previous_release_id}
    return _guard(go)


# ---------------------------------------------------------------------------
# #6: .o enrichment layer — per-release object-folder config + import/summary.
# ---------------------------------------------------------------------------
class ImportObjectsBody(BaseModel):
    obj_dir: str
    include_glob: str = ""      # empty: .o and .obj
    exclude_globs: str = ""


@router.post("/{release_id}/objects")
def import_release_objects(release_id: int, body: ImportObjectsBody,
                           state: AppState = Depends(get_state),
                           jobs: JobManager = Depends(get_jobs)) -> dict:
    """Scan a build-output folder of .o files and store the enrichment dataset
    (compiler-verified call edges, inlined functions, file attribution) for
    this release. Runs as the ``import_objects`` background job."""
    def go():
        state.require_edit()
        if not body.obj_dir:
            raise ProjectError("obj_dir is required.")
        job = jobs.start("import_objects",
                         {"release_id": release_id, "obj_dir": body.obj_dir,
                          "include_glob": body.include_glob,
                          "exclude_globs": body.exclude_globs})
        return job.public()
    return _guard(go)


@router.get("/{release_id}/objects")
def release_objects_summary(release_id: int,
                            state: AppState = Depends(get_state)) -> dict:
    from Application_Logic.Logic_Object_Import import REPORT_KEY, object_links

    def go():
        db = state.require_open()
        old = db.has_release_objects(release_id) and object_links(db, release_id)[2]
        return {"release_id": release_id,
                "config": db.get_release_object_config(release_id),
                "summary": db.get_release_object_summary(release_id),
                "outdated": old,
                "report": ("! These objects were read by an older version of the app. Import them "
                           "again to see every link.\n\n" if old else "")
                + (db.get_meta(f"{REPORT_KEY}:{release_id}") or "")}
    return _guard(go)


@router.delete("/{release_id}/objects")
def drop_release_objects(release_id: int, state: AppState = Depends(get_state),
                         bus: EventBus = Depends(get_bus)) -> dict:
    from Application_Logic.Logic_Code_Map import verify_calls
    from Application_Logic.Logic_Code_Map_Tab import map_lock
    from Application_Logic.Logic_Object_Import import REPORT_KEY, VERSION_KEY

    def go():
        db = state.require_edit()
        with map_lock:
            db.delete_release_objects(release_id)
            db.set_meta(f"{REPORT_KEY}:{release_id}", "")
            db.set_meta(f"{VERSION_KEY}:{release_id}", "")
            code_map = db.get_release_code_map(release_id)
            if code_map and code_map.get("functions"):
                verify_calls(code_map, None)       # the links those objects confirmed go too
                db.save_release_code_map(json.dumps(code_map), release_id=release_id)
        db.commit()
        bus.publish("db-changed",
                    {"reason": "objects-dropped", "release_id": release_id})
        return {"release_id": release_id, "result": "objects dropped"}
    return _guard(go)


@router.delete("/{release_id}/source")
def drop_release_source(release_id: int, state: AppState = Depends(get_state),
                        bus: EventBus = Depends(get_bus)) -> dict:
    """#2E: drop ONLY the stored source blobs for a release (mind/code maps stay).

    Frees database file space at the cost of code-map source viewing and test
    injection for this release until source is re-imported.
    """
    def go():
        db = state.require_edit()
        db.delete_release_source(release_id)
        db.commit()
        state.invalidate_matchers()   # its #define macros leave the match pool
        bus.publish("db-changed",
                    {"reason": "source-dropped", "release_id": release_id})
        return {"release_id": release_id, "result": "source dropped"}
    return _guard(go)


# ---------------------------------------------------------------------------
# Symbol files — several per release, one per component (FBL, APP, …). The
# symbol search, matching, Code Map and call-tree tests use their union.
# ---------------------------------------------------------------------------
class AddSymbolFileBody(BaseModel):
    component: str
    file_path: str


class RenameSymbolFileBody(BaseModel):
    name: str


def _log_symbol_change(state: AppState, db, release_id: int, desc: str) -> None:
    from Application_Logic.Logic_File_Locking import FileLockManager
    from backend.handlers import _log_release_history
    _log_release_history(db, state, release_id, desc, FileLockManager.get_username())


def _symbol_files_payload(db, release_id: int) -> dict:
    """Per component: file, stats, and how many of its function names also
    appear in an EARLIER component (those merge into the earlier entry)."""
    import os
    files = db.get_release_symbol_files(release_id)
    out, earlier = [], set()
    for f in files:
        names = set(db.get_function_names(f["elf_hash"]))
        out.append({
            "component": f["component"],
            "elf_hash": f["elf_hash"],
            "elf_path": f["elf_path"],
            "file_name": os.path.basename(f["elf_path"] or ""),
            "added_at": f["added_at"],
            "functions": len(names),
            "variables": len(db.get_variable_names(f["elf_hash"])),
            "parser_backend": db.get_parser_backend(f["elf_hash"]),
            "file_exists": bool(f["elf_path"]) and os.path.exists(f["elf_path"]),
            "duplicates_of_earlier": len(names & earlier),
        })
        earlier |= names
    return {"release_id": release_id, "files": out,
            "is_frozen": db.is_release_frozen(release_id)}


@router.get("/{release_id}/symbol-files")
def list_symbol_files(release_id: int, state: AppState = Depends(get_state)) -> dict:
    def go():
        db = state.require_open()
        state.release_index_by_id(release_id)
        return _symbol_files_payload(db, release_id)
    return _guard(go)


@router.post("/{release_id}/symbol-files")
def add_symbol_file(release_id: int, body: AddSymbolFileBody,
                    state: AppState = Depends(get_state),
                    jobs: JobManager = Depends(get_jobs)) -> dict:
    """Attach a symbol file (ELF/.out/.abs/.axf or a .json cache) to this
    release as ``component`` — added, or replacing that component's file.
    Parsing runs as the ``import_symbols`` background job."""
    def go():
        db = state.require_edit()
        state.release_index_by_id(release_id)
        comp = body.component.strip()
        if not comp:
            raise ProjectError("Component name is required.")
        if not body.file_path:
            raise ProjectError("file_path is required.")
        if db.is_release_frozen(release_id):
            raise ProjectError("That release is a frozen baseline — its symbol "
                               "files cannot change.")
        job = jobs.start("import_symbols", {"release_id": release_id,
                                            "file_path": body.file_path,
                                            "component": comp})
        return job.public()
    return _guard(go)


@router.patch("/{release_id}/symbol-files/{component}")
def rename_symbol_file(release_id: int, component: str, body: RenameSymbolFileBody,
                       state: AppState = Depends(get_state),
                       bus: EventBus = Depends(get_bus)) -> dict:
    def go():
        from Application_Logic.Logic_Database import BaselineLockedError
        db = state.require_edit()
        state.release_index_by_id(release_id)
        new = body.name.strip()
        try:
            db.rename_release_symbol_file(release_id, component, new)
        except (ValueError, BaselineLockedError) as e:
            raise ProjectError(str(e)) from e
        if new != component:
            _log_symbol_change(state, db, release_id,
                               f"Symbol file component '{component}' renamed to '{new}'")
        db.commit()
        bus.publish("db-changed", {"reason": "symbol-files-changed",
                                   "release_id": release_id})
        return _symbol_files_payload(db, release_id)
    return _guard(go)


@router.delete("/{release_id}/symbol-files/{component}")
def remove_symbol_file(release_id: int, component: str,
                       state: AppState = Depends(get_state),
                       bus: EventBus = Depends(get_bus)) -> dict:
    """Detach a component's symbol file. Its symbol data is deleted once no
    other release (branch/baseline) still uses the same file."""
    def go():
        import os
        from Application_Logic.Logic_Database import BaselineLockedError
        db = state.require_edit()
        rm = state.require_releases()
        state.release_index_by_id(release_id)
        try:
            removed = db.remove_release_symbol_file(release_id, component)
        except BaselineLockedError as e:
            raise ProjectError(str(e)) from e
        if removed is None:
            raise ProjectError(f"No component '{component}' in this release.")
        db.drop_elf_if_unreferenced(removed["elf_hash"])
        _log_symbol_change(state, db, release_id,
                           f"Symbol file for component '{component}' removed: "
                           f"{os.path.basename(removed['elf_path'] or '')}")
        db.commit()
        rm.refresh_elf_mirror(release_id)
        state.invalidate_matchers()
        bus.publish("db-changed", {"reason": "symbol-files-changed",
                                   "release_id": release_id})
        return _symbol_files_payload(db, release_id)
    return _guard(go)
