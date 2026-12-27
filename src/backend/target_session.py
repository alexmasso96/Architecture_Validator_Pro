"""
The worker's side of Target Tests: connection settings, the one-user-at-a-time
target lease, the AI chat's live connection, and the run / debug jobs.

Only one thing drives the target at a time: a run, a debug session or the AI.
Runs and debug sessions use their own connection in a child process
(``Logic_Target_Tests.run_in_process``); the AI's connection lives in this
process between chat turns and is closed before a run starts.
"""
from __future__ import annotations

import json
import queue
import threading
import time
from contextlib import contextmanager
from typing import Callable, Dict, Optional

from Application_Logic import Logic_Target_Tests as tt
from Application_Logic.Logic_File_Locking import FileLockManager
from Application_Logic.Logic_Target_Log import TargetLog, shorten
from Application_Logic.Logic_WinIdea_Bridge import (TargetBackend, TargetError,
                                                    make_backend, summarize_checks)

from .routers import prefs
from .state import AppState, ProjectError

DEFAULT_CONFIG = {"kind": "winidea", "workspace": "", "winidea_dir": "", "probe": "main",
                  "test_timeout_s": tt.DEFAULT_TEST_TIMEOUT_S,
                  # Where the diagnostic logs go; empty: none are written.
                  "log_dir": ""}
CONFIG_FIELDS = tuple(DEFAULT_CONFIG)


# ----------------------------------------------------------------------
# Settings (per user and machine: paths differ between PCs)
# ----------------------------------------------------------------------
def _config_key(state: AppState) -> str:
    return f"target_tests::{state.require_open().get_meta('project_uuid', '')}"


def get_config(state: AppState) -> dict:
    raw = prefs.read_pref(_config_key(state), "") or ""
    try:
        saved = json.loads(raw) if raw else {}
    except ValueError:
        saved = {}
    from .routers.log import log_dir
    cfg = {**DEFAULT_CONFIG, **{k: v for k, v in saved.items() if k in CONFIG_FIELDS}}
    # One folder for all logs of this computer (Preferences → Paths).
    cfg["log_dir"] = log_dir()
    return cfg


def set_config(state: AppState, patch: dict) -> dict:
    cfg = get_config(state)
    for k, v in patch.items():
        if k in CONFIG_FIELDS and v is not None:
            cfg[k] = v
    if cfg["kind"] not in ("winidea", "simulator"):
        raise ProjectError(f"Unknown target kind: {cfg['kind']}")
    if patch.get("log_dir") is not None:
        from .routers.log import set_log_dir
        try:
            cfg["log_dir"] = set_log_dir(patch["log_dir"])
        except ValueError as e:
            raise ProjectError(str(e)) from e
    cfg["test_timeout_s"] = max(5.0, min(float(cfg["test_timeout_s"]), 3600.0))
    prefs.write_pref(_config_key(state), json.dumps({k: v for k, v in cfg.items() if k != "log_dir"}))
    return cfg


def start_log(config: dict, activity: str, detail: str = "") -> tuple:
    """(log, the config that makes the backend write to it too)."""
    log = TargetLog.start(config.get("log_dir", ""), activity, detail)
    if not log:
        return log, config
    log.write("CONFIG", "\n".join(f"{k} = {v}" for k, v in config.items() if k != "program"))
    return log, {**config, "log_file": log.path}


def _log_checks(log: TargetLog, checks: dict) -> None:
    if log:
        log.write("CHECK", (checks.get("message") or "all passed") + "".join(
            f"\n{ {True: 'ok    ', False: 'FAILED', None: '-     '}[c.get('ok')] } {c['name']}: "
            f"{c.get('detail', '')}" for c in checks.get("checks") or []))
        if checks.get("info"):
            log.write("INFO", shorten(checks["info"]))


def _log_result(log: TargetLog, name: str, result: dict) -> None:
    if not log:
        return
    steps = "".join(f"\n  line {s.get('line')}: {s.get('call')}({', '.join(map(repr, s.get('args') or []))})"
                    + (f" -> {shorten(s['result'], 500)}" if s.get("result") is not None else "")
                    + (f" ERROR {s['error']}" if s.get("error") else "")
                    for s in result.get("steps") or [])
    expected = "".join(f"\n  {'ok    ' if e.get('ok') else 'FAILED'} line {e.get('line')}: {e.get('call')}"
                       f"({', '.join(map(repr, e.get('args') or []))}), got {e.get('actual')!r}"
                       for e in result.get("expectations") or [])
    log.write("RESULT", f"{name}: {result.get('verdict')} in {result.get('duration_ms')} ms. "
                        f"{result.get('message')}\nsteps:{steps or ' none'}\nexpectations:{expected or ' none'}")


# ----------------------------------------------------------------------
# The lease: one user of the target at a time
# ----------------------------------------------------------------------
class Lease:
    def __init__(self):
        self._lock = threading.Lock()
        self.holder: Optional[str] = None

    def acquire(self, who: str, again: bool = False) -> None:
        """``again``: fine when ``who`` already holds it (an AI's connection)."""
        with self._lock:
            if self.holder is not None and not (again and self.holder == who):
                raise ProjectError(f"The target is in use ({self.holder}). "
                                   "Wait for it to finish or stop it.")
            self.holder = who

    def release(self, who: str) -> None:
        with self._lock:
            if self.holder == who:
                self.holder = None


LEASE = Lease()


# ----------------------------------------------------------------------
# The AI chat's connection
# ----------------------------------------------------------------------
class WatchedTarget:
    """A connection whose calls can be given up on. winIDEA can hang, on a dialog
    or a dead probe, and a call into it can't be interrupted. So all of them are
    made on one thread of their own; when one takes far too long, or doesn't end
    after a stop, that thread is left behind and the connection is ``lost``."""

    # Longest a call may take, in seconds.
    LIMITS = {"flash": 1800.0, "verify_image": 600.0}
    LIMIT = 120.0
    AFTER_STOP = 15.0
    WAIT_SLICE = 0.5

    def __init__(self, connect: Callable[[], TargetBackend], stop_check: Callable[[], bool]):
        self._calls: "queue.Queue" = queue.Queue()
        self.stop_check = stop_check
        self.lost = False
        threading.Thread(target=self._work, name="winidea", daemon=True).start()
        self._backend = self._call("connecting", connect, (), {})

    def _work(self) -> None:
        while True:
            job = self._calls.get()
            if job is None:
                return
            fn, args, kwargs, out = job
            try:
                out.put((fn(*args, **kwargs), None))
            except BaseException as e:  # noqa: BLE001 — raised again by the caller
                out.put((None, e))

    def _call(self, name: str, fn, args: tuple, kwargs: dict):
        if self.lost:
            raise TargetError("winIDEA didn't answer before, so this connection isn't used any more.")
        end = time.monotonic() + self.LIMITS.get(name, self.LIMIT)
        out: "queue.Queue" = queue.Queue()
        self._calls.put((fn, args, kwargs, out))
        stopping = False
        while True:
            try:
                value, error = out.get(timeout=0.5)
            except queue.Empty:
                # Programming the ECU isn't given up on: nobody else may have it then.
                if not stopping and name not in self.LIMITS and self.stop_check():
                    stopping = True
                    end = min(end, time.monotonic() + self.AFTER_STOP)
                if time.monotonic() > end:
                    self.lost = True
                    raise TargetError(f"winIDEA didn't answer ({name}). Look at winIDEA: it may be "
                                      "showing a message.") from None
                continue
            if error is not None:
                raise error
            return value

    def wait_until_stopped(self, timeout_s: float) -> bool:
        """In short waits, so that a stop ends it and the target can be stopped."""
        end = time.monotonic() + float(timeout_s)
        while True:
            left = max(0.0, end - time.monotonic())
            if self._call("wait_until_stopped", self._backend.wait_until_stopped,
                          (min(self.WAIT_SLICE, left),), {}):
                return True
            # The simulator has no clock: waiting again changes nothing.
            if left <= self.WAIT_SLICE or self.stop_check() or self._backend.kind == "simulator":
                return False

    def __getattr__(self, name):
        value = getattr(self._backend, name)
        if not callable(value):
            return value
        return lambda *a, **k: self._call(name, value, a, k)

    def end(self) -> None:
        """No more calls: lets the thread go."""
        self._calls.put(None)


class AISession:
    """A connection an AI's target tools share: the chat's between its turns,
    the overnight queue's during one entry."""

    def __init__(self, who: str = "AI chat"):
        self.who = who
        self.active = 0                    # turns going on right now
        self.stop_check: Callable[[], bool] = lambda: False
        self._lock = threading.Lock()
        self.backend: Optional[TargetBackend] = None
        self.config: Optional[dict] = None
        self.checked = False
        self.log_file = TargetLog()
        self.audit: list = []

    def get(self, config: dict) -> TargetBackend:
        """The live backend, connected and checked once per connection."""
        with self._lock:
            LEASE.acquire(self.who, again=True)
            if self.backend is not None and (self.config != config or self.backend.lost):
                self._close()
            if self.backend is None:
                self.log_file, with_log = start_log(config, "ai-connection")
                self.backend = WatchedTarget(lambda: make_backend(with_log),
                                             lambda: self.stop_check())
                self.config = dict(config)
                self.checked = False
            if not self.checked:
                summary = summarize_checks(self.backend.checks())
                _log_checks(self.log_file, summary)
                if not summary["ok"]:
                    self._close()
                    LEASE.release(self.who)
                    raise TargetError(summary["message"])
                self.checked = True
            return self.backend

    def _close(self):
        if self.backend is not None and not self.backend.lost:
            try:
                # winIDEA may keep them after the connection is gone, and the next
                # test would stop there.
                self.backend.clear_breakpoints()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.backend.close()
            except Exception:  # noqa: BLE001
                pass
        if self.backend is not None:
            self.backend.end()
        self.backend = None
        self.checked = False

    def close(self):
        with self._lock:
            self._close()
            LEASE.release(self.who)

    @contextmanager
    def turn(self, stop_check: Callable[[], bool] = lambda: False):
        """While an answer is being worked on, nothing else may take the target."""
        with self._lock:
            self.active += 1
        self.stop_check = stop_check
        try:
            yield
        finally:
            with self._lock:
                self.active -= 1

    def log(self, entry: dict):
        self.log_file.write("AI", f"{entry.get('tool')}({shorten(entry.get('args'), 1000)})\n"
                                  f"{entry.get('result')}")
        self.audit.append({"at": tt.now_iso(), "user": FileLockManager.get_username(),
                           **entry})
        del self.audit[:-500]


AI_SESSION = AISession()
QUEUE_SESSION = AISession("overnight queue")


def free_target() -> None:
    """Close an AI's connection that is only being kept for its next question.
    Raises while one is at work, or something else uses the target."""
    for session in (AI_SESSION, QUEUE_SESSION):
        if session.active and LEASE.holder == session.who:
            raise ProjectError(f"The target is in use ({session.who}). "
                               "Wait for it to finish or stop it.")
        if not session.active:
            session.close()
    if LEASE.holder is not None:
        raise ProjectError(f"The target is in use ({LEASE.holder}). "
                           "Wait for it to finish or stop it.")


# ----------------------------------------------------------------------
# Debug commands: router → running debug job
# ----------------------------------------------------------------------
_DEBUG_QUEUES: Dict[str, "queue.Queue"] = {}


def debug_command(session: str, cmd: dict) -> None:
    q = _DEBUG_QUEUES.get(session)
    if q is None:
        raise ProjectError("That debug session has ended.")
    q.put(cmd)


def _commands(q: "queue.Queue") -> Callable[[float], Optional[dict]]:
    def get(timeout: float):
        try:
            return q.get(timeout=timeout) if timeout else q.get_nowait()
        except queue.Empty:
            return None
    return get


# ----------------------------------------------------------------------
# Jobs
# ----------------------------------------------------------------------
def run_job(state: AppState, params: dict, progress, cancel, worker_db) -> dict:
    """``target_test_run``: the connection check, then each test from a reset.
    Results are recorded; only an approved test's result is a verdict."""
    test_ids = [int(i) for i in params.get("test_ids") or []]
    if not test_ids:
        raise ProjectError("Pick the tests to run.")
    config = get_config(state)
    release_id = params.get("release_id")
    user = FileLockManager.get_username()
    with worker_db(state) as wdb:
        if release_id is None:
            release_id = wdb.get_active_release_id()
        tests = []
        for tid in test_ids:
            t = wdb.get_target_test(tid)
            if t is None:
                raise ProjectError(f"No such target test: {tid}")
            tests.append(t)
    free_target()
    LEASE.acquire("test run")
    names = [t["test_key"] or str(t["id"]) for t in tests]
    log, config = start_log(config, "run", names[0] if len(names) == 1 else f"{len(names)}-tests")
    for t in tests:
        log.write("SCRIPT", f"{t['test_key'] or t['id']} version {t['version']} "
                            f"({tt.status_of(t)}): {t['title']}\n{t['code']}")
    summary = {"checks": None, "results": []}
    try:
        info: dict = {}
        started: dict = {}

        def on_event(msg: dict):
            kind = msg.get("type")
            if kind == "checks":
                _log_checks(log, msg)
                summary["checks"] = msg
                info.update(msg.get("info") or {})
                state.bus.publish("target-test", {"event": "checks", **msg})
            elif kind == "started":
                started[msg["test_id"]] = tt.now_iso()
                log.write("TEST", f"{names[[x['id'] for x in tests].index(msg['test_id'])]} starts")
                t = next(x for x in tests if x["id"] == msg["test_id"])
                n = [x["id"] for x in tests].index(t["id"]) + 1
                progress(f"Running {t['test_key'] or t['id']} ({n}/{len(tests)})…",
                         100.0 * (n - 1) / len(tests))
                state.bus.publish("target-test", {"event": "started", "test_id": t["id"]})
            elif kind == "result":
                _log_result(log, names[[x["id"] for x in tests].index(msg["test_id"])], msg["result"])
                state.bus.publish("target-test", {"event": "result", "test_id": msg["test_id"],
                                                   "verdict": msg["result"]["verdict"]})
            elif kind == "fatal":
                log.write("ERROR", msg.get("message", ""))
                state.bus.publish("target-test", {"event": "fatal", **msg})

        results = tt.run_in_process(
            config, [{"id": t["id"], "code": t["code"]} for t in tests], on_event,
            cancel=cancel.is_set, test_timeout_s=float(config["test_timeout_s"]),
            isolate=params.get("isolate", True))
        checks = summary["checks"] or {"ok": False, "message": "The runner stopped early."}
        if not checks.get("ok"):
            raise ProjectError(checks.get("message") or "Connection check failed.")
        by_id = dict(zip([t["id"] for t in tests], results))
        with worker_db(state) as wdb:
            for t in tests:
                r = by_id.get(t["id"])
                if r is None:
                    continue
                approved = tt.status_of(t) == tt.STATUS_APPROVED
                rid = wdb.add_target_test_result(
                    t["id"], t["version"], approved, release_id, r["verdict"], r["message"],
                    started.get(t["id"], tt.now_iso()), r["duration_ms"], user, info,
                    {"steps": r["steps"], "expectations": r["expectations"],
                     "checks": checks.get("checks", [])})
                summary["results"].append({"test_id": t["id"], "result_id": rid,
                                           "verdict": r["verdict"], "message": r["message"],
                                           "approved": approved})
            wdb.commit()
    finally:
        LEASE.release("test run")
    state.bus.publish("db-changed", {"reason": "target-tests-run"})
    return {"checks": summary["checks"], "results": summary["results"],
            "not_run": [t["id"] for t in tests if t["id"] not in
                        {r["test_id"] for r in summary["results"]}]}


def debug_job(state: AppState, params: dict, progress, cancel) -> dict:
    """``target_test_debug``: one test, pausing at the editor's breakpoints.
    Runs the editor's code (saved or not); nothing is recorded."""
    code = params.get("code")
    if not code:
        raise ProjectError("Nothing to debug.")
    session = params.get("session") or ""
    config = get_config(state)
    free_target()
    LEASE.acquire("debug session")
    log, config = start_log(config, "debug")
    log.write("SCRIPT", f"breakpoints {params.get('breakpoints')}, watches {params.get('watches')}\n{code}")
    q: "queue.Queue" = queue.Queue()
    _DEBUG_QUEUES[session] = q
    out: dict = {"checks": None, "result": None}
    try:
        progress("Debugging…")

        def on_event(msg: dict):
            if msg.get("type") == "checks":
                out["checks"] = msg
                _log_checks(log, msg)
            elif msg.get("type") == "result":
                out["result"] = msg["result"]
                _log_result(log, "debug", msg["result"])
            else:
                log.write("DEBUG", shorten(msg))
            state.bus.publish("target-debug", {"session": session, **msg})

        tt.run_in_process(
            config, [{"id": "debug", "code": code}], on_event, commands=_commands(q),
            cancel=cancel.is_set,
            debug={"breakpoints": [int(b) for b in params.get("breakpoints") or []],
                   "watches": [str(w) for w in params.get("watches") or []],
                   "pause_at_start": bool(params.get("pause_at_start"))},
            test_timeout_s=float(config["test_timeout_s"]),
            isolate=params.get("isolate", True))
    finally:
        _DEBUG_QUEUES.pop(session, None)
        LEASE.release("debug session")
    if out["checks"] and not out["checks"].get("ok"):
        raise ProjectError(out["checks"].get("message") or "Connection check failed.")
    return out


def check_connection(state: AppState) -> dict:
    """The pre-run connection check, on demand (a short connection of its own)."""
    config = get_config(state)
    free_target()
    LEASE.acquire("connection check")
    shown = config
    log, config = start_log(config, "connection-check")
    backend = None
    try:
        backend = make_backend(config)
        try:
            checks = backend.checks()
        except TargetError as e:
            checks = [{"name": "Target", "ok": False, "detail": str(e)}]
        info = {}
        try:
            info = backend.info()
        except Exception:  # noqa: BLE001
            pass
        summary = {**summarize_checks(checks), "info": info}
        _log_checks(log, summary)
        return {**summary, "config": shown, "log_file": log.path}
    finally:
        if backend is not None:
            backend.close()
        LEASE.release("connection check")
