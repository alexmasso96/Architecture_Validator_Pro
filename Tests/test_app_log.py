"""
The app's diary: what happened, how long it took and what the project looks like,
without passwords or keys, and never in the way of the work it describes.
"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.abspath("src"))

from fastapi.testclient import TestClient

from Application_Logic import Logic_AI_Providers as providers
from Application_Logic import Logic_App_Log as al
from backend.app import create_app
from Tests.test_helpers import make_project_db

AUTH = {"Authorization": "Bearer t0ken-of-the-session"}


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCH_PREFS_FILE", str(tmp_path / "prefs.json"))
    monkeypatch.setenv("ARCHVALIDATOR_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("ARCH_CHAT_HISTORY_DIR", str(tmp_path / "chats"))
    path = str(tmp_path / "p.arch")
    cell = lambda n, m: {"TC. ID": {"text": n}, "Port": {"text": n}, "Match": {"widget_text": m}}
    make_project_db(path, layout=[("TC. ID", "Static Text", True), ("Port", "Port Search", True),
                                  ("Match", "Static Text", True)],
                    models=[{"name": "Win", "status": "In Work", "rows": [
                        cell("Speed", "Speed_Get (97.0%)"), cell("Odd", "Off_By (55.0%)"), cell("None", "")]}],
                    releases=[{"name": "R1"}]).close()
    with TestClient(create_app(token="t0ken-of-the-session"), raise_server_exceptions=False) as c:
        c.path, c.logs = path, tmp_path / "logs"
        yield c
    al.APP_LOG.stop()


def _call(c, method, url, code=200, **body):
    r = c.request(method, "/api" + url, json=body or None, headers=AUTH)
    assert r.status_code == code, r.text
    return r.json()


def _text(c):
    al.APP_LOG.flush()
    return "".join(p.read_text(encoding="utf-8") for p in sorted(c.logs.rglob("*_app*.log")))


def test_nothing_is_written_without_a_folder(app):
    _call(app, "POST", "/project/open", path=app.path)
    assert not al.APP_LOG.on and not app.logs.exists()


def test_a_session_is_written_down(app):
    assert _call(app, "PUT", "/log/config", log_dir=str(app.logs))["on"]
    _call(app, "POST", "/project/open", path=app.path, password="Hunter2-secret")
    _call(app, "GET", "/models")
    _call(app, "GET", "/project/status")
    _call(app, "POST", "/releases/999/activate", 409)
    text = _text(app)
    for part in ("Architecture Validator", "native ELF parser", "Ollama", "PROJECT Opened (exclusive)", "model Win (In Work): 3 ports",
                 "release R1 (open): 3 ports", "MATCH", "Win / Match:", "no match: None", "Odd -> Off_By (55.0%)",
                 "GET /models -> 200", "POST /releases/999/activate -> 409", "No such release: 999",
                 "EVENT   db-changed"):
        assert part in text, (part, text)
    assert "/project/status" not in text                       # asked every few seconds
    for secret in ("Hunter2", "t0ken-of-the-session"):
        assert secret not in text
    # All logs of this computer go to the one folder.
    assert _call(app, "GET", "/target-tests/config/target")["log_dir"] == str(app.logs)
    assert not _call(app, "PUT", "/log/config", log_dir="")["on"]


def test_the_folder_is_used_from_the_next_start(app, tmp_path):
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    al.APP_LOG.stop()
    before = len(list(app.logs.rglob("*.log")))
    with TestClient(create_app(token="x")):
        assert al.APP_LOG.on
    assert len(list(app.logs.rglob("*.log"))) == before + 1
    assert "Closing. Memory:" in _text(app)


def test_a_folder_that_cant_be_written_to(app):
    r = _call(app, "PUT", "/log/config", 409, log_dir=app.path)
    assert "Can't write" in r["detail"] and _call(app, "GET", "/log/config")["log_dir"] == ""


def test_jobs_and_failures(app):
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    _call(app, "POST", "/project/open", path=app.path)
    for kind, body in (("_demo", {"steps": 2}), ("import_source", {"release_id": 1, "source_dir": ""})):
        jid = _call(app, "POST", f"/jobs/{kind}", 202, **body)["job_id"]
        end = time.monotonic() + 10
        while _call(app, "GET", f"/jobs/{jid}")["status"] in ("queued", "running") and time.monotonic() < end:
            time.sleep(0.02)
    while "failed after" not in _text(app) and time.monotonic() < end:     # written right after
        time.sleep(0.02)
    text = _text(app)
    assert "_demo" in text and "done after" in text and "step 1/2" in text
    assert "import_source" in text and "failed after" in text and "Traceback" in text


def test_an_unexpected_error_has_its_traceback(app, monkeypatch):
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    monkeypatch.setattr("backend.state.AppState.status", lambda self: 1 / 0)
    assert app.get("/api/project/status", headers=AUTH).status_code == 500
    assert "ZeroDivisionError" in _text(app)


def test_the_window(app):
    _call(app, "POST", "/log/ui", entries=[{"kind": "click", "text": "Save"}])
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    assert _call(app, "POST", "/log/ui", entries=[
        {"kind": "click", "text": "Build", "at": "10:00:00"}, {"kind": "error", "text": "x is undefined"}])["on"]
    text = _text(app)
    assert "UI      10:00:00 click: Build" in text and "x is undefined" in text and "click: Save" not in text and "/log/ui" not in text


def test_an_ai_conversation_has_its_own_file(app, monkeypatch):
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))

    class Tool:
        name = "find_symbols"

    @al.logged_agent
    def generate(provider_id, model, messages, tools, tool_executor, system_prompt=None, options=None,
                 on_usage=None, on_tool_result=None, context_window=None):
        on_usage({"input_tokens": 5})
        on_tool_result("find_symbols", {"q": "x"}, "found")
        if model == "bad":
            raise providers.AIGenerationError("server down")
        return "the answer"
    seen = []
    assert generate("ollama", "good", [{"role": "user", "content": "hello?"}], [Tool()], None,
                    system_prompt="RULES", on_usage=seen.append) == "the answer"
    with pytest.raises(providers.AIGenerationError):
        generate("ollama", "bad", [], [], None)
    assert seen == [{"input_tokens": 5}]
    (good,), (bad,) = (list(app.logs.rglob(f"*_ai_{n}.log")) for n in ("good", "bad"))
    for part in ("RULES", "hello?", "find_symbols", "found", "the answer"):
        assert part in good.read_text()
    assert "server down" in bad.read_text() and "ollama bad: AIGenerationError" in _text(app)


@pytest.mark.parametrize("value,gone", [
    ({"password": "abc", "a": {"api_key": "abc"}, "x": [{"token": "abc"}]}, "abc"),
    ({"content": "y" * 5000}, "y" * 400), ({"ids": list(range(100))}, "57")])
def test_what_is_left_out(value, gone):
    assert gone not in al.brief(value)


def _broken_open(monkeypatch, fail):
    real = open

    def maybe(path, *a, **k):
        if str(path) == al.APP_LOG.path and fail():
            raise PermissionError(13, "held by a scanner")
        return real(path, *a, **k)
    monkeypatch.setattr("builtins.open", maybe)


def test_what_cant_be_written_is_kept_and_written_later(app, monkeypatch):
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    broken = [True]
    _broken_open(monkeypatch, lambda: broken[0])
    al.write("X", "during the trouble", urgent=True)
    al.APP_LOG.flush(0.5)
    assert al.APP_LOG.on and _call(app, "GET", "/log/config")["problem"] == "unreachable"
    broken[0] = False
    end = time.monotonic() + 8
    while al.APP_LOG.problem and time.monotonic() < end:
        time.sleep(0.05)
    assert "during the trouble" in _text(app) and _call(app, "GET", "/log/config")["problem"] == ""


def test_a_deleted_folder_is_made_again(app):
    import shutil
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    shutil.rmtree(app.logs)
    al.write("X", "after it was deleted", urgent=True)
    assert "after it was deleted" in _text(app)


def test_a_slow_folder_never_holds_up_the_app(app, monkeypatch):
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    _broken_open(monkeypatch, lambda: time.sleep(1.5))
    al.write("X", "y", urgent=True)
    time.sleep(0.3)                                        # it's waiting for the disk now
    began = time.monotonic()
    for _ in range(20):
        al.write("X", "y", urgent=True)
        _call(app, "GET", "/models", 409)
    assert time.monotonic() - began < 0.8


def test_the_app_starts_without_the_folder(app, monkeypatch):
    """A share that is gone answers after many seconds."""
    from Application_Logic.Logic_Target_Log import TargetLog
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    al.APP_LOG.stop()
    real, gone = TargetLog.start.__func__, [True]

    def slow(cls, *a, **k):
        if gone[0]:
            time.sleep(1)
            return cls()
        return real(cls, *a, **k)
    monkeypatch.setattr(TargetLog, "start", classmethod(slow))
    began = time.monotonic()
    with TestClient(create_app(token="x")):
        assert time.monotonic() - began < 0.9
        gone[0] = False
        end = time.monotonic() + 8
        while not al.APP_LOG.path and time.monotonic() < end:
            time.sleep(0.05)
        assert "The app starts" in _text(app) and "native ELF parser" in _text(app)


def test_logging_from_within_the_writer_doesnt_hang(app, monkeypatch):
    """What a garbage collection at the wrong moment does."""
    import logging
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    said = []

    def log_too():
        if not said:
            said.append(1)
            logging.getLogger("asyncio").error("Task exception was never retrieved")
        return False
    _broken_open(monkeypatch, log_too)
    al.write("X", "y", urgent=True)
    assert "never retrieved" in _text(app)


def test_it_never_grows_without_end(app, monkeypatch):
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    monkeypatch.setattr(al, "MAX_WAITING", 100)
    broken = [True]
    _broken_open(monkeypatch, lambda: broken[0])
    for i in range(1000):
        al.write("X", f"entry {i}")
    broken[0] = False
    end = time.monotonic() + 8
    while al.APP_LOG.problem and time.monotonic() < end:
        time.sleep(0.05)
    assert "entries were left out" in _text(app)
    monkeypatch.setattr(al, "MAX_FILE", 10)
    al.write("X", "z")
    text = _text(app)
    assert text.endswith("The file reached its size limit; nothing more is written.\n")
    assert _call(app, "GET", "/log/config")["problem"] == "full"


def test_a_request_that_hangs_leaves_a_trace(app, monkeypatch):
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    monkeypatch.setattr(al, "STILL_RUNNING", 0.1)
    monkeypatch.setattr("backend.state.AppState.open_project", lambda self, *a, **k: time.sleep(1.5) or {})
    _call(app, "POST", "/project/open", path=app.path)
    text = _text(app)
    assert text.index("POST /project/open starts") < text.index("still running after 0 s: POST /project/open")
    assert text.count("still running") == 1


def test_logins_and_keys_never_get_in(app, monkeypatch):
    """Whatever way they come: requests, answers, addresses, a library's error."""
    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(
        requests.ConnectionError("no route")))
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    for method, url, body in (
            ("PUT", "/net/proxy", {"url": "http://bob:PROXYPW@127.0.0.1:9"}),
            ("PUT", "/net/proxy", {"url": "bob:PROXYPW@127.0.0.1:9"}),
            ("PUT", "/ai/providers/vllm/endpoint",
             {"base_url": "http://bob:URL@PW@127.0.0.1:9/v1?api_key=URLKEY"}),
            ("PUT", "/ai/providers/gemini/key", {"api_key": "GEMKEY123"}),
            ("POST", "/project/new", {"password": "NEWPROJPW"}),
            ("GET", "/project/nothing?password=QUERYPW", {})):
        app.request(method, "/api" + url, json=body or None, headers=AUTH)
    try:
        raise OSError("Max retries exceeded with url: /v1/models/x:generateContent?key=ERRKEY99 (proxy "
                      "http://u:ERRPW@proxy:8080)")
    except OSError as e:
        al.error("The AI", e)
    al.APP_LOG.stop()
    with TestClient(create_app(token="x")):                # writes the settings and servers again
        text = _text(app)
    assert "The AI: OSError: Max retries" in text and "SETUP" in text
    for secret in ("PROXYPW", "URL@PW", "@PW@", "URLKEY", "GEMKEY", "NEWPROJPW", "QUERYPW", "ERRKEY", "ERRPW"):
        assert secret not in text, secret


@pytest.mark.parametrize("text", [
    "a = b ? c : d; // see mail@example.com", "case X: y@z", "label: value, 12:30:05 done",
    "Speed_Get (87.5%) -> Rte_Read(p, &key)", "for (i=0;i<n;i++) token = next(tokens);",
    "file:///C:/work/a.c:120: error", "key=value, secret sauce"])
def test_ordinary_text_stays_as_it_is(text):
    from Application_Logic.Logic_Target_Log import clean
    assert clean(text) == text


def test_cleaning_is_fast():
    from Application_Logic.Logic_Target_Log import clean
    began = time.monotonic()
    for text in ("a:" * 200_000 + "@", "x" * 400_000 + "@", '"token": "' + "\\" * 200_000,
                 "http://" * 50_000 + "@", "int f(void) { return a ? b : c; }\n" * 12_000):
        clean(text)
    assert time.monotonic() - began < 2


def test_slow_database_work_is_named(app, monkeypatch, tmp_path):
    from Application_Logic.Logic_Database import ProjectDatabase
    _call(app, "PUT", "/log/config", log_dir=str(app.logs))
    monkeypatch.setattr(al, "SLOW_DB", 0.0)
    db = ProjectDatabase()
    db.open(str(tmp_path / "d.arch"))
    db.set_meta("a", "SECRET VALUE")
    db.close()
    text = _text(app)
    assert "INSERT OR REPLACE INTO project_meta" in text and "a transaction took" in text
    assert "SECRET VALUE" not in text
