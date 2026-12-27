"""
Overnight queue: entries run one after another without anyone there, a failure
never stops the others, and the run ends when it was told to.
"""
import datetime
import json
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.abspath("src"))

from fastapi.testclient import TestClient

from Application_Logic import Logic_AI_Providers as providers
from Application_Logic import Logic_AI_Queue as q
from backend.app import create_app
from Tests.test_helpers import make_project_db
from Tests.test_target_tests import GOOD

TOKEN = "queue-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCH_CHAT_HISTORY_DIR", str(tmp_path / "chats"))
    monkeypatch.setenv("ARCHVALIDATOR_CONFIG_DIR", str(tmp_path / "cfg"))
    return q.Queue("k")


def _stop(**kw):
    return q.StopSignal(kw.pop("cancel", None) or threading.Event(), kw.pop("stop_at", None),
                        kw.pop("max_credits", None), **kw)


def _states(queue):
    return [i["status"] for i in queue.read()["items"]]


def _begin(queue, start=None):
    queue.begin(start, None, None)


# -- the queue -------------------------------------------------------------
def test_one_failure_doesnt_stop_the_others(queue):
    for n in range(3):
        queue.add(q.TARGET, f"t{n}", {"n": n})
    _begin(queue)

    def work(item, stop, log):
        log(f"working on {item['title']}")
        if item["params"]["n"] == 1:
            raise ValueError("broken")
        return {"status": q.DONE, "answer": item["title"]}
    q.run_queue(queue, work, _stop())
    d = queue.read()
    assert _states(queue) == [q.DONE, q.FAILED, q.DONE]
    assert d["items"][1]["error"] == "broken" and d["items"][2]["answer"] == "t2"
    assert d["items"][0]["log"] == ["working on t0"] and d["run"]["status"] == q.DONE


def test_work_added_while_it_runs_is_done_too(queue):
    queue.add(q.TARGET, "a", {})
    _begin(queue)

    def work(item, stop, log):
        if item["title"] == "a":
            queue.add(q.TARGET, "b", {})
        return {"status": q.DONE}
    q.run_queue(queue, work, _stop())
    assert _states(queue) == [q.DONE, q.DONE]


def test_a_server_that_comes_back_costs_nothing(queue):
    queue.add(q.TARGET, "a", {})
    _begin(queue)
    tries = []

    def work(item, stop, log):
        tries.append(1)
        if len(tries) < 3:
            raise providers.AIGenerationError("connection refused")
        return {"status": q.DONE, "error": ""}
    q.run_queue(queue, work, _stop(), retry_after=(0, 0, 0))
    (i,) = queue.read()["items"]
    assert i["status"] == q.DONE and len(tries) == 3 and not i["error"]


@pytest.mark.parametrize("error", [providers.AIAuthError("no key"), ValueError("bug"),
                                   providers.AIContextTooLong("too long")])
def test_what_wont_pass_isnt_tried_again(queue, error):
    queue.add(q.TARGET, "a", {})
    _begin(queue)
    tries = []

    def work(item, stop, log):
        tries.append(1)
        raise error
    q.run_queue(queue, work, _stop(), retry_after=(0, 0))
    assert len(tries) == 1 and _states(queue) == [q.FAILED]


def test_only_the_missing_part_is_tried_again(queue):
    queue.add(q.GENERATE, "a", {"test_case_ids": [1, 2, 3]})
    _begin(queue)
    asked = []

    def work(item, stop, log):
        asked.append(item["params"]["test_case_ids"])
        if len(asked) == 1:
            return {"status": q.PARTLY, "result": "2 written", "error": "3: x", "retry": True,
                    "retry_params": {"test_case_ids": [3]}}
        raise providers.AIGenerationError("still down")
    q.run_queue(queue, work, _stop(), retry_after=(0,))
    (i,) = queue.read()["items"]
    assert asked == [[1, 2, 3], [3]]
    assert i["status"] == q.PARTLY and i["result"] == "2 written" and "still down" in i["error"]


def test_it_stops_at_the_credit_limit(queue):
    for n in range(3):
        queue.add(q.TARGET, f"t{n}", {})
    _begin(queue)
    stop = _stop(max_credits=5)

    def work(item, s, log):
        s.credits += 3
        return {"status": q.DONE}
    q.run_queue(queue, work, stop)
    d = queue.read()
    assert _states(queue) == [q.DONE, q.DONE, q.WAITING]
    assert "limit of 5 credits" in d["run"]["note"] and d["run"]["credits"] == 6


def test_it_stops_at_the_time_to_stop_even_in_the_middle(queue):
    queue.add(q.TARGET, "a", {})
    queue.add(q.TARGET, "b", {})
    _begin(queue)
    stop = _stop()

    def work(item, s, log):
        stop.stop_at = q.now() + datetime.timedelta(seconds=1)     # from now, on a busy computer too
        while not s.is_set():
            time.sleep(0.02)
        raise providers.AIStopped()
    q.run_queue(queue, work, stop)
    d = queue.read()
    assert _states(queue) == [q.STOPPED, q.WAITING] and "the time to stop" in d["items"][0]["error"]


def test_it_waits_for_the_start_and_can_be_stopped_meanwhile(queue):
    queue.add(q.TARGET, "a", {})
    start = q.now() + datetime.timedelta(hours=5)
    _begin(queue, start)
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    began = time.monotonic()
    q.run_queue(queue, lambda *a: pytest.fail("too early"), _stop(cancel=cancel), start_at=start)
    assert time.monotonic() - began < 3 and _states(queue) == [q.WAITING]


def test_a_run_whose_app_was_closed_gives_its_entry_back(queue):
    queue.add(q.TARGET, "a", {})
    _begin(queue)
    queue.update(queue.read()["items"][0]["id"], status=q.RUNNING)
    with pytest.raises(ValueError, match="already running"):
        _begin(queue)
    old = q.iso(q.now() - datetime.timedelta(seconds=q.DEAD_AFTER + 5))
    queue.change(lambda d: d["run"].update(beat=old))
    d = queue.view()
    assert d["run"]["status"] == q.STOPPED and "app was closed" in d["run"]["note"]
    assert _states(queue) == [q.WAITING]
    _begin(queue)


def test_the_file_is_encrypted_and_a_damaged_one_is_kept(queue):
    queue.add(q.TARGET, "secret question", {"prompt": "secret question"})
    assert b"secret" not in queue.path.read_bytes()
    queue.path.write_bytes(b"garbage")
    assert queue.view()["items"] == [] and queue.path.with_suffix(".unreadable").exists()


def test_clock_times():
    at = datetime.datetime(2026, 12, 27, 23, 0)
    assert q.next_time("22:30", at) == datetime.datetime(2026, 12, 28, 22, 30)
    assert q.next_time("23:30", at) == datetime.datetime(2026, 12, 27, 23, 30)
    assert q.next_time("", at) is None
    for bad in ("25:00", "x", "7"):
        with pytest.raises(ValueError):
            q.next_time(bad, at)


def test_the_report(queue):
    queue.add(q.TARGET, "Is it called?", {})
    queue.add(q.GENERATE, "Windows", {})
    ids = [i["id"] for i in queue.read()["items"]]
    queue.update(ids[0], status=q.DONE, answer="Yes.", usage={"input_tokens": 1200, "output_tokens": 5},
                 tests=[{"key": "TT-1", "title": "Reached", "what": "new draft"}])
    text = q.report(queue.read(), "Proj")
    for part in ("# Overnight results: Proj", "1 done, 1 not started.", "## 1. Is it called?", "Yes.",
                 "- TT-1 Reached: new draft", "1.2k in"):
        assert part in text


# -- through the API -------------------------------------------------------
HLT = """# Test Case Design - Win

## Test Case: TC_1 First
**Given** a

## Test Case: TC_2 Second
**Given** b
"""


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCH_CHAT_HISTORY_DIR", str(tmp_path / "chats"))
    monkeypatch.setenv("ARCHVALIDATOR_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("ARCH_PREFS_FILE", str(tmp_path / "prefs.json"))
    monkeypatch.setattr(type(providers.get_provider("ollama")), "is_configured", lambda self: True)
    monkeypatch.setattr(providers, "context_window", lambda *a, **k: 32768)
    monkeypatch.setattr(q, "RETRY_AFTER", ())
    path = str(tmp_path / "p.arch")
    make_project_db(path, layout=[("TC. ID", "Static Text", True)],
                    models=[{"name": "Win", "status": "In Work", "rows": []}],
                    releases=[{"name": "R1", "description": "", "rows": []}]).close()
    (tmp_path / "hlt.md").write_text(HLT, encoding="utf-8")
    with TestClient(create_app(token=TOKEN)) as c:
        c.post("/api/project/open", json={"path": path, "mode": "exclusive"}, headers=AUTH)
        c.put("/api/target-tests/config/target", json={"kind": "simulator"}, headers=AUTH)
        c.folder = tmp_path
        yield c


def _post(c, url, body=None, code=200):
    r = c.post(f"/api/ai-queue{url}", json=body if body is not None else {}, headers=AUTH)
    assert r.status_code == code, r.text
    return r.json()


def _finish(c, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        d = c.get("/api/ai-queue", headers=AUTH).json()
        if d["run"].get("status") in (q.DONE, q.STOPPED):
            return d
        time.sleep(0.05)
    raise AssertionError(json.dumps(d)[:2000])


ASK = {"provider_id": "ollama", "model": "m"}


def test_a_night_of_work(client, monkeypatch):
    seen = []

    def model(provider_id, model, messages, tools, tool_executor=None, system_prompt="",
              on_usage=None, on_tool_call=None, **kw):
        seen.append({"system": system_prompt, "tools": {t.name for t in tools}, "ask": messages})
        on_usage({"input_tokens": 100, "output_tokens": 10, "credits": 0.5})
        if "target_reset" in seen[-1]["tools"]:
            on_tool_call("save_target_test", {"code": "x"})
            assert "Saved as draft" in tool_executor("save_target_test", {"code": GOOD, "model": "Win"})
            assert tool_executor("target_flash", {}).startswith("ERROR")
            return "It is reached."
        return "1. Do it"
    monkeypatch.setattr(providers, "generate_with_tools", model)

    cases = client.post("/api/ai/parse-hlt", json={"file_path": str(client.folder / "hlt.md")},
                        headers=AUTH).json()["test_cases"]
    _post(client, "/items", {"kind": "generate", "title": "Win designs", "params": {
        **ASK, "hlt_path": str(client.folder / "hlt.md"), "test_case_ids": [c["id"] for c in cases]}})
    d = _post(client, "/items", {"kind": "target", "title": "Reached?", "params": {
        **ASK, "prompt": "Is it reached?", "allow_target_flash": True}})
    assert [i["status"] for i in d["items"]] == ["waiting", "waiting"]
    _post(client, "/start", {})
    d = _finish(client)
    first, second = d["items"]
    assert (first["status"], second["status"]) == ("done", "done"), d
    assert "2 test design(s) written" in first["result"] and first["usage"]["credits"] == 1.0
    assert second["answer"] == "It is reached."
    assert [(t["key"], t["what"]) for t in second["tests"]] == [("TT-0042", "new draft")]
    assert "Nobody can answer" in seen[-1]["system"] and seen[-1]["ask"][0]["content"] == "Is it reached?"
    assert d["run"]["credits"] == 1.5
    path = _post(client, "/report")["path"]
    with open(path, encoding="utf-8") as f:
        assert "It is reached." in f.read()

    # A finished entry can go again; the rest is cleared away.
    d = _post(client, f"/items/{second['id']}/again")
    assert d["items"][1]["status"] == "waiting" and "answer" not in d["items"][1]
    assert [i["id"] for i in _post(client, "/clear")["items"]] == [second["id"]]


def test_the_project_stays_open_until_the_queue_is_stopped(client):
    _post(client, "/start", {}, code=409)                       # nothing in it
    _post(client, "/items", {"kind": "target", "title": "x", "params": {**ASK, "prompt": "x"}})
    clock = (datetime.datetime.now() + datetime.timedelta(hours=3)).strftime("%H:%M")
    d = _post(client, "/start", {"start_at": clock, "stop_at": clock})
    assert d["run"]["status"] == "waiting" and d["run"]["stop_at"] > d["run"]["start_at"]
    _post(client, "/start", {}, code=409)
    r = client.post("/api/project/close", headers=AUTH)
    assert r.status_code == 409 and "overnight queue" in r.json()["detail"]
    _post(client, "/stop")
    assert _finish(client)["items"][0]["status"] == "waiting"
    deadline = time.monotonic() + 5
    while client.post("/api/project/close", headers=AUTH).status_code != 200:
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_only_approved_target_tests_run_unattended(client, monkeypatch):
    def model(*a, tool_executor=None, **kw):
        tool_executor("save_target_test", {"code": GOOD.replace("TT-0042", "TT-0099"), "model": "Win"})
        return "ok"
    monkeypatch.setattr(providers, "generate_with_tools", model)
    r = client.post("/api/target-tests", json={"code": GOOD}, headers=AUTH)
    assert r.status_code == 200, r.text
    _post(client, "/items", {"kind": "target", "title": "x", "params": {**ASK, "prompt": "x"}})
    _post(client, "/start")
    draft = _finish(client)["items"][0]["tests"][0]["id"]
    _post(client, "/clear")
    _post(client, "/items", {"kind": "target_run", "title": "Run",
                             "params": {"test_ids": [r.json()["id"], draft]}})
    _post(client, "/items", {"kind": "target_run", "title": "Drafts", "params": {"test_ids": [draft]}})
    deadline = time.monotonic() + 5
    while client.post("/api/ai-queue/start", json={}, headers=AUTH).status_code != 200:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    mixed, drafts = _finish(client, 40)["items"]
    assert mixed["status"] == "partly" and "1 test(s) weren't run" in mixed["error"], mixed
    assert [(t["key"], t["what"].split()[0]) for t in mixed["tests"]] == [("TT-0042", "passed")]
    assert "TT-0099" in " ".join(mixed["log"])
    assert drafts["status"] == "failed" and "approved" in drafts["error"]


def test_incomplete_entries_are_refused(client):
    _post(client, "/items", {"kind": "target", "title": "x", "params": ASK}, code=409)
    _post(client, "/items", {"kind": "flash", "title": "x", "params": {}}, code=422)


def test_a_file_that_cant_be_read_right_now_loses_nothing(queue, monkeypatch):
    from pathlib import Path
    queue.add(q.TARGET, "a", {})
    monkeypatch.setattr(q.time, "sleep", lambda s: None)
    real, left = Path.read_bytes, [3]

    def busy(self):
        if self.suffix == ".aiqueue" and left[0]:
            left[0] -= 1
            raise PermissionError("in use")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", busy)
    queue.add(q.TARGET, "b", {})
    assert len(queue.read()["items"]) == 2
    left[0] = 99
    with pytest.raises(PermissionError):
        queue.add(q.TARGET, "c", {})
    left[0] = 0
    assert len(queue.read()["items"]) == 2


@pytest.mark.parametrize("write", ['target.write("a", 5)', 'target .write("a", 5)', 'target.call("f")',
                                   'target\\\n    .call("f")'])
def test_a_script_cant_write_when_writes_are_off(write, monkeypatch):
    from Application_Logic import Logic_WinIdea_Bridge as br
    from Application_Logic.Logic_AI_Target_Tools import TargetToolExecutor
    b = br.SimulatedTarget(br.DEMO_PROGRAM)
    b.connect()
    touched = []
    for name in ("write", "call_function"):
        monkeypatch.setattr(b, name, lambda *a, _n=name, **k: touched.append(_n))
    code = GOOD.replace('target.write("a", 5)', write)
    assert code != GOOD or write == 'target.write("a", 5)'
    out = TargetToolExecutor(None, lambda: b).execute("target_try_test", {"code": code})
    assert "memory writes are off" in out and not touched
    TargetToolExecutor(None, lambda: b, allow_writes=True).execute("target_try_test", {"code": code})
    assert touched


# -- found by review -------------------------------------------------------
def test_when_a_run_begins_and_ends():
    def at(day, clock):
        h, m = clock.split(":")
        return datetime.datetime(2026, 12, day, int(h), int(m))
    for now, start, stop, begins, stops in (
            (at(28, "22:03"), "22:00", "07:00", None, at(29, "07:00")),
            (at(28, "18:00"), "22:00", "07:00", at(28, "22:00"), at(29, "07:00")),
            (at(29, "00:30"), "22:00", "07:00", None, at(29, "07:00")),      # after midnight
            (at(28, "22:30"), "20:00", "22:00", at(29, "20:00"), at(29, "22:00")),   # over already
            (at(28, "07:30"), "05:00", "07:00", at(29, "05:00"), at(29, "07:00")),
            (at(28, "22:03"), "22:00", None, None, None),
            (at(28, "12:00"), None, "07:00", None, at(29, "07:00"))):
        assert q.run_window(start, stop, now) == (begins, stops), (now, start, stop)


def _add_many(folder, name, n):
    os.environ["ARCH_CHAT_HISTORY_DIR"] = folder + "/chats"
    os.environ["ARCHVALIDATOR_CONFIG_DIR"] = folder + "/cfg"
    sys.path.insert(0, os.path.abspath("src"))
    from Application_Logic import Logic_AI_Queue as qq
    for i in range(n):
        qq.Queue("k").add(qq.TARGET, f"{name}{i}", {})


def test_two_windows_dont_lose_each_others_changes(queue, tmp_path):
    import multiprocessing as mp
    queue.add(q.TARGET, "first", {})                      # makes the key
    ctx = mp.get_context("spawn")
    both = [ctx.Process(target=_add_many, args=(str(tmp_path), n, 25)) for n in "ab"]
    for p in both:
        p.start()
    for p in both:
        p.join(60)
    assert len(queue.read()["items"]) == 51
    assert not list(queue.path.parent.glob("*.tmp"))


def test_a_busy_file_doesnt_end_the_night(queue, monkeypatch):
    for n in "ab":
        queue.add(q.TARGET, n, {})
    _begin(queue)
    monkeypatch.setattr(q.time, "sleep", lambda s: None)
    real, fail = q.Queue._write, [0]

    def write(self, data):
        if fail[0]:
            fail[0] -= 1
            raise PermissionError("in use")
        real(self, data)
    monkeypatch.setattr(q.Queue, "_write", write)

    def work(item, stop, log):
        fail[0] = 2
        log("x")
        return {"status": q.DONE, "answer": item["title"]}
    q.run_queue(queue, work, _stop())
    assert [i["answer"] for i in queue.read()["items"]] == ["a", "b"]


def test_an_entry_left_running_can_run_again(queue):
    queue.add(q.TARGET, "a", {})
    _begin(queue)
    queue.update(queue.read()["items"][0]["id"], status=q.RUNNING)
    queue.set_run(status=q.DONE)
    _begin(queue)
    assert _states(queue) == [q.WAITING]


def test_a_script_the_ai_tries_stops_when_told(monkeypatch):
    from Application_Logic import Logic_WinIdea_Bridge as br
    from Application_Logic.Logic_AI_Target_Tools import TargetToolExecutor
    b = br.SimulatedTarget(br.DEMO_PROGRAM)
    b.connect()

    def slow(timeout_s):
        time.sleep(min(timeout_s, 0.5))
        return False
    monkeypatch.setattr(b, "wait_until_stopped", slow)
    code = GOOD.replace('    target.write("a", 5)', "    for i in range(1000):\n        target.run_until_stop(timeout_s=60)")
    began = time.monotonic()
    out = json.loads(TargetToolExecutor(None, lambda: b, stop_check=lambda: time.monotonic() > began + 1)
                     .execute("target_try_test", {"code": code}))
    assert out["verdict"] == "stopped" and time.monotonic() - began < 3
    began = time.monotonic()
    out = json.loads(TargetToolExecutor(None, lambda: b, test_timeout_s=1)
                     .execute("target_try_test", {"code": code}))
    assert "time limit" in out["message"] and time.monotonic() - began < 3
    endless = GOOD.replace('    target.write("a", 5)', "    for i in range(10**9):\n        x = i")
    out = TargetToolExecutor(None, lambda: b, test_timeout_s=0.5).execute("target_try_test", {"code": endless})
    assert "time limit" in out or "error" in out


def test_the_queue_and_the_chat_never_share_the_target():
    from backend import target_session as ts
    from backend.state import ProjectError
    cfg = {"kind": "simulator"}
    chat, night = ts.AISession("AI chat"), ts.AISession("overnight queue")
    try:
        with chat.turn():
            chat.get(cfg)
            with pytest.raises(ProjectError, match="AI chat"):
                night.get(cfg)
        chat.close()
        with night.turn():
            night.get(cfg)
            night.get(cfg)                       # its own next tool call
            with pytest.raises(ProjectError, match="overnight queue"):
                chat.get(cfg)
            with pytest.raises(ProjectError, match="overnight queue"):
                ts.LEASE.acquire("test run")
    finally:
        chat.close()
        night.close()
    ts.LEASE.acquire("test run")
    with pytest.raises(ProjectError):
        ts.LEASE.acquire("test run")             # a second run isn't the same one
    ts.LEASE.release("test run")


def test_the_users_answer_isnt_cut_off(monkeypatch):
    from backend import target_session as ts
    from backend.state import ProjectError
    cfg = {"kind": "simulator"}
    try:
        with ts.AI_SESSION.turn():
            backend = ts.AI_SESSION.get(cfg)
            with pytest.raises(ProjectError, match="AI chat"):
                ts.free_target()
            assert ts.AI_SESSION.backend is backend
        ts.free_target()                         # only kept for the next question
        assert ts.AI_SESSION.backend is None and ts.LEASE.holder is None
    finally:
        ts.AI_SESSION.close()


def test_cases_that_moved_are_found_and_missing_ones_are_told(client, monkeypatch):
    monkeypatch.setattr(providers, "generate_with_tools", lambda *a, **k: "1. Do it")
    path = client.folder / "hlt.md"
    ids = [c["id"] for c in client.post("/api/ai/parse-hlt", json={"file_path": str(path)},
                                        headers=AUTH).json()["test_cases"]]
    _post(client, "/items", {"kind": "generate", "title": "x", "params": {
        **ASK, "hlt_path": str(path), "test_case_ids": ids}})
    path.write_text(HLT.replace("## Test Case: TC_2 Second", "## Test Case: TC_9 New\n**Given** c\n\n## Test Case: TC_2 Second")
                    .replace("TC_1 First", "TC_1 Renamed"), encoding="utf-8")
    _post(client, "/start")
    (i,) = _finish(client)["items"]
    assert i["status"] == "partly" and "1 test design(s) written" in i["result"]
    assert "no longer in the design file: TC_1 First" in i["error"]


@pytest.mark.parametrize("quota,limit,status", [([5, 65, 65, 65], 50, "stopped"), ([None, None], 50, "done")])
def test_the_credit_limit_without_a_cost_per_request(client, monkeypatch, quota, limit, status):
    from backend.routers import ai
    monkeypatch.setattr(type(providers.get_provider("copilot")), "is_configured", lambda self: True)
    left = list(quota) * 3
    answer = lambda *a: None if quota[0] is None else {"quotas": {"premium_interactions": {"used": left.pop(0)}}}
    monkeypatch.setattr(ai, "_quota_before", answer)
    monkeypatch.setattr(ai, "_fetch_quota", answer)

    def model(*a, on_usage=None, **k):
        on_usage({"input_tokens": 5, "output_tokens": 1})
        return "1. Do it"
    monkeypatch.setattr(providers, "generate_with_tools", model)
    path = client.folder / "hlt.md"
    ids = [c["id"] for c in client.post("/api/ai/parse-hlt", json={"file_path": str(path)},
                                        headers=AUTH).json()["test_cases"]]
    for n in "ab":
        _post(client, "/items", {"kind": "generate", "title": n, "params": {
            "provider_id": "copilot", "model": "m", "hlt_path": str(path), "test_case_ids": ids}})
    _post(client, "/start", {"max_credits": limit})
    d = _finish(client)
    assert d["run"]["status"] == status
    if status == "stopped":
        # After the first of its two cases.
        assert d["run"]["credits"] == 60 and [i["status"] for i in d["items"]] == ["partly", "waiting"]
    else:
        assert "couldn't be applied" in d["run"]["note"]


def test_a_run_that_breaks_says_so(queue, monkeypatch):
    for n in "ab":
        queue.add(q.TARGET, n, {})
    _begin(queue)
    monkeypatch.setattr(q.time, "sleep", lambda s: None)
    real, broken = q.Queue.next_waiting, [False]

    def read(self):
        if broken[0]:
            raise PermissionError("in use")
        broken[0] = True
        return real(self)
    monkeypatch.setattr(q.Queue, "next_waiting", read)
    with pytest.raises(PermissionError):
        q.run_queue(queue, lambda *a: {"status": q.DONE}, _stop())
    run = queue.read()["run"]
    assert run["status"] == q.STOPPED and "ended early" in run["note"]


def test_a_run_taken_for_dead_after_sleep_shows_as_running_again(queue):
    queue.add(q.TARGET, "a", {})
    _begin(queue)
    (i,) = queue.read()["items"]
    queue.update(i["id"], status=q.RUNNING)
    queue.change(lambda d: d["run"].update(beat=q.iso(q.now() - datetime.timedelta(hours=8))))
    assert queue.view()["run"]["status"] == q.STOPPED           # another window
    queue.alive((q.RUNNING, i["id"]), 1.5)
    d = queue.view()
    assert (d["run"]["status"], d["run"]["note"], _states(queue)) == (q.RUNNING, "", [q.RUNNING])


def test_a_damaged_file_is_never_written_over(queue, monkeypatch):
    from pathlib import Path
    queue.add(q.TARGET, "a", {})
    queue.path.write_bytes(b"damaged")
    monkeypatch.setattr(q.time, "sleep", lambda s: None)

    def busy(self, target):
        raise PermissionError("in use")
    monkeypatch.setattr(Path, "replace", busy)
    with pytest.raises(PermissionError):
        queue.add(q.TARGET, "b", {})
    assert queue.path.read_bytes() == b"damaged"


def test_a_stopped_second_try_keeps_the_first_ones_result(queue):
    from backend import ai_queue as work

    class Jobs:
        tries = 0

        def handler(self, _kind):
            def run(params, progress, cancel):
                Jobs.tries += 1
                first = Jobs.tries == 1
                return {"cases": int(first), "done_ids": ["1:a"] if first else [], "found_ids": params["test_case_ids"],
                        "failed": [{"title": "b", "error": "x"}] if first else [],
                        "output_path": "/x/Win.md" if first else None}
            return run
    queue.add(q.GENERATE, "g", {"provider_id": "ollama", "model": "m", "test_case_ids": ["1:a", "2:b"]})
    _begin(queue)
    old = work._require_provider
    work._require_provider = lambda item: None
    try:
        q.run_queue(queue, lambda i, s, log: work._generate(None, Jobs(), i, s, log), _stop(), retry_after=(0,))
    finally:
        work._require_provider = old
    (i,) = queue.read()["items"]
    assert i["status"] == q.PARTLY and "1 test design(s) written to `/x/Win.md`" in i["result"]


def _cfg(monkeypatch, backend):
    from backend import target_session as ts
    monkeypatch.setattr(ts, "make_backend", lambda config: backend)
    monkeypatch.setattr(ts, "summarize_checks", lambda c: {"ok": True, "checks": [], "message": ""})
    monkeypatch.setattr(ts, "_log_checks", lambda *a: None)
    return ts


class HangingTarget:
    kind = "winidea"
    calls = []

    def checks(self):
        return []

    def run(self):
        self.calls.append("run")
        threading.Event().wait(60)

    def clear_breakpoints(self):
        self.calls.append("clear")

    def close(self):
        self.calls.append("close")


def test_a_hanging_winidea_doesnt_hold_the_queue(monkeypatch):
    b = HangingTarget()
    ts = _cfg(monkeypatch, b)
    monkeypatch.setattr(ts.WatchedTarget, "AFTER_STOP", 0.5)
    session, stop = ts.AISession("overnight queue"), threading.Event()
    threading.Timer(0.3, stop.set).start()
    began = time.monotonic()
    with session.turn(stop.is_set):
        target = session.get({"kind": "winidea"})
        assert target.kind == "winidea"
        with pytest.raises(ts.TargetError, match="didn't answer"):
            target.run()
        with pytest.raises(ts.TargetError):
            target.run()                         # not asked again
    session.close()
    assert time.monotonic() - began < 5 and ts.LEASE.holder is None and b.calls == ["run"]
    # Without a stop, the time limit for a call ends it.
    monkeypatch.setattr(ts.WatchedTarget, "LIMIT", 0.5)
    with pytest.raises(ts.TargetError, match="didn't answer"):
        session.get({"kind": "winidea"}).run()
    session.close()


def test_the_entry_has_the_target_from_its_start(client, monkeypatch):
    """A question in the chat while the entry still reads the code."""
    from backend import target_session as ts
    from backend.state import ProjectError
    seen = []

    def model(*a, tool_executor=None, **kw):
        with ts.AI_SESSION.turn():
            with pytest.raises(ProjectError, match="overnight queue"):
                ts.AI_SESSION.get({"kind": "simulator"})
        seen.append(tool_executor("target_status", {}))
        return "ok"
    monkeypatch.setattr(providers, "generate_with_tools", model)
    ts.AI_SESSION.get({"kind": "simulator"})               # kept by a finished chat
    _post(client, "/items", {"kind": "target", "title": "x", "params": {**ASK, "prompt": "x"}})
    _post(client, "/start")
    assert _finish(client)["items"][0]["status"] == "done"
    assert not seen[0].startswith("ERROR"), seen
    assert ts.LEASE.holder is None


def test_the_limit_works_inside_one_entry(client, monkeypatch):
    from backend.routers import ai
    monkeypatch.setattr(type(providers.get_provider("copilot")), "is_configured", lambda self: True)
    used = [0]
    balance = lambda *a: {"quotas": {"premium_interactions": {"used": used[0]}}}
    monkeypatch.setattr(ai, "_quota_before", balance)
    monkeypatch.setattr(ai, "_fetch_quota", balance)

    def model(*a, **k):
        used[0] += 5
        return "1. Do it"
    monkeypatch.setattr(providers, "generate_with_tools", model)
    path = client.folder / "many.md"
    path.write_text("# Test Case Design - Win\n\n" + "\n".join(
        f"## Test Case: TC_{n} x\n**Given** a\n" for n in range(12)), encoding="utf-8")
    ids = [c["id"] for c in client.post("/api/ai/parse-hlt", json={"file_path": str(path)},
                                        headers=AUTH).json()["test_cases"]]
    _post(client, "/items", {"kind": "generate", "title": "g", "params": {
        "provider_id": "copilot", "model": "m", "hlt_path": str(path), "test_case_ids": ids}})
    _post(client, "/start", {"max_credits": 10})
    d = _finish(client)
    assert used[0] == 10 == d["run"]["credits"] and d["items"][0]["status"] == "partly", d


class SlowTarget(HangingTarget):
    """Waits and programs for a long time, for a good reason."""

    def __init__(self):
        self.calls, self.running = [], False

    def run(self):
        self.calls.append("run")
        self.running = True

    def wait_until_stopped(self, timeout_s):
        time.sleep(timeout_s)
        return not self.running

    def stop(self):
        self.calls.append("stop")
        self.running = False

    def flash(self):
        time.sleep(2)
        self.calls.append("flash")


def test_a_stop_during_a_wait_leaves_the_target_tidy(monkeypatch):
    b = SlowTarget()
    ts = _cfg(monkeypatch, b)
    monkeypatch.setattr(ts.WatchedTarget, "AFTER_STOP", 0.3)
    session, stop = ts.AISession("overnight queue"), threading.Event()
    with session.turn(stop.is_set):
        target = session.get({"kind": "winidea"})
        target.run()
        assert target.wait_until_stopped(1) is False                 # its own time
        threading.Timer(0.3, stop.set).start()
        began = time.monotonic()
        assert target.wait_until_stopped(60) is False and time.monotonic() - began < 2
        target.stop()
        # Programming isn't given up on, however long after the stop.
        target.flash()
        assert ts.LEASE.holder == "overnight queue"
    session.close()
    assert b.calls == ["run", "stop", "flash", "clear", "close"] and ts.LEASE.holder is None


def test_the_note_about_the_limit_is_right(monkeypatch):
    from backend import ai_queue as work
    from backend.routers import ai
    used = [0]
    balance = lambda *a: {"quotas": {"premium_interactions": {"used": used[0]}}}
    monkeypatch.setattr(ai, "_quota_before", balance)
    monkeypatch.setattr(ai, "_fetch_quota", balance)
    stop, usage = _stop(max_credits=100), {}
    cost = work._CopilotCost({"params": {"provider_id": "copilot"}}, usage, stop)
    cost.settle()                                                    # failed before a reply
    assert stop.note == ""
    usage["input_tokens"] = 10
    cost.settle()
    assert "couldn't be applied" in stop.note
    used[0] = 6
    cost.settle()
    assert stop.note == "" and stop.credits == 6
