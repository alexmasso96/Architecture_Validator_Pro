"""
Target bridge for Target Tests — the one place that talks to a debugger.

``TargetBackend`` is the small interface everything else uses: the test
runner, the debug session and the AI chat's target tools. Two backends:

``WinIdeaBridge``
    winIDEA through its ``isystem.connect`` Python SDK. The SDK must match the
    winIDEA build, so it's loaded from the selected winIDEA installation first
    and only then from whatever is installed in Python. winIDEA runs on Windows
    only; elsewhere the import fails and the bridge reports "not available".
    Calls that differ between winIDEA versions stay inside this class: the rest
    of the app never sees a version number.

``SimulatedTarget``
    A tiny in-process model of a program (functions, variables, ``if``
    branches, calls). It drives the tests of this feature and the in-app
    tutorial, and lets someone try the view without an ECU.

Pure module: no DB, no HTTP.
"""
from __future__ import annotations

import ast
import functools
import glob
import importlib
import os
import re
import sys
import time
from typing import Callable, Dict, List, Optional

from .Logic_Target_Log import TargetLog, sdk_inventory, traced

# A check result: ok True = passed, False = failed, None = not checked.
Check = Dict[str, object]

DEFAULT_PROBE = "main"


class TargetError(Exception):
    """A debugger operation failed; the message is shown to the user / model."""


class TargetUnavailable(TargetError):
    """No debugger can be reached (SDK missing, winIDEA not running, …)."""


# ======================================================================
# Interface
# ======================================================================
class TargetBackend:
    """What a test, a debug session and the AI may do with a target.

    Locations are a function name, a file plus a line, or a function (or file)
    plus the text of one of its lines. Call stacks are outermost first:
    ``["main", "Os_Task10ms", "Speed_Main"]``.
    """

    kind = "abstract"

    def connect(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def info(self) -> dict:
        return {"kind": self.kind}

    def checks(self) -> List[Check]:
        raise NotImplementedError

    def reset(self) -> None:
        raise NotImplementedError

    def set_breakpoint(self, location: str, line=None,
                       text: Optional[str] = None) -> Optional[str]:
        """``text``: part of a source line in the function or file ``location``.
        It has to fit exactly one line with code; that line comes back as
        "file:line". ``line`` may hold the text too."""
        raise NotImplementedError

    def clear_breakpoints(self) -> None:
        raise NotImplementedError

    def run(self) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError

    def wait_until_stopped(self, timeout_s: float) -> bool:
        raise NotImplementedError

    def status(self) -> dict:
        """{"state": "running"|"stopped", "function", "file", "line"}."""
        raise NotImplementedError

    def read(self, expr: str) -> str:
        raise NotImplementedError

    def write(self, expr: str, value) -> None:
        raise NotImplementedError

    def call_stack(self) -> List[str]:
        raise NotImplementedError

    def registers(self) -> Dict[str, str]:
        return {}

    def step(self, kind: str = "over") -> None:
        raise NotImplementedError

    # -- beyond stepping and reading variables. A backend that can't do one of
    # -- these says so; nothing else depends on them.
    def _unsupported(self, what: str):
        raise TargetError(f"{what} isn't supported on this target ({self.kind}).")

    def set_data_breakpoint(self, variable: str, access: str = "write") -> None:
        """Stop when ``variable`` is read, written or either ('read', 'write',
        'any'). Cleared by ``clear_breakpoints``."""
        self._unsupported("A data breakpoint")

    def read_frame(self, expr: str, frame: int) -> str:
        """``read`` in a caller's stack frame: 0 is where the target stopped,
        1 its caller, and so on."""
        self._unsupported("Reading in another stack frame")

    def symbol_info(self, name: str) -> dict:
        """``{name, address, size, type}`` of a variable or function in the
        program that's loaded."""
        self._unsupported("Symbol information")

    def verify_image(self) -> str:
        """Compare the program on the target with the files winIDEA downloads.
        Returns what was checked; raises when they differ."""
        self._unsupported("Verifying the image")

    def read_memory(self, address: int, size: int) -> bytes:
        self._unsupported("Reading memory by address")

    def read_register(self, name: str) -> str:
        self._unsupported("Reading a register")

    def call_function(self, name: str, args: Optional[List[str]] = None) -> str:
        """Run a function on the target and return what it returned, as text.
        It changes the target's state like a memory write does."""
        self._unsupported("Calling a function")

    def flash(self) -> None:
        """Program the target with the files winIDEA is set up to download."""
        self._unsupported("Flashing")


def summarize_checks(checks: List[Check]) -> dict:
    failed = [c for c in checks if c.get("ok") is False]
    return {"ok": not failed, "checks": checks,
            "message": ("" if not failed else
                        "Connection check failed: " + "; ".join(
                            f"{c['name']} — {c.get('detail', '')}" for c in failed))}


DATA_ACCESS = ("read", "write", "any")
MAX_MEMORY_READ = 1024
MAX_CALL_ARGS = 8


def _access(access: str) -> str:
    access = str(access or "write").lower()
    if access not in DATA_ACCESS:
        raise TargetError("A data breakpoint is on 'read', 'write' or 'any'.")
    return access


# ======================================================================
# winIDEA (isystem.connect)
# ======================================================================
_SDK_SUBDIRS = ("", "sdk/python", "SDK/Python", "sdk", "SDK", "python", "Python")


def _sdk_paths(winidea_dir: str) -> List[str]:
    """Folders under a winIDEA installation that may hold ``isystem/connect``."""
    if not winidea_dir or not os.path.isdir(winidea_dir):
        return []
    found = []
    for sub in _SDK_SUBDIRS:
        base = os.path.join(winidea_dir, sub)
        if os.path.isdir(os.path.join(base, "isystem")):
            found.append(base)
    if not found:
        for pkg in glob.glob(os.path.join(winidea_dir, "*", "*", "isystem")) + \
                glob.glob(os.path.join(winidea_dir, "*", "isystem")):
            found.append(os.path.dirname(pkg))
    return found


def _python_versions(path: str) -> List[str]:
    """The Python versions ('3.12') an SDK folder has a compiled part for."""
    found = set()
    for pattern in ("*.pyd", "*.so"):
        for f in glob.glob(os.path.join(path, "isystem", "**", pattern), recursive=True):
            m = re.search(r"(?:cp|cpython-|python|_)3(\d{1,2})", os.path.basename(f))
            if m:
                found.add(int(m[1]))
    return [f"3.{n}" for n in sorted(found)]


def _why_not(path: str, e: Exception) -> str:
    """Why an SDK folder couldn't be used, with what to do when the reason is
    the Python version: each winIDEA's SDK is compiled for certain ones."""
    mine = f"{sys.version_info[0]}.{sys.version_info[1]}"
    has = _python_versions(path)
    text = f"{path}: {type(e).__name__}: {e}"
    if has and mine not in has:
        text += (f" — this SDK is built for Python {', '.join(has)}, and the app runs on {mine}. "
                 f"Install the SDK version that matches your winIDEA for Python {mine} into a "
                 "folder of its own (pip install --target <folder> isystem.connect==<version>) "
                 "and choose that folder as the winIDEA folder")
    return text


def load_sdk(winidea_dir: str = "", importer: Callable = importlib.import_module,
             log: Optional[TargetLog] = None):
    """``(module, where)`` for ``isystem.connect``: the installation's copy first,
    then the Python environment's. Raises ``TargetUnavailable`` when neither
    imports (always so on Linux and macOS)."""
    errors = []
    log = log or TargetLog()
    paths = _sdk_paths(winidea_dir)
    log.write("SDK", f"looking for isystem.connect under {winidea_dir or '(no winIDEA folder set)'}: "
                     f"{', '.join(paths) or 'no isystem folder there'}")
    if winidea_dir and not paths:
        errors.append(f"{winidea_dir}: no isystem folder in it")
    for path in paths:
        sys.path.insert(0, path)
        try:
            for name in [m for m in sys.modules if m == "isystem" or m.startswith("isystem.")]:
                del sys.modules[name]
            return importer("isystem.connect"), path
        except Exception as e:  # noqa: BLE001 — try the next place
            log.error(f"Loading {path} (built for Python "
                      f"{', '.join(_python_versions(path)) or '?'})", e)
            errors.append(_why_not(path, e))
        finally:
            try:
                sys.path.remove(path)
            except ValueError:
                pass
    try:
        return importer("isystem.connect"), "python environment"
    except Exception as e:  # noqa: BLE001
        log.error("Loading isystem.connect from the Python environment", e)
        errors.append(f"python environment: {e}")
    raise TargetUnavailable(
        "winIDEA's isystem.connect SDK could not be loaded"
        + (" (winIDEA runs on Windows only)" if os.name != "nt" else "")
        + ". " + " | ".join(errors))


_FILE_RE = re.compile(r"[/\\]|\.(c|h|cc|cpp|cxx|hh|hpp|hxx|tpp|ipp|inl|inc|s|si|asm|arm|src|"
                      r"800|850)$", re.I)


def is_file(location: str) -> bool:
    """Whether a location names a source file (else: a function, which may be
    qualified with its file: ``"speed.c"#Speed_Main``)."""
    return "#" not in location and _FILE_RE.search(location) is not None


def _base(path: str) -> str:
    return re.split(r"[/\\]", path)[-1].lower()


def split_location(location, line=None, text=None) -> tuple:
    """(location, line number or None, text or None). A script may give the text
    where the line number goes."""
    location = str(location).strip()
    if isinstance(line, str):
        if line.strip().isdecimal():
            line = int(line)
        elif line.strip():
            if text:
                raise TargetError("Give a line number or the line's text, not two texts.")
            line, text = None, line
        else:
            line = None
    if text is not None:
        text = str(text).strip()
        if not text:
            raise TargetError("The text to look for is empty.")
        if "\n" in text:
            raise TargetError("The text has to be on one source line.")
        if line is not None:
            raise TargetError("Give a line number or the line's text, not both.")
    if line is None and text is None and is_file(location):
        raise TargetError(f"'{location}' is a file: give a line number or the line's text too.")
    if line is not None:
        line = int(line)
        if not is_file(location) and ("." not in location or "#" in location):
            raise TargetError(f"A line number needs a source file, but '{location}' is a function. "
                              "Give the file, or the function with the line's text.")
    return location, line, text


def not_one_line(text: str, where: str, lines: List[int]) -> TargetError:
    if not lines:
        return TargetError(f"No line with code in {where} contains '{text}'. Lines without code, "
                           "such as comments, declarations and code the compiler removed, can't "
                           "stop the target.")
    return TargetError(f"'{text}' is on {len(lines)} lines in {where}: "
                       f"{', '.join(map(str, lines))}. Give more of the line's text, or the file "
                       "and the line number.")


def no_code_there(file: str, line: int, near: List[int]) -> TargetError:
    return TargetError(f"{file}:{line} has no code, so the target can't stop there. "
                       f"The nearest lines with code: {', '.join(map(str, near))}.")


def _first(obj, names, *args):
    """Call the first method of ``names`` that ``obj`` has."""
    for n in names:
        fn = getattr(obj, n, None)
        if callable(fn):
            return fn(*args)
    raise AttributeError(names[0])


class WinIdeaBridge(TargetBackend):
    """winIDEA over ``isystem.connect``.

    Every SDK call goes through this class. The calls were checked against the
    SDK's own source (isystem.connect 9.26), not yet against a target: what's
    left to confirm on an ECU is the order of the stack frames (``_frames``).
    """

    kind = "winidea"

    def __init__(self, workspace: str = "", winidea_dir: str = "",
                 probe: str = DEFAULT_PROBE, sdk=None, log: Optional[TargetLog] = None):
        self.workspace = workspace
        self.winidea_dir = winidea_dir
        self.probe = probe or DEFAULT_PROBE
        self.log = log or TargetLog()
        self.ic = traced(sdk, self.log) if sdk is not None else None
        self.sdk_where = "given" if sdk is not None else ""
        self.cmgr = None
        self.dbg = None
        self.exe = None
        self.bpc = None
        self.data = None
        self._data_bps = False
        self._unknown_files = set()        # winIDEA has no code for these names

    # -- connection -------------------------------------------------------
    def connect(self) -> None:
        if self.ic is None:
            sdk, self.sdk_where = load_sdk(self.winidea_dir, log=self.log)
            self.log.write("SDK", f"loaded from {self.sdk_where}: "
                                  f"{getattr(sdk, '__file__', '?')}")
            if self.log:
                self.log.write("SDK", "what the app needs from it:\n" + sdk_inventory(sdk))
            self.ic = traced(sdk, self.log)
        ic = self.ic
        try:
            self.cmgr = ic.ConnectionMgr()
            if self.workspace:
                cfg = ic.CConnectionConfig()
                cfg.workspace(self.workspace)
                self.cmgr.connect(cfg)
            else:
                self.cmgr.connectMRU("")
        except Exception as e:  # noqa: BLE001
            self.cmgr = None
            raise TargetUnavailable(f"Could not connect to winIDEA: {e}") from e
        self.dbg = ic.CDebugFacade(self.cmgr)
        self.exe = ic.CExecutionController(self.cmgr)
        self.bpc = ic.CBreakpointController(self.cmgr)

    def close(self) -> None:
        if self.cmgr is not None:
            try:
                self.cmgr.disconnect(0)
            except Exception:  # noqa: BLE001 — disconnecting must not fail
                pass
        self.cmgr = self.dbg = self.exe = self.bpc = self.data = None

    def _require(self):
        if self.dbg is None:
            raise TargetUnavailable("Not connected to winIDEA.")

    def _call(self, what: str, fn, *args):
        self._require()
        try:
            return fn(*args)
        except TargetError:
            raise
        except Exception as e:  # noqa: BLE001 — SDK errors reach the user as text
            raise TargetError(f"{what} failed: {e}") from e

    # -- versions -----------------------------------------------------------
    def winidea_version(self) -> str:
        try:
            ide = self.ic.CIDEController(self.cmgr)
            v = ide.getWinIDEAVersion()
            return f"{v.getMajor()}.{v.getMinor()}.{v.getBuild()}"
        except Exception:  # noqa: BLE001
            return "unknown"

    def sdk_version(self) -> str:
        for name in ("getModuleVersion", "getVersion"):
            fn = getattr(self.ic, name, None)
            if callable(fn):
                try:
                    return str(fn())
                except Exception:  # noqa: BLE001
                    pass
        return str(getattr(self.ic, "__version__", "unknown"))

    def info(self) -> dict:
        return {"kind": self.kind, "workspace": self.workspace,
                "winidea_version": self.winidea_version() if self.cmgr else "",
                "sdk_version": self.sdk_version() if self.ic else "",
                "sdk_location": self.sdk_where}

    # -- connection check ------------------------------------------------
    def checks(self) -> List[Check]:
        out: List[Check] = []
        try:
            if self.dbg is None:
                self.connect()
        except TargetUnavailable as e:
            sdk_ok = self.ic is not None
            out.append({"name": "SDK", "ok": sdk_ok,
                        "detail": (f"isystem.connect from {self.sdk_where}" if sdk_ok
                                   else str(e))})
            if sdk_ok:
                out.append({"name": "winIDEA", "ok": False, "detail": str(e)})
            return out
        win, sdk = self.winidea_version(), self.sdk_version()
        out.append({"name": "SDK", "ok": True,
                    "detail": f"isystem.connect {sdk} from {self.sdk_where}"})
        connected = bool(_safe(lambda: self.cmgr.isConnected(), True))
        out.append({"name": "winIDEA", "ok": connected,
                    "detail": f"winIDEA {win}" + (f", workspace {self.workspace}"
                                                  if self.workspace else "")})
        match = _versions_match(win, sdk)
        out.append({"name": "SDK matches winIDEA", "ok": match,
                    "detail": f"winIDEA {win}, SDK {sdk}"
                    + ("" if match is not False else
                       " — select the winIDEA folder in Preferences so its own SDK is used")})
        try:
            st = self.status()
            out.append({"name": "Target", "ok": True,
                        "detail": f"debugger connected, CPU {st['state']}"})
        except TargetError as e:
            out.append({"name": "Target", "ok": False, "detail": str(e)})
            return out
        try:
            self.read(self.probe)
            out.append({"name": "Memory read", "ok": True, "detail": f"read '{self.probe}'"})
        except TargetError as e:
            out.append({"name": "Memory read", "ok": False, "detail": str(e)})
        return out

    # -- execution -------------------------------------------------------
    def reset(self) -> None:
        self._call("Reset", self.dbg.reset)

    def set_breakpoint(self, location: str, line=None,
                       text: Optional[str] = None) -> Optional[str]:
        self._require()
        location, line, text = split_location(location, line, text)
        if text is not None:
            file, line = self._find_line(location, text)
            self._call(f"Breakpoint at {file}:{line}", self.dbg.setBP, line, file)
            return f"{file}:{line}"
        if line is None:
            self._call(f"Breakpoint at {location}", self.dbg.setBP, location)
            return None
        near = self._lines_near(location, line)
        if near and line not in near:
            raise no_code_there(location, line, near)
        self._call(f"Breakpoint at {location}:{line}", self.dbg.setBP, line, location)
        return None

    # Only lines that have code can stop the target. How far around such a line to
    # look for some to name, how far to find out whether winIDEA knows the file at
    # all, and how many lines a text may be on.
    NEAR = 10
    FAR = 200
    MAX_SAME = 50

    def _code_at(self, ctl, file: str, line: int) -> Optional[List[int]]:
        """The addresses of a source line's code: [] for a line without code (or
        a file winIDEA doesn't know), None when this SDK can't tell."""
        try:
            return [int(a) for a in ctl.getAddressOfSourceLine(file, int(line))]
        except Exception as e:  # noqa: BLE001 — the caller decides what that means
            self.log.error(f"Addresses of {file}:{line}", e)
            return None

    def _lines_near(self, file: str, line: int) -> List[int]:
        """[line] when it has code, else the nearest lines that have. Empty when
        winIDEA can't say: the breakpoint is then set unchecked."""
        ctl = _safe(lambda: self.ic.CAddressController(self.cmgr), None)
        found = self._code_at(ctl, file, line) if ctl is not None else None
        if found:
            return [line]
        if found is None:
            return []
        near = []
        for d in range(1, (self.NEAR if file in self._unknown_files else self.FAR) + 1):
            near += [n for n in (line - d, line + d) if n > 0 and self._code_at(ctl, file, n)]
            if len(near) >= 2 or (near and d >= self.NEAR):
                break
        if not near:
            self._unknown_files.add(file)
        return sorted(near)

    def _function_end(self, ctl, file: str, begin: int, search) -> Optional[int]:
        """The last line of the function that starts at ``begin``: the first line
        from the left margin that is a closing brace, or ends in one (a function
        on one line). The size of the function's code is no substitute: inlined
        helpers and moved code don't keep to it. ``search(start, pattern)`` gives
        the line of a match, ``start`` counted from ``begin``."""
        start = 0
        for _ in range(self.MAX_SAME):
            end = _safe(lambda: search(start, r"^\}.*$|^[^\s#/].*\}\s*$"), 0)
            if end < begin + start:
                return None
            # "};" also closes a table inside the function; that has no code.
            table = _safe(lambda: search(start, r"^\}\s*;.*$"), 0) == end
            if not table or self._code_at(ctl, file, end):
                return end
            start = end + 1 - begin
        return None

    def _find_line(self, location: str, text: str) -> tuple:
        """(file, line) of the only line with code that contains ``text``, in a
        function or a file. winIDEA looks for it (``getSourceLocation``) in the
        source it debugs, so the line fits the program on the target. A place
        that can't be confirmed is refused: an unattended test would stop
        somewhere else, or never, and nobody would notice."""
        ic = self.ic
        D = ic.CLineDescription
        ctl = ic.CAddressController(self.cmgr)
        in_file = is_file(location)
        kind = D.E_RESOURCE_FILE if in_file else D.E_RESOURCE_FUNCTION

        def look(start: int, pattern: str = "", how=D.E_MATCH_PLAIN):
            """(file, line) of the first match from line ``start`` on: 1-based in a
            file, counted from its first line in a function. Always searches to the
            end of the file. Without a pattern: line ``start`` itself."""
            loc = ctl.getSourceLocation(D(kind, location, start, bool(pattern), 0,
                                          D.E_SEARCH_ANY, how, pattern, 0))
            return str(loc.getFileName()), int(loc.getLineNumber())

        begin, shift, end, names = 1, 0, None, []
        if not in_file:
            own_file, begin = self._call(f"Looking up {location}", look, 0)
            if begin <= 0:
                raise TargetError(f"winIDEA doesn't know where {location} is in the source.")
            shift = begin
            end = self._function_end(ctl, own_file, begin,
                                     lambda start, how: look(start, how, D.E_MATCH_REG_EX)[1])
            if end is None:
                raise TargetError(f"winIDEA can't tell where {location} ends, so the text can't be "
                                  "looked for in it. Give the file and the line number.")
            # The search may name the file differently (a local path) than the
            # program does; addresses and breakpoints need the program's name.
            address = _safe(lambda: int(self.symbol_info(location)["address"], 0) & ~1, None)
            at = _safe(lambda: ctl.getSourceLineAtAddress(address), None) if address else None
            if at is not None and int(at.getLineNumber()) > 0:
                names = [n for n in (own_file, str(at.getFileName()))
                         if _base(n) == _base(own_file)
                         and self._code_at(ctl, n, int(at.getLineNumber()))]

        hits, empty, start = [], None, begin
        for _ in range(self.MAX_SAME):
            try:
                file, line = look(start - shift, text)
            except AttributeError:
                raise
            except Exception as e:  # noqa: BLE001 — also how "not found" may be reported
                self.log.error(f"Looking for '{text}' in {location}", e)
                if start == begin:
                    raise TargetError(f"winIDEA didn't find '{text}' in {location}: {e}") from e
                break
            if line < start or (end is not None and line > end):
                break                                     # none (0), begun again, or past the end
            if names:
                file = names[0]
            at = self._code_at(ctl, file, line)
            if in_file and not at and _base(file) == _base(location) \
                    and self._code_at(ctl, location, line):
                file, at = location, [0]
            if at is None:
                raise TargetError(f"winIDEA can't tell whether {file}:{line} has code. Give the "
                                  "file and the line number instead of the text.")
            if at:
                hits.append((file, line))
            else:
                empty = empty or (file, line)
            start = line + 1
        else:
            raise TargetError(f"'{text}' is on more than {self.MAX_SAME} lines in {location}. "
                              "Give more of the line's text.")
        if not hits and empty:
            near = self._lines_near(*empty)
            if not near:
                raise TargetError(f"winIDEA found '{text}' at {empty[0]}:{empty[1]}, but it knows no "
                                  "code for a file of that name. Check the source paths in winIDEA, "
                                  "or give the file as winIDEA shows it, and the line number.")
            raise no_code_there(*empty, near)
        if len(hits) != 1:
            raise not_one_line(text, location, [n for _f, n in hits])
        return hits[0]

    def clear_breakpoints(self) -> None:
        self._call("Clearing breakpoints",
                   lambda: _first(self.dbg, ("deleteAll", "deleteAllBPs")))
        # Also those an earlier connection left. Only failing to clear our own is
        # an error: an older SDK, or a target without them, has none to clear.
        try:
            self._call("Clearing data breakpoints", lambda: self.bpc.deleteAllHWBP())
        except TargetError:
            if self._data_bps:
                raise
        self._data_bps = False

    def set_data_breakpoint(self, variable: str, access: str = "write") -> None:
        """``CBreakpointController.setHWBP``: any address of the variable, no
        value compare. The probe has only a few of these."""
        d = self.ic.IConnectDebug
        flag = {"read": d.bHW_accRD, "write": d.bHW_accWR, "any": d.bHW_accRW}[_access(access)]
        self._call(f"Data breakpoint on '{variable}'", self.bpc.setHWBP,
                   flag, d.bHW_SizeDefault, 0, True, str(variable), 0)
        self._data_bps = True

    def run(self) -> None:
        self._call("Run", self.dbg.run)

    def stop(self) -> None:
        self._call("Stop", self.dbg.stop)

    def wait_until_stopped(self, timeout_s: float) -> bool:
        self._require()
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            if self.status()["state"] == "stopped":
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def status(self) -> dict:
        st = self._call("Reading the CPU status", self.dbg.getCPUStatus)
        stopped = bool(_safe(st.isStopped, False))
        out = {"state": "stopped" if stopped else "running",
               "function": None, "file": None, "line": None}
        if stopped:
            # Only the frame the target stopped in: much faster than all of them.
            frames = _safe(lambda: self._stack_frames(active_only=True), [])
            if frames:
                out["function"] = _frame_name(frames[0])
                out["file"] = _frame_value(frames[0], ("getFileName", "FileName")) or None
                line = _frame_value(frames[0], ("getLineNumber", "LineNumber"))
                out["line"] = int(line) if str(line).isdigit() and int(line) > 0 else None
        return out

    def read(self, expr: str) -> str:
        v = self._call(f"Reading '{expr}'", self.dbg.evaluate,
                       self.ic.IConnectDebug.fRealTime, expr)
        return _value_text(v)

    def _data_ctrl(self):
        self._require()
        if self.data is None:
            self.data = self.ic.CDataController(self.cmgr)
        return self.data

    def read_frame(self, expr: str, frame: int) -> str:
        """``CDataController2.setStackFrameContext`` makes a frame's locals and
        arguments readable; the current frame is selected again afterwards."""
        frame = int(frame)
        if frame <= 0:
            return self.read(expr)
        self._require()
        ctl = self._call("Selecting the stack frame", self.ic.CDataController2, self.cmgr)
        self._call(f"Selecting stack frame {frame}", ctl.setStackFrameContext, 0, frame)
        try:
            return self.read(expr)
        finally:
            _safe(lambda: ctl.setStackFrameContext(0, 0), None)

    def symbol_info(self, name: str) -> dict:
        d = self.ic.IConnectDebug
        self._require()
        ctl = self.ic.CAddressController(self.cmgr)
        info = self._call(f"Looking up '{name}'", ctl.getSymbolInfo,
                          d.fMonitor | d.gafExpression, str(name))
        return {"name": str(name), "address": f"0x{int(info.getAddress()):08X}",
                "size": int(info.getSizeMAUs()),
                "type": str(_safe(lambda: info.toString(), "")).strip()}

    def verify_image(self) -> str:
        """``CLoaderController.verifyDownload`` raises when the target differs
        from winIDEA's download files."""
        self._require()
        ctl = self.ic.CLoaderController(self.cmgr)
        self._call("Verifying the image", ctl.verifyDownload)
        return "The program on the target matches winIDEA's download files."

    def read_memory(self, address: int, size: int) -> bytes:
        """``CDataController.readMemory``: the bytes, then one access byte each
        that says whether that byte could be read."""
        size = max(1, min(int(size), MAX_MEMORY_READ))
        raw = list(self._call(f"Reading memory at 0x{int(address):X}",
                              self._data_ctrl().readMemory,
                              self.ic.IConnectDebug.fRealTime, 0, int(address), size, 1))
        data, access = raw[:size], raw[size:2 * size]
        ok = getattr(self.ic, "ACCESS_OK", None)
        if ok is not None and any(a != ok for a in access):
            raise TargetError(f"Memory at 0x{int(address):X} couldn't be read.")
        return bytes(int(b) & 0xFF for b in data)

    def read_register(self, name: str) -> str:
        v = self._call(f"Reading register '{name}'", self._data_ctrl().readRegister,
                       self.ic.IConnectDebug.fRealTime, str(name))
        return _value_text(v)

    def call_function(self, name: str, args: Optional[List[str]] = None) -> str:
        """``CExecutionController.call``: arguments of primitive types only,
        given as text. The target has to be stopped with its stack set up."""
        args = [str(a) for a in (args or [])]
        if len(args) > MAX_CALL_ARGS:
            raise TargetError(f"A function call takes at most {MAX_CALL_ARGS} arguments.")
        if len(args) > 3:
            vec = self.ic.StrVector()
            for a in args:
                vec.push_back(a)
            return str(self._call(f"Calling {name}", self.exe.call, str(name), vec))
        return str(self._call(f"Calling {name}", self.exe.call, str(name), *args))

    def flash(self) -> None:
        """Programs the files of winIDEA's session (``CSessionCtrl.begin_program``;
        ``CLoaderController.download`` before winIDEA 9.21). The target is left
        at its reset vector."""
        self._require()
        ic = self.ic
        if hasattr(ic, "CSessionCtrl") and hasattr(ic.CSessionCtrl, "begin_program"):
            self._call("Flashing", ic.CSessionCtrl(self.cmgr).begin_program)
        else:
            self._call("Flashing", ic.CLoaderController(self.cmgr).download)

    def write(self, expr: str, value) -> None:
        self._call(f"Writing '{expr}'", self.dbg.modify,
                   self.ic.IConnectDebug.fMonitor, expr, str(value))

    def step(self, kind: str = "over") -> None:
        names = {"over": ("stepOverHigh", "stepHigh"), "into": ("stepHigh",),
                 "out": ("stepOutHigh", "runUntilReturn")}.get(kind, ("stepHigh",))
        self._call(f"Step {kind}", lambda: _first(self.dbg, names))

    def call_stack(self) -> List[str]:
        return self._call("Reading the call stack", self._frames)

    def _stack_frames(self, active_only: bool = False) -> list:
        """The SDK's stack frames, the current one first.

        ``CDataController.getStackFrames(isActiveFrameOnly, isAbsPaths, frames)``
        fills a ``StackFrameVector`` with ``CStackFrame`` objects (isystem.connect
        9.12 and later). An SDK without it is asked the older ways.
        """
        ic, cmgr = self.ic, self.cmgr
        if hasattr(ic, "CDataController") and hasattr(ic, "StackFrameVector"):
            if self.data is None:
                self.data = ic.CDataController(cmgr)
            frames = ic.StackFrameVector()
            self.data.getStackFrames(bool(active_only), False, frames)
            return list(frames)
        for name in ("getCallStack", "getStackFrames"):
            if callable(getattr(self.dbg, name, None)):
                return list(getattr(self.dbg, name)())
        raise TargetError("Reading the call stack isn't available in this "
                          "isystem.connect version.")

    def _frames(self) -> List[str]:
        """Function names, outermost first.

        TO CONFIRM on an ECU: winIDEA is taken to list the current frame first.
        """
        return list(reversed([_frame_name(f) for f in self._stack_frames()]))


def _needs_sdk(fn):
    """A part of the SDK that this winIDEA version doesn't have ends in an error
    that says so, not in a bug in the app."""
    @functools.wraps(fn)
    def run(self, *args, **kw):
        try:
            return fn(self, *args, **kw)
        except AttributeError as e:
            self.log.error(fn.__name__, e)
            raise TargetError(f"This winIDEA version's SDK can't do that ({e}).") from e
    return run


for _n in ("connect", "reset", "set_breakpoint", "clear_breakpoints", "set_data_breakpoint", "run",
           "stop", "status", "read", "read_frame", "symbol_info", "verify_image", "read_memory",
           "read_register", "call_function", "flash", "write", "step", "call_stack"):
    setattr(WinIdeaBridge, _n, _needs_sdk(getattr(WinIdeaBridge, _n)))


def _value_text(v) -> str:
    """A CValueType (or whatever an older SDK returns) as text."""
    if hasattr(v, "getResult") or hasattr(v, "toString"):
        return str(_first(v, ("getResult", "toString")))
    return str(v)


def _frame_value(frame, names):
    """A stack frame's field, whether the SDK gives a method or an attribute."""
    for attr in names:
        v = getattr(frame, attr, None)
        if v is not None:
            return v() if callable(v) else v
    return None


def _frame_name(frame) -> str:
    name = _frame_value(frame, ("getFunction", "getFunctionName", "FunctionName",
                                "functionName", "name"))
    return str(name if name is not None else frame)


def _safe(fn, default):
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return default


def _versions_match(winidea: str, sdk: str) -> Optional[bool]:
    """True/False when both are known (major.minor.build), else None."""
    def parts(v):
        nums = [p for p in str(v).replace("-", ".").split(".") if p.isdigit()]
        return tuple(nums[:3]) if len(nums) >= 3 else None
    a, b = parts(winidea), parts(sdk)
    if a is None or b is None:
        return None
    return a == b


# ======================================================================
# Simulator
# ======================================================================
_SAFE_NODES = (ast.Expression, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare,
               ast.Name, ast.Load, ast.Constant, ast.And, ast.Or, ast.Not,
               ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
               ast.BitAnd, ast.BitOr, ast.BitXor, ast.LShift, ast.RShift,
               ast.USub, ast.UAdd, ast.Invert, ast.Eq, ast.NotEq, ast.Lt,
               ast.LtE, ast.Gt, ast.GtE)


def eval_expr(expr: str, variables: Dict[str, object]):
    """A C-like expression over variables: arithmetic, comparisons, and/or."""
    text = str(expr).replace("&&", " and ").replace("||", " or ")
    text = text.replace("!=", "\x00").replace("!", " not ").replace("\x00", "!=")
    tree = ast.parse(text.strip(), mode="eval")
    for node in ast.walk(tree):
        if not isinstance(node, _SAFE_NODES):
            raise TargetError(f"Unsupported expression: {expr}")
        if isinstance(node, ast.Name) and node.id not in variables:
            raise TargetError(f"Unknown symbol '{node.id}'")
    return eval(compile(tree, "<expr>", "eval"), {"__builtins__": {}}, dict(variables))  # noqa: S307


def _names(expr: str) -> List[str]:
    """The variable names a simulator expression reads."""
    text = str(expr).replace("&&", " and ").replace("||", " or ").replace("!=", "\x00")
    text = text.replace("!", " not ").replace("\x00", "!=")
    try:
        return [n.id for n in ast.walk(ast.parse(text.strip(), mode="eval"))
                if isinstance(n, ast.Name)]
    except SyntaxError:
        return []


class SimulatedTarget(TargetBackend):
    """A program model the tests and the tutorial can debug.

    ``program``::

        {"entry": "main",
         "variables": {"a": 0, "speed_out": 0},
         "functions": {
            "main": {"file": "main.c", "line": 10,
                     "body": [{"call": "Speed_Main", "line": 12}]},
            "Speed_Main": {"file": "speed.c", "line": 120, "body": [
                {"if": "a == 5", "line": 123,
                 "then": [{"call": "Com_SendSignal", "line": 124}]},
                {"set": "speed_out", "expr": "speed_out + 1", "line": 126}]},
            "Com_SendSignal": {"file": "com.c", "line": 40, "body": []}}}

    The entry function runs again when it returns (a cyclic main loop), so a
    breakpoint that's never reached stops on the step budget, which
    ``wait_until_stopped`` reports as a timeout.
    """

    kind = "simulator"
    STEP_BUDGET = 20_000

    def __init__(self, program: dict):
        self.program = program
        self.functions = program.get("functions", {})
        self.entry = program.get("entry", "main")
        self._initial = dict(program.get("variables", {}))
        self.variables: Dict[str, object] = {}
        self.breakpoints: List[tuple] = []
        self.data_breakpoints: List[tuple] = []
        self.connected = False
        self._gen = None
        self._where = None
        self._state = "stopped"
        self._pending = None
        self.log: List[str] = []

    def connect(self) -> None:
        self.connected = True
        self.reset()

    def info(self) -> dict:
        return {"kind": self.kind, "winidea_version": "simulator", "sdk_version": "-",
                "workspace": ""}

    def checks(self) -> List[Check]:
        if not self.connected:
            self.connect()
        return [{"name": "Simulator", "ok": True, "detail": "simulated target"},
                {"name": "Target", "ok": self.connected,
                 "detail": "connected" if self.connected else "not connected"}]

    def _require(self):
        if not self.connected:
            raise TargetUnavailable("Not connected to the simulator.")

    def reset(self) -> None:
        self._require()
        self.variables = dict(self._initial)
        self._gen = self._program()
        self._where = None
        self._state = "stopped"
        self._pending = None
        self.log.append("reset")

    # -- the program as a generator of (kind, function, file, line, stack) -------
    def _program(self):
        while True:
            yield from self._function(self.entry, [])

    def _function(self, name: str, stack: List[str]):
        fn = self.functions.get(name)
        if fn is None:
            raise TargetError(f"Simulator: no function '{name}'")
        stack = stack + [name]
        yield ("entry", name, fn.get("file", ""), fn.get("line", 0), stack)
        yield from self._block(fn.get("body", []), name, fn.get("file", ""), stack)

    def _block(self, body, name, file, stack):
        for stmt in body:
            where = (name, file, stmt.get("line", 0), stack)
            yield ("line",) + where
            if "call" in stmt:
                yield from self._function(stmt["call"], stack)
            elif "if" in stmt:
                if self._watched(_names(stmt["if"]), "read"):
                    yield ("data",) + where
                branch = stmt.get("then", []) if eval_expr(stmt["if"], self.variables) \
                    else stmt.get("else", [])
                yield from self._block(branch, name, file, stack)
            elif "set" in stmt:
                reads = self._watched(_names(stmt.get("expr", "0")), "read")
                self.variables[stmt["set"]] = eval_expr(stmt.get("expr", "0"), self.variables)
                # Like a probe, a data breakpoint stops after the access.
                if reads or self._watched([stmt["set"]], "write"):
                    yield ("data",) + where

    def _watched(self, names, kind: str) -> bool:
        return any(var in names and access in (kind, "any")
                   for var, access in self.data_breakpoints)

    def _hits(self, ev) -> bool:
        kind, name, file, line, _stack = ev
        if kind == "data":
            return True
        for loc, bl in self.breakpoints:
            if bl is None and kind == "entry" and loc == name:
                return True
            if bl is not None and kind in ("line", "entry") and line == bl and \
                    _base(file) == _base(loc):
                return True
        return False

    def set_breakpoint(self, location: str, line=None,
                       text: Optional[str] = None) -> Optional[str]:
        self._require()
        location, line, text = split_location(location, line, text)
        file = location
        if not is_file(location):
            if location not in self.functions:
                raise TargetError(f"No function '{location}' in the program.")
            if text is None:
                self.breakpoints.append((location, None))
                return None
            file = self.functions[location].get("file", "")
        lines = self._source(location)
        if text is not None:
            found = sorted({n for n, code in lines if text in code})
            if len(found) != 1:
                raise not_one_line(text, location, found)
            self.breakpoints.append((file, found[0]))
            return f"{file}:{found[0]}"
        known = sorted({n for n, _code in lines}, key=lambda n: (abs(n - line), n))
        if not known:
            raise TargetError(f"No file '{location}' in the program.")
        if line not in known:
            raise no_code_there(file, line, sorted(known[:2]))
        self.breakpoints.append((file, line))
        return None

    def _source(self, location: str) -> List[tuple]:
        """(line, text) of the lines with code in a function or a file. The first
        line of a function has its entry code, but no text to look for."""
        def walk(body):
            for s in body:
                yield s.get("line", 0), s.get("text") or (
                    f"{s['call']}();" if "call" in s else f"if ({s['if']})" if "if" in s else
                    f"{s.get('set')} = {s.get('expr', '0')};")
                yield from walk(s.get("then", []))
                yield from walk(s.get("else", []))
        name = _base(location)
        return [ln for fn, f in self.functions.items()
                if fn == location or _base(f.get("file", "")) == name
                for ln in [(f.get("line", 0), ""), *walk(f.get("body", []))]]

    def clear_breakpoints(self) -> None:
        self.breakpoints = []
        self.data_breakpoints = []

    def set_data_breakpoint(self, variable: str, access: str = "write") -> None:
        self._require()
        if variable not in self.variables:
            raise TargetError(f"Unknown variable '{variable}'")
        self.data_breakpoints.append((variable, _access(access)))

    def read_frame(self, expr: str, frame: int) -> str:
        depth = len(self.call_stack())
        if not 0 <= int(frame) < depth:
            raise TargetError(f"There is no stack frame {frame} (the stack has {depth}).")
        return self.read(expr)       # the model has globals only

    def symbol_info(self, name: str) -> dict:
        self._require()
        if name in self.functions:
            return {"name": name, "address": self.read(name), "size": 0, "type": "function"}
        if name in self.variables:
            return {"name": name, "address": f"0x{0x20000000 + 4 * sorted(self.variables).index(name):08X}",
                    "size": 4, "type": "int"}
        raise TargetError(f"Unknown symbol '{name}'")

    def verify_image(self) -> str:
        self._require()
        return "Simulator: there is no image to verify."

    def read_register(self, name: str) -> str:
        regs = self.registers()
        if name.upper() not in regs:
            raise TargetError(f"Unknown register '{name}'")
        return regs[name.upper()]

    def call_function(self, name: str, args: Optional[List[str]] = None) -> str:
        """Runs the function's body to its end, changing the variables it sets."""
        self._require()
        if name not in self.functions:
            raise TargetError(f"No function '{name}' in the program.")
        for n, _ in enumerate(self._function(name, [])):
            if n > self.STEP_BUDGET:
                raise TargetError(f"{name} didn't return.")
        self.log.append(f"call {name}({', '.join(str(a) for a in args or [])})")
        return "no type information"

    def flash(self) -> None:
        self._require()
        self.log.append("flash")
        self.clear_breakpoints()
        self.reset()

    def _advance(self, until: Callable[[tuple], bool]) -> bool:
        for _ in range(self.STEP_BUDGET):
            ev = self._pending if self._pending is not None else next(self._gen)
            self._pending = None
            if until(ev):
                self._where = ev
                self._state = "stopped"
                return True
        self._state = "running"
        return False

    def run(self) -> None:
        self._require()
        # Leave the current stop location before looking for the next hit.
        start = self._where
        self._state = "running"
        self._advance(lambda ev: ev is not start and self._hits(ev))

    def stop(self) -> None:
        self._state = "stopped"

    def wait_until_stopped(self, timeout_s: float) -> bool:
        return self._state == "stopped"

    def status(self) -> dict:
        if self._where is None or self._state != "stopped":
            return {"state": self._state, "function": None, "file": None, "line": None}
        _k, name, file, line, _s = self._where
        return {"state": "stopped", "function": name, "file": file, "line": line}

    def read(self, expr: str) -> str:
        self._require()
        if expr in self.functions:
            return f"0x{abs(hash(expr)) % 0xFFFFFF:06X}"
        return str(eval_expr(expr, self.variables))

    def write(self, expr: str, value) -> None:
        self._require()
        if expr not in self.variables:
            raise TargetError(f"Unknown variable '{expr}'")
        self.variables[expr] = eval_expr(str(value), self.variables)
        self.log.append(f"write {expr}={self.variables[expr]}")

    def call_stack(self) -> List[str]:
        if self._where is None or self._state != "stopped":
            raise TargetError("The target is stopped outside any known function, so it has no call "
                              "stack." if self._state == "stopped" else
                              "The target is running; stop it to read the call stack.")
        return list(self._where[4])

    def registers(self) -> Dict[str, str]:
        line = self._where[3] if self._where else 0
        return {"PC": f"0x{line:08X}"}

    def step(self, kind: str = "over") -> None:
        self._require()
        start = self._where
        depth = len(start[4]) if start else 0
        if kind == "into":
            self._advance(lambda ev: ev is not start)
        elif kind == "out":
            self._advance(lambda ev: ev is not start and len(ev[4]) < depth)
        else:
            self._advance(lambda ev: ev is not start and len(ev[4]) <= depth)


# ======================================================================
# Factory
# ======================================================================
def make_backend(config: dict) -> TargetBackend:
    """A backend from the saved connection settings::

        {"kind": "winidea", "workspace": "...", "winidea_dir": "...", "probe": "main"}
        {"kind": "simulator", "program": {...}}
    """
    config = config or {}
    kind = config.get("kind", "winidea")
    if kind == "simulator":
        return SimulatedTarget(config.get("program") or DEMO_PROGRAM)
    if kind == "winidea":
        return WinIdeaBridge(workspace=config.get("workspace", ""),
                             winidea_dir=config.get("winidea_dir", ""),
                             probe=config.get("probe", DEFAULT_PROBE),
                             log=TargetLog(config.get("log_file", "")))
    raise TargetError(f"Unknown target kind: {kind}")


# The example from the feature ticket: Com_SendSignal only runs when a == B (5).
DEMO_PROGRAM = {
    "entry": "main",
    "variables": {"a": 0, "speed_out": 0},
    "functions": {
        "main": {"file": "main.c", "line": 10,
                 "body": [{"call": "Os_Task10ms", "line": 14}]},
        "Os_Task10ms": {"file": "os.c", "line": 30,
                        "body": [{"call": "Speed_Main", "line": 32}]},
        "Speed_Main": {"file": "speed.c", "line": 120, "body": [
            {"if": "a == 5", "line": 123,
             "then": [{"call": "Com_SendSignal", "line": 124}]},
            {"set": "speed_out", "expr": "speed_out + 1", "line": 126}]},
        "Com_SendSignal": {"file": "com.c", "line": 40, "body": []},
    },
}
