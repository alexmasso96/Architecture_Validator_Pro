"""
Ports of releases saved by older versions
=========================================
Up to project format 5, a release had one list of ports: those of the model that
was open when the release was left or frozen. Which model that was isn't stored,
so the list is compared with the ports the models have now. It's given to a model
only when the match is clear. Everything else is listed for the user to decide
(``unassigned``), and the old lists stay in the project (``release_rows``).

``convert`` runs once, when a project is opened for editing.
"""
from __future__ import annotations

import json
import logging
from typing import Dict, List, Optional

from .Logic_Column_Layout import migrate_rows
from .Logic_Database import OLD_ROWS_RENAMES

logger = logging.getLogger(__name__)

META_DONE = "release_rows_converted"
META_OPEN = "release_rows_unassigned"        # [release id]: nobody knows whose ports
META_GIVEN = "release_rows_given"            # {release id: model id} chosen by convert, to be checked

SEARCH_TYPES = {"Port Search", "Function Search", "Variable Search"}
_MATCH = 0.5             # this share of the shorter of the two has to be in both,
_OF_LIST = 0.2           # and at least this share of the list,
_CLEARER = 2             # and this many times more than of any other model
_NEARLY_ALL = 0.8        # needed when a model has lost its ports: it could be that one's


def _text(cell) -> str:
    if isinstance(cell, dict):
        cell = cell.get("widget_text") or cell.get("text")
    return str(cell or "").strip()


def _name_columns(layout: list) -> List[str]:
    """The columns that say which port a row is about."""
    return [c[0] for c in layout if c[1] in SEARCH_TYPES][:1] or [
        c[0] for c in layout if c[0] != "TC. ID"]


def _names(rows: list, columns: List[str]) -> set:
    out = {tuple(_text(r.get(c)) for c in columns) for r in rows}
    return {n for n in out if any(n)}


def _old_rows(db, release_id: int) -> Optional[list]:
    """The release's old list, with today's column names. None if it can't be read."""
    try:
        rows = db.get_release_rows(release_id)
        for renames in json.loads(db.get_meta(OLD_ROWS_RENAMES) or "[]"):
            migrate_rows(rows, renames, ())
        return rows
    except Exception:  # noqa: BLE001 — damaged, or encrypted with another password
        logger.exception("The old list of ports of release %s can't be read", release_id)
        return None


def _saved(db, key: str, empty):
    try:
        return json.loads(db.get_meta(key) or "null") or empty
    except ValueError:
        return empty


def match_model(rows: list, models: Dict[int, set], columns: List[str]) -> Optional[int]:
    """The model the list of ports clearly belongs to."""
    wanted = _names(rows, columns)
    if not wanted:
        return None
    common = sorted(((len(wanted & have), mid) for mid, have in models.items() if have),
                    reverse=True)
    if not common:
        return None
    best, model = common[0]
    # The model may have lost or gained ports since. One that shows a baseline
    # just now has only the baseline's.
    if best < _MATCH * min(len(wanted), len(models[model])) or best < _OF_LIST * len(wanted):
        return None
    if len(common) > 1 and best < _CLEARER * common[1][0]:
        return None
    if best < _NEARLY_ALL * len(wanted) and not all(models.values()):
        return None
    return model


def convert(db) -> List[int]:
    """Give the lists of an older project to their models. Returns the releases
    whose list no model clearly fits."""
    if db.read_only or db.get_meta(META_DONE):
        return []
    layout = db.load_column_layout()
    current = {m["id"]: db.get_model_rows(m["id"]) for m in db.get_all_models()}
    active = db.get_active_release_id()
    left, given = [], {}
    for release in db.get_all_releases():
        rid = release["id"]
        rows = _old_rows(db, rid)
        if not rows:
            continue
        own = db.get_meta(f"baseline_layout_{rid}")
        columns = _name_columns((json.loads(own).get("layout") if own else None) or layout)
        models = {m: _names(r, columns) for m, r in current.items()}
        if rid == active and not release["is_baseline"]:
            # The open release's ports are in the table, and this is a copy of one
            # model's. If it's in no model, it may be the only one left.
            names = _names(rows, columns)
            if names and not any(len(names & have) >= _MATCH * len(names) for have in models.values()):
                left.append(rid)
            continue
        model = match_model(rows, models, columns)
        if model is None:
            left.append(rid)
            logger.warning("Release %s: %d ports from an older version fit no model clearly",
                           release["name"], len(rows))
        else:
            db.save_release_model_rows(rid, model, rows, _allow_frozen=True)
            given[rid] = model
    db.set_meta(META_OPEN, json.dumps(left))
    db.set_meta(META_GIVEN, json.dumps(given))
    db.set_meta(META_DONE, "1")
    db.commit()
    return left


def unassigned(db) -> List[dict]:
    """What the user should look at: a release, and a few of its ports. With a
    ``model_id``, ``convert`` has chosen that one. The older version may have mixed
    the models up before, so the choice can be changed."""
    ids = _saved(db, META_OPEN, [])
    given = _saved(db, META_GIVEN, {})
    if not ids and not given:
        return []
    columns = _name_columns(db.load_column_layout())
    out = []
    for release in db.get_all_releases():
        rid = release["id"]
        if (rid not in ids and str(rid) not in given) or release["is_deleted"]:
            continue
        rows = _old_rows(db, rid)
        if rows:
            out.append({"release_id": rid, "release": release["name"],
                        "is_baseline": bool(release["is_baseline"]), "ports": len(rows),
                        "model_id": given.get(str(rid)),
                        "examples": [" ".join(filter(None, n)) for n in
                                     sorted(_names(rows, columns))[:5]]})
    return out


def assign(db, release_id: int, model_id: Optional[int], replace: bool = False) -> None:
    """The user's answer. None: the list isn't needed (it stays in the project)."""
    ids = _saved(db, META_OPEN, [])
    given = _saved(db, META_GIVEN, {})
    chosen = given.get(str(release_id))
    if release_id not in ids and chosen is None:
        raise ValueError("The ports of this release have been assigned already.")
    if model_id != chosen:
        if db.get_active_release_id() == release_id and (model_id or chosen) is not None:
            raise ValueError("Open another release first. This one is open, so its ports are the "
                             "ones in the table.")
        rows = _old_rows(db, release_id)
        if rows is None:
            raise ValueError("This list can't be read.")
        if model_id is not None:
            if not replace and db.get_release_model_rows(release_id, model_id):
                raise ValueError("This release already has ports of that model.")
            db.save_release_model_rows(release_id, model_id, rows, _allow_frozen=True)
        # Taken back from the model it was given to, unless it was worked on since.
        if chosen is not None and db.get_release_model_rows(release_id, chosen) == rows:
            db.drop_release_model(release_id, chosen)
    given.pop(str(release_id), None)
    db.set_meta(META_OPEN, json.dumps([i for i in ids if i != release_id]))
    db.set_meta(META_GIVEN, json.dumps(given))
    db.commit()


def ports_of(db, release_id: int, model_id: int) -> Optional[list]:
    """A model's ports in a release or baseline, for comparing and showing. In a
    project that isn't converted, because it's only open to view, the old list
    counts when it fits the model. None when the release doesn't say."""
    rows = db.get_release_model_rows(release_id, model_id)
    if rows is None and not db.get_meta(META_DONE):
        old = _old_rows(db, release_id)
        columns = _name_columns(db.load_column_layout())
        models = {m["id"]: _names(db.get_model_rows(m["id"]), columns) for m in db.get_all_models()}
        if old and match_model(old, models, columns) == model_id:
            return old
    return rows
