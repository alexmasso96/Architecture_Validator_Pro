"""Keeps the machine awake during an overnight build run (#15)."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from contextlib import contextmanager

logger = logging.getLogger(__name__)

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001

# PowerSetRequest request types (winnt.h POWER_REQUEST_TYPE).
_POWER_REQUEST_SYSTEM_REQUIRED = 1
_POWER_REQUEST_EXECUTION_REQUIRED = 3
_POWER_REQUEST_CONTEXT_VERSION = 0
_POWER_REQUEST_CONTEXT_SIMPLE_STRING = 0x1


def _windows_power_request(reason: str):
    """Asks Windows to keep the machine running and this process scheduled.

    SetThreadExecutionState alone only stops idle sleep. On laptops with Modern
    Standby, locking the screen or turning it off can still pause desktop apps
    and the builds they started, unless the app holds an "execution required"
    power request. It also shows in ``powercfg /requests`` with ``reason``.
    Returns ``(handle, kinds)`` to clear later, or None when not available."""
    import ctypes
    from ctypes import wintypes

    class _ReasonContext(ctypes.Structure):
        _fields_ = [("Version", wintypes.ULONG), ("Flags", wintypes.DWORD),
                    ("SimpleReasonString", wintypes.LPWSTR)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.PowerCreateRequest.restype = wintypes.HANDLE
    kernel32.PowerCreateRequest.argtypes = [ctypes.POINTER(_ReasonContext)]
    kernel32.PowerSetRequest.argtypes = [wintypes.HANDLE, ctypes.c_int]
    kernel32.PowerSetRequest.restype = wintypes.BOOL

    context = _ReasonContext(_POWER_REQUEST_CONTEXT_VERSION,
                             _POWER_REQUEST_CONTEXT_SIMPLE_STRING, reason)
    handle = kernel32.PowerCreateRequest(ctypes.byref(context))
    if not handle or handle == wintypes.HANDLE(-1).value:
        return None
    kinds = []
    for kind in (_POWER_REQUEST_SYSTEM_REQUIRED, _POWER_REQUEST_EXECUTION_REQUIRED):
        # Execution-required needs Windows 8; older systems just skip it.
        if kernel32.PowerSetRequest(handle, kind):
            kinds.append(kind)
    return handle, kinds


def _clear_windows_power_request(request) -> None:
    import ctypes
    from ctypes import wintypes

    handle, kinds = request
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.PowerClearRequest.argtypes = [wintypes.HANDLE, ctypes.c_int]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    for kind in kinds:
        kernel32.PowerClearRequest(handle, kind)
    kernel32.CloseHandle(handle)


@contextmanager
def prevent_sleep(reason: str = "Architecture Validator Pro is running test builds"):
    """Best effort: a machine that can't be held awake still runs the builds.

    Holds the machine awake with the screen locked or off. It can't stop a sleep
    the user asks for (Start → Sleep, closing a laptop's lid)."""
    helper = None
    request = None
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(
                _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
            try:
                request = _windows_power_request(reason)
            except (OSError, AttributeError):
                logger.warning("Could not create a power request", exc_info=True)
        elif sys.platform == "darwin":
            helper = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        else:
            helper = subprocess.Popen(
                ["systemd-inhibit", "--what=sleep", "--why=Overnight test builds",
                 "sleep", "infinity"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, AttributeError):
        logger.warning("Could not prevent sleep for the build run", exc_info=True)
    try:
        yield
    finally:
        if helper is not None:
            helper.terminate()
        elif sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
            except (OSError, AttributeError):
                pass
            if request is not None:
                try:
                    _clear_windows_power_request(request)
                except (OSError, AttributeError):
                    pass
