"""
Every model's ports are kept per release. There used to be one list per release,
of whichever model was open, so switching releases emptied models or put one
model's ports into another.
"""
import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.abspath("src"))

from fastapi.testclient import TestClient

from Application_Logic.Logic_Database import ProjectDatabase
from backend.app import create_app
from Tests.test_helpers import make_project_db, save_old_release_rows

AUTH = {"Authorization": "Bearer t"}
LAYOUT = [("TC. ID", "Static Text", True), ("Port", "Port Search", True)]


def _rows(prefix, n):
    return [{"TC. ID": {"text": str(i)}, "Port": {"text": f"{prefix}{i}"}} for i in range(n)]


class Project:
    """A project with the models A and B, driven the way the app does it."""

    def __init__(self, path, client):
        self.path, self.c = path, client

    def call(self, method, url, code=200, **body):
        r = self.c.request(method, "/api" + url, json=body or None, headers=AUTH)
        assert r.status_code == code, r.text
        return r.json()

    def open(self, mode="exclusive", password=None):
        return self.call("POST", "/project/open", path=self.path, mode=mode,
                         **({"password": password} if password else {}))

    def id(self, kind, name):
        if kind == "models":
            return next(m["id"] for m in self.call("GET", "/models")["models"] if m["name"] == name)
        return next(n["id"] for n in self.call("GET", "/releases/lineage")["nodes"] if n["name"] == name)

    def model(self, name):
        self.call("POST", f"/models/{self.id('models', name)}/activate")

    def release(self, name, code=200):
        return self.call("POST", f"/releases/{self.id('releases', name)}/activate", code)

    def new(self, name, **kw):
        self.call("POST", "/releases", name=name, **kw)

    def branch(self, src, name):
        self.call("POST", f"/releases/{self.id('releases', src)}/branch", name=name)

    def freeze(self, src, name, code=200):
        return self.call("POST", "/baselines", code, name=name, release_id=self.id("releases", src))

    def unsure(self):
        return [x for x in self.call("GET", "/releases/unassigned-ports")["releases"] if not x["model_id"]]

    def ports(self):
        """{model: its port names} as the table shows them."""
        db = ProjectDatabase()
        db.open(self.path, create_schema=False, apply_journal=False)
        try:
            return {m["name"]: [r["Port"]["text"] for r in db.get_model_rows(m["id"])]
                    for m in db.get_all_models()}
        finally:
            db.close()

    def edit(self, model, rows):
        db = ProjectDatabase()
        db.open(self.path, create_schema=False, apply_journal=False)
        try:
            mid = next(m["id"] for m in db.get_all_models() if m["name"] == model)
            db.save_model_rows(mid, rows)
            db.commit()
        finally:
            db.close()


A5, B3 = [f"a{i}" for i in range(5)], [f"b{i}" for i in range(3)]
START = {"A": A5, "B": B3}


@pytest.fixture()
def p(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCH_PREFS_FILE", str(tmp_path / "prefs.json"))
    path = str(tmp_path / "p.arch")
    make_project_db(path, layout=LAYOUT,
                    models=[{"name": "A", "status": "In Work", "rows": _rows("a", 5)},
                            {"name": "B", "status": "In Work", "rows": _rows("b", 3)}],
                    releases=[{"name": "R5"}]).close()
    with TestClient(create_app(token="t")) as c:
        project = Project(path, c)
        project.open()
        yield project


def test_a_new_release_and_back(p):
    p.new("R6")
    assert p.ports() == START
    p.release("R5")
    assert p.ports() == START
    p.release("R6")
    assert p.ports() == START


def test_the_open_model_makes_no_difference(p):
    p.new("R6")
    p.model("B")
    p.release("R5")
    p.model("A")
    p.release("R6")
    p.model("B")
    assert p.ports() == START


def test_each_release_keeps_its_own_ports(p):
    p.new("R6")
    p.edit("A", _rows("a", 7))
    p.edit("B", _rows("x", 2))
    p.release("R5")
    assert p.ports() == START
    p.edit("B", [])
    p.model("B")
    p.release("R6")
    assert p.ports() == {"A": [f"a{i}" for i in range(7)], "B": ["x0", "x1"]}
    p.release("R5")
    assert p.ports() == {"A": A5, "B": []}                 # empty because it was emptied there


# -- branches, baselines, deleting -------------------------------------------
def test_a_branch_starts_with_its_parents_ports(p):
    p.new("R6")
    p.edit("A", _rows("n", 2))
    p.branch("R5", "R5.1")                                 # not the open release
    assert p.ports() == START
    p.edit("B", _rows("y", 1))
    p.release("R6")
    assert p.ports() == {"A": ["n0", "n1"], "B": B3}
    p.branch("R6", "R6.1")                                 # the open one
    assert p.ports() == {"A": ["n0", "n1"], "B": B3}
    p.release("R5")
    assert p.ports() == START
    p.release("R5.1")
    assert p.ports() == {"A": A5, "B": ["y0"]}


def test_a_baseline_holds_every_model(p):
    p.freeze("R5", "R5 frozen")
    p.edit("A", _rows("n", 1))
    p.edit("B", _rows("m", 1))
    p.new("R6")
    p.model("B")
    p.release("R5 frozen")
    assert p.ports() == START
    status = p.call("GET", "/project/status")
    assert status["active_release_is_baseline"] and status["active_model_in_release"]
    p.model("A")
    p.release("R6")
    assert p.ports() == {"A": ["n0"], "B": ["m0"]}
    # Of a release that isn't open: its ports, not the ones in the table.
    p.edit("A", _rows("z", 2))
    p.freeze("R5", "R5 later")
    p.release("R5 later")
    assert p.ports() == {"A": ["n0"], "B": ["m0"]}
    p.release("R6")
    assert p.ports()["A"] == ["z0", "z1"]


def test_comparing_with_a_baseline_per_model(p):
    p.freeze("R5", "Base")
    p.edit("B", _rows("b", 4))
    bid = p.id("releases", "Base")
    for name, added in (("A", 0), ("B", 1)):
        p.model(name)
        diff = p.call("GET", f"/baselines/{bid}/diff")
        assert (diff["summary"]["added"], diff["summary"]["removed"]) == (added, 0)
        assert p.call("GET", f"/baselines/{bid}")["row_count"] == len(START[name])


def test_unfreezing_and_freezing_the_previous_release(p):
    p.new("R6", baseline_previous=True)
    p.edit("A", [])
    p.release("R5")
    assert p.ports() == START
    p.call("POST", f"/releases/{p.id('releases', 'R5')}/unfreeze")
    p.edit("B", [])
    p.release("R6")
    assert p.ports() == {"A": [], "B": B3}
    p.release("R5")
    assert p.ports() == {"A": A5, "B": []}


def test_a_model_added_later(p):
    p.freeze("R5", "Before C")
    p.new("R6")
    p.call("POST", "/models", name="C", status="In Work")
    p.edit("C", _rows("c", 2))
    p.release("Before C")
    assert p.ports() == {**START, "C": []}                 # it isn't in the baseline
    p.model("C")
    assert p.call("GET", "/project/status")["active_model_in_release"] is False
    p.release("R6")
    assert p.ports()["C"] == ["c0", "c1"]
    p.release("R5")
    assert p.ports()["C"] == ["c0", "c1"]                  # R5 doesn't say: nothing disappears


def test_a_model_with_ports_in_another_release_isnt_deleted_for_good(p):
    p.new("R6")
    p.edit("B", [])
    r = p.call("DELETE", f"/models/{p.id('models', 'B')}", 409)
    assert "R5" in r["detail"]


def test_deleting_the_open_release(p):
    p.new("R6")
    p.edit("A", [])
    p.call("DELETE", f"/releases/{p.id('releases', 'R6')}")
    p.release("R5")
    assert p.ports() == START


def test_saving_and_opening_again(p):
    p.new("R6")
    p.edit("A", _rows("n", 1))
    p.call("POST", "/project/save")
    p.call("POST", "/project/close")
    p.open()
    assert p.ports() == {"A": ["n0"], "B": B3}
    p.release("R5")
    assert p.ports() == START


def test_a_switch_is_all_or_nothing(p, monkeypatch):
    p.new("R6")
    p.edit("A", _rows("n", 1))
    real = ProjectDatabase.is_release_frozen
    calls = []

    def failing(self, rid):
        calls.append(rid)
        if len(calls) > 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, rid)
    c = ProjectDatabase()
    c.open(p.path, create_schema=False, apply_journal=False)
    r5, r6 = (next(r["id"] for r in c.get_all_releases() if r["name"] == n) for n in ("R5", "R6"))
    c._conn.execute("DELETE FROM release_models WHERE release_id=? AND model_id=2", (r5,))
    c.commit()
    monkeypatch.setattr(ProjectDatabase, "is_release_frozen", failing)
    with pytest.raises(sqlite3.OperationalError):
        c.switch_release(r6, r5)
    monkeypatch.undo()
    assert c.get_active_release_id() == r6
    c.close()
    assert p.ports() == {"A": ["n0"], "B": B3}


# -- projects of older versions ------------------------------------------------
def make_old(path, lists):
    """Turn a project into one of version 5, with one list of ports per release."""
    db = ProjectDatabase()
    db.open(path)
    ids = {r["name"]: r["id"] for r in db.get_all_releases()}
    for name, rows in lists.items():
        save_old_release_rows(db, ids[name], rows)
    db._conn.execute("DROP TRIGGER guard_older_app")
    db._conn.execute("DROP VIEW idx_release_rows")
    db._conn.execute("CREATE INDEX idx_release_rows ON release_rows(release_id, row_index)")
    for table in ("release_model_rows", "release_models"):
        db._conn.execute(f"DROP TABLE {table}")
    db._conn.execute("UPDATE project_meta SET value='5' WHERE key='schema_version'")
    db._conn.execute("DELETE FROM project_meta WHERE key LIKE 'release_rows%'")
    db.commit()
    db.close()


@pytest.fixture()
def old(p):
    """R6 is open; R5 and a baseline have the list of whichever model was open."""
    p.freeze("R5", "Base")
    p.freeze("R5", "Unclear")
    p.new("R6")
    p.new("Empty")
    p.release("R6")
    p.call("POST", "/project/close")

    def build(**lists):
        make_old(p.path, {k.replace("_", " "): v for k, v in lists.items()})
        return p
    yield build


def test_old_lists_go_to_the_model_they_fit(old):
    p = old(R5=_rows("a", 4) + _rows("gone", 1), Base=_rows("b", 3), Unclear=_rows("q", 3), R6=_rows("a", 5))
    p.open()
    seen = p.call("GET", "/releases/unassigned-ports")["releases"]
    left = [x for x in seen if x["model_id"] is None]
    assert [(x["release"], x["ports"], x["is_baseline"], x["examples"]) for x in left] == [
        ("Unclear", 3, True, ["q0", "q1", "q2"])]
    # What was decided is shown as well.
    assert {x["release"]: x["model_id"] for x in seen if x["model_id"]} == {
        "R5": p.id("models", "A"), "Base": p.id("models", "B")}
    assert p.ports() == START                              # the open release isn't touched
    p.release("R5")
    assert p.ports() == {"A": ["a0", "a1", "a2", "a3", "gone0"], "B": B3}
    p.release("Base")
    assert p.ports() == {"A": [], "B": B3}                 # that's all it ever held
    p.release("R6")
    assert p.ports() == START
    p.release("Empty")                                     # an empty list says nothing
    assert p.ports() == START

    p.call("POST", f"/releases/{p.id('releases', 'Unclear')}/assign-ports", model_id=p.id("models", "A"))
    assert p.unsure() == []
    p.release("Unclear")
    assert p.ports() == {"A": ["q0", "q1", "q2"], "B": []}
    p.release("R6")
    assert p.ports() == START


def test_ports_that_got_into_the_wrong_model_are_still_there(old, p):
    """What the old bug did: A shows B's ports, and A's own are in R5's list."""
    p = old(R5=_rows("a", 5), R6=_rows("b", 3))
    p.edit("A", _rows("b", 3))
    p.edit("B", [])
    p.open()
    (left,) = p.call("GET", "/releases/unassigned-ports")["releases"]
    assert (left["release"], left["ports"]) == ("R5", 5)
    p.call("POST", f"/releases/{left['release_id']}/assign-ports", model_id=p.id("models", "A"))
    p.release("R5")
    assert p.ports()["A"] == A5


def test_a_list_that_fits_two_models_is_never_guessed(old, p):
    p = old(R5=_rows("a", 5))
    p.edit("B", _rows("a", 3))
    p.open()
    assert [x["release"] for x in p.call("GET", "/releases/unassigned-ports")["releases"]] == ["R5"]
    p.release("R5")
    assert p.ports() == {"A": A5, "B": ["a0", "a1", "a2"]}


def test_an_old_project_open_on_a_baseline(old, p):
    """A shows the baseline's ports; its own are in the list of the release that
    was left. B isn't in the baseline, so it still has its own."""
    p = old(R6=_rows("a", 5), Base=_rows("a", 2))
    db = ProjectDatabase()
    db.open(p.path, create_schema=False)
    db.set_active_release(next(r["id"] for r in db.get_all_releases() if r["name"] == "Base"))
    db.commit()
    db.close()
    p.edit("A", _rows("a", 2))
    p.open()
    p.release("R6")
    assert p.ports() == START
    p.release("Base")
    assert p.ports() == {"A": ["a0", "a1"], "B": []}


def test_opening_to_view_converts_nothing(old, p):
    p = old(Base=_rows("b", 3), R5=_rows("a", 5))
    p.open(mode="view")
    conn = sqlite3.connect(p.path)
    assert conn.execute("SELECT value FROM project_meta WHERE key='schema_version'").fetchone()[0] == "5"
    conn.close()
    base = p.id("releases", "Base")
    assert p.call("GET", f"/baselines/{base}?model_id=2")["row_count"] == 3
    assert "only the model that was open" in p.call("GET", f"/baselines/{base}/diff?model_id=1", 409)["detail"]


def test_an_older_app_is_kept_out(p):
    """What an app up to format 5 does whenever it opens a project."""
    conn = sqlite3.connect(p.path)
    with pytest.raises(sqlite3.IntegrityError, match="newer version of Architecture Validator Pro"):
        conn.execute("INSERT OR IGNORE INTO project_meta (key, value) VALUES ('project_uuid', 'x')")
    conn.close()


def test_a_project_of_a_newer_app_is_refused(p):
    p.call("POST", "/project/close")
    conn = sqlite3.connect(p.path)
    with conn:
        conn.execute("UPDATE project_meta SET value='99' WHERE key='schema_version'")
    conn.close()
    for mode in ("exclusive", "view"):
        assert "newer version" in p.call("POST", "/project/open", 409, path=p.path, mode=mode)["detail"]
    assert not os.path.exists(p.path + ".lock")


def test_an_encrypted_project(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCH_PREFS_FILE", str(tmp_path / "prefs.json"))
    path = str(tmp_path / "e.arch")
    with TestClient(create_app(token="t")) as c:
        p = Project(path, c)
        p.call("POST", "/project/new", path=path, password="a-good-password")
        names = [m["name"] for m in p.call("GET", "/models")["models"]]
        p.call("POST", "/releases", name="R5")
        p.call("POST", "/models", name="B", status="In Work")
        for name, rows in ((names[0], _rows("secret", 3)), ("B", _rows("b", 1))):
            for row in rows:
                p.call("POST", f"/models/{p.id('models', name)}/ports", updates=row)
        p.new("R6")
        p.release("R5")
        p.release("R6")
        counts = {m["name"]: m["row_count"] for m in p.call("GET", "/models")["models"]}
        assert counts == {names[0]: 3, "B": 1}
        assert p.call("POST", "/project/save")
    raw = sqlite3.connect(path)
    stored = [r[0] for r in raw.execute("SELECT row_data FROM release_model_rows")]
    raw.close()
    assert stored and not any("secret" in s for s in stored)


def test_no_switch_while_ports_are_being_written(p, monkeypatch):
    from backend.jobs import JobManager
    p.new("R6")
    monkeypatch.setattr(JobManager, "running_kinds", lambda self, exclude=(): ["fuzzy_rematch"])
    for call in (lambda: p.release("R5", 409), lambda: p.call("POST", "/releases", 409, name="R7")):
        assert "still changing the ports" in call()["detail"]


def test_the_open_releases_list_is_asked_about_when_its_in_no_model(old, p):
    p = old(R6=_rows("only", 4), R5=_rows("a", 5))
    p.open()
    (left,) = p.unsure()
    assert left["release"] == "R6"
    a = p.id("models", "A")
    url = f"/releases/{left['release_id']}/assign-ports"
    assert "Open another release first" in p.call("POST", url, 409, model_id=a)["detail"]
    p.release("R5")
    assert "already has ports" in p.call("POST", url, 409, model_id=a)["detail"]
    p.call("POST", url, model_id=a, replace=True)
    p.release("R6")
    assert p.ports()["A"] == ["only0", "only1", "only2", "only3"]


# -- what the review of this change found ------------------------------------
def _names(p, column):
    db = ProjectDatabase()
    db.open(p.path, create_schema=False, apply_journal=False)
    try:
        return {m["name"]: [(r.get(column) or {}).get("text") for r in db.get_model_rows(m["id"])]
                for m in db.get_all_models()}
    finally:
        db.close()


def _columns(p, *columns, **renames):
    p.call("PUT", "/columns", renames=renames, columns=[
        {"name": n, "type": t} for n, t in columns])


def test_a_renamed_column_keeps_its_cells_in_every_release(p):
    p.freeze("R5", "Base")
    p.new("R6")
    _columns(p, ("TC. ID", "Static Text"), ("Name", "Port Search"), Port="Name")
    for release in ("R6", "R5", "Base"):
        p.release(release)
        assert _names(p, "Name") == START, release
    # A baseline is still compared by its ports, not shown as all changed.
    d = p.call("GET", f"/baselines/{p.id('releases', 'Base')}/diff?model_id=1")
    assert not d.get("added") and not d.get("removed"), d


def test_a_deleted_column_stays_deleted_but_not_in_baselines(p):
    p.freeze("R5", "Base")
    p.new("R6")
    _columns(p, ("TC. ID", "Static Text"))
    p.release("R5")
    assert _names(p, "Port")["A"] == [None] * 5
    p.release("Base")
    assert _names(p, "Port") == START


def test_an_old_list_follows_a_renamed_column(old):
    p = old(Unclear=_rows("q", 3))
    p.open()
    _columns(p, ("TC. ID", "Static Text"), ("Name", "Port Search"), Port="Name")
    (left,) = p.unsure()
    assert left["examples"] == ["q0", "q1", "q2"]
    p.call("POST", f"/releases/{left['release_id']}/assign-ports", model_id=p.id("models", "A"))
    p.release("Unclear")
    assert _names(p, "Name")["A"] == ["q0", "q1", "q2"]


def test_a_slow_job_never_writes_into_another_release(p):
    from Application_Logic.Logic_Database import ReleaseChangedError
    p.edit("A", _rows("n", 2))
    p.new("R6")
    db = ProjectDatabase()
    db.open(p.path)
    r6, a = db.get_active_release_id(), p.id("models", "A")
    rows = db.get_model_rows(a)
    p.release("R5")
    p.edit("A", _rows("a", 5))
    with pytest.raises(ReleaseChangedError, match="Another release was opened"):
        db.save_model_rows(a, rows, for_release=r6)
    db.close()
    assert p.ports()["A"] == A5


def test_ports_without_a_release_are_kept(p):
    p.new("R6")
    p.call("DELETE", f"/releases/{p.id('releases', 'R6')}")
    p.edit("A", _rows("new", 2))
    r = p.release("R5")
    assert r["kept_as"] == "Kept ports" and p.ports() == START
    assert p.release("Kept ports")["kept_as"] is None
    assert p.ports() == {"A": ["new0", "new1"], "B": B3}


def test_a_deleted_release_doesnt_come_back(p):
    p.new("R6")
    p.edit("A", _rows("new", 2))
    p.call("DELETE", f"/releases/{p.id('releases', 'R6')}")
    assert p.release("R5")["kept_as"] is None
    assert p.ports() == START


def test_a_model_no_release_has_isnt_lost_to_a_baseline(p):
    p.freeze("R5", "Base")
    p.new("R6")
    p.call("POST", "/models", name="C", status="In Work")
    p.edit("C", _rows("c", 2))
    p.call("DELETE", f"/releases/{p.id('releases', 'R6')}")
    kept = p.release("Base")["kept_as"]
    assert p.ports()["C"] == []
    p.release(kept)
    assert p.ports()["C"] == ["c0", "c1"]


def test_nothing_is_added_while_a_baseline_is_open(p, tmp_path):
    p.freeze("R5", "Base")
    p.release("Base")
    file = tmp_path / "x.csv"
    file.write_text("a")
    for url, body in (("/models", {"name": "C", "copy_from_id": p.id("models", "A")}),
                      ("/import/commit", {"diff_id": "x"})):
        r = p.c.post("/api" + url, json=body, headers=AUTH)
        assert r.status_code == 409 and "read-only baseline" in r.text, (url, r.text)


@pytest.mark.parametrize("how", ["new", "unfreeze"])
def test_going_on_from_a_baseline_without_a_model(p, how):
    p.freeze("R5", "Base")
    p.call("POST", "/models", name="C", status="In Work")
    p.edit("C", _rows("c", 2))
    p.edit("A", _rows("later", 1))
    p.release("Base")
    assert p.ports() == {**START, "C": []}
    if how == "new":
        p.new("R7")
    else:
        p.call("POST", f"/releases/{p.id('releases', 'Base')}/unfreeze")
    here = "R7" if how == "new" else "Base"
    assert p.ports() == {**START, "C": ["c0", "c1"]}
    p.release("R5")
    assert p.ports() == {"A": ["later0"], "B": B3, "C": ["c0", "c1"]}
    p.release(here)
    assert p.ports() == {**START, "C": ["c0", "c1"]}


def test_the_release_left_for_a_baseline_isnt_deleted_under_it(p):
    p.new("R6")
    p.freeze("R5", "Base")
    p.release("Base")
    r = p.call("DELETE", f"/releases/{p.id('releases', 'R6')}", 409)
    assert "Open a release first" in r["detail"]
    p.release("R6")
    assert p.ports() == START


def test_a_wrong_assignment_can_be_changed(old, p):
    """The old bug had swapped A and B, so the lists fit the wrong ones."""
    p = old(R5=_rows("a", 5), R6=_rows("b", 3))
    p.edit("A", _rows("b", 3))
    p.edit("B", _rows("a", 5))
    p.open()
    (given,) = p.call("GET", "/releases/unassigned-ports")["releases"]
    assert (given["release"], given["model_id"]) == ("R5", p.id("models", "B"))
    url = f"/releases/{given['release_id']}/assign-ports"
    p.call("POST", url, model_id=p.id("models", "A"))
    assert p.call("GET", "/releases/unassigned-ports")["releases"] == []
    db = ProjectDatabase()
    db.open(p.path)
    assert db.get_release_model_rows(given["release_id"], p.id("models", "B")) is None
    db.close()
    p.release("R5")
    assert p.ports()["A"] == A5


def test_confirming_an_assignment_changes_nothing(old):
    p = old(R5=_rows("a", 4))
    p.open()
    (given,) = p.call("GET", "/releases/unassigned-ports")["releases"]
    p.call("POST", f"/releases/{given['release_id']}/assign-ports", model_id=given["model_id"])
    assert p.call("GET", "/releases/unassigned-ports")["releases"] == []
    p.release("R5")
    assert p.ports() == {"A": ["a0", "a1", "a2", "a3"], "B": B3}


def test_an_emptied_model_makes_the_match_unsure():
    from Application_Logic.Logic_Release_Rows import match_model
    rows = _rows("b", 10)
    a = {("b0",), ("b1",), ("x",), ("y",)}
    assert match_model(rows, {1: a, 2: set()}, ["Port"]) is None
    assert match_model(rows, {1: {(f"b{i}",) for i in range(9)}, 2: set()}, ["Port"]) == 1


def test_a_crash_during_a_rename_leaves_the_release_open(p, monkeypatch):
    p.new("R6")

    def killed(self, rid):
        raise KeyboardInterrupt
    monkeypatch.setattr(ProjectDatabase, "set_active_release", killed)
    from Application_Logic.Logic_Release_Manager import ReleaseManager
    db = ProjectDatabase()
    db.open(p.path)
    rm = ReleaseManager()
    rm.set_db(db)
    with pytest.raises(KeyboardInterrupt):
        rm.save_registry()
    assert db.get_active_release_id() == p.id("releases", "R6")
    db.close()


def test_a_switch_waits_for_an_edit(p, monkeypatch):
    """Adding a port reads all ports and writes them back."""
    import threading
    p.new("R6")
    real, inside, go_on = ProjectDatabase.save_model_rows, threading.Event(), threading.Event()

    def slow(self, *a, **k):
        inside.set()
        go_on.wait(5)
        return real(self, *a, **k)
    monkeypatch.setattr(ProjectDatabase, "save_model_rows", slow)
    add = threading.Thread(target=lambda: p.call(
        "POST", f"/models/{p.id('models', 'A')}/ports", updates={"Port": "added"}))
    add.start()
    assert inside.wait(5)
    r5 = p.id("releases", "R5")
    switch = threading.Thread(target=lambda: p.call("POST", f"/releases/{r5}/activate"))
    switch.start()
    switch.join(0.3)
    assert switch.is_alive()
    go_on.set()
    add.join(5)
    switch.join(5)
    monkeypatch.undo()
    assert p.ports() == START
    p.release("R6")
    assert p.ports()["A"] == A5 + ["added"]


def test_a_damaged_old_list_doesnt_stop_the_project(old):
    p = old(R5=_rows("a", 4), Base=_rows("b", 3))
    conn = sqlite3.connect(p.path)
    with conn:
        conn.execute("UPDATE release_rows SET row_data='{broken' WHERE release_id="
                     "(SELECT id FROM releases WHERE name='Base')")
    conn.close()
    p.open()
    assert [x["release"] for x in p.call("GET", "/releases/unassigned-ports")["releases"]] == ["R5"]


def test_a_failed_conversion_leaves_no_lock(old, monkeypatch):
    p = old(R5=_rows("a", 4))
    monkeypatch.setattr("Application_Logic.Logic_Release_Rows.match_model", lambda *a: 1 / 0)
    r = p.call("POST", "/project/open", 409, path=p.path, mode="exclusive")
    assert "can still be opened to view" in r["detail"].replace("It can", "can")
    assert not os.path.exists(p.path + ".lock")
    monkeypatch.undo()
    p.open()


def test_a_copied_model_has_the_ports_of_today(p):
    p.edit("A", _rows("now", 2))
    p.call("POST", "/models", name="C", copy_from_id=p.id("models", "A"))
    assert p.ports()["C"] == ["now0", "now1"]


def test_apps_up_to_3_1_1_cant_open_it(p):
    """They don't give a project an identity. What they do at every open is this."""
    conn = sqlite3.connect(p.path)
    with pytest.raises(sqlite3.OperationalError, match="already a table named"):
        conn.executescript("CREATE INDEX IF NOT EXISTS idx_release_rows ON release_rows(release_id, row_index);")
    conn.close()
    p.call("POST", "/project/close")
    p.open()                                               # but this app can, again and again
    assert p.ports() == START


@pytest.mark.parametrize("mode,version", [("view", "5"), ("exclusive", "6")])
def test_viewing_an_old_encrypted_project_keeps_its_format(old, mode, version, tmp_path):
    from Application_Logic import Logic_Crypto as crypto
    p = old(R5=_rows("a", 5))
    crypto.encrypt_file(p.path, p.path + ".enc", "a-good-password")
    os.replace(p.path + ".enc", p.path)
    p.open(mode=mode, password="a-good-password")
    conn = sqlite3.connect(p.path)
    assert conn.execute("SELECT value FROM project_meta WHERE key='schema_version'").fetchone()[0] == version
    conn.close()
