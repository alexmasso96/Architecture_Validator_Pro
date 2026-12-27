"""
Phase 9 — agentic tool-calling backend: provider tool shapes (mocked, no
network), the native + text-fallback agent loops, circuit breakers, and the
sandboxed read-only ToolExecutor (path-jail).
"""
import os
import sys

sys.path.append(os.path.abspath("src"))

import pytest
from Application_Logic import Logic_AI_Providers as P
from Application_Logic import Logic_AI_Tools as T


# ---------------------------------------------------------------------------
# _post_and_json error handling (shared by generate + the loop)
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._p = payload if payload is not None else {}
        self.text = text
    def json(self):
        if isinstance(self._p, Exception):
            raise self._p
        return self._p


@pytest.fixture(autouse=True)
def no_retry_waits(monkeypatch):
    monkeypatch.setattr(P, "_RETRY_WAITS", (0, 0))
    P._token_scales.clear()


def test_post_and_json_errors(monkeypatch):
    prov = P.get_provider("openai")
    monkeypatch.setattr(P.requests, "post", lambda *a, **k: _Resp(401))
    with pytest.raises(P.AIAuthError):
        prov._post_and_json("u", {}, {})
    monkeypatch.setattr(P.requests, "post", lambda *a, **k: _Resp(500, text="boom"))
    with pytest.raises(P.AIGenerationError):
        prov._post_and_json("u", {}, {})
    monkeypatch.setattr(P.requests, "post", lambda *a, **k: _Resp(200, ValueError("x")))
    with pytest.raises(P.AIGenerationError):
        prov._post_and_json("u", {}, {})


# ---------------------------------------------------------------------------
# Per-provider tool shapes
# ---------------------------------------------------------------------------

TOOLS = [P.Tool("read_file", "read a file", {"type": "object", "properties": {"path": {"type": "string"}}})]


def test_openai_tool_shapes():
    o = P.OpenAIProvider()
    tp = o.build_tools_param(TOOLS)
    assert tp[0]["type"] == "function" and tp[0]["function"]["name"] == "read_file"
    data = {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "c1", "function": {"name": "read_file", "arguments": '{"path": "a.c"}'}}]}}]}
    calls = o.parse_tool_calls(data)
    assert calls == [P.ToolCall(id="c1", name="read_file", input={"path": "a.c"})]
    assert o.capture_assistant_turn(data)["tool_calls"][0]["id"] == "c1"
    fr = o.format_tool_results({"c1": ("read_file", "FILE BODY")})
    assert fr == [{"role": "tool", "tool_call_id": "c1", "content": "FILE BODY"}]


def test_anthropic_tool_shapes():
    a = P.AnthropicProvider()
    tp = a.build_tools_param(TOOLS)
    assert tp[0]["name"] == "read_file" and "input_schema" in tp[0]
    data = {"content": [{"type": "text", "text": "let me look"},
                        {"type": "tool_use", "id": "u1", "name": "read_file", "input": {"path": "a.c"}}]}
    calls = a.parse_tool_calls(data)
    assert calls == [P.ToolCall(id="u1", name="read_file", input={"path": "a.c"})]
    # assistant turn MUST be replayed verbatim (full block array, text+tool_use)
    cap = a.capture_assistant_turn(data)
    assert cap["role"] == "assistant" and cap["content"] == data["content"]
    fr = a.format_tool_results({"u1": ("read_file", "BODY")})
    assert fr[0]["role"] == "user"
    assert fr[0]["content"][0] == {"type": "tool_result", "tool_use_id": "u1", "content": "BODY"}


def test_gemini_tool_shapes():
    g = P.GeminiProvider()
    tp = g.build_tools_param(TOOLS)
    assert tp[0]["functionDeclarations"][0]["name"] == "read_file"
    data = {"candidates": [{"content": {"parts": [
        {"functionCall": {"name": "read_file", "args": {"path": "a.c"}}}]}}]}
    calls = g.parse_tool_calls(data)
    assert calls == [P.ToolCall(id="read_file", name="read_file", input={"path": "a.c"})]
    fr = g.format_tool_results({"read_file": ("read_file", "BODY")})
    # functionResponse must echo the function name
    assert fr[0]["parts"][0]["functionResponse"]["name"] == "read_file"


# ---------------------------------------------------------------------------
# Agent loop — native + fallback
# ---------------------------------------------------------------------------

class _StubProvider(P.AIProvider):
    """Scripted provider: no network. `script` is a list of dicts consumed per turn."""
    id = "stub"
    label = "Stub"

    def __init__(self, script, supports_tools=True):
        self.script = list(script)
        self.SUPPORTS_TOOLS = supports_tools
        self.posts = []

    def is_configured(self):
        return True

    def build_request(self, messages, model, system_prompt, tools_param=None):
        return ("http://stub", {}, {"messages": list(messages),
                                    "system": system_prompt, "tools": tools_param})

    def _post_and_json(self, url, headers, body, stop_check=None):
        self.posts.append(body)
        return self.script.pop(0)

    def parse_response(self, data):
        return data.get("text", "")

    def parse_tool_calls(self, data):
        return [P.ToolCall(**c) for c in data.get("calls", [])]

    def capture_assistant_turn(self, data):
        return {"role": "assistant", "content": data.get("text", "")}

    def format_tool_results(self, results):
        return [{"role": "tool", "content": out} for _cid, (_n, out) in results.items()]


@pytest.fixture()
def stub(monkeypatch):
    def _install(script, supports_tools=True):
        sp = _StubProvider(script, supports_tools)
        monkeypatch.setitem(P._REGISTRY, "stub", sp)
        return sp
    return _install


def test_native_loop_executes_tool_then_returns(stub):
    sp = stub([
        {"calls": [{"id": "c1", "name": "read_file", "input": {"path": "a.c"}}]},
        {"text": "final answer"},
    ])
    seen = []
    out = P.generate_with_tools(
        "stub", "m", [{"role": "user", "content": "go"}], T.default_tools(),
        tool_executor=lambda n, a: seen.append((n, a)) or "FILE BODY")
    assert out == "final answer"
    assert seen == [("read_file", {"path": "a.c"})]
    assert len(sp.posts) == 2          # two model turns


def test_fallback_loop_parses_bracket_tags(stub):
    sp = stub([{"text": "I need to look. [READ: door_control.c]"},
               {"text": "done"}], supports_tools=False)
    seen = []
    out = P.generate_with_tools(
        "stub", "m", [{"role": "user", "content": "go"}], T.default_tools(),
        tool_executor=lambda n, a: seen.append((n, a)) or "CODE")
    assert out == "done"
    assert seen == [("read_file", {"path": "door_control.c"})]
    # fallback injects the tag catalogue into the system prompt
    assert "[READ:" in sp.posts[0]["system"]


CALL = {"calls": [{"id": "c", "name": "read_file", "input": {}}]}


@pytest.mark.parametrize("limits,lookups", [
    ({"max_tool_calls": 3}, 3),
    ({"max_turns": 4}, 3),
    ({"max_tool_output_chars": 2000}, 3),
])
def test_a_limit_ends_in_an_answer(stub, limits, lookups):
    """At a limit the model is asked to answer from what it found, without
    tools; the work isn't thrown away."""
    sp = stub([CALL] * 3 + ([CALL] if "max_tool_calls" in limits else [])
              + [{"text": "what I found"}])
    ran = []
    out = P.generate_with_tools("stub", "m", [{"role": "user", "content": "go"}],
                                T.default_tools(),
                                tool_executor=lambda n, a: ran.append(n) or "x" * 1000, **limits)
    assert out == "what I found"
    assert len(ran) == lookups
    assert sp.posts[-1]["messages"][-1] == {"role": "user", "content": P._ANSWER_NOW}
    assert sp.posts[0]["tools"] is None and "tools" not in sp.posts[-1]


def test_a_limit_without_an_answer_says_so(stub):
    stub([CALL] * 50)
    with pytest.raises(P.AIGenerationError, match="made 2 lookups but wrote no answer"):
        P.generate_with_tools("stub", "m", [{"role": "user", "content": "go"}],
                              T.default_tools(), tool_executor=lambda n, a: "x", max_turns=3)


def test_an_empty_reply_is_asked_again_once(stub):
    sp = stub([CALL, {"text": ""}, {"text": "the answer"}])
    out = P.generate_with_tools("stub", "m", [{"role": "user", "content": "go"}],
                                T.default_tools(), tool_executor=lambda n, a: "x")
    assert out == "the answer"
    assert sp.posts[-1]["messages"][-1]["content"] == P._EMPTY_REPLY
    # Empty again, now or later: asked for the answer alone, so nothing found is lost.
    for script in ([{"text": ""}, {"text": ""}, {"text": "it"}],
                   [{"text": ""}, CALL, {"text": ""}, {"text": "it"}]):
        sp = stub(script)
        assert P.generate_with_tools("stub", "m", [{"role": "user", "content": "go"}],
                                     T.default_tools(), tool_executor=lambda n, a: "x") == "it"
        assert sp.posts[-1]["messages"][-1]["content"] == P._ANSWER_NOW


def test_confirmations_are_kept_and_repeats_never_invited():
    """Target Tests' tools save, write and flash: their results aren't removed,
    and the note left for a removed one doesn't ask for the call again."""
    saved = "Saved as draft test 12 in the test suite Pwt. The user reviews and approves it."
    added = [{"role": "assistant", "content": ""}, {"role": "tool", "content": saved},
             {"role": "tool", "content": "x" * 5000}, {"role": "assistant", "content": ""}]
    assert P._free_context(added, 100_000, 1.0)
    assert added[1]["content"] == saved and added[2]["content"] == P._REMOVED
    assert "don't repeat a call that saves, writes, runs or flashes" in P._REMOVED


def test_c_indexes_arent_tags(stub):
    answer = "The bug is `s_tab[list] = buf[diff] + port[ports];`"
    sp = stub([{"text": "[FIND: torque]"}, {"text": answer}], supports_tools=False)
    ask = lambda **k: P.generate_with_tools("stub", "m", [{"role": "user", "content": "go"}],
                                            T.default_tools(), tool_executor=lambda n, a: "x", **k)
    assert ask() == answer and len(sp.posts) == 2
    stub([{"text": "[MINDMAP]"}, {"text": f"[PORTS]\n{answer}"}], supports_tools=False)
    assert ask(max_turns=2) == answer


def test_stop_doesnt_wait_for_a_reply(monkeypatch):
    import threading
    import time
    reply, closed = threading.Event(), threading.Event()

    class Late(_Resp):
        def close(self):
            closed.set()

    def slow(*a, **k):
        reply.wait(10)
        return Late(200, {})
    monkeypatch.setattr(P.requests, "post", slow)
    began = time.monotonic()
    with pytest.raises(P.AIStopped):
        P.get_provider("openai")._post_and_json(
            "u", {}, {}, stop_check=lambda: time.monotonic() - began > 0.3)
    assert time.monotonic() - began < 3
    reply.set()
    assert closed.wait(3)                 # the reply nobody wants is closed


def test_old_results_make_room_in_a_small_window(stub):
    calls = [{"calls": [{"id": str(i), "name": "read_file", "input": {"n": i}}]} for i in range(6)]
    sp = stub(calls + [{"text": "done"}])
    freed = []
    P.generate_with_tools("stub", "m", [{"role": "user", "content": "go"}], T.default_tools(),
                          tool_executor=lambda n, a: f"result {a['n']} " + "x" * 3000,
                          context_window=5000, on_context_freed=lambda: freed.append(1))
    assert freed
    last = sp.posts[-1]["messages"]
    results = [m["content"] for m in last if m["role"] == "tool"]
    assert results[0] == P._REMOVED and results[-1].startswith("result 5 ")
    assert last[0] == {"role": "user", "content": "go"}
    # Every request fits: window less the room for the answer.
    assert all(P._estimate_body(b) <= 5000 - 5000 // 4 for b in sp.posts)


def test_results_not_seen_yet_are_shortened_not_removed():
    added = [{"role": "assistant", "content": ""}, {"role": "tool", "content": "a" * 9000},
             {"role": "assistant", "content": ""}, {"role": "tool", "content": "b" * 9000},
             {"role": "tool", "content": "c" * 9000}]
    assert P._free_context(added, tokens=5000, scale=1.0)
    assert added[1]["content"] == P._REMOVED
    for m, ch in ((added[3], "b"), (added[4], "c")):
        assert m["content"].startswith(ch * 800) and m["content"].endswith(P._CUT)
    # Nothing left to free: says so instead of looping.
    assert P._free_context([{"role": "assistant", "content": "x"}], 100, 1.0) is False


def test_context_too_long_is_retried_shorter(stub, monkeypatch):
    sp = stub([CALL, {"text": "done"}])
    real, failed = sp._post_and_json, []

    def post(url, headers, body, stop_check=None):
        if len(body["messages"]) > 1 and len(failed) < 2:
            failed.append(1)
            raise P.AIContextTooLong("too long")
        return real(url, headers, body)
    monkeypatch.setattr(sp, "_post_and_json", post)
    out = P.generate_with_tools("stub", "m", [{"role": "user", "content": "go"}],
                                T.default_tools(), tool_executor=lambda n, a: "x" * 9000)
    assert out == "done" and len(failed) == 2
    assert len(sp.posts[-1]["messages"][-1]["content"]) < 9000


def test_error_kinds(monkeypatch):
    prov = P.get_provider("openai")
    too_long = '{"error": {"code": "context_length_exceeded"}}'
    monkeypatch.setattr(P.requests, "post", lambda *a, **k: _Resp(400, text=too_long))
    with pytest.raises(P.AIContextTooLong):
        prov._post_and_json("u", {}, {})
    # Busy, then fine: asked again.
    replies = [_Resp(503), _Resp(429), _Resp(200, {"ok": 1})]
    monkeypatch.setattr(P.requests, "post", lambda *a, **k: replies.pop(0))
    assert prov._post_and_json("u", {}, {}) == {"ok": 1}
    # A timeout isn't repeated, and says what it was.
    asked = []

    def slow(*a, **k):
        asked.append(1)
        raise P.requests.ReadTimeout("read timed out")
    monkeypatch.setattr(P.requests, "post", slow)
    with pytest.raises(P.AIGenerationError, match="didn't answer within 5 minutes"):
        prov._post_and_json("u", {}, {})
    assert asked == [1]
    # requests reports a timeout while the reply is read as a lost connection.
    import urllib3

    def stalled(*a, **k):
        asked.append(1)
        raise P.requests.ConnectionError(urllib3.exceptions.ReadTimeoutError(None, "u", "timed out"))
    monkeypatch.setattr(P.requests, "post", stalled)
    with pytest.raises(P.AIGenerationError, match="didn't answer within"):
        prov._post_and_json("u", {}, {})
    assert asked == [1, 1]


def test_forbidding_tools_per_provider():
    tools = [{"name": "t"}]
    for prov, key, value in ((P.OpenAIProvider(), "tool_choice", "none"),
                             (P.CopilotProvider(), "tool_choice", "none"),
                             (P.VLLMProvider(), "tool_choice", "none"),
                             (P.AnthropicProvider(), "tool_choice", {"type": "none"}),
                             (P.GeminiProvider(), "toolConfig",
                              {"functionCallingConfig": {"mode": "NONE"}})):
        body = {"tools": tools}
        prov.forbid_tools(body)
        assert body == {"tools": tools, key: value}
    body = {"tools": tools}                       # Ollama has no such setting
    P.OllamaProvider().forbid_tools(body)
    assert body == {}


def test_copilot_reads_every_choice():
    """Copilot can send a Claude model's text and tool calls as two choices."""
    data = P._merge_choices({"choices": [
        {"message": {"role": "assistant", "content": "Let me look."}, "finish_reason": "tool_calls"},
        {"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "function": {"name": "read_file", "arguments": '{"path": "a.c"}'}}]}}]})
    c = P.CopilotProvider()
    assert c.parse_tool_calls(data) == [P.ToolCall("c1", "read_file", {"path": "a.c"})]
    assert c.parse_response(data) == "Let me look."
    assert c.capture_assistant_turn(data)["tool_calls"][0]["id"] == "c1"
    one = {"choices": [{"message": {"content": "x"}}]}
    assert P._merge_choices(one) is one


def test_loop_returns_plain_text_when_no_tool(stub):
    stub([{"text": "just an answer"}])
    out = P.generate_with_tools("stub", "m", [{"role": "user", "content": "hi"}],
                               T.default_tools(), tool_executor=lambda n, a: "x")
    assert out == "just an answer"


# ---------------------------------------------------------------------------
# Sandboxed tool executor — path jail
# ---------------------------------------------------------------------------

@pytest.fixture()
def sandbox(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "door.c").write_text("void f(void){ lock(); }\n")
    sub = root / "sub"; sub.mkdir()
    (sub / "g.c").write_text("int g;\n")
    # sibling dir that must NOT be reachable (the '/root-evil' vs '/root' case)
    evil = tmp_path / "root-evil"; evil.mkdir()
    (evil / "secret.c").write_text("SECRET\n")
    return T.ToolExecutor(str(root))


def test_read_file_ok(sandbox):
    assert "lock()" in sandbox.read_file("door.c")
    assert "int g;" in sandbox.read_file("sub/g.c")


def test_read_file_escapes_rejected(sandbox):
    for bad in ("../root-evil/secret.c", "../../etc/passwd", "/etc/passwd"):
        with pytest.raises(T.ToolError):
            sandbox.read_file(bad)


def test_sibling_prefix_not_escapable(sandbox):
    # '/root-evil' shares the '/root' prefix but must be rejected (os.sep guard).
    with pytest.raises(T.ToolError):
        sandbox.read_file("../root-evil")


def test_no_sandbox_refuses(tmp_path):
    ex = T.ToolExecutor(None)
    with pytest.raises(T.ToolError):
        ex.read_file("anything")          # never falls back to CWD


def test_list_and_search(sandbox):
    listing = sandbox.list_files("*.c")
    assert "door.c" in listing and "sub/g.c" in listing
    assert "secret.c" not in listing       # sibling never listed
    found = sandbox.search_code("lock")
    assert "door.c (1)\n  1: void f(void){ lock(); }" in found


def test_read_is_capped(sandbox):
    with open(os.path.join(sandbox.source_root, "big.c"), "w") as f:
        f.write("int value;\n" * 5000)
    sandbox._idx = None
    out = sandbox.read_file("big.c")
    assert "lines 1-300 of 5000" in out and len(out) < 10_000
    sandbox.max_chars = 1000
    out = sandbox.read_file("big.c")
    assert len(out) < 1200 and "cut here to save context" in out


def test_execute_dispatch_and_unknown(sandbox):
    assert "lock()" in sandbox.execute("read_file", {"path": "door.c"})
    with pytest.raises(T.ToolError):
        sandbox.execute("rm_rf", {})


def test_get_mind_map_and_requirements_with_db(sandbox):
    import json
    from Application_Logic import Logic_AI_Context as ctx

    class FakeDB:
        is_open = True
        def __init__(self):
            self._m = {ctx.META_REQUIREMENTS: json.dumps([{"id": "R1", "text": "lock"}])}
        def get_model_mindmap(self, mid, release_id=None):
            return {"builder_version": "2.0", "model_name": "M",
                    "files": {}, "ports": {}, "requirements": {},
                    "functions": {"f": {"file": "x.c", "signature": "void f(void)",
                                        "calls": [], "reads": [], "writes": []}}}
        def get_meta(self, k, default=None):
            return self._m.get(k, default)
    ex = T.ToolExecutor(sandbox.source_root, db=FakeDB(), model_id=1)
    assert "void f(void)" in ex.get_mind_map()
    assert "R1" in ex.get_requirements()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
