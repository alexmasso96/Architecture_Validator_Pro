"""
SSE event bus (plan §3.1): a single stream carrying job progress, db-changed,
and lock events to the UI.

Publishers are usually worker threads (job callbacks, the lock heartbeat), so
``publish`` is thread-safe: it hops onto the event loop with
``call_soon_threadsafe`` and fans the event out to every subscribed asyncio
queue. The SSE endpoint drains one queue per connected client.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from Application_Logic import Logic_App_Log as app_log

logger = logging.getLogger(__name__)


# Console lines waiting for one UI before more are dropped. A minimized or
# locked window may not read its stream for hours while a build prints; its
# backlog would otherwise grow without end and take minutes to replay. Only
# console lines are dropped: the build saves its whole log, and every other
# event (job states, db-changed) is always delivered.
MAX_PENDING_CONSOLE_LINES = 5000

# Jobs write their own entries, and debug snapshots have a log of their own.
_LOGGED_ELSEWHERE = {"job", "ai-queue", "target-debug"}


def _is_console_line(event: dict) -> bool:
    data = event.get("data")
    return (event.get("type") == "build" and isinstance(data, dict)
            and data.get("event") == "log")


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Called once at app startup so worker-thread publishers can reach the loop."""
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish(self, event_type: str, data: Any) -> None:
        """Fan ``{"type": event_type, "data": data}`` out to all subscribers.

        Safe to call from any thread. A no-op if the loop isn't bound yet
        (e.g. events emitted before startup) — those are simply dropped.
        """
        event = {"type": event_type, "data": data}
        if event_type not in _LOGGED_ELSEWHERE:
            app_log.write("EVENT", f"{event_type} {app_log.brief(data, 600)}")
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._fanout, event)
        except RuntimeError:
            # Loop already closed (shutting down) — drop the event.
            pass

    def _fanout(self, event: dict) -> None:
        console = _is_console_line(event)
        for q in list(self._subscribers):
            if console and q.qsize() >= MAX_PENDING_CONSOLE_LINES:
                continue
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:  # pragma: no cover - unbounded queues
                logger.warning("SSE subscriber queue full; dropping event %s", event["type"])
