"""
Source-Level Test Code Injection — backend integration tests.

Exercises the full router surface against a real .arch via TestClient: test
project CRUD, helper-file import, injection hooks, fuzzy resolve/shift, export
(modified + reconstruct), and the build runner / settings. The active release is
seeded with production source so the injection paths have something to anchor to.
"""
import os
import re
import sys
import tempfile
import time

import pytest

sys.path.insert(0, os.path.abspath("src"))

from fastapi.testclient import TestClient

from Application_Logic import Logic_Hook_Import as hook_import
from backend.app import create_app
from Application_Logic.Logic_Database import ProjectDatabase
from Tests.test_helpers import make_project_db

TOKEN = "inject-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

MAIN_C = "\n".join([
    "int main(void)",
    "{",
    "    int x = 1;",
    "    int y = 2;",
    "    foo();",
    "    return 0;",
    "}",
    "",
])


@pytest.fixture()
def project_path():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "proj.arch")
        db = make_project_db(
            path,
            layout=[("TC. ID", "Static Text", True)],
            models=[{"name": "Arch_A", "status": "In Work", "rows": []}],
            releases=[{"name": "R1", "description": "first",
                       "rows": [{"TC. ID": {"text": "1"}}]}],
        )
        # Seed the active release with production source to inject into.
        rid = db.get_all_releases()[0]["id"] if hasattr(db, "get_all_releases") else None
        if rid is None:
            # Fall back: query the releases table directly.
            rid = db.execute("SELECT id FROM releases ORDER BY id LIMIT 1").fetchone()[0]
        db.save_release_source_files(rid, [("src/main.c", MAIN_C)])
        db.commit()
        db.close()
        yield path


@pytest.fixture()
def client(project_path):
    app = create_app(token=TOKEN)
    with TestClient(app) as c:
        c.post("/api/project/open", json={"path": project_path, "mode": "exclusive"},
               headers=AUTH)
        yield c


def _new_project(client, name="MyTests"):
    r = client.post("/api/injection/projects", json={"name": name}, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()["id"]


# -- test projects ------------------------------------------------------
def test_create_list_delete_project(client):
    pid = _new_project(client)
    listing = client.get("/api/injection/projects", headers=AUTH).json()
    assert any(p["id"] == pid and p["name"] == "MyTests"
               for p in listing["projects"])
    r = client.delete(f"/api/injection/projects/{pid}", headers=AUTH)
    assert r.status_code == 200
    listing = client.get("/api/injection/projects", headers=AUTH).json()
    assert all(p["id"] != pid for p in listing["projects"])


def test_create_empty_name_rejected(client):
    r = client.post("/api/injection/projects", json={"name": "  "}, headers=AUTH)
    assert r.status_code == 409


# -- helper-file import -------------------------------------------------
def test_import_and_read_helper_files(client):
    pid = _new_project(client)
    r = client.post(
        f"/api/injection/projects/{pid}/import",
        json={"files": [
            {"rel_path": "helpers/stub.c", "content": "int stub(void){return 0;}"},
            {"rel_path": "helpers/stub.h", "content": "int stub(void);"},
            {"rel_path": "README.md", "content": "ignored"},  # non-source skipped
        ]},
        headers=AUTH)
    assert r.status_code == 200, r.text
    assert r.json()["imported"] == 2
    files = client.get(f"/api/injection/projects/{pid}/files", headers=AUTH).json()
    names = {f["rel_path"] for f in files["files"]}
    assert names == {"helpers/stub.c", "helpers/stub.h"}
    content = client.get(
        f"/api/injection/projects/{pid}/files/content",
        params={"rel_path": "helpers/stub.h"}, headers=AUTH).json()
    assert content["content"] == "int stub(void);"


# -- production source tree --------------------------------------------
def test_source_files_and_content(client):
    files = client.get("/api/injection/source/files", headers=AUTH).json()
    assert any(f["rel_path"] == "src/main.c" for f in files["files"])
    content = client.get("/api/injection/source/content",
                         params={"rel_path": "src/main.c"}, headers=AUTH).json()
    assert "int main(void)" in content["content"]


# -- injection hooks + resolution --------------------------------------
def _add_hook(client, pid, **kw):
    body = {"src_file_path": "src/main.c", "function_name": "main",
            "line_above_code": "int x = 1;", "line_below_code": "int y = 2;",
            "injected_code": "CHECK(x);"}
    body.update(kw)
    r = client.post(f"/api/injection/projects/{pid}/injections", json=body, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()["injection_id"]


def test_add_update_list_injection(client):
    pid = _new_project(client)
    iid = _add_hook(client, pid)
    rows = client.get(f"/api/injection/projects/{pid}/injections", headers=AUTH).json()
    hook = next(h for h in rows["injections"] if h["id"] == iid)
    assert hook["confidence"] == 4           # both anchors found, in order
    assert hook["resolved_index"] == 3

    # Update the snippet via the same endpoint (injection_id present).
    r = client.post(f"/api/injection/projects/{pid}/injections",
                    json={"injection_id": iid, "src_file_path": "src/main.c",
                          "function_name": "main", "line_above_code": "int x = 1;",
                          "line_below_code": "int y = 2;",
                          "injected_code": "LOG();"}, headers=AUTH)
    assert r.status_code == 200
    rows = client.get(f"/api/injection/projects/{pid}/injections", headers=AUTH).json()
    assert next(h for h in rows["injections"] if h["id"] == iid)["injected_code"] == "LOG();"


def test_resolve_conflict(client):
    r = client.post("/api/injection/resolve",
                    json={"src_file_path": "src/main.c",
                          "line_above_code": "GONE;", "line_below_code": "MISSING;"},
                    headers=AUTH)
    assert r.status_code == 200
    assert r.json()["index"] is None and r.json()["confidence"] == 0


def test_shift_within_and_out_of_function(client):
    pid = _new_project(client)
    iid = _add_hook(client, pid)  # index 3 (between x and y)
    # First shift up stays inside the function body (index 2).
    r = client.post(f"/api/injection/injections/{iid}/shift",
                    json={"direction": "up"}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] and r.json()["index"] == 2
    # Keep shifting up; the block must eventually be refused at the opening brace
    # rather than escaping the function. Bound the loop so a logic bug can't hang.
    refused = False
    for _ in range(6):
        r = client.post(f"/api/injection/injections/{iid}/shift",
                        json={"direction": "up"}, headers=AUTH)
        if r.status_code == 409:
            refused = True
            break
        assert r.json()["index"] >= 1   # never lands on/above the signature line
    assert refused, "shift never hit the function boundary"


def test_delete_injection(client):
    pid = _new_project(client)
    iid = _add_hook(client, pid)
    r = client.delete(f"/api/injection/injections/{iid}", headers=AUTH)
    assert r.status_code == 200
    rows = client.get(f"/api/injection/projects/{pid}/injections", headers=AUTH).json()
    assert all(h["id"] != iid for h in rows["injections"])


# -- export -------------------------------------------------------------
def test_export_modified_only(client):
    pid = _new_project(client)
    _add_hook(client, pid, injected_code="ASSERT(x>0);")
    client.post(f"/api/injection/projects/{pid}/import",
                json={"files": [{"rel_path": "helpers/t.c", "content": "void t(){}"}]},
                headers=AUTH)
    with tempfile.TemporaryDirectory() as out:
        r = client.post(f"/api/injection/projects/{pid}/export",
                        json={"mode": "modified", "out_dir": out, "overwrite": True,
                              "continue_anyway": True},
                        headers=AUTH)
        assert r.status_code == 200, r.text
        injected = open(os.path.join(out, "src", "main.c")).read()
        assert "ASSERT(x>0);" in injected
        assert os.path.exists(os.path.join(out, "helpers", "t.c"))


def test_export_reconstruct(client):
    pid = _new_project(client)
    _add_hook(client, pid, injected_code="ASSERT(1);")
    with tempfile.TemporaryDirectory() as out:
        r = client.post(f"/api/injection/projects/{pid}/export",
                        json={"mode": "reconstruct", "out_dir": out, "overwrite": True,
                              "continue_anyway": True},
                        headers=AUTH)
        assert r.status_code == 200, r.text
        assert os.path.exists(os.path.join(out, "src", "main.c"))


# -- build settings + runner -------------------------------------------
def test_settings_roundtrip(client):
    r = client.post("/api/injection/settings",
                    json={"terminal": "bash", "build_command": "echo hi",
                          "build_cwd": "/tmp"}, headers=AUTH)
    assert r.status_code == 200
    s = client.get("/api/injection/settings", headers=AUTH).json()
    assert s["terminal"] == "bash" and s["build_command"] == "echo hi"


def test_settings_unknown_terminal_rejected(client):
    r = client.post("/api/injection/settings", json={"terminal": "fish"}, headers=AUTH)
    assert r.status_code == 409


def test_build_argv_per_terminal():
    from backend.routers.injection import _build_argv
    assert _build_argv("cmd", "make", "C:\\proj", "") == ["cmd.exe", "/c", "make"]
    assert _build_argv("powershell", "make", "", "") == \
        ["powershell.exe", "-NoProfile", "-Command", "make"]
    assert _build_argv("bash", "make", "/proj", "") == ["bash", "-lc", "make"]
    wsl = _build_argv("wsl", "make all", "/home/u/proj", "Ubuntu")
    assert wsl[:4] == ["wsl.exe", "-d", "Ubuntu", "--"]
    assert wsl[-3:] == ["sh", "-c", "cd /home/u/proj && make all"]


@pytest.mark.skipif(sys.platform == "win32", reason="bash terminal")
def test_build_runner_streams_output():
    """The build runner fans subprocess output over the ``build`` event and ends
    with a ``done`` payload carrying the return code."""
    from backend.routers import injection as inj

    captured = []

    class FakeBus:
        def publish(self, event_type, data):
            captured.append((event_type, data))

    argv = inj._build_argv("bash", "echo BUILD_OK", "", "")
    inj._stream_build("b1", argv, "", "bash", FakeBus())

    assert captured[0][1]["event"] == "start"
    logs = [d["line"] for t, d in captured if d.get("event") == "log"]
    assert any("BUILD_OK" in line for line in logs)
    assert captured[-1][1]["event"] == "done"
    assert captured[-1][1]["returncode"] == 0


def test_build_endpoint_starts(client, tmp_path):
    pid = _new_project(client)
    client.post("/api/injection/settings",
                json={"terminal": "bash"}, headers=AUTH)
    r = client.post(f"/api/injection/projects/{pid}/build",
                    json={"command": "echo hi", "cwd": str(tmp_path)}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert "build_id" in r.json()


def test_make_script_path_means_its_folder(client, tmp_path):
    script = tmp_path / "make.cmd"
    script.write_text("echo hi")
    client.post("/api/injection/settings", json={"build_cwd": str(script)}, headers=AUTH)
    s = client.get("/api/injection/settings", headers=AUTH).json()
    assert s["build_cwd"] == str(tmp_path)


def test_old_make_script_setting_still_gives_the_folder():
    from Application_Logic import Logic_Test_Builds as tb

    class Meta:
        def get_meta(self, key, default=None):
            return {"inject_make_script": "/proj/make/make.cmd"}.get(key, default)

    assert tb.stored_build_folder(Meta()) == "/proj/make"


def test_build_without_a_folder_is_refused(client):
    pid = _new_project(client)
    r = client.post(f"/api/injection/projects/{pid}/build",
                    json={"command": "make 0", "cwd": ""}, headers=AUTH)
    assert r.status_code == 409 and "No build folder" in r.json()["detail"]


def test_build_in_a_missing_folder_is_refused(client, tmp_path):
    pid = _new_project(client)
    r = client.post(f"/api/injection/projects/{pid}/build",
                    json={"command": "make 0", "cwd": str(tmp_path / "gone")},
                    headers=AUTH)
    assert r.status_code == 409 and "can't be found" in r.json()["detail"]


def test_terminal_opens_in_the_build_folder(client, tmp_path, monkeypatch):
    from backend.routers import injection as inj
    opened = []
    monkeypatch.setattr(inj.subprocess, "Popen",
                        lambda argv, **kw: opened.append((argv, kw["cwd"])))
    r = client.post("/api/injection/terminal", json={"cwd": str(tmp_path)}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert opened[0][1] == str(tmp_path)


def test_terminal_needs_a_build_folder(client):
    r = client.post("/api/injection/terminal", json={"cwd": ""}, headers=AUTH)
    assert r.status_code == 409


def test_terminal_window_per_terminal_on_windows(monkeypatch):
    from Application_Logic import Logic_Test_Builds as tb
    monkeypatch.setattr(tb.sys, "platform", "win32")
    assert tb.terminal_window_argv("cmd", "X:\\make", "") == ["cmd.exe"]
    assert tb.terminal_window_argv("powershell", "X:\\make", "") == \
        ["powershell.exe", "-NoExit"]
    assert tb.terminal_window_argv("wsl", "/home/u", "Ubuntu") == \
        ["wsl.exe", "-d", "Ubuntu", "--cd", "/home/u"]


def test_build_no_command_rejected(client):
    pid = _new_project(client)
    r = client.post(f"/api/injection/projects/{pid}/build",
                    json={"command": "  "}, headers=AUTH)
    assert r.status_code == 409


# -- hook placement ------------------------------------------------------
from Application_Logic import Logic_Code_Injection as anchors

TWO_FUNCS = [
    "void a(void)",
    "{",
    "    step_a();",
    "}",
    "",
    "void b(void)",
    "{",
    "    step_b();",
    "    if (x)",
    "    {",
    "        step_c();",
    "    }",
    "",
    "    done();",
    "}",
]


def _resolved(lines, index):
    return anchors.resolve_injection(lines, *anchors.anchor_context(lines, index))


def test_every_cursor_position_resolves_to_itself():
    for index in range(len(TWO_FUNCS) + 1):
        r = _resolved(TWO_FUNCS, index)
        assert r["index"] == index, index
        assert r["confidence"] == 4, index


def test_one_line_anchors_stay_on_their_own_pair():
    # A hook saved before the anchors held several lines, with a common line above.
    r = anchors.resolve_injection(TWO_FUNCS, "{", "    step_b();")
    assert r == {"index": 7, "confidence": 4, "anchor": "both"}
    # A lone "}" could be any of them, so it's reported as a guess.
    assert anchors.resolve_injection(TWO_FUNCS, "    }", "")["confidence"] == 3


def test_identical_places_are_not_called_exact():
    lines = ["void a(void)", "{", "    go();", "}", "void b(void)", "{", "    go();", "}"]
    r = anchors.resolve_injection(lines, "{", "    go();")
    assert r["index"] == 2 and r["confidence"] == 3
    # The function line in the context tells them apart.
    r = anchors.resolve_injection(lines, "void b(void)\n{", "    go();")
    assert r["index"] == 6 and r["confidence"] == 4


def test_hook_survives_lines_added_above_it():
    above, below = anchors.anchor_context(TWO_FUNCS, 8)
    moved = ["#include <x.h>", "", "{", "    other();", "}", ""] + TWO_FUNCS
    assert anchors.resolve_injection(moved, above, below)["index"] == 14


def test_form_feed_doesnt_shift_lines():
    assert anchors.source_lines("a\f\r\nb\nc") == ["a\f", "b", "c"]


def test_at_index_sets_anchors_from_the_source(client):
    pid = _new_project(client)
    r = client.post(f"/api/injection/projects/{pid}/injections",
                    json={"src_file_path": "src/main.c", "at_index": 2,
                          "injected_code": "CHECK();"}, headers=AUTH)
    assert r.status_code == 200, r.text
    hook = client.get(f"/api/injection/projects/{pid}/injections", headers=AUTH)\
        .json()["injections"][0]
    assert hook["resolved_index"] == 2 and hook["confidence"] == 4


# -- helper destination --------------------------------------------------
def test_import_puts_files_in_the_chosen_folder(client):
    pid = _new_project(client)
    body = {"files": [{"rel_path": "harness.c", "content": "void h(void){}"}],
            "dest": "src/tests/"}
    client.post(f"/api/injection/projects/{pid}/import", json=body, headers=AUTH)
    files = client.get(f"/api/injection/projects/{pid}/files", headers=AUTH).json()
    assert [f["rel_path"] for f in files["files"]] == ["src/tests/harness.c"]


def test_import_preview_flags_a_production_file_and_stores_nothing(client):
    pid = _new_project(client)
    body = {"files": [{"rel_path": "main.c", "content": "x"},
                      {"rel_path": "new.c", "content": "y"}],
            "dest": "src", "preview": True}
    r = client.post(f"/api/injection/projects/{pid}/import", json=body, headers=AUTH)
    assert r.json()["files"] == [
        {"rel_path": "src/main.c", "replaces_source": True},
        {"rel_path": "src/new.c", "replaces_source": False},
    ]
    assert client.get(f"/api/injection/projects/{pid}/files", headers=AUTH)\
        .json()["files"] == []


def test_import_refuses_a_destination_outside_the_source(client):
    pid = _new_project(client)
    body = {"files": [{"rel_path": "a.c", "content": "x"}], "dest": "../up"}
    r = client.post(f"/api/injection/projects/{pid}/import", json=body, headers=AUTH)
    assert r.status_code == 409


def test_helper_replacing_a_hooked_file_is_reported(client, tmp_path):
    pid = _new_project(client)
    iid = _add_hook(client, pid)
    client.post(f"/api/injection/projects/{pid}/import",
                json={"files": [{"rel_path": "src/main.c", "content": "stub"}]},
                headers=AUTH)
    r = client.post(f"/api/injection/projects/{pid}/export",
                    json={"mode": "modified", "out_dir": str(tmp_path / "o"),
                          "continue_anyway": True}, headers=AUTH)
    assert {"src_file_path": "src/main.c", "injection_id": iid} in r.json()["conflicts"]


# -- function search -----------------------------------------------------
def test_source_functions_lists_name_file_and_line(client):
    r = client.get("/api/injection/source/functions", headers=AUTH)
    assert {"name": "main", "rel_path": "src/main.c", "line": 1} in r.json()["functions"]


# -- build settings ------------------------------------------------------
def test_cmd_gets_quoted_commands_verbatim_on_windows(monkeypatch):
    from Application_Logic import Logic_Test_Builds as tb
    argv = tb.build_argv("cmd", '"C:\\my proj\\make.bat" 0', "", "")
    assert tb.popen_args(argv) is argv
    monkeypatch.setattr(tb.sys, "platform", "win32")
    assert tb.popen_args(argv) == 'cmd.exe /s /c ""C:\\my proj\\make.bat" 0"'
    assert tb.popen_args(tb.build_argv("bash", "make", "", "")) == ["bash", "-lc", "make"]
    assert tb.default_terminal() == "cmd"


def test_build_runs_command_in_the_working_folder(client, tmp_path):
    (tmp_path / "make").write_text("echo ran-$1-in-$(pwd)\n")
    (tmp_path / "make").chmod(0o755)
    from Application_Logic import Logic_Test_Builds as tb
    lines = []
    code = tb.run_command(tb.build_argv("bash", "./make 0", str(tmp_path), ""),
                          str(tmp_path), "bash", lines.append, __import__("threading").Event())
    assert code == 0 and lines[0].startswith("ran-0-in-")


def test_new_test_build_follows_the_project_settings(client):
    pid = _new_project(client)
    client.post("/api/injection/settings",
                json={"build_command": "make 0", "build_cwd": "/proj/make",
                      "terminal": "cmd", "source_path": "/proj/src",
                      "clean_command": "make clean", "output_path": "/proj/out"},
                headers=AUTH)
    r = client.post("/api/test-builds", json={"name": "Wd", "test_project_id": pid},
                    headers=AUTH)
    assert r.status_code == 200, r.text
    made = r.json()
    # Nothing is copied: an empty setting means the project's.
    assert (made["build_command"], made["terminal"], made["output_dir"]) == ("", "", "")

    def effective():
        listed = client.get("/api/test-builds", headers=AUTH).json()
        return next(b for b in listed["builds"] if b["id"] == made["id"])["effective"]

    assert effective() == {"build_command": "make 0", "build_cwd": "/proj/make",
                           "clean_command": "make clean", "terminal": "cmd",
                           "wsl_distro": "", "source_dir": "/proj/src",
                           "output_dir": "/proj/out"}
    # A later change in Preferences reaches the build, but not what it sets itself.
    client.patch(f"/api/test-builds/{made['id']}", json={"build_command": "make wd"},
                 headers=AUTH)
    client.post("/api/injection/settings", json={"output_path": "/proj/out2"}, headers=AUTH)
    after = effective()
    assert (after["build_command"], after["output_dir"]) == ("make wd", "/proj/out2")
    # Emptying the build's own value goes back to the project's.
    client.patch(f"/api/test-builds/{made['id']}", json={"build_command": ""}, headers=AUTH)
    assert effective()["build_command"] == "make 0"


def test_tracked_lists_are_counted_per_scope(client):
    pid = _new_project(client)
    made = client.post("/api/test-builds", json={"name": "Wd", "test_project_id": pid},
                       headers=AUTH).json()
    entry = {"path": "app.hex", "role": "Flash"}
    client.put("/api/test-builds/artifacts/list", headers=AUTH,
               json={"test_build_id": None, "artifacts": [entry]})
    client.put("/api/test-builds/artifacts/list", headers=AUTH,
               json={"test_build_id": made["id"], "artifacts": [entry, entry]})
    counts = client.get("/api/test-builds/artifacts/list", headers=AUTH).json()["counts"]
    assert counts == {"project": 1, str(made["id"]): 2}


# ----------------------------------------------------------------------
# The project folder and changed files
# ----------------------------------------------------------------------
def _project_folder(client, tmp_path):
    """A project folder on disk with a makefile, an ARXML, a binary and .git."""
    root = tmp_path / "ecu"
    (root / "src").mkdir(parents=True)
    (root / "cfg").mkdir()
    (root / ".git").mkdir()
    (root / "src" / "main.c").write_text(MAIN_C)
    (root / "Makefile").write_bytes(b"CFLAGS = -O2\r\nall:\r\n\tcc $(CFLAGS) src/main.c\r\n")
    (root / "cfg" / "Os.arxml").write_text("<AUTOSAR><OS/></AUTOSAR>\n")
    (root / "cfg" / "legacy.txt").write_bytes("Gr\xfc\xdfe".encode("latin-1"))
    (root / "app.bin").write_bytes(b"\x00\x01\x02")
    assert client.post("/api/injection/settings", json={"source_path": str(root)},
                       headers=AUTH).status_code == 200
    return root


def _get(client, url, **params):
    r = client.get(f"/api/injection/{url}", params=params, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def test_project_tree_lists_the_whole_folder_one_level_at_a_time(client, tmp_path):
    pid = _new_project(client)
    assert _get(client, f"projects/{pid}/tree") == {
        "folder": "", "available": False, "dir": "", "entries": []}

    root = _project_folder(client, tmp_path)
    top = _get(client, f"projects/{pid}/tree")
    assert top["available"] and top["folder"] == str(root)
    # Folders first, .git left out, every kind of file listed.
    assert [(e["name"], e["is_dir"]) for e in top["entries"]] == [
        ("cfg", True), ("src", True), ("app.bin", False), ("Makefile", False)]
    cfg = _get(client, f"projects/{pid}/tree", dir="cfg")
    assert [e["rel_path"] for e in cfg["entries"]] == ["cfg/legacy.txt", "cfg/Os.arxml"]
    r = client.get(f"/api/injection/projects/{pid}/tree", params={"dir": "../.."}, headers=AUTH)
    assert r.status_code == 409


def test_any_text_file_can_be_opened_and_binary_or_other_encodings_only_read(client, tmp_path):
    pid = _new_project(client)
    _project_folder(client, tmp_path)
    mk = _get(client, f"projects/{pid}/disk/content", rel_path="Makefile")
    assert mk["editable"] and mk["content"].startswith("CFLAGS = -O2\r\n")   # line ends kept
    assert _get(client, f"projects/{pid}/disk/content", rel_path="cfg/Os.arxml")["editable"]
    binary = _get(client, f"projects/{pid}/disk/content", rel_path="app.bin")
    assert not binary["editable"] and "binary" in binary["reason"]
    legacy = _get(client, f"projects/{pid}/disk/content", rel_path="cfg/legacy.txt")
    assert not legacy["editable"] and "UTF-8" in legacy["reason"]
    r = client.get(f"/api/injection/projects/{pid}/disk/content",
                   params={"rel_path": "../outside.txt"}, headers=AUTH)
    assert r.status_code == 409


def test_changing_a_project_file_keeps_a_copy_in_the_test_project(client, tmp_path):
    pid = _new_project(client)
    root = _project_folder(client, tmp_path)
    new_make = "CFLAGS = -O0 -g\r\nall:\r\n\tcc $(CFLAGS) src/main.c\r\n"
    r = client.put(f"/api/injection/projects/{pid}/files/content", headers=AUTH,
                   json={"rel_path": "Makefile", "content": new_make})
    assert r.status_code == 200 and r.json()["created"] is True
    # The file on disk is untouched: only a test build writes the copy over it.
    assert b"-O2" in (root / "Makefile").read_bytes()

    assert _get(client, f"projects/{pid}/files/content", rel_path="Makefile")["content"] == new_make
    original = _get(client, f"projects/{pid}/files/original", rel_path="Makefile")
    assert original["source"] == "disk" and "-O2" in original["content"]

    client.put(f"/api/injection/projects/{pid}/files/content", headers=AUTH,
               json={"rel_path": "tests/stub.c", "content": "int stub;\n"})
    files = {f["rel_path"]: f for f in _get(client, f"projects/{pid}/changes")["files"]}
    assert files["Makefile"]["status"] == "modified" and not files["Makefile"]["original_changed"]
    assert files["tests/stub.c"]["status"] == "added"

    # Someone changes the original: the copy says so, and saving again keeps
    # the original it was made from.
    (root / "Makefile").write_bytes(b"CFLAGS = -O3\r\n")
    client.put(f"/api/injection/projects/{pid}/files/content", headers=AUTH,
               json={"rel_path": "Makefile", "content": new_make + "# more\r\n"})
    files = {f["rel_path"]: f for f in _get(client, f"projects/{pid}/changes")["files"]}
    assert files["Makefile"]["original_changed"] is True

    # A file that isn't UTF-8 text can't become a changed file.
    r = client.put(f"/api/injection/projects/{pid}/files/content", headers=AUTH,
                   json={"rel_path": "cfg/legacy.txt", "content": "x"})
    assert r.status_code == 409
    # Reverting is removing the copy.
    client.delete(f"/api/injection/projects/{pid}/files", params={"rel_path": "Makefile"},
                  headers=AUTH)
    assert "Makefile" not in {f["rel_path"]
                              for f in _get(client, f"projects/{pid}/changes")["files"]}


def test_changes_list_hooked_files_and_hooks_a_changed_file_overrides(client, tmp_path):
    pid = _new_project(client)
    _project_folder(client, tmp_path)
    client.post(f"/api/injection/projects/{pid}/injections", headers=AUTH,
                json={"src_file_path": "src/main.c", "function_name": "main",
                      "line_above_code": "int x = 1;", "line_below_code": "int y = 2;",
                      "injected_code": "x++;"})
    files = _get(client, f"projects/{pid}/changes")["files"]
    assert files == [{"rel_path": "src/main.c", "size": 0, "status": "hooks", "hooks": 1,
                      "original_changed": False, "hooks_lost": 0}]

    client.put(f"/api/injection/projects/{pid}/files/content", headers=AUTH,
               json={"rel_path": "src/main.c", "content": "int main(void) { return 1; }\n"})
    files = _get(client, f"projects/{pid}/changes")["files"]
    assert [(f["status"], f["hooks_lost"]) for f in files] == [("modified", 1)]


def test_a_changed_makefile_is_exported_with_the_hooked_files(client, tmp_path):
    pid = _new_project(client)
    _project_folder(client, tmp_path)
    client.put(f"/api/injection/projects/{pid}/files/content", headers=AUTH,
               json={"rel_path": "Makefile", "content": "CFLAGS = -O0\n"})
    out = tmp_path / "export"
    r = client.post(f"/api/injection/projects/{pid}/export", headers=AUTH,
                    json={"mode": "modified", "out_dir": str(out), "continue_anyway": True})
    assert r.status_code == 200, r.text
    assert (out / "Makefile").read_text() == "CFLAGS = -O0\n"


# -- hooks from sources that already have the test code in them ----------
def _write(folder, files):
    for rel, text in files.items():
        path = os.path.join(folder, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(text.encode("utf-8") if isinstance(text, str) else text)
    return str(folder)


def _compare(client, pid, **body):
    r = client.post(f"/api/injection/projects/{pid}/integrated/compare", json=body, headers=AUTH)
    assert r.status_code == 200, r.text
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        job = client.get(f"/api/jobs/{r.json()['job_id']}", headers=AUTH).json()
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.02)
    raise AssertionError("the comparison didn't finish")


def _apply_plan(client, pid, plan, **choices):
    r = client.post(f"/api/injection/projects/{pid}/integrated/{plan['plan_id']}/apply",
                    json={"choices": choices}, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


INTEGRATED = MAIN_C.replace("    foo();", "    TEST_BEFORE();\n    foo();").replace(
    "    int y = 2;", "    int y = TEST_Y;").replace("\n", "\r\n")


def test_integrated_sources_become_hooks_and_files(client, tmp_path):
    pid = _new_project(client)
    client.post(f"/api/injection/projects/{pid}/injections", headers=AUTH, json={
        "src_file_path": "src/main.c", "function_name": "main", "injected_code": "mine();", "at_index": 6})
    folder = _write(tmp_path / "work", {
        "Copy/src/main.c": INTEGRATED, "Copy/src/test/runner.c": "int runner;\n",
        "Copy/out/left.c": "int left;\n", "Copy/src/main.o": b"\x7fELF"})
    job = _compare(client, pid, folder=folder)
    assert job["status"] == "done", job
    plan = job["result"]
    files = {f["rel_path"]: f for f in plan["files"]}
    assert {p: f["mode"] for p, f in files.items()} == {
        "src/main.c": "hooks", "src/test/runner.c": "new", "out/left.c": "skip"}
    assert (files["src/main.c"]["hooks"], files["src/main.c"]["removed"]) == (2, 1)
    shown = client.get(f"/api/injection/projects/{pid}/integrated/{plan['plan_id']}/file",
                       params={"rel_path": "src/main.c"}, headers=AUTH).json()
    assert shown["original"] == MAIN_C and "TEST_BEFORE" in shown["integrated"]

    assert _apply_plan(client, pid, plan) == {"hooks": 2, "files": 1, "paths": ["src/test/runner.c"]}
    hooks = client.get(f"/api/injection/projects/{pid}/injections", headers=AUTH).json()["injections"]
    assert len(hooks) == 3 and all(h["confidence"] == 4 for h in hooks)
    out = str(tmp_path / "out")
    r = client.post(f"/api/injection/projects/{pid}/export", headers=AUTH,
                    json={"out_dir": out, "continue_anyway": True})
    assert r.status_code == 200 and r.json()["conflicts"] == [], r.text
    with open(os.path.join(out, "src", "main.c")) as f:
        built = f.read()
    assert "    TEST_BEFORE();\n    foo();" in built and "mine();" in built
    assert re.search(r"#if 0 /\* original, replaced for the test build, \w{8} \*/\n    int y = 2;\n#endif\n    int y = TEST_Y;", built)
    # The plan is used up.
    assert client.post(f"/api/injection/projects/{pid}/integrated/{plan['plan_id']}/apply",
                       json={}, headers=AUTH).status_code == 409


def test_importing_again_replaces_only_the_last_import(client, tmp_path):
    pid = _new_project(client)
    client.post(f"/api/injection/projects/{pid}/injections", headers=AUTH, json={
        "src_file_path": "src/main.c", "injected_code": "mine();", "at_index": 6})
    folder = _write(tmp_path, {"src/main.c": INTEGRATED, "src/runner.c": "int runner;\n"})
    _apply_plan(client, pid, _compare(client, pid, folder=folder)["result"])
    last = client.get(f"/api/injection/projects/{pid}/integrated", headers=AUTH).json()
    assert last == {"folder": folder, "original_folder": "", "hooks": 2, "files": 1}

    client.put(f"/api/injection/projects/{pid}/files/content", headers=AUTH,
               json={"rel_path": "src/runner.c", "content": "int edited;\n"})
    os.remove(os.path.join(folder, "src", "runner.c"))
    _write(tmp_path, {"src/main.c": MAIN_C.replace("    foo();", "    OTHER();\n    foo();")})
    plan = _compare(client, pid, folder=folder)["result"]
    assert plan["info"]["last"] == {"hooks": 2, "files": 1, "edited": ["src/runner.c"],
                                    "file_names": ["src/runner.c"]}
    _apply_plan(client, pid, plan)
    hooks = client.get(f"/api/injection/projects/{pid}/injections", headers=AUTH).json()["injections"]
    assert sorted(h["injected_code"].strip() for h in hooks) == ["OTHER();", "mine();"]
    assert client.get(f"/api/injection/projects/{pid}/files", headers=AUTH).json()["files"] == []


def test_test_code_written_into_another_version(client, tmp_path):
    """The hooks come from comparing with that version, and are then looked for
    in the active release."""
    old = "/* old */\nint gone(void)\n{\n    return 1;\n}\n" + MAIN_C
    new = old.replace("    foo();", "    TEST();\n    foo();").replace("    return 1;", "    TEST2();\n    return 1;")
    a = _write(tmp_path / "a", {"P/src/main.c": old})
    b = _write(tmp_path / "b", {"P/src/main.c": new})
    pid = _new_project(client)
    plan = _compare(client, pid, folder=b, original_folder=a)["result"]
    (f,) = plan["files"]
    assert f["rel_path"] == "src/main.c" and f["hooks"] == 2
    assert "1 of 2 hooks may be in the wrong place" in f["warning"]
    _apply_plan(client, pid, plan, **{"src/main.c": "file"})
    (c,) = client.get(f"/api/injection/projects/{pid}/files", headers=AUTH).json()["files"]
    assert c["rel_path"] == "src/main.c" and c["base_hash"]


def test_comparing_the_wrong_folders(client, tmp_path):
    pid = _new_project(client)
    url = f"/api/injection/projects/{pid}/integrated/compare"
    for body in ({"folder": ""}, {"folder": str(tmp_path / "nope")},
                 {"folder": str(tmp_path), "original_folder": str(tmp_path)}):
        assert client.post(url, json=body, headers=AUTH).status_code == 409
    assert "no files" in _compare(client, pid, folder=str(tmp_path))["error"]
    same = _compare(client, pid, folder=_write(tmp_path, {"src/main.c": MAIN_C}))["result"]
    assert same["files"] == [] and same["info"]["same"] == 1


def test_one_half_of_a_replacement_cant_be_moved(client, tmp_path):
    pid = _new_project(client)
    folder = _write(tmp_path, {"src/main.c": MAIN_C.replace("int y = 2;", "int y = 3;")})
    _apply_plan(client, pid, _compare(client, pid, folder=folder)["result"])
    hooks = client.get(f"/api/injection/projects/{pid}/injections", headers=AUTH).json()["injections"]
    assert len(hooks) == 2
    for h in hooks:
        r = client.post(f"/api/injection/injections/{h['id']}/shift", json={"direction": "up"}, headers=AUTH)
        assert r.status_code == 409 and "replacement" in r.json()["detail"]
        r = client.post(f"/api/injection/projects/{pid}/injections", headers=AUTH, json={
            "injection_id": h["id"], "src_file_path": "src/main.c", "injected_code": h["injected_code"],
            "at_index": 1})
        assert r.status_code == 409


def test_an_exported_copy_doesnt_bring_the_users_hooks_twice(client, tmp_path):
    pid = _new_project(client)
    client.post(f"/api/injection/projects/{pid}/injections", headers=AUTH, json={
        "src_file_path": "src/main.c", "injected_code": "    counter++;", "at_index": 4})
    first = _write(tmp_path / "first", {"src/main.c": MAIN_C.replace("return 0;", "return 1;")})
    _apply_plan(client, pid, _compare(client, pid, folder=first)["result"])
    out = str(tmp_path / "out")
    assert client.post(f"/api/injection/projects/{pid}/export", headers=AUTH,
                       json={"out_dir": out, "continue_anyway": True}).status_code == 200
    path = os.path.join(out, "src", "main.c")
    with open(path) as f:
        exported = f.read()
    with open(path, "w") as f:
        f.write(exported.replace("    counter++;\n", "    counter++;\n    log();\n"))
    plan = _compare(client, pid, folder=out)["result"]
    (f,) = plan["files"]
    assert "1 hook(s) of this test project are already" in f["warning"] and f["mode"] == "hooks"
    _apply_plan(client, pid, plan)
    out2 = str(tmp_path / "out2")
    client.post(f"/api/injection/projects/{pid}/export", headers=AUTH,
                json={"out_dir": out2, "continue_anyway": True})
    with open(os.path.join(out2, "src", "main.c")) as f:
        built = f.read()
    assert built.count("counter++;") == 1 and built.count("log();") == 1
    assert built.count("return 0;") == 1 and built.count("return 1;") == 1


def test_another_version_never_puts_old_files_back_unasked(client, tmp_path):
    """V1 has the test code; the active release is newer, and spelled differently."""
    v1 = "/* v1 */\n#define F(x) \\\n    g(x)\n" + MAIN_C
    a = _write(tmp_path / "a", {"SRC/Main.c": v1})
    b = _write(tmp_path / "b", {"SRC/Main.c": v1.replace("g(x)", "h(x)")})
    pid = _new_project(client)
    (f,) = _compare(client, pid, folder=b, original_folder=a)["result"]["files"]
    assert (f["rel_path"], f["status"], f["mode"]) == ("src/main.c", "file", "skip")
    assert "older version back" in f["warning"]
    b = _write(tmp_path / "b", {"SRC/Main.c": v1.replace("    foo();", "    T();\n    foo();")})
    (f,) = _compare(client, pid, folder=b, original_folder=a)["result"]["files"]
    assert (f["rel_path"], f["mode"], f["warning"]) == ("src/main.c", "hooks", "")


@pytest.mark.skipif(os.name == "nt", reason="links need rights on Windows")
def test_a_link_out_of_the_folder_doesnt_stop_the_comparison(client, tmp_path):
    ext = _write(tmp_path / "ext", {"x.mk": "A=1\n"})
    a = _write(tmp_path / "a", {"src/main.c": MAIN_C})
    os.symlink(os.path.join(ext, "x.mk"), os.path.join(a, "x.mk"))
    b = _write(tmp_path / "b", {"src/main.c": INTEGRATED, "x.mk": "A=2\n"})
    pid = _new_project(client)
    files = {f["rel_path"] for f in _compare(client, pid, folder=b, original_folder=a)["result"]["files"]}
    assert files == {"src/main.c", "x.mk"}


@pytest.mark.parametrize("mine,at,edit,want", [
    # Directly above the line that is changed in the IDE.
    ("    counter++;", 4, ("    foo();", "    foo2();"), {"counter++;": 1, "foo2();": 1}),
    # The same as the line next to it.
    ("    foo();", 4, None, {"foo();": 2}),
    ("    foo();", 5, None, {"foo();": 2})])
def test_the_users_hook_comes_once(client, tmp_path, mine, at, edit, want):
    pid = _new_project(client)
    client.post(f"/api/injection/projects/{pid}/injections", headers=AUTH, json={
        "src_file_path": "src/main.c", "injected_code": mine, "at_index": at})

    def export(name):
        out = str(tmp_path / name)
        r = client.post(f"/api/injection/projects/{pid}/export", headers=AUTH,
                        json={"out_dir": out, "continue_anyway": True})
        assert r.status_code == 200, r.text
        return os.path.join(out, "src", "main.c")
    path = export("one")
    with open(path) as f:
        text = f.read()
    if edit:
        with open(path, "w") as f:
            f.write("".join(l.replace(*edit) for l in text.splitlines(True)))
    for name in ("two", "three"):                       # importing an export again changes nothing
        plan = _compare(client, pid, folder=os.path.dirname(os.path.dirname(path)))["result"]
        if plan["files"]:
            _apply_plan(client, pid, plan)
        path = export(name)
        with open(path) as f:
            live = hook_import.without_exported_pairs(f.read())
        assert {k: live.count(k) for k in want} == want, live


def test_a_line_that_only_looks_like_the_users_hook_stays(client, tmp_path):
    """The user's hook is before the call; the integrated code has the same line after it."""
    pid = _new_project(client)
    client.post(f"/api/injection/projects/{pid}/injections", headers=AUTH, json={
        "src_file_path": "src/main.c", "injected_code": "    counter++;", "at_index": 4})
    folder = _write(tmp_path, {"src/main.c": MAIN_C.replace("    foo();\n", "    foo2();\n    counter++;\n")})
    plan = _compare(client, pid, folder=folder)["result"]
    assert "may come twice" in plan["files"][0]["warning"]
    _apply_plan(client, pid, plan)
    hooks = client.get(f"/api/injection/projects/{pid}/injections", headers=AUTH).json()["injections"]
    assert any(h["injected_code"].endswith("foo2();\n    counter++;") for h in hooks)
