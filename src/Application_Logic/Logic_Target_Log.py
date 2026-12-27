"""
Diagnostic log of Target Tests: a folder of plain-text files that show what the
app asked of winIDEA and what came back, to find out afterwards why something
didn't work on an ECU nobody else can reach.

One file per activity (a connection check, a run, a debug session, one AI
answer), in a folder per day::

    <log folder>/2026-12-28/101602_run_TT-0001.log

``TargetLog`` writes the file; ``traced`` wraps the winIDEA SDK so that every
call, its arguments, its raw reply and every method the SDK turns out not to
have are written down. Writing never fails the activity it describes: on an
error the log switches itself off.

The files hold scripts, variable values and, for the AI, the whole conversation
with the code it read. They are written only when a folder is set.
"""
from __future__ import annotations

import datetime
import os
import platform
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

MAX_VALUE = 4_000            # characters of one argument or reply
MAX_FILE = 60_000_000        # a runaway test must not fill the disk
_QUIET = {"getCPUStatus"}    # polled 20 times a second: only its result matters


def _now() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]


def shorten(value: Any, limit: int = MAX_VALUE) -> str:
    try:
        text = value if isinstance(value, str) else repr(value)
    except Exception as e:  # noqa: BLE001 — a broken repr is worth knowing, not failing on
        text = f"<{type(value).__name__}, repr failed: {e}>"
    return text if len(text) <= limit else f"{text[:limit]} … ({len(text)} characters)"


_LOGIN = re.compile(r"""(?:(?<=://)|(?<![\w/]))[^\s/:@"']{1,100}:[^\s"']{1,200}@(?=[\w\[])""")
_IN_URL = re.compile(r"""([?&](?:api_?key|key|(?:access_|refresh_)?token|password|passwd|pwd|secret|sig)=)[^&\s"')]+""", re.I)
_NAMED = re.compile(r"""(["'](?:api_?key|(?:access_|refresh_|session_)?token|password|passphrase|secret|authorization|x-api-key|x-goog-api-key)["']\s*:\s*)(["'])(?:\\.|(?!\2)[^\\\n])*\2""", re.I)
_KEYS = re.compile(r"\b(Bearer\s+)[\w.~+/=-]{8,}|\b(sk-|gh[opsu]_|github_pat_|AIza|tid=)[\w;=:.-]{12,}", re.I)


def clean(text: str) -> str:
    """Text without passwords and keys: logins and keys in addresses (also in a
    library's error text or a traceback), fields named like a secret, and what
    looks like a key."""
    if "@" in text:
        text = _LOGIN.sub("•••@", text)
    if "=" in text:
        text = _IN_URL.sub(r"\1•••", text)
    text = _NAMED.sub(r"\1\2•••\2", text)
    return _KEYS.sub(lambda m: (m[1] or m[2]) + "•••", text)


class TargetLog:
    """Appends to one log file. An empty path makes a log that does nothing."""

    def __init__(self, path: str = ""):
        self.path = path
        self._lock = threading.Lock()
        self._types: set = set()
        self._last: dict = {}
        self._size = 0

    def __bool__(self) -> bool:
        return bool(self.path)

    @classmethod
    def start(cls, folder: str, activity: str, detail: str = "") -> "TargetLog":
        """A new file for one activity, opened with what the machine and the app
        are. A folder that can't be written gives a log that does nothing."""
        folder = (folder or "").strip()
        if not folder:
            return cls()
        now = datetime.datetime.now()
        name = "_".join(p for p in (now.strftime("%H%M%S"), activity, detail) if p)
        name = re.sub(r"[^\w.-]+", "-", name)[:80]
        day = Path(folder).expanduser() / now.strftime("%Y-%m-%d")
        try:
            day.mkdir(parents=True, exist_ok=True)
            path = day / f"{name}.log"
            for n in range(2, 100):
                if not path.exists():
                    break
                path = day / f"{name}_{n}.log"
            path.touch()
        except OSError:
            return cls()
        log = cls(str(path))
        log.write("LOG", f"{activity} {detail}".strip())
        log.write("APP", f"Architecture Validator {_app_version()}, Python "
                         f"{sys.version.split()[0]} {8 * (8 if sys.maxsize > 2**32 else 4)}-bit, "
                         f"{platform.platform()}")
        return log

    def write(self, tag: str, text: str) -> None:
        if not self.path:
            return
        lines = clean(str(text)).splitlines() or [""]
        out = f"{_now()} {tag:<8}{lines[0]}\n" + "".join(f"{'':21}{s}\n" for s in lines[1:])
        with self._lock:
            if self._size > MAX_FILE:
                return
            try:
                # Opened for each entry: the runner's process writes to the same
                # file, and a crash of the SDK must not take the last lines along.
                with open(self.path, "a", encoding="utf-8", errors="replace") as f:
                    f.write(out)
                self._size += len(out)
                if self._size > MAX_FILE:
                    with open(self.path, "a", encoding="utf-8") as f:
                        f.write(f"{_now()} LOG     The file reached its size limit; nothing "
                                "more is written.\n")
            except OSError:
                self.path = ""

    def error(self, what: str, e: BaseException) -> None:
        import traceback
        if self.path:
            self.write("ERROR", f"{what}: {type(e).__name__}: {e}\n"
                       + "".join(traceback.format_exception(type(e), e, e.__traceback__)).rstrip())

    def changed(self, key: str, value: str) -> bool:
        """Whether ``value`` differs from the last one under ``key``."""
        if self._last.get(key) == value:
            return False
        self._last[key] = value
        return True

    def describe_type(self, obj: Any) -> None:
        """Once per type: what it offers. The SDK differs between versions."""
        t = type(obj)
        name = t.__name__
        if not self.path or name in self._types:
            return
        self._types.add(name)
        members = [m for m in dir(obj) if not m.startswith("_") and m not in ("this", "thisown")]
        self.write("TYPE", f"{name} has: {', '.join(members) or '(nothing public)'}")


def _app_version() -> str:
    try:
        from desktop import build_info
        info = build_info.current()
        return " ".join(str(info[k]) for k in ("version", "commit") if info.get(k))
    except Exception:  # noqa: BLE001
        return "development"


# ----------------------------------------------------------------------
# The SDK, watched
# ----------------------------------------------------------------------
_PLAIN = (str, bytes, int, float, bool, type(None))


class _Traced:
    """An SDK object whose attribute reads and calls are logged."""

    def __init__(self, obj, name: str, log: TargetLog):
        object.__setattr__(self, "_obj", obj)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_log", log)

    def __getattr__(self, attr):
        try:
            value = getattr(self._obj, attr)
        except AttributeError:
            if not attr.startswith("__"):
                key = f"{self._name}.{attr}"
                if self._log.changed("missing " + key, "yes"):
                    self._log.write("MISSING", f"{key} is not in this SDK")
            raise
        return _wrap(value, f"{self._name}.{attr}", self._log)

    def __setattr__(self, attr, value):
        self._log.write("SDK", f"{self._name}.{attr} = {shorten(unwrap(value))}")
        setattr(self._obj, attr, unwrap(value))

    def __iter__(self):
        return (_wrap(v, f"{self._name}[{i}]", self._log) for i, v in enumerate(self._obj))

    def __len__(self):
        return len(self._obj)

    def __getitem__(self, i):
        return _wrap(self._obj[i], f"{self._name}[{i}]", self._log)

    def __bool__(self):
        return bool(self._obj)

    def __str__(self):
        return str(self._obj)

    def __repr__(self):
        return repr(self._obj)


class _TracedClass(_Traced):
    def __call__(self, *args):
        return _call(self._obj, self._name, args, self._log)


def unwrap(value):
    return value._obj if isinstance(value, _Traced) else value


def _wrap(value, name: str, log: TargetLog):
    if isinstance(value, _PLAIN) or isinstance(value, _Traced):
        return value
    if isinstance(value, type):
        return _TracedClass(value, name, log)
    if callable(value):
        return lambda *args: _call(value, name, args, log)
    log.describe_type(value)
    return _Traced(value, name, log)


def _call(fn, name: str, args: tuple, log: TargetLog):
    raw = [unwrap(a) for a in args]
    short = name.rsplit(".", 1)[-1]
    shown = f"{name}({', '.join(shorten(repr(a) if isinstance(a, str) else a, 300) for a in raw)})"
    quiet = short in _QUIET
    if not quiet and short != "isStopped":
        # Before the call: if the SDK hangs or crashes, this is the last line.
        log.write("SDK", shown)
    began = time.monotonic()
    try:
        result = fn(*raw)
    except BaseException as e:
        log.write("FAILED", f"{shown} after {_ms(began)}: {type(e).__name__}: {e}")
        raise
    if short == "isStopped":
        if log.changed(short, repr(result)):
            log.write("CPU", "stopped" if result else "running")
        return result
    if not quiet:
        filled = [f"{shorten(list(a) if hasattr(a, '__iter__') else a, 1500)}" for a in raw
                  if not isinstance(a, _PLAIN) and hasattr(a, "__len__")]
        log.write("  ->", f"{shorten(repr(result) if isinstance(result, str) else result)}" + (f"; filled: {'; '.join(filled)}" if filled else "")
                  + f"  ({_ms(began)})")
    return _wrap(result, f"{name}()" if not isinstance(fn, type) else short, log)


def _ms(began: float) -> str:
    return f"{(time.monotonic() - began) * 1000:.0f} ms"


def traced(sdk, log: Optional[TargetLog]):
    """The SDK module, with every use of it logged. Without a log: the SDK."""
    return _Traced(sdk, "ic", log) if log else sdk


# ----------------------------------------------------------------------
# What the SDK offers
# ----------------------------------------------------------------------
# Everything WinIdeaBridge uses, so one connection check tells which parts of it
# this winIDEA version can do.
USED = {
    "ConnectionMgr": ("connect", "connectMRU", "isConnected", "disconnect"),
    "CConnectionConfig": ("workspace",),
    "CIDEController": ("getWinIDEAVersion",),
    "CDebugFacade": ("getCPUStatus", "setBP", "deleteAll", "deleteAllBPs", "run", "stop",
                     "reset", "evaluate", "modify", "stepOverHigh", "stepHigh", "stepOutHigh",
                     "runUntilReturn", "getCallStack", "getStackFrames"),
    "CExecutionController": ("call",),
    "CBreakpointController": ("setHWBP", "deleteAllHWBP"),
    "CDataController": ("getStackFrames", "readMemory", "readRegister"),
    "CDataController2": ("setStackFrameContext",),
    "CAddressController": ("getSymbolInfo", "getSourceLocation", "getAddressOfSourceLine",
                           "getSourceLineAtAddress"),
    "CLineDescription": ("E_RESOURCE_FUNCTION", "E_RESOURCE_FILE", "E_SEARCH_ANY",
                         "E_MATCH_PLAIN", "E_MATCH_REG_EX"),
    "CLoaderController": ("verifyDownload", "download"),
    "CSessionCtrl": ("begin_program",),
    "StackFrameVector": (), "StrVector": ("push_back",),
    "IConnectDebug": ("fRealTime", "fMonitor", "gafExpression", "bHW_accRD", "bHW_accWR",
                      "bHW_accRW", "bHW_SizeDefault"),
}


def sdk_inventory(sdk) -> str:
    """Which of the classes and methods the bridge needs this SDK has."""
    sdk = unwrap(sdk)
    lines = []
    for cls, members in USED.items():
        found = getattr(sdk, cls, None)
        if found is None:
            lines.append(f"{cls}: NOT IN THIS SDK")
            continue
        missing = [m for m in members if not hasattr(found, m)]
        lines.append(f"{cls}: " + (f"missing {', '.join(missing)}" if missing else "ok"))
    lines.append("All names: " + ", ".join(n for n in dir(sdk) if not n.startswith("_")))
    return "\n".join(lines)
