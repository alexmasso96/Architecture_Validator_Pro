"""Target Tests: script checks, the runtime on the simulator, the isolated
runner with debug pauses, the approval rules and the API."""
import os
import sys
import re
import time

import pytest

sys.path.insert(0, os.path.abspath("src"))

from fastapi.testclient import TestClient

from Application_Logic import Logic_Target_Tests as tt
from Application_Logic import Logic_WinIdea_Bridge as br
from backend.app import create_app
from Tests.test_helpers import make_project_db

GOOD = '''from target_tests import test, target, expect


@test(id="TT-0042", title="Speed reaches Com_SendSignal when a == B",
      port="SpeedProvider.Speed", requirement="REQ-123")
def tt_0042():
    target.break_at("speed.c", 123)
    target.run_until_stop(timeout_s=2)
    target.write("a", 5)

    target.break_at("Com_SendSignal")
    target.run_until_stop(timeout_s=2)

    expect.stopped_at("Com_SendSignal")
    expect.call_stack(["main", "Os_Task10ms", "Speed_Main", "Com_SendSignal"])
    expect.value("speed_out", ">= 0")
'''

UNREACHED = GOOD.replace('    target.write("a", 5)\n', "")


def sim():
    b = br.SimulatedTarget(br.DEMO_PROGRAM)
    b.connect()
    return b


# ----------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------
def test_example_script_is_allowed_and_its_metadata_is_read():
    assert tt.validate(GOOD) == []
    meta = tt.parse_meta(GOOD)
    assert meta["id"] == "TT-0042" and meta["port"] == "SpeedProvider.Speed"
    assert tt.referenced_functions(GOOD) == [
        "Com_SendSignal", "main", "Os_Task10ms", "Speed_Main"]


@pytest.mark.parametrize("body, needle", [
    ("    import os\n", "Import"),
    ("    open('x')\n", "open"),
    ("    target.__class__\n", "doesn't exist"),
    ("    x = 1\n    x.real\n", "with a dot"),
    ("    while True:\n        pass\n", "while"),
    ("    eval('1')\n", "eval"),
    ("    f = lambda: 1\n", "Lambda"),
    ("    target.read(*['a'])\n", "Starred"),
    ("    target.flash('x')\n", "doesn't exist"),
])
def test_disallowed_code_is_reported(body, needle):
    code = ("from target_tests import test, target, expect\n\n@test(id='T')\n"
            "def t():\n" + body)
    issues = tt.validate(code)
    assert issues, body
    assert any(needle in i["message"] for i in issues), issues


def test_top_level_code_and_other_imports_are_refused():
    assert tt.validate("import os\n")
    assert tt.validate("from target_tests import test\nx = 1\n")
    assert any("exactly one" in i["message"] for i in tt.validate(
        "from target_tests import test\n"))


# ----------------------------------------------------------------------
# Runtime on the simulator
# ----------------------------------------------------------------------
def test_reaching_the_call_behind_the_if_passes():
    r = tt.execute(GOOD, sim())
    assert r["verdict"] == tt.VERDICT_PASSED, r["message"]
    calls = [s["call"] for s in r["steps"]]
    assert calls[0] == "reset" and "target.write" in calls
    assert all(e["ok"] for e in r["expectations"])


def test_without_the_write_the_call_is_not_reached():
    r = tt.execute(UNREACHED, sim())
    assert r["verdict"] == tt.VERDICT_FAILED
    assert "Com_SendSignal" in r["message"]
    assert r["expectations"][0]["actual"] == "Speed_Main"


def test_each_run_starts_from_a_reset():
    b = sim()
    assert tt.execute(GOOD, b)["verdict"] == tt.VERDICT_PASSED
    assert b.breakpoints == []
    # The write from the first run doesn't carry over.
    assert tt.execute(UNREACHED, b)["verdict"] == tt.VERDICT_FAILED


def test_a_target_error_is_an_error_with_its_line():
    code = GOOD.replace('target.write("a", 5)', 'target.write("nope", 5)')
    r = tt.execute(code, sim())
    assert r["verdict"] == tt.VERDICT_ERROR
    assert r["message"].startswith("line 9:") and "nope" in r["message"]


def test_a_script_without_expectations_fails():
    code = ("from target_tests import test, target, expect\n\n@test(id='T')\n"
            "def t():\n    target.run_to('Speed_Main')\n")
    assert tt.execute(code, sim())["verdict"] == tt.VERDICT_FAILED


def test_not_reached_and_conditions():
    code = ("from target_tests import test, target, expect\n\n@test(id='T')\n"
            "def t():\n    expect.not_reached('Com_SendSignal', timeout_s=1)\n"
            "    expect.value('a', 0)\n    expect.value('a', '< 1')\n"
            "    expect.true(int(target.read('a')) == 0, 'a is 0')\n")
    r = tt.execute(code, sim())
    assert r["verdict"] == tt.VERDICT_PASSED, r["message"]


def test_simulator_steps_and_call_stack():
    b = sim()
    b.set_breakpoint("Speed_Main")
    b.run()
    assert b.call_stack() == ["main", "Os_Task10ms", "Speed_Main"]
    b.step("over")
    assert b.status()["line"] == 123
    b.write("a", 5)
    b.step("over")   # the if
    b.step("into")
    assert b.status()["function"] == "Com_SendSignal"


def test_compare_conditions():
    assert tt._compare("5", 5)
    assert tt._compare("0x10", "== 16")
    assert tt._compare("3", "> 2") and not tt._compare("3", "> 3")
    assert tt._compare("on", "== 'on'")


# ----------------------------------------------------------------------
# winIDEA bridge (without winIDEA)
# ----------------------------------------------------------------------
def test_bridge_without_sdk_reports_why():
    def no_sdk(name):
        raise ImportError("No module named 'isystem'")
    with pytest.raises(br.TargetUnavailable) as e:
        br.load_sdk("", importer=no_sdk)
    assert "isystem.connect" in str(e.value)


def test_bridge_checks_with_a_fake_sdk():
    class V:
        def getMajor(self): return 9
        def getMinor(self): return 21
        def getBuild(self): return 121

    class Status:
        def isStopped(self): return True

    class FakeIC:
        class IConnectDebug:
            fRealTime = 1
            fMonitor = 2

        @staticmethod
        def getModuleVersion():
            return "9.21.121"

        class ConnectionMgr:
            def connectMRU(self, _): pass
            def isConnected(self): return True
            def disconnect(self, _): pass

        class CIDEController:
            def __init__(self, _): pass
            def getWinIDEAVersion(self): return V()

        class CDebugFacade:
            def __init__(self, _): pass
            def getCPUStatus(self): return Status()
            def evaluate(self, _flags, expr): return f"0x100 ({expr})"
            def getCallStack(self):
                return ["Speed_Main", "Os_Task10ms", "main"]

        class CExecutionController:
            def __init__(self, _): pass

        class CBreakpointController:
            def __init__(self, _): pass

    b = br.WinIdeaBridge(sdk=FakeIC)
    checks = b.checks()
    assert all(c["ok"] is not False for c in checks), checks
    assert {c["name"] for c in checks} >= {"SDK", "winIDEA", "SDK matches winIDEA",
                                            "Target", "Memory read"}
    assert b.call_stack() == ["main", "Os_Task10ms", "Speed_Main"]
    assert b.info()["winidea_version"] == "9.21.121"
    assert br._versions_match("9.21.110", "9.21.121") is False
    assert br._versions_match("9.21.121", "unknown") is None


def test_bridge_reads_the_stack_the_way_the_sdk_gives_it():
    """isystem.connect 9.26: CDataController.getStackFrames fills a
    StackFrameVector of frames, the current one first."""
    class Frame:
        def __init__(self, fn, file, line): self.fn, self.file, self.line = fn, file, line
        def getFunction(self): return self.fn
        def getFileName(self): return self.file
        def getLineNumber(self): return self.line

    asked = []

    class Status:
        def isStopped(self): return True

    class FakeIC:
        class StackFrameVector(list):
            pass

        class CDataController:
            def __init__(self, _): pass

            def getStackFrames(self, active_only, abs_paths, frames):
                asked.append((active_only, abs_paths))
                all_frames = [Frame("Com_SendSignal", "com.c", 40),
                              Frame("Speed_Main", "speed.c", 123), Frame("main", "main.c", 9)]
                frames.extend(all_frames[:1] if active_only else all_frames)

        class CDebugFacade:
            def __init__(self, _): pass
            def getCPUStatus(self): return Status()

    b = br.WinIdeaBridge(sdk=FakeIC)
    b.cmgr, b.dbg = object(), FakeIC.CDebugFacade(None)
    assert b.call_stack() == ["main", "Speed_Main", "Com_SendSignal"]
    assert b.status() == {"state": "stopped", "function": "Com_SendSignal",
                          "file": "com.c", "line": 40}
    assert asked == [(False, False), (True, False)]


# ----------------------------------------------------------------------
# Isolated runner and debugging
# ----------------------------------------------------------------------
def test_runner_in_a_child_process():
    events = []
    results = tt.run_in_process({"kind": "simulator"},
                                [{"id": 1, "code": GOOD}, {"id": 2, "code": UNREACHED}],
                                events.append)
    assert [r["verdict"] for r in results] == [tt.VERDICT_PASSED, tt.VERDICT_FAILED]
    assert events[0]["type"] == "checks" and events[0]["ok"]


def test_failed_connection_check_runs_nothing():
    events = []
    results = tt.run_in_process({"kind": "winidea", "winidea_dir": "/nowhere"},
                                [{"id": 1, "code": GOOD}], events.append, isolate=False)
    assert results == []
    assert events[0]["type"] == "checks" and not events[0]["ok"]


def test_debug_pauses_at_breakpoints_and_shows_state():
    import queue
    cmds = queue.Queue()
    paused = []

    def on_event(msg):
        if msg["type"] == "paused":
            paused.append(msg)
            cmds.put({"action": "step"} if len(paused) == 1 else {"action": "continue"})

    def commands(timeout):
        try:
            return cmds.get(timeout=timeout) if timeout else cmds.get_nowait()
        except queue.Empty:
            return None

    results = tt.run_in_process({"kind": "simulator"}, [{"id": "d", "code": GOOD}], on_event,
                                commands=commands,
                                debug={"breakpoints": [14], "watches": ["a"]})
    assert results[0]["verdict"] == tt.VERDICT_PASSED
    assert paused[0]["line"] == 14
    assert paused[0]["snapshot"]["watches"] == {"a": "5"}
    assert paused[0]["snapshot"]["call_stack"][-1] == "Com_SendSignal"
    assert paused[1]["line"] == 15      # one step later


def test_stop_while_paused():
    def on_event(msg):
        pass
    results = tt.run_in_process({"kind": "simulator"}, [{"id": "d", "code": GOOD}], on_event,
                                commands=lambda t: {"action": "stop"},
                                debug={"breakpoints": [7]}, isolate=False)
    assert results[0]["verdict"] == tt.VERDICT_STOPPED


# ----------------------------------------------------------------------
# Approval rules (on a real project DB)
# ----------------------------------------------------------------------
@pytest.fixture()
def db(tmp_path):
    d = make_project_db(str(tmp_path / "p.arch"), layout=[("TC. ID", "Static Text", True)],
                        models=[{"name": "A", "status": "In Work", "rows": []}],
                        releases=[{"name": "R1"}])
    yield d
    d.close()


def test_ai_tests_are_drafts_and_manual_edits_are_approved(db):
    ap = tt.Approvals(db, "alex")
    tid = ap.create(GOOD, tt.ORIGIN_AI, rationale="a must equal B")
    t = db.get_target_test(tid)
    assert tt.status_of(t) == tt.STATUS_DRAFT and t["test_key"] == "TT-0042"
    ap.approve(tid)
    t = db.get_target_test(tid)
    assert tt.status_of(t) == tt.STATUS_APPROVED and t["approved_by"] == "alex"

    # A manual correction is approved straight away.
    ap.save_manual(tid, GOOD.replace(">= 0", "> 0"))
    t = db.get_target_test(tid)
    assert t["version"] == 2 and tt.status_of(t) == tt.STATUS_APPROVED


def test_accepting_a_proposal_and_approving_it_are_two_steps(db):
    ap = tt.Approvals(db, "alex")
    tid = ap.create(GOOD, tt.ORIGIN_USER)
    assert tt.status_of(db.get_target_test(tid)) == tt.STATUS_APPROVED

    ap.propose(tid, UNREACHED, "try without the write")
    t = db.get_target_test(tid)
    assert t["pending_code"] == UNREACHED and tt.status_of(t) == tt.STATUS_APPROVED
    with pytest.raises(tt.ApprovalError):
        ap.approve(tid)                      # accept or reject first

    ap.accept_proposal(tid)
    t = db.get_target_test(tid)
    assert t["code"] == UNREACHED and not t["pending_code"]
    assert tt.status_of(t) == tt.STATUS_DRAFT   # accepted, not approved

    ap.revert(tid)
    t = db.get_target_test(tid)
    assert t["code"] == GOOD and tt.status_of(t) == tt.STATUS_APPROVED
    assert [v["origin"] for v in db.list_target_test_versions(tid)] == [
        tt.ORIGIN_REVERT, tt.ORIGIN_AI, tt.ORIGIN_USER]


def test_rejecting_a_proposal_keeps_the_test(db):
    ap = tt.Approvals(db, "alex")
    tid = ap.create(GOOD, tt.ORIGIN_USER)
    ap.propose(tid, UNREACHED)
    ap.reject_proposal(tid)
    t = db.get_target_test(tid)
    assert t["code"] == GOOD and t["version"] == 1 and not t["pending_code"]


def test_an_invalid_script_cannot_be_approved(db):
    ap = tt.Approvals(db, "alex")
    tid = ap.create(GOOD + "\nimport os\n", tt.ORIGIN_AI)
    with pytest.raises(tt.ApprovalError):
        ap.approve(tid)


# ----------------------------------------------------------------------
# API
# ----------------------------------------------------------------------
TOKEN = "tt-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCH_PREFS_FILE", str(tmp_path / "appdata" / "prefs.json"))
    path = str(tmp_path / "proj.arch")
    d = make_project_db(path, layout=[("TC. ID", "Static Text", True)],
                        models=[{"name": "A", "status": "In Work", "rows": []}],
                        releases=[{"name": "R1"}])
    d.close()
    app = create_app(token=TOKEN)
    with TestClient(app) as c:
        assert c.post("/api/project/open", json={"path": path, "mode": "exclusive"},
                      headers=AUTH).status_code == 200
        yield c


def _ok(r):
    assert r.status_code < 300, r.text
    return r.json()


def _wait(c, job_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        j = _ok(c.get(f"/api/jobs/{job_id}", headers=AUTH))
        if j["status"] in ("done", "failed", "cancelled"):
            return j
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def test_api_create_edit_run_and_record(client):
    c = client
    cfg = _ok(c.put("/api/target-tests/config/target", json={"kind": "simulator"},
                    headers=AUTH))
    assert cfg["kind"] == "simulator"
    check = _ok(c.post("/api/target-tests/connection/check", headers=AUTH))
    assert check["ok"]

    t = _ok(c.post("/api/target-tests", json={"code": GOOD}, headers=AUTH))
    assert t["status"] == "approved" and t["test_key"] == "TT-0042"
    blank = _ok(c.post("/api/target-tests", json={"title": "x", "function": "Speed_Main"},
                       headers=AUTH))
    assert blank["test_key"] == "TT-0043" and blank["issues"] == []

    job = _ok(c.post("/api/target-tests/run", json={"test_ids": [t["id"], blank["id"]]},
                     headers=AUTH))
    j = _wait(c, job["job_id"])
    assert j["status"] == "done", j
    verdicts = {r["test_id"]: r["verdict"] for r in j["result"]["results"]}
    assert verdicts == {t["id"]: "passed", blank["id"]: "passed"}

    listed = _ok(c.get("/api/target-tests", headers=AUTH))["tests"]
    row = next(x for x in listed if x["id"] == t["id"])
    assert row["last_result"]["verdict"] == "passed" and row["last_result"]["approved"]

    detail = _ok(c.get(f"/api/target-tests/{t['id']}", headers=AUTH))
    res = _ok(c.get(f"/api/target-tests/results/{detail['results'][0]['id']}", headers=AUTH))
    assert res["evidence"]["expectations"][1]["actual"][-1] == "Com_SendSignal"

    edited = _ok(c.put(f"/api/target-tests/{t['id']}", json={"code": UNREACHED},
                       headers=AUTH))
    assert edited["status"] == "approved" and edited["version"] == 2


def test_api_failed_connection_check_runs_nothing(client):
    c = client
    _ok(c.put("/api/target-tests/config/target",
              json={"kind": "winidea", "winidea_dir": "/nowhere"}, headers=AUTH))
    check = _ok(c.post("/api/target-tests/connection/check", headers=AUTH))
    assert not check["ok"] and "isystem.connect" in check["message"]
    t = _ok(c.post("/api/target-tests", json={"code": GOOD}, headers=AUTH))
    j = _wait(c, _ok(c.post("/api/target-tests/run", json={"test_ids": [t["id"]]},
                            headers=AUTH))["job_id"])
    assert j["status"] == "failed" and "Connection check failed" in j["error"]
    assert _ok(c.get(f"/api/target-tests/{t['id']}", headers=AUTH))["results"] == []


def test_api_proposal_flow(client):
    c = client
    t = _ok(c.post("/api/target-tests", json={"code": GOOD}, headers=AUTH))
    state = c.app.state.appstate
    tt.Approvals(state.db, "ai").propose(t["id"], UNREACHED, "why")
    d = _ok(c.post(f"/api/target-tests/{t['id']}/proposal/accept", headers=AUTH))
    assert d["status"] == "draft" and d["code"] == UNREACHED
    d = _ok(c.post(f"/api/target-tests/{t['id']}/approve", headers=AUTH))
    assert d["status"] == "approved"


def test_api_debug_session(client):
    c = client
    _ok(c.put("/api/target-tests/config/target", json={"kind": "simulator"}, headers=AUTH))
    bus = c.app.state.bus
    seen = []
    orig = bus.publish

    def spy(kind, payload):
        if kind == "target-debug":
            seen.append(payload)
            if payload.get("type") == "paused":
                from backend import target_session
                target_session.debug_command(payload["session"], {"action": "continue"})
        return orig(kind, payload)
    bus.publish = spy
    d = _ok(c.post("/api/target-tests/debug",
                   json={"code": GOOD, "breakpoints": [14], "watches": ["a"]}, headers=AUTH))
    j = _wait(c, d["job_id"])
    assert j["status"] == "done", j
    assert j["result"]["result"]["verdict"] == "passed"
    assert any(p.get("type") == "paused" and p["line"] == 14 for p in seen)


# ----------------------------------------------------------------------
# AI chat tools
# ----------------------------------------------------------------------
def _ai(db=None, allow_writes=False):
    from Application_Logic import Logic_AI_Target_Tools as at
    backend = sim()
    log = []
    ex = at.TargetToolExecutor(None, get_backend=lambda: backend, db=db, user="ai",
                               allow_writes=allow_writes, audit=log.append)
    return ex, backend, log


def test_ai_feedback_loop_on_the_simulator():
    ex, b, log = _ai(allow_writes=True)
    assert "Breakpoint set" in ex.execute("target_set_breakpoint", {"location": "Com_SendSignal"})
    out = ex.execute("target_run_until_stop", {"timeout_s": 1})
    assert "No breakpoint was hit" in out          # behind the if
    ex.execute("target_set_breakpoint", {"location": "speed.c", "line": 123})
    assert "Speed_Main" in ex.execute("target_run_until_stop", {})
    assert ex.execute("target_read", {"expr": "a"}) == "a = 0"
    assert "written" in ex.execute("target_write", {"expr": "a", "value": "5"})
    assert "Com_SendSignal" in ex.execute("target_run_until_stop", {})
    assert ex.execute("target_call_stack", {}).endswith("Speed_Main -> Com_SendSignal")
    assert len(log) == 8 and log[0]["tool"] == "target_set_breakpoint"


def test_ai_writes_need_the_users_switch():
    ex, b, _ = _ai(allow_writes=False)
    assert ex.execute("target_write", {"expr": "a", "value": "5"}).startswith("ERROR")
    assert b.variables["a"] == 0
    assert ex.execute("target_try_test", {"code": GOOD}).startswith("ERROR")
    assert '"verdict": "failed"' in ex.execute("target_try_test", {"code": UNREACHED})


def test_ai_saves_drafts_and_proposals_only(db):
    ex, _b, _ = _ai(db=db, allow_writes=True)
    assert '"verdict": "passed"' in ex.execute("target_try_test", {"code": GOOD})
    out = ex.execute("save_target_test", {"code": GOOD, "model": "A", "rationale": "B is 5"})
    tid = int(out.split("draft test ")[1].split(" ")[0])
    t = db.get_target_test(tid)
    assert tt.status_of(t) == tt.STATUS_DRAFT and t["rationale"] == "B is 5"

    tt.Approvals(db, "alex").approve(tid)
    ex.execute("propose_target_test_change", {"id": tid, "code": UNREACHED, "rationale": "x"})
    t = db.get_target_test(tid)
    assert tt.status_of(t) == tt.STATUS_APPROVED and t["pending_code"] == UNREACHED
    assert ex.execute("save_target_test", {"code": "import os", "model": "A",
                                           "rationale": ""}).startswith("ERROR")
    assert "TT-0042" in ex.execute("list_target_tests", {})


def test_chat_context_lists_the_target_tools(client):
    body = {"provider_id": "anthropic", "model": "x", "messages": [],
            "live_target": True, "ground_in_mindmap": False}
    ctx = _ok(client.post("/api/ai/context", json=body, headers=AUTH))
    assert "target_run_until_stop" in ctx["tool_names"]
    assert "save_target_test" in ctx["tool_names"]
    body["live_target"] = False
    ctx = _ok(client.post("/api/ai/context", json=body, headers=AUTH))
    assert "target_run_until_stop" not in ctx["tool_names"]


def test_debug_watch_added_while_paused_gets_a_fresh_snapshot():
    import queue
    cmds = queue.Queue()
    paused = []

    def on_event(msg):
        if msg["type"] == "paused":
            paused.append(msg)
            if len(paused) == 1:
                cmds.put({"watches": ["speed_out"]})      # no action: just a new watch
            else:
                cmds.put({"action": "continue"})

    def commands(timeout):
        try:
            return cmds.get(timeout=timeout) if timeout else cmds.get_nowait()
        except queue.Empty:
            return None

    results = tt.run_in_process({"kind": "simulator"}, [{"id": "d", "code": GOOD}], on_event,
                                commands=commands, debug={"breakpoints": [14]})
    assert results[0]["verdict"] == tt.VERDICT_PASSED
    assert paused[0]["snapshot"]["watches"] == {}
    assert paused[1]["line"] == 14 and "speed_out" in paused[1]["snapshot"]["watches"]


# ----------------------------------------------------------------------
# Test suites: one per architecture model
# ----------------------------------------------------------------------
def _port_row(name):
    return {"Port": {"text": name}}


@pytest.fixture()
def suite_db(tmp_path):
    d = make_project_db(
        str(tmp_path / "s.arch"),
        layout=[("TC. ID", "Static Text", True), ("Port", "Port Search", True)],
        models=[{"name": "SpeedProvider", "rows": [_port_row("Speed"), _port_row("Shared")]},
                {"name": "Brake", "rows": [_port_row("Pressure"), _port_row("Shared")]}],
        releases=[{"name": "R1"}])
    yield d
    d.close()


def _ids(db):
    return {m["name"]: m["id"] for m in db.get_all_models()}


def test_a_new_tests_suite_is_the_named_model_then_its_port_then_the_fallback(suite_db):
    ids = _ids(suite_db)
    assert tt.resolve_suite(suite_db, model="brake", port="SpeedProvider.Speed") == ids["Brake"]
    assert tt.resolve_suite(suite_db, port="SpeedProvider.Anything") == ids["SpeedProvider"]
    assert tt.resolve_suite(suite_db, port="Pressure", fallback=ids["SpeedProvider"]) == ids["Brake"]
    # A port two models have doesn't say which: the fallback decides.
    assert tt.resolve_suite(suite_db, port="Shared", fallback=ids["Brake"]) == ids["Brake"]
    assert tt.resolve_suite(suite_db, port="Unknown") is None
    assert tt.resolve_suite(suite_db, fallback=999) is None
    with pytest.raises(tt.ApprovalError, match="SpeedProvider, Brake"):
        tt.resolve_suite(suite_db, model="Nope")


def test_ai_tests_go_into_their_models_suite(suite_db):
    ids = _ids(suite_db)
    ex, _b, _ = _ai(db=suite_db, allow_writes=True)
    ex.model_id = ids["SpeedProvider"]           # the model the chat is about

    out = ex.execute("save_target_test", {"code": GOOD, "model": "Brake", "rationale": ""})
    assert "test suite Brake" in out
    brake_test = int(out.split("draft test ")[1].split(" ")[0])
    assert suite_db.get_target_test(brake_test)["model_id"] == ids["Brake"]

    # No model named: the test's port (SpeedProvider.Speed) names it.
    ex.model_id = ids["Brake"]
    out = ex.execute("save_target_test", {"code": GOOD, "rationale": ""})
    assert "test suite SpeedProvider" in out

    out = ex.execute("save_target_test", {"code": GOOD, "model": "Engine", "rationale": ""})
    assert out.startswith("ERROR") and "SpeedProvider, Brake" in out
    assert len(suite_db.list_target_tests()) == 2

    listing = ex.execute("list_target_tests", {}).splitlines()
    assert listing[0] == "Suite SpeedProvider: 1 test" and listing[2] == "Suite Brake: 1 test"
    assert '"suite": "Brake"' in ex.execute("get_target_test", {"id": brake_test})


def test_ai_must_name_a_suite_when_nothing_else_does(suite_db):
    ex, _b, _ = _ai(db=suite_db)
    code = GOOD.replace('port="SpeedProvider.Speed"', 'port="Shared"')
    out = ex.execute("save_target_test", {"code": code, "rationale": ""})
    assert out.startswith("ERROR") and "SpeedProvider, Brake" in out
    assert suite_db.list_target_tests() == []


def test_the_system_prompt_names_the_suites():
    from Application_Logic import Logic_AI_Target_Tools as at
    text = at.system_prompt(suites=["SpeedProvider", "Brake"], current="Brake")
    assert "SpeedProvider, Brake" in text and "working on: Brake" in text
    many = at.system_prompt(suites=[f"M{i}" for i in range(at.MAX_SUITES_IN_PROMPT + 5)])
    assert "and 5 more" in many


def test_model_is_not_a_script_keyword():
    code = GOOD.replace('requirement="REQ-123"', 'requirement="REQ-123", model="Brake"')
    assert any("@test takes" in i["message"] for i in tt.validate(code))


def test_suites_follow_the_models(suite_db):
    ids = _ids(suite_db)
    ap = tt.Approvals(suite_db, "alex")
    tid = ap.create(GOOD, tt.ORIGIN_USER, model_id=ids["Brake"])
    assert [s["name"] for s in tt.suites(suite_db)] == ["SpeedProvider", "Brake"]

    ap.move(tid, ids["SpeedProvider"])
    t = suite_db.get_target_test(tid)
    assert t["model_id"] == ids["SpeedProvider"]
    assert tt.status_of(t) == tt.STATUS_APPROVED          # moving isn't a change to review
    with pytest.raises(tt.ApprovalError):
        ap.move(tid, 999)

    # A renamed model keeps its tests; a deleted one keeps its suite while it has tests.
    suite_db.update_model(ids["SpeedProvider"], name="Speed", is_deleted=1)
    suite_db.update_model(ids["Brake"], is_deleted=1)
    assert tt.suites(suite_db) == [
        {"model_id": ids["SpeedProvider"], "name": "Speed", "status": "In Work", "deleted": True}]

    # The model is gone for good: the test is in the suite with no model.
    suite_db.delete_model(ids["SpeedProvider"])
    assert suite_db.get_target_test(tid) is not None
    assert tt.suites(suite_db)[-1]["model_id"] is None


def test_api_lists_suites_and_moves_tests(client):
    models = _ok(client.get("/api/models", headers=AUTH))
    a = next(m["id"] for m in models["models"] if m["name"] == "A")
    b = _ok(client.post("/api/models", json={"name": "B"}, headers=AUTH))["id"]

    t = _ok(client.post("/api/target-tests", json={"title": "x"}, headers=AUTH))
    assert t["model_id"] == a                          # the active model's suite
    t2 = _ok(client.post("/api/target-tests", json={"title": "y", "model_id": b}, headers=AUTH))
    assert t2["model_id"] == b

    listing = _ok(client.get("/api/target-tests", headers=AUTH))
    assert [s["name"] for s in listing["suites"]] == ["A", "B"]
    assert {x["id"]: x["model_id"] for x in listing["tests"]} == {t["id"]: a, t2["id"]: b}

    moved = _ok(client.put(f"/api/target-tests/{t['id']}/suite", json={"model_id": b},
                           headers=AUTH))
    assert moved["model_id"] == b and moved["status"] == "approved"
    assert client.put(f"/api/target-tests/{t['id']}/suite", json={"model_id": 999},
                      headers=AUTH).status_code == 409


# ----------------------------------------------------------------------
# More of the debugger: data breakpoints, frames, symbols, memory, calls, flash
# ----------------------------------------------------------------------
def test_a_data_breakpoint_stops_where_the_variable_is_written():
    b = sim()
    b.set_data_breakpoint("speed_out", "write")
    b.run()
    assert b.status()["function"] == "Speed_Main" and b.status()["line"] == 126
    assert b.call_stack()[-1] == "Speed_Main"
    assert b.read("speed_out") == "1"            # stopped after the write

    b.clear_breakpoints()
    b.reset()
    b.set_data_breakpoint("a", "read")           # read by `if (a == 5)`
    b.run()
    assert b.status()["line"] == 123
    with pytest.raises(br.TargetError):
        b.set_data_breakpoint("a", "sometimes")
    with pytest.raises(br.TargetError):
        b.set_data_breakpoint("nope")


def test_scripts_can_use_data_breakpoints_symbols_and_calls():
    code = '''from target_tests import test, target, expect


@test(id="TT-0100", title="speed_out is written by Speed_Main")
def tt_0100():
    target.break_on_write("speed_out")
    target.run_until_stop(timeout_s=2)
    expect.stopped_at("Speed_Main")
    expect.true(target.symbol("speed_out")["size"] == 4, "speed_out is 4 bytes")
    expect.value("speed_out", 1)
    target.clear_breakpoints()
    target.call("Speed_Main")
    expect.value("speed_out", 2)
    expect.true(target.read("a", frame=1) == "0", "the caller sees a too")
'''
    assert tt.validate(code) == []
    r = tt.execute(code, sim())
    assert r["verdict"] == "passed", r
    assert [s["call"] for s in r["steps"]][:3] == ["reset", "target.break_on_write",
                                                   "target.run_until_stop"]


def test_winidea_bridge_makes_the_sdk_calls_for_the_new_tools():
    calls = []

    class Value:
        def __init__(self, text): self.text = text
        def getResult(self): return self.text

    class Info:
        def getAddress(self): return 0x20001000
        def getSizeMAUs(self): return 4
        def toString(self): return "uint32_t"

    class FakeIC:
        ACCESS_OK = 1

        class IConnectDebug:
            fRealTime, fMonitor, gafExpression = 1, 2, 0
            bHW_accRD, bHW_accWR, bHW_accRW, bHW_SizeDefault = 10, 11, 12, 0

        class CBreakpointController:
            def __init__(self, _): pass
            def setHWBP(self, *args): calls.append(("setHWBP", args))
            def deleteAllHWBP(self): calls.append(("deleteAllHWBP",))

        class CDebugFacade:
            def __init__(self, _): pass
            def deleteAll(self): calls.append(("deleteAll",))
            def evaluate(self, flags, expr): return Value(f"7 ({expr})")

        class CExecutionController:
            def __init__(self, _): pass
            def call(self, *args):
                calls.append(("call", args))
                return "42"

        class CDataController:
            def __init__(self, _): pass
            def readMemory(self, flags, area, address, n, per):
                return [0xDE, 0xAD] + [FakeIC.ACCESS_OK] * 2 if address == 0x100 else [0, 0, 0, 0]
            def readRegister(self, flags, name): return Value("0x1000")

        class CDataController2:
            def __init__(self, _): pass
            def setStackFrameContext(self, flags, frame): calls.append(("frame", frame))

        class CAddressController:
            def __init__(self, _): pass
            def getSymbolInfo(self, flags, name): return Info()

        class CLoaderController:
            def __init__(self, _): pass
            def verifyDownload(self): calls.append(("verifyDownload",))

        class CSessionCtrl:
            def __init__(self, _): pass
            def begin_program(self): calls.append(("begin_program",))

        class StrVector(list):
            def push_back(self, v): self.append(v)

    b = br.WinIdeaBridge(sdk=FakeIC)
    b.cmgr = object()
    b.dbg, b.exe, b.bpc = (FakeIC.CDebugFacade(None), FakeIC.CExecutionController(None),
                           FakeIC.CBreakpointController(None))

    b.set_data_breakpoint("speed_out", "write")
    assert calls[-1] == ("setHWBP", (11, 0, 0, True, "speed_out", 0))
    b.clear_breakpoints()
    assert calls[-2:] == [("deleteAll",), ("deleteAllHWBP",)]

    assert b.read_frame("arg", 2) == "7 (arg)"
    assert [c for c in calls if c[0] == "frame"] == [("frame", 2), ("frame", 0)]
    assert b.symbol_info("speed_out") == {"name": "speed_out", "address": "0x20001000",
                                          "size": 4, "type": "uint32_t"}
    assert b.read_memory(0x100, 2) == b"\xde\xad"
    with pytest.raises(br.TargetError):
        b.read_memory(0x200, 2)                   # the access bytes say unreadable
    assert b.read_register("PC") == "0x1000"
    assert "matches" in b.verify_image() and calls[-1] == ("verifyDownload",)
    assert b.call_function("Speed_Get", [1, 2]) == "42"
    assert calls[-1] == ("call", ("Speed_Get", "1", "2"))
    b.call_function("f", [1, 2, 3, 4])
    assert calls[-1] == ("call", ("f", ["1", "2", "3", "4"]))
    b.flash()
    assert calls[-1] == ("begin_program",)


def test_ai_tools_for_data_breakpoints_symbols_calls_and_flash():
    ex, b, log = _ai()
    assert "stops on write" in ex.execute("target_set_data_breakpoint",
                                          {"variable": "speed_out"})
    assert "Speed_Main" in ex.execute("target_run_until_stop", {})
    assert ex.execute("target_read", {"expr": "a", "frame": 1}) == "a (frame 1) = 0"
    assert '"type": "int"' in ex.execute("target_symbol_info", {"name": "speed_out"})
    assert ex.execute("target_symbol_info", {"name": "nope"}).startswith("ERROR")
    assert ex.execute("target_read_register", {"name": "PC"}).startswith("PC = 0x")
    assert ex.execute("target_read_memory", {"address": "0x100", "size": 4}).startswith("ERROR")
    assert "no image" in ex.execute("target_verify_image", {})

    # Calling a function and flashing each need their own switch.
    assert ex.execute("target_call_function", {"function": "Speed_Main"}).startswith("ERROR")
    assert ex.execute("target_flash", {}).startswith("ERROR")
    assert "flash" not in b.log
    ex.allow_writes = ex.allow_flash = True
    assert "returned" in ex.execute("target_call_function", {"function": "Speed_Main"})
    assert "programmed" in ex.execute("target_flash", {}) and "flash" in b.log
    assert [e["tool"] for e in log][-2:] == ["target_call_function", "target_flash"]

    ex.allow_writes = False
    code = GOOD.replace('target.write("a", 5)', 'target.call("Speed_Main")')
    assert ex.execute("target_try_test", {"code": code}).startswith("ERROR")


def test_the_prompt_says_whether_flashing_is_allowed():
    from Application_Logic import Logic_AI_Target_Tools as at
    assert "Flashing is NOT allowed" in at.system_prompt()
    assert "Flashing is ALLOWED" in at.system_prompt(allow_flash=True)


# ----------------------------------------------------------------------
# Breakpoints by line text, and on lines without code
# ----------------------------------------------------------------------
SOURCE = """\
#include "speed.h"

void Speed_Main(void)
{
    /* if (a == B) decides */
    uint8 x;
    if (a == B)
    {
        done = TRUE;
    }
    Com_SendSignal();
    done = TRUE;
}

void Speed_Off(void)
{
    Com_SendSignal();
    off = TRUE;
}
""".splitlines()
# line: address of its code (lines that aren't here have none)
CODE = {3: 0x100, 7: 0x104, 9: 0x108, 11: 0x10C, 12: 0x110, 13: 0x114,
        15: 0x118, 17: 0x11C, 18: 0x120, 19: 0x124}
FUNCS = {"Speed_Main": (3, 0x100, 0x18), "Speed_Off": (15, 0x118, 0x10)}


def _line_sdk(missing="empty", code=True, sizes=True, regex=True, source=SOURCE, at=CODE,
              local="src/speed.c", funcs=FUNCS):
    """An SDK that looks lines up in ``source``; ``at`` has the addresses of the lines
    with code. missing: how it reports a text that isn't there ("empty" result,
    "raise", or "wrap" around to the file's start). local: the file name searches
    give; addresses are known for src/speed.c only."""
    bps = []

    class Loc:
        def __init__(self, line, file=local): self.line, self.file = line, file
        def getFileName(self): return self.file if self.line else ""
        def getLineNumber(self): return self.line

    class IC:
        class IConnectDebug:
            fMonitor = gafExpression = 0

        class CDebugFacade:
            def __init__(self, _): pass
            def setBP(self, *args): bps.append(args)

        class CLineDescription:
            E_RESOURCE_FUNCTION, E_RESOURCE_FILE, E_SEARCH_ANY = 1, 2, 3
            E_MATCH_PLAIN, E_MATCH_REG_EX = 4, 5
            def __init__(self, *args): self.args = args

        class CAddressController:
            def __init__(self, _): pass

            def getSourceLocation(self, d):
                kind, name, start, search, count, _where, how, text, offset = d.args
                assert (count, offset) == (0, 0)
                first = start if kind == 2 else funcs[name][0] + start
                if not search:
                    return Loc(first)
                order = list(range(first, len(source) + 1))
                if missing == "wrap":
                    order += range(1, first)
                for n in order:
                    if how == 5 and regex and re.fullmatch(text, source[n - 1]):
                        return Loc(n)
                    if how == 4 and text in source[n - 1]:
                        return Loc(n)
                if missing == "raise":
                    raise RuntimeError("pattern not found")
                return Loc(0)

            def getSymbolInfo(self, _flags, name):
                if name not in funcs:
                    raise RuntimeError("unknown symbol")

                class Info:
                    def getAddress(self): return funcs[name][1]
                    def getSizeMAUs(self): return funcs[name][2] if sizes else 0
                return Info()

            def getSourceLineAtAddress(self, address):
                return Loc(next((n for n, a in at.items() if a == address), 0), "src/speed.c")

            if code:
                def getAddressOfSourceLine(self, file, line):
                    a = at.get(line, []) if file == "src/speed.c" else []
                    return a if isinstance(a, list) else [a]

    b = br.WinIdeaBridge(sdk=IC)
    b.cmgr, b.dbg = object(), IC.CDebugFacade(None)
    return b, bps


@pytest.mark.parametrize("missing", ["empty", "raise", "wrap"])
def test_winidea_finds_a_line_by_its_text(missing):
    b, bps = _line_sdk(missing)
    # The comment with the same text comes first, but has no code.
    assert b.set_breakpoint("Speed_Main", text="  if (a == B) ") == "src/speed.c:7"
    assert b.set_breakpoint("Speed_Main", "Com_SendSignal();") == "src/speed.c:11"
    assert b.set_breakpoint("Speed_Off", "Com_SendSignal();") == "src/speed.c:17"
    assert b.set_breakpoint("src/speed.c", text="off = TRUE") == "src/speed.c:18"
    assert bps == [(7, "src/speed.c"), (11, "src/speed.c"), (17, "src/speed.c"), (18, "src/speed.c")]


@pytest.mark.parametrize("missing", ["empty", "raise", "wrap"])
def test_a_text_must_fit_one_line_with_code(missing):
    b, bps = _line_sdk(missing)
    for where, text, says in [("Speed_Main", "done = TRUE", "2 lines in Speed_Main: 9, 12"),
                              ("Speed_Main", "uint8 x", "speed.c:6 has no code.*3, 7"),
                              ("Speed_Main", "off = TRUE", "No line with code"),
                              ("src/speed.c", "Com_SendSignal", "11, 17"),
                              ("Speed_Main", "not there", "not there"),
                              ("Nope", "x", "Nope")]:
        with pytest.raises(br.TargetError, match=says):
            b.set_breakpoint(where, text=text)
    assert bps == []


def test_a_line_without_code_names_the_nearest():
    b, bps = _line_sdk()
    with pytest.raises(br.TargetError, match=r"no code.*: 3, 7"):
        b.set_breakpoint("src/speed.c", 5)
    b.set_breakpoint("src/speed.c", 7)
    # A file winIDEA doesn't know under this name can't be checked, so it decides.
    b.set_breakpoint("speed_other.c", 5)
    b.set_breakpoint("Speed_Main")
    assert bps == [(7, "src/speed.c"), (5, "speed_other.c"), ("Speed_Main",)]


def test_a_place_that_cannot_be_confirmed_is_refused():
    b, bps = _line_sdk(code=False)                # no addresses of lines
    for text in ("Com_SendSignal", "if (a == B)", "off = TRUE"):
        with pytest.raises(br.TargetError):
            b.set_breakpoint("Speed_Main", text)
    b, bps = _line_sdk(regex=False)               # no end of the function
    with pytest.raises(br.TargetError, match="can't tell where Speed_Main ends"):
        b.set_breakpoint("Speed_Main", "if (a == B)")
    assert bps == []
    b, bps = _line_sdk(code=False)
    b.set_breakpoint("src/speed.c", 5)            # the user's own line: winIDEA decides
    assert bps == [(5, "src/speed.c")]
    b, bps = _line_sdk()
    del b.ic.CLineDescription
    with pytest.raises(br.TargetError, match="can't do that"):
        b.set_breakpoint("Speed_Main", "if (a == B)")


def test_the_closing_brace_ends_the_function():
    b, bps = _line_sdk(sizes=False)
    assert b.set_breakpoint("Speed_Main", "Com_SendSignal();") == "src/speed.c:11"
    for text, says in (("off = TRUE", "No line with code"), ("done = TRUE", "9, 12")):
        with pytest.raises(br.TargetError, match=says):
            b.set_breakpoint("Speed_Main", text)


def test_optimised_code():
    # Speed_Off is inlined into Speed_Main; line 9 has its only code elsewhere.
    b, bps = _line_sdk(at={**CODE, 9: 0x900, 17: [0x11C, 0x10D], 18: [0x120, 0x10E]})
    assert b.set_breakpoint("Speed_Main", "Com_SendSignal();") == "src/speed.c:11"
    with pytest.raises(br.TargetError, match="No line with code"):
        b.set_breakpoint("Speed_Main", "off = TRUE")
    with pytest.raises(br.TargetError, match="9, 12"):
        b.set_breakpoint("Speed_Main", "done = TRUE")


def test_short_functions_and_tables():
    source = ["void Speed_Main(void) { x = 1; }", "void Speed_Off(void)", "{", "    off = 1;",
              "    static const uint8 t[] = {", "        1", "};", "    off = 1;", "    y = 2;", "}"]
    b, bps = _line_sdk(source=source, at={1: 0x100, 2: 0x118, 4: 0x11C, 8: 0x120, 9: 0x124, 10: 0x126},
                       funcs={"Speed_Main": (1, 0x100, 0x18), "Speed_Off": (2, 0x118, 0x10)})
    assert b.set_breakpoint("Speed_Main", "x = 1;") == "src/speed.c:1"
    assert b.set_breakpoint("Speed_Off", "y = 2;") == "src/speed.c:9"
    for where, text, says in (("Speed_Main", "y = 2;", "No line"), ("Speed_Off", "off = 1;", "4, 8")):
        with pytest.raises(br.TargetError, match=says):
            b.set_breakpoint(where, text)


def test_a_far_line_does_not_make_the_file_unknown():
    b, bps = _line_sdk(at={**CODE, 700: 0x900})
    b.set_breakpoint("src/speed.c", 400)           # too far from any code to tell
    with pytest.raises(br.TargetError, match="no code"):
        b.set_breakpoint("src/speed.c", 5)


def test_the_programs_name_of_the_file_is_used():
    b, bps = _line_sdk(local="C:/work/Speed.c")
    assert b.set_breakpoint("Speed_Main", "Com_SendSignal();") == "src/speed.c:11"
    assert b.set_breakpoint("src/speed.c", text="off = TRUE") == "src/speed.c:18"
    b, bps = _line_sdk(local="C:/work/other.c")
    with pytest.raises(br.TargetError, match="no code for a file of that name"):
        b.set_breakpoint("Speed_Main", "Com_SendSignal();")
    assert bps == []


def test_a_text_on_very_many_lines_is_refused():
    source = ["void Speed_Main(void)", "x = 1;"] + ["/* x = 1; */"] * 60 + ["x = 1;", "}"]
    b, bps = _line_sdk(source=source, at={1: 0x90, 2: 0x100, 63: 0x104})
    with pytest.raises(br.TargetError, match="more than 50 lines"):
        b.set_breakpoint("src/speed.c", text="x = 1;")
    # A long stretch without code doesn't hide that the file is known.
    with pytest.raises(br.TargetError, match="no code"):
        b.set_breakpoint("src/speed.c", 32)
    assert bps == []


def test_file_and_function_names():
    b, bps = _line_sdk()
    for args in (("startup.850", 42), ("a.tpp", 4), ("odd.ext", 4), ('"src/speed.c"#Speed_Main',)):
        b.set_breakpoint(*args)
    assert bps == [(42, "startup.850"), (4, "a.tpp"), (4, "odd.ext"), ('"src/speed.c"#Speed_Main',)]


@pytest.mark.parametrize("args", [("speed.c",), ("Speed_Main", 5), ("speed.c", 5, "x"),
                                  ("Speed_Main", "a", "b"), ("Speed_Main", None, " "),
                                  ("Speed_Main", None, "a\nb")])
def test_unclear_places_are_refused(args):
    for b in (_line_sdk()[0], sim()):
        with pytest.raises(br.TargetError):
            b.set_breakpoint(*args)


def test_a_script_breaks_on_line_text():
    code = GOOD.replace('target.break_at("speed.c", 123)',
                        'target.break_at("Speed_Main", text="if (a == 5)")')
    assert code != GOOD and tt.validate(code) == []
    r = tt.execute(code, sim())
    assert r["verdict"] == tt.VERDICT_PASSED, r["message"]
    step = next(s for s in r["steps"] if s["call"] == "target.break_at")
    assert step["args"] == ["Speed_Main", "if (a == 5)"] and step["result"] == "speed.c:123"
    assert "Speed_Main" in tt.referenced_functions(code)

    for place, ok in [('"Com_SendSignal", text="nope"', None),
                      ('"Speed_Main", text="Com_SendSignal"', True),
                      ('"Speed_Main", "speed_out ="', False)]:
        r = tt.execute("from target_tests import test, target, expect\n\n@test(id='T')\n"
                       f"def t():\n    expect.not_reached({place})\n", sim())
        assert r["verdict"] == {None: tt.VERDICT_ERROR, True: tt.VERDICT_PASSED,
                                False: tt.VERDICT_FAILED}[ok], (place, r["message"])


def _run(*body, a=0):
    b = br.SimulatedTarget({**br.DEMO_PROGRAM, "variables": {"a": a, "speed_out": 0}})
    b.connect()
    return tt.execute("from target_tests import test, target, expect\n\n@test(id='T')\ndef t():\n"
                      + "".join(f"    {ln}\n" for ln in body), b)


def test_not_reached_is_not_disturbed_by_other_breakpoints():
    for place in ('"Com_SendSignal"', '"Speed_Main", text="Com_SendSignal"', '"speed.c", 124'):
        for a, verdict in ((0, tt.VERDICT_PASSED), (5, tt.VERDICT_FAILED)):
            for first in ('target.break_at("Os_Task10ms")', "x = 1"):
                r = _run(first, f"expect.not_reached({place}, timeout_s=0.2)", a=a)
                assert r["verdict"] == verdict, (place, a, first, r["message"])
    # The others are back afterwards, also when the place is refused.
    r = _run('target.break_at("Speed_Main")', 'expect.not_reached("Com_SendSignal", timeout_s=0.2)',
             "target.run_until_stop()", 'expect.stopped_at("Speed_Main")')
    assert r["verdict"] == tt.VERDICT_PASSED, r["message"]
    r = _run('expect.not_reached("speed.c", 124, timeout_s=0.2)',
             'expect.not_reached("speed.c", 126, timeout_s=0.2)')
    assert [e["ok"] for e in r["expectations"]] == [True, False]


def test_a_refused_place_names_its_own_line():
    r = _run('target.break_at("Speed_Main")', "x = 1", 'expect.not_reached("Speed_Main", text="nope")')
    assert r["verdict"] == tt.VERDICT_ERROR and r["message"].startswith("line 7:")
    assert _run('expect.not_reached("Speed.c", 120, timeout_s=0.2)')["verdict"] == tt.VERDICT_FAILED
    assert _run('expect.not_reached("spede.c", 120, timeout_s=0.2)')["verdict"] == tt.VERDICT_ERROR


def test_ai_is_told_how_to_wait():
    ex, _b, _log = _ai()
    assert "target_run_until_stop" in ex.execute("target_wait", {"seconds": 1})


def test_ai_sets_breakpoints_by_text():
    ex, b, _log = _ai()
    # Some models fill in every field.
    assert "speed.c:123" in ex.execute("target_set_breakpoint", {
        "location": "Speed_Main", "line": 0, "text": "if (a == 5)"})
    assert b.breakpoints == [("speed.c", 123)]
    assert "123, 126" not in ex.execute("target_set_breakpoint", {"location": "speed.c", "line": 126, "text": ""})
    assert "nearest" in ex.execute("target_set_breakpoint", {"location": "speed.c", "line": 122})
