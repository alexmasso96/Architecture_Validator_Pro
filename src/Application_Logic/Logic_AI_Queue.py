"""
Overnight queue — AI work that runs without anyone there.
=========================================================
The user puts work in during the day (test designs to generate, questions for the
Target Tests AI, approved target tests to run), says when to start and when to
stop at the latest, and finds the answers in the morning.

This module is the queue itself: the entries, where they're kept, when the run
starts and stops, what is tried again, and the report. ``backend/ai_queue.py``
does the work of an entry.

Like the chat history, a queue is personal and holds source code, so it's kept
per user and project in the app-data folder, encrypted.
"""
from __future__ import annotations

import copy
import datetime
import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Callable, Dict, List, Optional

from cryptography.fernet import InvalidToken

from . import Logic_AI_Chat_History as history
from . import Logic_AI_Credentials as creds
from .Logic_AI_Providers import AIAuthError, AIContextTooLong, AIError

logger = logging.getLogger(__name__)

GENERATE, TARGET, TARGET_RUN = "generate", "target", "target_run"
KINDS = (GENERATE, TARGET, TARGET_RUN)

WAITING, RUNNING, DONE, PARTLY, FAILED, STOPPED = (
    "waiting", "running", "done", "partly", "failed", "stopped")
FINISHED = (DONE, PARTLY, FAILED, STOPPED)

MAX_LOG = 400
# Waits before an entry is tried again after the AI's server failed, in seconds.
# Overnight there's time: a server that restarts or is busy is back by then.
RETRY_AFTER = (60, 300, 900)
# A run whose app was closed or crashed stops saying it's alive.
BEAT_SECONDS = 20
DEAD_AFTER = 90


def now() -> datetime.datetime:
    return datetime.datetime.now().replace(microsecond=0)


def iso(t: Optional[datetime.datetime]) -> Optional[str]:
    return t.isoformat() if t else None


# "Start at 22:00", pressed at 22:03, means now and not tomorrow.
JUST_PASSED = datetime.timedelta(hours=3)


def run_window(start: Optional[str], stop: Optional[str], at: datetime.datetime) -> tuple:
    """``(begins, stops)`` of a run set up at ``at``. ``begins`` is None for right
    away, ``stops`` None for no limit. A window that is already over is
    tomorrow's: 20:00 to 22:00, set up at 22:30, must not run until 22:00 the next
    day."""
    begins = next_time(start, at)
    if begins is None:
        return None, next_time(stop, at)
    passed = begins - datetime.timedelta(days=1)
    if at - passed <= JUST_PASSED:
        stops = next_time(stop, passed)
        if stops is None or stops > at:
            return None, stops
    return begins, next_time(stop, begins)


def next_time(clock: Optional[str], after: datetime.datetime) -> Optional[datetime.datetime]:
    """The next moment the clock shows ``"HH:MM"`` after ``after``."""
    if not clock:
        return None
    try:
        h, m = (int(x) for x in clock.split(":"))
        t = after.replace(hour=h, minute=m, second=0)
    except (ValueError, TypeError):
        raise ValueError(f"Not a time: {clock}") from None
    return t if t > after else t + datetime.timedelta(days=1)


def _patiently(action):
    """Do a file operation, again for a while when something else has the file
    open: on Windows, a virus scanner or a backup does that for a moment."""
    for wait in (0.05, 0.2, 0.5, 1.0, 2.0):
        try:
            return action()
        except FileNotFoundError:
            raise
        except OSError:
            time.sleep(wait)
    return action()


@contextmanager
def _between_apps(path):
    """One app at a time changes the file. Two windows on a project share it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as f:
        end = time.monotonic() + 15
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > end:
                    raise OSError("The overnight queue is in use by another window.") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            if os.name == "nt":
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f, fcntl.LOCK_UN)


class Queue:
    """One user's queue for one project, on disk."""

    _lock = threading.RLock()

    def __init__(self, key: str):
        self.key = key

    # -- storage ----------------------------------------------------------
    @property
    def path(self):
        return history._dir() / f"{self.key}.aiqueue"

    def _read(self) -> Dict:
        # Only a missing file is an empty queue. One that can't be read right now
        # must raise: writing an empty one back would lose every answer.
        try:
            token = _patiently(self.path.read_bytes)
        except FileNotFoundError:
            return {"items": [], "run": {}}
        try:
            data = json.loads(creds._fernet().decrypt(token).decode("utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                return {"items": data["items"], "run": data.get("run") or {}}
        except (InvalidToken, ValueError, UnicodeDecodeError):
            # Set aside, not written over: it may be readable again one day.
            _patiently(lambda: self.path.replace(self.path.with_suffix(".unreadable")))
        return {"items": [], "run": {}}

    def _write(self, data: Dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(creds._fernet().encrypt(json.dumps(data).encode("utf-8")))
            _patiently(lambda: os.replace(tmp, self.path))
        finally:
            tmp.unlink(missing_ok=True)

    def read(self) -> Dict:
        with self._lock:
            return self._read()

    def change(self, fn: Callable[[Dict], None]) -> Dict:
        with self._lock, _between_apps(self.path.with_suffix(".lock")):
            data = self._read()
            fn(data)
            self._write(data)
            return copy.deepcopy(data)

    # -- entries ----------------------------------------------------------
    def add(self, kind: str, title: str, params: Dict) -> Dict:
        if kind not in KINDS:
            raise ValueError(f"Unknown kind of work: {kind}")
        item = {"id": uuid.uuid4().hex[:12], "kind": kind, "title": " ".join(title.split())[:200],
                "params": params, "status": WAITING, "added_at": iso(now()), "log": []}
        self.change(lambda d: d["items"].append(item))
        return item

    def update(self, item_id: str, **fields) -> None:
        def go(d):
            for i in d["items"]:
                if i["id"] == item_id:
                    i.update(fields)
        self.change(go)

    def remove(self, item_id: Optional[str] = None) -> None:
        """One entry, or every finished one. A running entry stays."""
        self.change(lambda d: d.update(items=[
            i for i in d["items"] if i["status"] == RUNNING
            or (i["id"] != item_id if item_id else i["status"] not in FINISHED)]))

    def again(self, item_id: str) -> None:
        """Put a finished entry back in the queue."""
        def go(d):
            for i in d["items"]:
                if i["id"] == item_id and i["status"] in FINISHED:
                    for k in ("answer", "error", "usage", "result", "tests", "started_at", "finished_at"):
                        i.pop(k, None)
                    i.update(status=WAITING, log=[])
        self.change(go)

    def next_waiting(self) -> Optional[Dict]:
        return next((i for i in self.read()["items"] if i["status"] == WAITING), None)

    # -- the run ----------------------------------------------------------
    def begin(self, start_at, stop_at, max_credits) -> Dict:
        run = {"id": uuid.uuid4().hex[:12], "status": WAITING if start_at else RUNNING,
               "start_at": iso(start_at), "stop_at": iso(stop_at), "max_credits": max_credits,
               "began_at": iso(now()), "beat": iso(now()), "credits": 0.0, "note": ""}

        def go(d):
            self._mark_dead(d)
            if d["run"].get("status") in (WAITING, RUNNING):
                raise ValueError("The queue is already running.")
            for i in d["items"]:
                if i["status"] == RUNNING:       # left by a run that ended badly
                    i["status"] = WAITING
            if not any(i["status"] == WAITING for i in d["items"]):
                raise ValueError("There's nothing in the queue to run.")
            d["run"] = run
        self.change(go)
        return run

    def set_run(self, **fields) -> None:
        self.change(lambda d: d["run"].update(fields, beat=iso(now())))

    def alive(self, state: tuple, credits: float) -> None:
        """The run's heartbeat. After the computer slept, another window may have
        taken the run for dead; it isn't."""
        status, item_id = state

        def go(d):
            if d["run"].get("status") == STOPPED:
                d["run"]["note"] = ""
            d["run"].update(status=status, credits=credits, beat=iso(now()))
            for i in d["items"]:
                if i["id"] == item_id and i["status"] == WAITING:
                    i["status"] = RUNNING
        self.change(go)

    @staticmethod
    def _mark_dead(d: Dict) -> bool:
        """A run that hasn't said it's alive for a while ended with its app: its
        unfinished entry waits again."""
        run = d["run"]
        if run.get("status") not in (WAITING, RUNNING):
            return False
        beat = run.get("beat")
        if beat and (now() - datetime.datetime.fromisoformat(beat)).total_seconds() < DEAD_AFTER:
            return False
        run.update(status=STOPPED, note="The app was closed before the queue was finished.")
        for i in d["items"]:
            if i["status"] == RUNNING:
                i.update(status=WAITING)
                i["log"] = (i.get("log") or []) + ["The app was closed while this ran."]
        return True

    def view(self) -> Dict:
        data = self.read()
        if self._mark_dead(data):
            data = self.change(self._mark_dead)
        return data


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------
class StopSignal:
    """What an entry's work asks whether to stop: the user, the clock, the
    credit limit, or a closed project. Looks like a threading.Event."""

    def __init__(self, cancel: threading.Event, stop_at: Optional[datetime.datetime],
                 max_credits: Optional[float], other: Callable[[], str] = lambda: ""):
        self.cancel, self.stop_at, self.max_credits, self.other = cancel, stop_at, max_credits, other
        self.credits = 0.0
        self.note = ""               # something the user should know about the run

    def reason(self) -> str:
        if self.cancel.is_set():
            return "You stopped the queue."
        if self.stop_at and now() >= self.stop_at:
            return f"It was {self.stop_at:%H:%M}, the time to stop."
        if self.max_credits and self.credits >= self.max_credits:
            return f"The limit of {self.max_credits:g} credits was reached."
        return self.other()

    def is_set(self) -> bool:
        return bool(self.reason())

    def wait(self, seconds: float) -> bool:
        """Sleep, but not past a stop. True when there's a reason to stop."""
        end = now() + datetime.timedelta(seconds=seconds)
        while not self.is_set() and now() < end:
            self.cancel.wait(min(1.0, max(0.05, (end - now()).total_seconds())))
        return self.is_set()


def worth_retrying(error: Exception) -> bool:
    """The AI's server failed, which passes. A wrong key or a question that is
    too long doesn't."""
    return isinstance(error, AIError) and not isinstance(error, (AIAuthError, AIContextTooLong))


def run_queue(queue: Queue, work: Callable[[Dict, StopSignal, Callable[[str], None]], Dict],
              stop: StopSignal, start_at: Optional[datetime.datetime] = None,
              changed: Callable[[], None] = lambda: None,
              progress: Callable[..., None] = lambda msg, percent=None: None,
              retry_after=RETRY_AFTER) -> Dict:
    """Wait for the start, then do the entries one after another, including ones
    added meanwhile. ``work(item, stop, log)`` returns the fields to keep; an
    entry that fails never stops the others."""
    beat = threading.Event()
    state = [(WAITING if start_at else RUNNING, None)]      # (status, entry at work)

    def alive():
        while not beat.wait(BEAT_SECONDS):
            try:
                queue.alive(state[0], round(stop.credits, 4))
            except OSError:
                continue                 # one missed beat isn't the end of the run
    threading.Thread(target=alive, name="ai-queue-beat", daemon=True).start()
    done, broke = 0, ""
    try:
        if start_at:
            progress(f"The overnight queue starts at {start_at:%H:%M}")
            while now() < start_at and not stop.is_set():
                stop.wait(min(30, (start_at - now()).total_seconds() + 0.1))
        if not stop.is_set():
            state[0] = (RUNNING, None)
            _keep(lambda: queue.set_run(status=RUNNING))
            changed()
        while not stop.is_set():
            item = _keep(queue.next_waiting)
            if item is None:
                break
            state[0] = (RUNNING, item["id"])
            _run_item(queue, item, work, stop, changed, progress, retry_after)
            state[0] = (RUNNING, None)
            done += 1
            _keep(lambda: queue.set_run(credits=round(stop.credits, 4)))
            changed()
    except Exception as e:
        broke = f"The queue ended early: {e}"
        raise
    finally:
        beat.set()
        why = stop.reason() or broke
        _keep(lambda: queue.set_run(status=STOPPED if why else DONE, ended_at=iso(now()),
                                    note=why or stop.note, credits=round(stop.credits, 4)))
        changed()
    return {"entries": done, "note": why}


def _keep(save: Callable[[], object], waits=(5, 20, 60, 120)):
    """Read or save the queue, and don't give up soon: a night's work is in it."""
    for wait in waits:
        try:
            return save()
        except OSError:
            logger.warning("The overnight queue couldn't be saved; trying again", exc_info=True)
            time.sleep(wait)
    return save()


def _run_item(queue, item, work, stop, changed, progress, retry_after) -> None:
    lines: List[str] = []
    saved = [datetime.datetime.min]

    def log(line: str) -> None:
        if lines and lines[-1] == line:
            return
        lines.append(line)
        del lines[:-MAX_LOG]
        progress(f"{item['title']}: {line.strip()}")
        # Not each line: the whole queue is written every time.
        if (now() - saved[0]).total_seconds() >= 3:
            saved[0] = now()
            try:
                queue.update(item["id"], log=list(lines))
            except OSError:
                return                      # only the progress; the result is kept below
            changed()

    _keep(lambda: queue.update(item["id"], status=RUNNING, started_at=iso(now()), log=[]))
    changed()
    fields: Dict = {}
    for attempt in range(len(retry_after) + 1):
        try:
            fields = {**fields, **work(item, stop, log)}
            # Part of it failed, or nothing was tried: the rest can still work.
            item = {**item, "params": {**item["params"], **fields.pop("retry_params", {})}}
            retry = fields.pop("retry", False)
        except Exception as e:  # noqa: BLE001 — the next entry must still run
            # What an earlier attempt finished stays finished.
            fields = {**fields, **getattr(e, "queue_fields", {}), "error": str(e) or type(e).__name__,
                      "status": PARTLY if fields.get("status") == PARTLY else FAILED}
            retry = worth_retrying(e)
        if not retry or stop.is_set() or attempt == len(retry_after):
            break
        wait = retry_after[attempt]
        log(f"{fields.get('error') or 'Not everything worked'}. Trying again in "
            + (f"{wait // 60} min." if wait >= 60 else f"{wait} s."))
        _keep(lambda: queue.update(item["id"], log=list(lines)))
        changed()
        if stop.wait(wait):
            break
    why = stop.reason()
    if why and fields.get("status") != DONE:
        fields.update(status=PARTLY if fields.get("status") == PARTLY else STOPPED,
                      error=" ".join(filter(None, [why, fields.get("error")])))
    _keep(lambda: queue.update(item["id"], finished_at=iso(now()), log=list(lines), **fields))


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------
_WORD = {DONE: "Done", PARTLY: "Partly done", FAILED: "Failed", STOPPED: "Stopped",
         WAITING: "Not started", RUNNING: "Running"}


def usage_line(usage: Optional[Dict]) -> str:
    from .Logic_AI_Generation import usage_text
    return usage_text(usage) if usage and usage.get("input_tokens") else ""


def report(data: Dict, project: str = "") -> str:
    """The queue's results as Markdown, short enough on top to read on a phone."""
    items = data["items"]
    run = data.get("run") or {}
    count = {s: sum(i["status"] == s for i in items) for s in _WORD}
    out = [f"# Overnight results{f': {project}' if project else ''}", ""]
    if run.get("began_at"):
        out += [f"{run['began_at'].replace('T', ' ')} to "
                f"{(run.get('ended_at') or 'now').replace('T', ' ')}"
                + (f" · {run['credits']:.2f} credits" if run.get("credits") else ""), ""]
    out += [", ".join(f"{n} {_WORD[s].lower()}" for s, n in count.items() if n) + ".", ""]
    if run.get("note"):
        out += [run["note"], ""]
    for n, i in enumerate(items, 1):
        out += [f"## {n}. {i['title']}", "", f"**{_WORD[i['status']]}**"
                + (f" · {usage_line(i.get('usage'))}" if usage_line(i.get("usage")) else ""), ""]
        if i.get("error"):
            out += [f"> {i['error']}", ""]
        for t in i.get("tests") or []:
            out.append(f"- {t['key']} {t['title']}: {t['what']}")
        if i.get("tests"):
            out.append("")
        if i.get("result"):
            out += [i["result"], ""]
        if i.get("answer"):
            out += [i["answer"], ""]
    return "\n".join(out).rstrip() + "\n"
