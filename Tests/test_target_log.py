"""
Target Tests' diagnostic log: what was asked of winIDEA and what came back must
be in it, and watching must not change what the bridge does.
"""
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath("src"))

from Application_Logic import Logic_Target_Log as tl
from Application_Logic import Logic_Target_Tests as tt
from Application_Logic import Logic_WinIdea_Bridge as br

SCRIPT = '''from target_tests import test, target, expect


@test(id="TT-0001", title="Reached", port="p")
def tt_0001():
    target.write("a", 5)
    target.break_at("Com_SendSignal")
    target.run_until_stop(timeout_s=2)
    expect.stopped_at("Com_SendSignal")
'''


class Frame:
    def __init__(self, fn, file, line):
        self.fn, self.file, self.line = fn, file, line

    def getFunction(self): return self.fn
    def getFileName(self): return self.file
    def getLineNumber(self): return self.line


class Value:
    def __init__(self, text): self.text = text
    def getResult(self): return self.text


class SDK:
    """The part of isystem.connect 9.26 the bridge uses, as it behaves there."""
    ACCESS_OK = 0

    class IConnectDebug:
        fRealTime, fMonitor, gafExpression = 1, 2, 4
        bHW_accRD, bHW_accWR, bHW_accRW, bHW_SizeDefault = 1, 2, 3, 0

    class ConnectionMgr:
        def connectMRU(self, _): pass
        def isConnected(self): return True
        def disconnect(self, _): pass

    class CIDEController:
        def __init__(self, cmgr): assert isinstance(cmgr, SDK.ConnectionMgr)      # never a wrapper

        def getWinIDEAVersion(self):
            class V:
                def getMajor(self): return 9
                def getMinor(self): return 26
                def getBuild(self): return 22
            return V()

    class CDebugFacade:
        polls = 0

        def __init__(self, cmgr): assert isinstance(cmgr, SDK.ConnectionMgr)

        def getCPUStatus(self):
            SDK.CDebugFacade.polls += 1

            class Status:
                stopped = SDK.CDebugFacade.polls > 5
                def isStopped(self): return self.stopped
            return Status()

        def evaluate(self, _flags, expr):
            if expr == "missing":
                raise RuntimeError("Symbol 'missing' not found")
            return Value(f"0x5 ({expr})")
        def setBP(self, *a): pass
        def deleteAll(self): pass
        def run(self): pass

    class CExecutionController:
        def __init__(self, _): pass
        def call(self, name, *args): return "7"

    class CBreakpointController:
        def __init__(self, _): pass

    class StackFrameVector(list):
        pass

    class StrVector(list):
        push_back = list.append

    class CDataController:
        def __init__(self, _): pass

        def getStackFrames(self, active_only, _abs, frames):
            assert isinstance(frames, SDK.StackFrameVector)
            frames.extend([Frame("Leaf", "c.c", 4), Frame("main", "m.c", 9)][:1 if active_only else 2])

        def readMemory(self, _f, _area, _addr, size, _w):
            return [1] * size + [0] * size

    __version__ = "9.26.22"


def _use(bridge):
    SDK.CDebugFacade.polls = 0
    out = [bridge.checks(), bridge.info(), bridge.wait_until_stopped(2), bridge.status(),
           bridge.call_stack(), bridge.read("speed"), bridge.read_memory(0x100, 4),
           bridge.call_function("F", ["1", "2", "3", "4"])]
    bridge.set_breakpoint("Leaf")
    bridge.set_breakpoint("c.c", 4)
    bridge.clear_breakpoints()
    bridge.run()
    for call in (lambda: bridge.read("missing"), lambda: bridge.symbol_info("x"),
                 lambda: bridge.set_data_breakpoint("speed")):
        with pytest.raises(br.TargetError) as e:
            call()
        out.append(str(e.value))
    bridge.close()
    return out


def test_watching_the_sdk_changes_nothing_and_shows_everything(tmp_path):
    log = tl.TargetLog(str(tmp_path / "a.log"))
    assert _use(br.WinIdeaBridge(sdk=SDK)) == _use(br.WinIdeaBridge(sdk=SDK, log=log))
    text = (tmp_path / "a.log").read_text()
    for part in ("CDebugFacade.evaluate(1, 'speed')", "FAILED", "Symbol 'missing' not found",
                 "TYPE    Frame has: file, fn, getFileName, getFunction, getLineNumber, line",
                 "MISSING ic.CAddressController is not in this SDK",
                 "CBreakpointController.setHWBP is not in this SDK",
                 "'main'", "'Leaf'"):
        assert part in text, part + "\n" + text
    # The status poll isn't logged each time, only when the CPU's state changes.
    assert text.count("getCPUStatus") <= 1 and text.count("CPU     running") == 1
    assert text.count("CPU     stopped") == 1
    with pytest.raises(br.TargetError, match="This winIDEA version's SDK can't do that"):
        b = br.WinIdeaBridge(sdk=SDK)
        b.connect()
        b.symbol_info("x")


def test_the_last_line_names_a_call_that_never_returned(tmp_path):
    log = tl.TargetLog(str(tmp_path / "a.log"))

    class Dies(SDK):
        class CDebugFacade(SDK.CDebugFacade):
            def run(self):
                raise SystemExit("the DLL took the process down")
    b = br.WinIdeaBridge(sdk=Dies, log=log)
    b.connect()
    with pytest.raises(SystemExit):
        b.run()
    lines = (tmp_path / "a.log").read_text().splitlines()
    assert lines[-2].endswith("CDebugFacade.run()")


def test_what_the_sdk_lacks_is_listed_up_front():
    text = tl.sdk_inventory(SDK)
    assert "CAddressController: NOT IN THIS SDK" in text
    assert "CBreakpointController: missing setHWBP, deleteAllHWBP" in text
    assert "CIDEController: ok" in text


def test_an_sdk_for_another_python_says_so(tmp_path):
    pkg = tmp_path / "SDK" / "isystem"
    pkg.mkdir(parents=True)
    (pkg / "_connect.cp312-win_amd64.pyd").write_bytes(b"")

    def importer(name):
        raise ImportError("DLL load failed while importing _connect")
    with pytest.raises(br.TargetUnavailable) as e:
        br.load_sdk(str(tmp_path), importer, tl.TargetLog(str(tmp_path / "a.log")))
    mine = f"{sys.version_info[0]}.{sys.version_info[1]}"
    assert f"built for Python 3.12, and the app runs on {mine}" in str(e.value)
    assert "pip install --target" in str(e.value)
    assert "Traceback" in (tmp_path / "a.log").read_text()


def test_a_log_never_gets_in_the_way(tmp_path, monkeypatch):
    assert not tl.TargetLog.start("", "run")
    (tmp_path / "file").write_text("")
    assert not tl.TargetLog.start(str(tmp_path / "file"), "run")       # not a folder
    a, b = tl.TargetLog.start(str(tmp_path), "run", "TT/1"), tl.TargetLog.start(str(tmp_path), "run", "TT/1")
    assert a.path != b.path and "TT-1" in a.path
    monkeypatch.setattr(tl, "MAX_FILE", 1000)
    for _ in range(100):
        a.write("X", "y" * 100)
    assert Path(a.path).stat().st_size < 2000
    assert "reached its size limit" in Path(a.path).read_text()

    class Broken:
        def __repr__(self): raise ValueError("no")
    assert "repr failed" in tl.shorten(Broken())
    os.remove(a.path)
    os.rmdir(Path(a.path).parent) if not any(Path(a.path).parent.iterdir()) else None
    b.path = str(tmp_path / "gone" / "x.log")
    b.write("X", "y")                      # the folder disappeared: off, no error
    assert not b


# ----------------------------------------------------------------------
# Through the API, on the simulator
# ----------------------------------------------------------------------
@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCH_PREFS_FILE", str(tmp_path / "prefs.json"))
    monkeypatch.setenv("ARCHVALIDATOR_CONFIG_DIR", str(tmp_path / "creds"))
    from fastapi.testclient import TestClient
    from backend import target_session as ts
    from backend.app import create_app
    with TestClient(create_app(token="t")) as c:
        c.headers["Authorization"] = "Bearer t"
        c.post("/api/project/new", json={"path": str(tmp_path / "p.arch")})
        c.post("/api/models", json={"name": "M"})
        c.put("/api/target-tests/config/target", json={"kind": "simulator"})
        yield c
        ts.AI_SESSION.close()


def _logs(folder):
    return {p.name.split("_", 1)[1]: p.read_text() for p in sorted(Path(folder).rglob("*.log"))}


def _run(c, path, body):
    jid = c.post(path, json=body).json()["job_id"]
    deadline = time.time() + 30
    while time.time() < deadline:
        job = c.get(f"/api/jobs/{jid}").json()
        if job["status"] in ("done", "failed", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError("not finished")


def test_every_activity_writes_a_file(client, tmp_path, monkeypatch):
    folder = tmp_path / "logs"
    r = client.post("/api/target-tests/connection/check").json()
    assert r["log_file"] == "" and not folder.exists()                  # off until set
    cfg = client.put("/api/target-tests/config/target", json={"log_dir": str(folder)}).json()
    assert cfg["log_dir"] == str(folder)
    assert "settings_logging-on.log" in _logs(folder)                  # proves it can be written

    assert client.post("/api/target-tests/connection/check").json()["ok"]
    tid = client.post("/api/target-tests", json={"code": SCRIPT}).json()["id"]
    job = _run(client, "/api/target-tests/run", {"test_ids": [tid]})
    assert job["status"] == "done", job

    from Application_Logic import Logic_AI_Providers as providers
    monkeypatch.setattr(providers.OllamaProvider, "is_configured", lambda self: True)
    monkeypatch.setattr(providers.OllamaProvider, "_show", lambda self, m: {"num_ctx": 32768})

    def loop(*a, tool_executor=None, on_tool_result=None, on_usage=None, **kw):
        out = tool_executor("target_status", {})
        on_tool_result("target_status", {}, out)
        on_usage({"input_tokens": 5, "output_tokens": 1})
        return "It is stopped."
    monkeypatch.setattr(providers, "generate_with_tools", loop)
    client.post("/api/ai/chat", json={"provider_id": "ollama", "model": "m", "live_target": True,
                                      "messages": [{"role": "user", "content": "Is it running?"}]})
    logs = _logs(folder)
    assert set(logs) == {"settings_logging-on.log", "connection-check.log", "run_TT-0001.log",
                         "ai-connection.log", "ai-answer.log"}
    run = logs["run_TT-0001.log"]
    for part in ("SCRIPT", 'target.write("a", 5)', "CHECK   all passed", "TT-0001: passed",
                 "expect.stopped_at('Com_SendSignal')", "ended with exit code 0", "kind = simulator"):
        assert part in run, part + "\n" + run
    ai = logs["ai-answer.log"]
    for part in ("Is it running?", "TOOL    target_status({})", "ANSWER  It is stopped.",
                 "TARGET TESTS", "context 32768"):
        assert part in ai, part + "\n" + ai
    assert "target_status" in logs["ai-connection.log"]
    assert not list(folder.rglob("*.crash.txt"))

    r = client.put("/api/target-tests/config/target", json={"log_dir": str(tmp_path / "p.arch")})
    assert r.status_code == 409 and "Can't write" in r.json()["detail"]
    client.put("/api/target-tests/config/target", json={"log_dir": ""})
    n = len(list(folder.rglob("*.log")))
    client.post("/api/target-tests/connection/check")
    assert len(list(folder.rglob("*.log"))) == n
