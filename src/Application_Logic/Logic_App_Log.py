"""
The app's own diary: what happened, how long it took, and what the project looks
like, to find out afterwards how the app behaved with real software.

One file per start of the app, in the log folder of Preferences → Paths (the same
one the Target Tests logs go to), in a folder per day::

    <log folder>/2026-12-28/083012_app.log

``write(tag, text)`` can be called from anywhere and does nothing when no folder
is set. A thread of its own writes the entries about once a second: the virus
scanner of a work PC looks at every write, and the app never waits for the disk.

Passwords, keys and tokens are never written: ``redact`` leaves them out of what
the app logs as data, and ``clean`` out of any text, just before it's written. Names, paths, the
user's changes and code are, so the folder is the user's to choose and nothing is
written without one.
"""
from __future__ import annotations

import atexit
import datetime
import functools
import inspect
import json
import logging
import os
import re
import sys
import threading
import time
import traceback
from collections import Counter, deque
from contextlib import contextmanager
from typing import Any, Optional

from .Logic_Target_Log import TargetLog, clean, shorten

FLUSH_SECONDS = 1.0
STILL_RUNNING = 5.0               # seconds
MAX_FILE = 100_000_000
MAX_WAITING = 50_000              # entries, while the folder can't be reached
SLOW_DB = 0.5                     # seconds

_SECRET = re.compile(r"pass(word|phrase)?$|_pw$|^pw$|api_?key|token$|secret|credential|authorization|"
                     r"client_id|user_code|device_code|salt|canary", re.I)
# Our own modules, and what they use that can fail in interesting ways.
_LOGGERS = ("Application_Logic", "backend", "core", "desktop", "cli")


class _Writer:
    """Writes one log. Only its thread touches the disk: a share that is gone or a
    scanner that holds the file must never hold up the app.

    Adding an entry takes no lock, because Python's logging can call it from
    anywhere, even from a garbage collection in the middle of this code."""

    def __init__(self, folder: str, path: str = "") -> None:
        self.folder, self.path = folder, path
        self.failing = self.full = False
        self.running: dict = {}          # requests at work: key -> (what, began)
        self._queue: deque = deque()
        self._held: list = []            # taken from the queue, not on the disk yet
        self._dropped = self._size = 0
        self._soon = self._end = False
        self._thread = threading.Thread(target=self._run, name="app-log", daemon=True)
        self._thread.start()

    def add(self, entry: str, urgent: bool) -> None:
        if len(self._queue) >= MAX_WAITING:
            self._dropped += 1
            return
        self._queue.append(entry)
        if urgent:
            self._soon = True

    def flush(self, seconds: float) -> None:
        """Wait until everything is written, but not for a folder that is gone."""
        end = time.monotonic() + seconds
        self._soon = True
        while ((self._queue or self._held) and not self.full and self._thread.is_alive()
               and time.monotonic() < end):
            self._soon = True
            time.sleep(0.005)

    def end(self, seconds: float) -> None:
        self.flush(seconds)
        self._end = True

    def _run(self) -> None:
        pause, slept, told = FLUSH_SECONDS, 0.0, set()
        while not self._end and not self.full:
            time.sleep(0.02 if self._soon else 0.1)
            slept += 0.1
            if slept < pause and not (self._soon and not self.failing):
                continue
            slept, self._soon = 0.0, False
            for key, (what, began) in list(self.running.items()):
                if key not in told and time.monotonic() - began >= STILL_RUNNING:
                    told.add(key)
                    self._queue.append(_entry("REQ", f"still running after {STILL_RUNNING:.0f} s: {what}"))
            told &= set(self.running)
            self.failing = not self._save()
            pause = min(pause * 2, 30.0) if self.failing else FLUSH_SECONDS

    def _save(self) -> bool:
        for _ in range(min(len(self._queue), MAX_WAITING - len(self._held))):
            self._held.append(self._queue.popleft())
        if not self._held:
            return True
        try:
            if not self.path or not os.path.exists(self.path):
                self.path = TargetLog.start(self.folder, "app").path
                if not self.path:
                    return False
            data = clean("".join(self._held))
            if self._size + len(data) > MAX_FILE:
                data, self.full = _entry("LOG", "The file reached its size limit; nothing more is written."), True
            if self._dropped:
                data += _entry("LOG", f"{self._dropped} entries were left out: the folder was too slow, or gone.")
            with open(self.path, "a", encoding="utf-8", errors="replace") as f:
                f.write(data)
        except OSError:
            self.full = False
            return False                    # kept, and tried again
        self._size += len(data)
        self._dropped = 0
        self._held.clear()
        return True


def _entry(tag: str, text: Any) -> str:
    now = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
    first, *rest = str(text).splitlines() or [""]
    return f"{now} {tag:<8}{first}\n" + "".join(f"{'':21}{line}\n" for line in rest)


class AppLog:
    def __init__(self) -> None:
        self._writer: Optional[_Writer] = None
        self._handler: Optional[logging.Handler] = None

    # -- on and off ------------------------------------------------------
    @property
    def on(self) -> bool:
        w = self._writer
        return w is not None and not w.full

    @property
    def path(self) -> str:
        """The file, as soon as there is one."""
        return self._writer.path if self._writer else ""

    @property
    def folder(self) -> str:
        return self._writer.folder if self._writer else ""

    @property
    def problem(self) -> str:
        """Why nothing is written just now, for Preferences."""
        w = self._writer
        if w is None:
            return ""
        return "full" if w.full else "unreachable" if w.failing else ""

    def start(self, folder: str, wait: bool = True) -> bool:
        """Write to ``folder`` from now on; "" stops it. False when it can't be
        written to. Without ``wait`` the folder is only looked at in the background,
        and tried again until it's there: the app must start without it too."""
        folder = (folder or "").strip()
        if folder == self.folder and not self.problem:
            return True
        self.stop()
        if not folder:
            return True
        path = ""
        if wait:
            path = TargetLog.start(folder, "app").path      # makes the file, with version and system
            if not path:
                return False
        self._writer = _Writer(folder, path)
        if not wait:
            self.write("LOG", "The app starts")
        self._handler = _Handler(self)
        logging.getLogger().addHandler(self._handler)
        return True

    def stop(self) -> None:
        if self._handler is not None:
            logging.getLogger().removeHandler(self._handler)
            self._handler = None
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.end(3.0)

    # -- writing -----------------------------------------------------------
    def write(self, tag: str, text: Any, urgent: bool = False) -> None:
        """Never waits and never fails. ``urgent``: not only at the next second."""
        writer = self._writer
        if writer is not None and not writer.full:
            writer.add(_entry(tag, text), urgent)

    def error(self, what: str, e: BaseException) -> None:
        self.write("ERROR", f"{what}: {type(e).__name__}: {e}\n" + "".join(
            traceback.format_exception(type(e), e, e.__traceback__)).rstrip(), urgent=True)

    def flush(self, seconds: float = 3.0) -> None:
        if self._writer is not None:
            self._writer.flush(seconds)

    @contextmanager
    def request(self, what: str):
        """While it's at work, the log says so when it takes long."""
        writer, key = self._writer, object()
        if writer is not None:
            writer.running[key] = (what, time.monotonic())
        try:
            yield
        finally:
            if writer is not None:
                writer.running.pop(key, None)


class _Handler(logging.Handler):
    """What the app's modules log anyway, with the tracebacks."""

    def __init__(self, log: AppLog) -> None:
        super().__init__(logging.INFO)
        self._log = log

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.WARNING and not record.name.startswith(_LOGGERS):
            return
        if "Session token" in str(record.msg):
            return
        try:
            text = f"{record.levelname} {record.name}: {record.getMessage()}"
            if record.exc_info and record.exc_info[1] is not None:
                text += "\n" + "".join(traceback.format_exception(*record.exc_info)).rstrip()
            self._log.write("LOG", text, urgent=record.levelno >= logging.ERROR)
        except Exception:  # noqa: BLE001 — a log line is never worth an error
            pass


APP_LOG = AppLog()
atexit.register(APP_LOG.flush, 2.0)
write = APP_LOG.write
error = APP_LOG.error


def redact(value: Any, depth: int = 0) -> Any:
    """Fit to be written: no secrets, and only the beginning of anything long."""
    if isinstance(value, dict):
        return {k: "•••" if _SECRET.search(str(k)) and v not in (None, "", False, True)
                else redact(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        shown = [redact(v, depth + 1) for v in value[:12]]
        return shown + [f"… {len(value) - 12} more"] if len(value) > 12 else shown
    if isinstance(value, str) and len(value) > 300:
        return f"{value[:300]}… ({len(value)} characters)"
    return value


def brief(value: Any, limit: int = 2000) -> str:
    try:
        return shorten(json.dumps(redact(value), ensure_ascii=False, default=str), limit)
    except (TypeError, ValueError):
        return shorten(redact(str(value)), limit)


@contextmanager
def timed(tag: str, what: str, at_least: float = 0.0):
    """Write how long something took, and how it failed."""
    began = time.monotonic()
    try:
        yield
    except Exception as e:
        write(tag, f"{what}: failed after {time.monotonic() - began:.2f} s: {type(e).__name__}: {e}")
        raise
    took = time.monotonic() - began
    if took >= at_least:
        write(tag, f"{what}: {took:.2f} s")


def memory() -> str:
    """The app's memory now, when the system tells it without more software."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class _Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
                    (n, ctypes.c_size_t) for n in ("peak", "now", "a", "b", "c", "d", "e", "f")]
            c = _Counters(cb=ctypes.sizeof(_Counters))
            fn = ctypes.WinDLL("psapi").GetProcessMemoryInfo
            fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Counters), wintypes.DWORD]
            kernel = ctypes.WinDLL("kernel32")
            kernel.GetCurrentProcess.restype = wintypes.HANDLE
            if fn(kernel.GetCurrentProcess(), ctypes.byref(c), c.cb):
                return f"{c.now / 1e6:.0f} MB (highest {c.peak / 1e6:.0f})"
            return ""
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return f"highest {peak / (1e6 if sys.platform == 'darwin' else 1e3):.0f} MB"
    except Exception:  # noqa: BLE001
        return ""


def logged_agent(generate):
    """Around the AI's agent loop: one file with the whole conversation, and a line
    in the diary. Target Tests' answers have a log of their own already."""
    signature = inspect.signature(generate)

    @functools.wraps(generate)
    def run(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        given = bound.arguments
        if not APP_LOG.on or any(getattr(t, "name", "").startswith("target_") for t in given["tools"] or ()):
            return generate(*args, **kwargs)
        who = f"{given['provider_id']} {given['model']}"
        file = TargetLog.start(APP_LOG.folder, "ai", str(given["model"]))
        file.write("MODEL", f"{who}, context {given.get('context_window')}, "
                            f"{brief(given.get('options'))}\ntools: "
                            f"{', '.join(t.name for t in given['tools'] or ()) or 'none'}")
        file.write("SYSTEM", given.get("system_prompt") or "")
        for m in given["messages"]:
            file.write(str(m.get("role", "")).upper()[:6], str(m.get("content", "")))
        tokens: Counter = Counter()
        calls = [0]

        def on_usage(usage, then=given.get("on_usage")):
            tokens.update({k: v for k, v in usage.items() if isinstance(v, (int, float))})
            file.write("USAGE", str(usage))
            if then:
                then(usage)

        def on_tool_result(name, used, out, then=given.get("on_tool_result")):
            calls[0] += 1
            file.write("TOOL", f"{name}({shorten(used, 2000)})\n{shorten(out, 30_000)}")
            if then:
                then(name, used, out)
        given.update(on_usage=on_usage, on_tool_result=on_tool_result)
        began = time.monotonic()
        end = "answered"
        try:
            answer = generate(*bound.args, **bound.kwargs)
            file.write("ANSWER", answer)
            return answer
        except BaseException as e:
            end = f"{type(e).__name__}: {e}"
            file.error("No answer", e)
            raise
        finally:
            write("AI", f"{who}: {end} after {time.monotonic() - began:.1f} s, {calls[0]} lookups, "
                        f"{dict(tokens)}, {os.path.basename(file.path)}")
    return run


# ---------------------------------------------------------------------------
# What the project looks like
# ---------------------------------------------------------------------------
def describe_project(db, why: str) -> None:
    """Numbers that say what the app has to deal with, and how well it fits."""
    if not APP_LOG.on:
        return
    began = time.monotonic()
    try:
        write("PROJECT", f"{why}\n" + "\n".join(_project_lines(db))
              + f"\n(counted in {time.monotonic() - began:.2f} s)")
    except Exception as e:  # noqa: BLE001
        error("Describing the project", e)


def _project_lines(db) -> list:
    one = lambda sql, *p: db.execute(sql, p).fetchone()[0]
    path = db.db_path or ""
    out = [f"file {path}, {os.path.getsize(path) / 1e6:.1f} MB, format {db.stored_schema_version()}, "
           f"{'encrypted' if db.get_meta('enc_scheme') else 'not encrypted'}, "
           f"journal {getattr(db, 'journal_mode', '')}"]
    layout = db.load_column_layout()
    out.append("columns: " + ", ".join(f"{c[0]} [{c[1]}]" for c in layout))
    active = db.get_active_release_id()
    for m in db.get_all_models():
        out.append(f"model {m['name']} ({m['status']}{', deleted' if m['is_deleted'] else ''}): "
                   f"{db.get_row_count(m['id'])} ports")
    for r in db.get_all_releases():
        rid = r["id"]
        files = one("SELECT COUNT(*) FROM release_source_files WHERE release_id=?", rid)
        size = one("SELECT COALESCE(SUM(size),0) FROM release_source_files WHERE release_id=?", rid)
        links = one("SELECT COUNT(*) FROM release_object_edges WHERE release_id=?", rid)
        symbols = "; ".join(
            f"{f['component']} {os.path.basename(f['elf_path'] or '?')}: "
            f"{one('SELECT COUNT(*) FROM elf_functions WHERE elf_hash=?', f['elf_hash'])} functions, "
            f"{one('SELECT COUNT(*) FROM elf_global_vars WHERE elf_hash=?', f['elf_hash'])} variables, "
            f"read by {db.get_parser_backend(f['elf_hash'])}" for f in db.get_release_symbol_files(rid))
        out.append(f"{'baseline' if r['is_baseline'] else 'release'} {r['name']}"
                   f"{' (open)' if rid == active else ''}: {db.count_release_ports(rid)} ports, "
                   f"{files} source files ({size / 1e6:.1f} MB), {links} object links, "
                   f"symbols: {symbols or 'none'}")
    return out


_SCORE = re.compile(r"\((\d+(?:\.\d+)?)\s*%\)")


def _cell(cell) -> str:
    if isinstance(cell, dict):
        cell = cell.get("widget_text") or cell.get("text")
    return str(cell or "").strip()


def describe_matches(db, why: str) -> None:
    """How well the ports match, per model and Match column: the spread of the
    scores, and the ones to look at."""
    if not APP_LOG.on:
        return
    try:
        layout = db.load_column_layout()
        # The matches are in the column right after the one that is searched.
        columns = [(a[0], b[0]) for a, b in zip(layout, layout[1:])
                   if a[1] in ("Port Search", "Function Search", "Variable Search")]
        lines = []
        for m in db.get_all_models():
            rows = [] if m["is_deleted"] else db.get_model_rows(m["id"])
            for searched, col in columns if rows else ():
                spread, worst = Counter(), []
                for row in rows:
                    name, found = _cell(row.get(searched)), _cell(row.get(col))
                    score = _SCORE.search(found)            # "Speed_Get (87.5%)"
                    if not name:
                        spread["no name"] += 1
                    elif not found:
                        spread["no match"] += 1
                        worst.append((-1.0, name, ""))
                    elif score is None:
                        spread["without a score"] += 1
                    else:
                        s = float(score[1])
                        spread[f"{int(s // 10) * 10:3d} %+"] += 1
                        if s < 80:
                            worst.append((s, name, found))
                lines.append(f"{m['name']} / {col}: " + ", ".join(
                    f"{k}: {n}" for k, n in sorted(spread.items(), reverse=True)))
                lines += [f"    {'no match: ' if s < 0 else ''}{a}{f' -> {b}' if b else ''}"
                          for s, a, b in sorted(worst)[:15]]
        if lines:
            write("MATCH", why + "\n" + "\n".join(lines))
    except Exception as e:  # noqa: BLE001
        error("Describing the matches", e)


def describe_verdicts(db, why: str) -> None:
    """The Test columns: how many of each verdict, and the reasons behind them."""
    if not APP_LOG.on:
        return
    try:
        columns = [c[0] for c in db.load_column_layout() if c[1] == "CallTreeTestColumn"]
        lines = []
        for m in db.get_all_models():
            rows = [] if m["is_deleted"] else db.get_model_rows(m["id"])
            for col in columns if rows else ():
                cells = [r[col] for r in rows if isinstance(r.get(col), dict) and r[col].get("text")]
                if not cells:
                    continue
                verdicts = Counter(c["text"] for c in cells)
                lines.append(f"{m['name']} / {col}: " + ", ".join(
                    f"{n} {v}" for v, n in verdicts.most_common()))
                # The names in a reason differ; its shape says what the problem is.
                shapes: dict = {}
                for c in cells:
                    if c["text"] != "Passed":
                        shape = re.sub(r"'[^']*'|\d+", "…", c.get("reason") or "")
                        shapes.setdefault((c["text"], shape), []).append(c.get("function") or "?")
                for (verdict, shape), names in sorted(shapes.items(), key=lambda kv: -len(kv[1]))[:8]:
                    lines.append(f"    {len(names)} x {verdict}: {shape} ({', '.join(names[:8])}"
                                 f"{', …' if len(names) > 8 else ''})")
        if lines:
            write("VERDICT", why + "\n" + "\n".join(lines))
    except Exception as e:  # noqa: BLE001
        error("Describing the verdicts", e)


def describe_code_map(code_map: dict, why: str) -> None:
    """What the Code Map has, and where the source and the binary don't meet."""
    if not APP_LOG.on:
        return
    try:
        functions = (code_map or {}).get("functions") or {}
        count = lambda key: sum(len(f.get(key) or ()) for f in functions.values())
        no_file = [n for n, f in functions.items() if not f.get("file")]
        no_address = [n for n, f in functions.items() if not f.get("address")]
        called = {c for f in functions.values() for c in f.get("calls") or ()}
        unknown = Counter(c for f in functions.values() for c in f.get("calls") or () if c not in functions)
        roots = [n for n, f in functions.items() if f.get("calls") and n not in called]
        some = lambda names, n=20: ", ".join(names[:n]) + (f" … ({len(names)})" if len(names) > n else "")
        write("CODEMAP", "\n".join([
            why, f"{len(functions)} functions, {count('calls')} calls ({count('verified_calls')} verified, "
                 f"{count('added_calls')} only in the compiler's output, {count('image_calls')} from the image), "
                 f"{len(code_map.get('global_variables') or {})} variables, "
                 f"{len(code_map.get('defines') or {})} defines, source read by {code_map.get('source_parser')}",
            f"in the binary, without source: {some(no_file)}",
            f"in the source, not in the binary: {some(no_address)}",
            f"called, but not a known function: {some([n for n, _c in unknown.most_common()])}",
            f"never called, but calling others: {some(sorted(roots))}"]))
    except Exception as e:  # noqa: BLE001
        error("Describing the Code Map", e)
