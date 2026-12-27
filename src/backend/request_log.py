"""
Writes the app's requests into its diary (Logic_App_Log): what the window asked
for, what came back and how long it took. A plain ASGI layer, because a stream
such as the AI's answer must pass through untouched.
"""
from __future__ import annotations

import json
import re
import time

from Application_Logic import Logic_App_Log as app_log

# Asked again and again; written only when they fail or are slow.
QUIET = ("/api/project/status", "/api/sync", "/api/health", "/api/update", "/api/log")
STREAMS = ("/api/events",)
SLOW = 1.0
_MAX_BODY = 64_000
# Their beginning is written too: if the app hangs or crashes in one, it's the last line.
_HEAVY = re.compile(r"^/api/(project/(open|new|save|close)|sync|import)|/(activate|branch|unfreeze)$")
_NO_BODY = ("/api/net/proxy",)               # nothing but a login
_TOKEN = re.compile(r"(token|key|password)=[^&]*", re.I)


class RequestLog:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (scope["type"] != "http" or not app_log.APP_LOG.on or not path.startswith("/api/")
                or path.startswith(STREAMS)):
            return await self.app(scope, receive, send)
        method = scope.get("method", "")
        body, reply = bytearray(), bytearray()
        status, sent = [0], [0]

        async def receive_and_keep():
            message = await receive()
            if message["type"] == "http.request" and body is not None and len(body) <= _MAX_BODY:
                body.extend(message.get("body", b""))
            return message

        async def send_and_keep(message):
            if message["type"] == "http.response.start":
                status[0] = message["status"]
            elif message["type"] == "http.response.body":
                sent[0] += len(message.get("body", b""))
                if status[0] >= 400 and len(reply) < 4000:
                    reply.extend(message.get("body", b""))
            await send(message)

        query = _TOKEN.sub(r"\1=•••", scope.get("query_string", b"").decode("latin-1"))
        what = f"{method} {path[4:]}{'?' + query if query else ''}"
        began = time.monotonic()
        if path.startswith(_NO_BODY):
            body = None
        if method != "GET" and _HEAVY.search(path):
            app_log.write("REQ", f"{what} starts", urgent=True)
        try:
            with app_log.APP_LOG.request(what):
                await self.app(scope, receive_and_keep, send_and_keep)
        except Exception as e:
            app_log.error(f"{what} after {time.monotonic() - began:.2f} s{self._body(body)}", e)
            raise
        took = time.monotonic() - began
        failed = status[0] >= 400
        if (method == "GET" or path == "/api/log/ui") and path.startswith(QUIET) and not failed and took < SLOW:
            return
        app_log.write("REQ", f"{what} -> {status[0]} in {took * 1000:.0f} ms, {sent[0]} bytes"
                      + ("  SLOW" if took >= SLOW else "")
                      + (self._body(body) if method != "GET" else "")
                      + (f"\nanswer: {self._answer(reply)}" if failed else ""),
                      urgent=status[0] >= 500)

    @staticmethod
    def _answer(reply: bytearray) -> str:
        text = reply.decode("utf-8", "replace")
        try:
            answer = json.loads(text)
            for problem in answer["detail"]:
                for sent_back in ("input", "ctx"):       # the request's own data
                    problem.pop(sent_back, None)
            text = json.dumps(answer, ensure_ascii=False)
        except (ValueError, KeyError, TypeError, AttributeError):
            pass                                         # an ordinary message
        return text[:2000]

    @staticmethod
    def _body(body) -> str:
        if not body:
            return ""
        if len(body) > _MAX_BODY:
            return "\nbody: more than 64 kB"
        try:
            return "\nbody: " + app_log.brief(json.loads(bytes(body)))
        except ValueError:
            return f"\nbody: {len(body)} bytes, not JSON"
