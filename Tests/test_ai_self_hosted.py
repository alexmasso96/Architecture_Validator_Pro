"""
Self-hosted AI providers: Ollama (native /api/chat) and vLLM (OpenAI-compatible).

Pure request/response mapping is tested directly; discovery, proxy bypass and
the agentic tool loop run against a real local HTTP stub standing in for the
server (no Ollama/vLLM install needed).
"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

sys.path.insert(0, os.path.abspath("src"))

from Application_Logic import Logic_AI_CLI_File as cli_file
from Application_Logic import Logic_AI_Credentials as creds
from Application_Logic import Logic_AI_Providers as prov


@pytest.fixture(autouse=True)
def isolated_creds(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCHVALIDATOR_CONFIG_DIR", str(tmp_path))
    for p in prov.list_providers():
        if isinstance(p, prov.SelfHostedProvider):
            p._model_cache = (0.0, [])
    yield


# ---------------------------------------------------------------------------
# A minimal stand-in for an Ollama / vLLM server.
# ---------------------------------------------------------------------------
class _Stub(BaseHTTPRequestHandler):
    requests_seen: list = []
    script: list = []            # queued JSON responses for POSTs (a list = streamed chunks)
    show: dict = {}              # /api/show
    show_code: int = 200
    default_ctx: int = 0         # what /api/generate loads a model with
    running: list = []           # /api/ps models

    def log_message(self, *a):   # keep pytest output quiet
        pass

    def _send(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        _Stub.requests_seen.append(("GET", self.path, dict(self.headers), None))
        if self.path == "/api/tags":
            self._send({"models": [{"name": "qwen2.5-coder:7b"},
                                   {"name": "nomic-embed-text:latest"}]})
        elif self.path == "/api/ps":
            self._send({"models": _Stub.running})
        elif self.path == "/v1/models":
            self._send({"data": [{"id": "Qwen/Qwen2.5-Coder-32B-Instruct",
                                  "max_model_len": 32768}]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/api/show":
            self._send(_Stub.show, _Stub.show_code)
            return
        if self.path == "/api/generate":
            _Stub.requests_seen.append(("POST", self.path, dict(self.headers), body))
            _Stub.running = [{"name": body["model"], "context_length": _Stub.default_ctx}]
            self._send({"done": True, "done_reason": "load"})
            return
        _Stub.requests_seen.append(("POST", self.path, dict(self.headers), body))
        reply = _Stub.script.pop(0) if _Stub.script else {"error": "no script"}
        if isinstance(reply, list):
            self.send_response(200)
            self.end_headers()
            for chunk in reply:
                self.wfile.write(json.dumps(chunk).encode() + b"\n")
            return
        self._send(reply)


@pytest.fixture()
def stub_server():
    _Stub.requests_seen = []
    _Stub.script = []
    _Stub.show, _Stub.show_code = {}, 200
    _Stub.running, _Stub.default_ctx = [], 0
    for cache in ("_show_cache", "_default_cache"):
        prov.get_provider("ollama").__dict__.pop(cache, None)
    srv = HTTPServer(("127.0.0.1", 0), _Stub)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw,expected", [
    ("http://localhost:11434", "http://localhost:11434"),
    ("http://localhost:11434/", "http://localhost:11434"),
    ("  http://gpu-box:8000/v1/ ", "http://gpu-box:8000"),
    ("https://llm.corp.example/v1", "https://llm.corp.example"),
])
def test_normalize_base_url(raw, expected):
    assert prov.normalize_base_url(raw) == expected


def test_validate_base_url():
    assert prov.validate_base_url("http://localhost:11434") is None
    assert prov.validate_base_url("localhost:11434") is not None
    assert prov.validate_base_url("") is not None


def test_unconfigured_providers_are_inert():
    for pid in ("ollama", "vllm"):
        p = prov.get_provider(pid)
        assert p.is_configured() is False
        assert p.list_models() == []          # no network attempt when unset
        assert p.SUPPORTS_TOOLS is False


def test_ollama_request_uses_native_api_with_num_ctx():
    creds.set_endpoint("ollama", {"base_url": "http://localhost:11434",
                                  "num_ctx": 32768})
    p = prov.get_provider("ollama")
    url, headers, body = p.build_request(
        [{"role": "user", "content": "hi"}], "qwen2.5-coder:7b", "be brief")
    assert url == "http://localhost:11434/api/chat"
    assert "Authorization" not in headers
    assert body["stream"] is False
    assert body["options"]["num_ctx"] == 32768
    assert body["messages"][0] == {"role": "system", "content": "be brief"}


def test_ollama_tool_call_parsing_and_results():
    p = prov.get_provider("ollama")
    data = {"message": {"role": "assistant", "content": "",
                        "tool_calls": [{"function": {"name": "read_file",
                                                     "arguments": {"path": "a.c"}}}]}}
    calls = p.parse_tool_calls(data)
    assert len(calls) == 1 and calls[0].name == "read_file"
    assert calls[0].input == {"path": "a.c"} and calls[0].id == "call_0"
    out = p.format_tool_results({"call_0": ("read_file", "int x;")})
    assert out == [{"role": "tool", "content": "int x;", "tool_name": "read_file"}]


def test_vllm_request_is_openai_shaped_without_max_tokens():
    creds.set_endpoint("vllm", {"base_url": "http://gpu-box:8000"})
    creds.set_key("vllm", "secret-key")
    p = prov.get_provider("vllm")
    url, headers, body = p.build_request(
        [{"role": "user", "content": "hi"}], "orca-mini", None)
    assert url == "http://gpu-box:8000/v1/chat/completions"
    assert headers["Authorization"] == "Bearer secret-key"
    # A model id starting with "o" must NOT get OpenAI's o-series treatment,
    # and no max_tokens (vLLM rejects prompt + max_tokens > max_model_len).
    assert "max_completion_tokens" not in body and "max_tokens" not in body


def test_supports_tools_follows_endpoint_config():
    creds.set_endpoint("vllm", {"base_url": "http://x:8000", "supports_tools": True})
    assert prov.get_provider("vllm").SUPPORTS_TOOLS is True
    creds.set_endpoint("vllm", {"base_url": "http://x:8000", "supports_tools": False})
    assert prov.get_provider("vllm").SUPPORTS_TOOLS is False


def test_endpoint_store_is_not_listed_as_a_key():
    creds.set_endpoint("ollama", {"base_url": "http://localhost:11434"})
    assert "ollama" not in creds.list_configured()
    assert creds.get_endpoint("ollama")["base_url"] == "http://localhost:11434"
    creds.clear_endpoint("ollama")
    assert creds.get_endpoint("ollama") is None


# ---------------------------------------------------------------------------
# Against a live stub server
# ---------------------------------------------------------------------------
def test_discovery_and_proxy_bypass(stub_server, monkeypatch):
    # A dead corporate proxy in the environment: if requests used it, every
    # call below would fail. The self-hosted default must connect directly.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")

    creds.set_endpoint("ollama", {"base_url": stub_server})
    models = prov.get_provider("ollama").list_models()
    assert [m["id"] for m in models] == ["qwen2.5-coder:7b"]   # embed model hidden

    creds.set_endpoint("vllm", {"base_url": stub_server + "/v1"})
    models = prov.get_provider("vllm").list_models()
    assert models == [{"id": "Qwen/Qwen2.5-Coder-32B-Instruct",
                       "name": "Qwen/Qwen2.5-Coder-32B-Instruct",
                       "context_tokens": 32768}]


def test_unreachable_server_yields_no_models_and_is_cached(monkeypatch):
    creds.set_endpoint("vllm", {"base_url": "http://127.0.0.1:9"})
    p = prov.get_provider("vllm")
    assert p.list_models() == []
    # The failure is cached: a second listing must not hit the network again
    # (otherwise every provider-list request pays the discovery timeout).
    calls = []
    monkeypatch.setattr(p, "discover_models", lambda: calls.append(1) or [])
    assert p.list_models() == []
    assert calls == []
    # An explicit refresh (Save & test / Test connection) bypasses the cache.
    p.refresh_models()
    assert calls == [1]


def test_ollama_agent_loop_with_native_tools(stub_server):
    creds.set_endpoint("ollama", {"base_url": stub_server, "supports_tools": True})
    _Stub.script = [
        {"message": {"role": "assistant", "content": "",
                     "tool_calls": [{"function": {"name": "read_file",
                                                  "arguments": {"path": "m.c"}}}]}},
        {"message": {"role": "assistant", "content": "m.c defines motor_stop."}},
    ]
    executed = []

    def executor(name, args):
        executed.append((name, args))
        return "void motor_stop(void) {}"

    answer = prov.generate_with_tools(
        "ollama", "qwen2.5-coder:7b", [{"role": "user", "content": "what is in m.c?"}],
        tools=[prov.Tool("read_file", "Read a file",
                         {"type": "object", "properties": {"path": {"type": "string"}}})],
        tool_executor=executor)
    assert answer == "m.c defines motor_stop."
    assert executed == [("read_file", {"path": "m.c"})]
    posts = [r for r in _Stub.requests_seen if r[0] == "POST"]
    assert posts[0][3]["tools"][0]["function"]["name"] == "read_file"
    # Second turn replays the assistant tool call then the tool result.
    second = posts[1][3]["messages"]
    assert second[-2]["tool_calls"][0]["function"]["name"] == "read_file"
    assert second[-1] == {"role": "tool", "content": "void motor_stop(void) {}",
                          "tool_name": "read_file"}


def _chunk(content="", done=False, **message):
    return {"message": {"role": "assistant", "content": content, **message}, "done": done}


def test_ollama_reply_is_read_as_a_stream(stub_server):
    creds.set_endpoint("ollama", {"base_url": stub_server})
    p = prov.get_provider("ollama")
    call = {"function": {"name": "read_file", "arguments": {"path": "a.c"}}}
    _Stub.script = [[_chunk(thinking="hm"), _chunk("Hel"), _chunk("lo", tool_calls=[call]),
                     {**_chunk(done=True), "prompt_eval_count": 9, "eval_count": 2}]]
    data = p._post_and_json(stub_server + "/api/chat", {}, {"model": "m", "stream": False})
    assert _Stub.requests_seen[-1][3]["stream"] is True
    assert data["message"] == {"role": "assistant", "content": "Hello", "thinking": "hm",
                               "tool_calls": [call]}
    assert prov.parse_usage(data) == {"input_tokens": 9, "output_tokens": 2}
    # Half an answer isn't passed off as a whole one.
    for cut in ([_chunk("Hel"), _chunk("lo")], [_chunk("The")]):
        _Stub.script = [cut]
        with pytest.raises(prov.AIGenerationError, match="before the answer was complete"):
            p._post_and_json(stub_server + "/api/chat", {}, {"model": "m"})
    _Stub.script = [[_chunk("Hel"), {"error": "out of memory"}]]
    with pytest.raises(prov.AIGenerationError, match="out of memory"):
        p._post_and_json(stub_server + "/api/chat", {}, {"model": "m"})
    # Stop takes effect while the model is writing.
    _Stub.script = [[_chunk("a"), _chunk("b"), _chunk(done=True)]]
    stops = iter([False, False, True])
    with pytest.raises(prov.AIStopped):
        p._post_and_json(stub_server + "/api/chat", {}, {"model": "m"},
                         stop_check=lambda: next(stops, True))


def test_context_size_comes_from_the_server(stub_server):
    p = prov.get_provider("ollama")

    def size(show=None, default=0, options=None, **endpoint):
        _Stub.show, _Stub.default_ctx = show or {}, default
        for cache in ("_show_cache", "_default_cache"):
            p.__dict__.pop(cache, None)
        creds.set_endpoint("ollama", {"base_url": stub_server, **endpoint})
        if default:
            p.resolve_num_ctx("m", ask=True)
        _u, _h, body = p.build_request([{"role": "user", "content": "x"}], "m", None)
        p.apply_options(body, "m", options)
        info = p.model_info("m")
        assert options or body["options"]["num_ctx"] == info["context_tokens"]
        return body["options"]["num_ctx"], info["context_source"]

    big = {"parameters": "top_k   20\nnum_ctx                        131072\n",
           "model_info": {"qwen.context_length": 1_048_576}}
    assert size(big) == (131072, "server")
    # A size picked in the chat or in AI Settings wins.
    assert size(big, options={"num_ctx": 32768})[0] == 32768
    assert size(big, num_ctx=65536) == (65536, "settings")
    # Settings used to save 16384 whether it was chosen or not.
    assert size(big, num_ctx=16384) == (131072, "server")
    assert size(big, num_ctx=16384, num_ctx_chosen=True) == (16384, "settings")
    assert size({**big, "model_info": {"x.context_length": 32768}}, num_ctx=65536) \
        == (32768, "settings")                           # more than the model takes
    # The model has no size of its own: the server's default, learnt when a chat
    # starts, unless it's too small for the agent.
    plain = {"model_info": {"llama.context_length": 131072}}
    assert size(plain, default=125000) == (125000, "server")
    assert size(plain, default=4096) == (16384, "app")
    assert size(plain) == (16384, "app")
    # What a loaded model runs with is mostly what this app asked for: no answer.
    _Stub.running = [{"name": "m", "context_length": 65536}]
    assert p.resolve_num_ctx("m") == (16384, "app")
    assert size({"model_info": {"tiny.context_length": 8192}}) == (8192, "app")


def test_a_failed_lookup_doesnt_change_the_context_size(stub_server, monkeypatch):
    creds.set_endpoint("ollama", {"base_url": stub_server})
    p = prov.get_provider("ollama")
    _Stub.show_code = 503                               # busy: known to be unknown for a moment
    assert p.resolve_num_ctx("m") == (16384, "app")
    _Stub.show, _Stub.show_code = {"parameters": "num_ctx 131072"}, 200
    monkeypatch.setattr(p, "_SHOW_RETRY", -1, raising=False)
    p.__dict__.pop("_show_cache")
    assert p.resolve_num_ctx("m") == (131072, "server")
    _Stub.show_code = 503
    p._show_cache["m"] = (0, p._show_cache["m"][1])      # expired
    assert p.resolve_num_ctx("m") == (131072, "server")  # what was known stays


def test_vllm_text_fallback_when_tools_disabled(stub_server):
    creds.set_endpoint("vllm", {"base_url": stub_server, "supports_tools": False})
    _Stub.script = [
        {"choices": [{"message": {"role": "assistant", "content": "[READ: m.c]"}}]},
        {"choices": [{"message": {"role": "assistant", "content": "Done."}}]},
    ]
    answer = prov.generate_with_tools(
        "vllm", "Qwen/Qwen2.5-Coder-32B-Instruct",
        [{"role": "user", "content": "read m.c"}],
        tools=[prov.Tool("read_file", "Read a file",
                         {"type": "object", "properties": {"path": {"type": "string"}}})],
        tool_executor=lambda n, a: "int x;")
    assert answer == "Done."
    posts = [r for r in _Stub.requests_seen if r[0] == "POST"]
    assert "tools" not in posts[0][3]     # no native tools param sent


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------
def test_endpoint_routes(stub_server):
    from fastapi.testclient import TestClient
    from backend.app import create_app
    auth = {"Authorization": "Bearer t"}
    with TestClient(create_app(token="t")) as c:
        listed = {p["id"]: p for p in c.get("/api/ai/providers", headers=auth).json()["providers"]}
        assert listed["ollama"]["kind"] == "self_hosted"
        assert listed["ollama"]["configured"] is False
        assert listed["openai"]["kind"] == "cloud"

        r = c.put("/api/ai/providers/vllm/endpoint",
                  json={"base_url": stub_server + "/v1/", "api_key": "k1",
                        "supports_tools": True}, headers=auth)
        assert r.status_code == 200, r.text
        v = r.json()
        assert v["configured"] is True and v["supports_tools"] is True
        assert v["endpoint"]["base_url"] == stub_server
        assert v["endpoint"]["has_api_key"] is True
        assert "k1" not in json.dumps(v)                 # key never echoed
        assert v["models"][0]["context_tokens"] == 32768

        t = c.post("/api/ai/providers/vllm/test", headers=auth).json()
        assert t["ok"] is True

        # api_key omitted → stored key kept; "" → cleared.
        c.put("/api/ai/providers/vllm/endpoint",
              json={"base_url": stub_server}, headers=auth)
        assert creds.get_key("vllm") == "k1"
        c.put("/api/ai/providers/vllm/endpoint",
              json={"base_url": stub_server, "api_key": ""}, headers=auth)
        assert creds.get_key("vllm") is None

        assert c.put("/api/ai/providers/vllm/endpoint", json={"base_url": "gpu:8000"},
                     headers=auth).status_code == 400
        assert c.put("/api/ai/providers/ollama/endpoint",
                     json={"base_url": stub_server, "num_ctx": 100},
                     headers=auth).status_code == 400
        assert c.put("/api/ai/providers/openai/endpoint",
                     json={"base_url": stub_server}, headers=auth).status_code == 400

        d = c.delete("/api/ai/providers/vllm/endpoint", headers=auth).json()
        assert d["configured"] is False and d["models"] == []


# ---------------------------------------------------------------------------
# Copilot CLI file with the company's own model servers
# ---------------------------------------------------------------------------
def _cli_file(url="http://gpu-box:8800/v1", **provider):
    return {
        "providers": [
            {"name": "main", "type": "openai", "baseUrl": url, "wireApi": "completions", **provider},
            {"name": "second", "type": "openai", "baseUrl": "http://gpu-box:8000/v1"},
            {"name": "other", "type": "azure", "baseUrl": "http://gpu-box:9000"},
        ],
        "models": [
            {"id": "cli-name", "provider": "main", "name": "Qwen (main)",
             "wireModel": "Qwen/Qwen2.5-Coder-32B-Instruct",
             "maxContextWindowTokens": 262144, "maxOutputTokens": 16384,
             "capabilities": {"supports": {"toolCalls": True,
                                           "reasoning_effort": ["low", "medium", "xhigh", "odd"]}}},
            {"id": "plain", "provider": "second",
             "capabilities": {"supports": {"toolCalls": False}}},
        ],
    }


def test_cli_file_servers():
    main, second, other = cli_file.read_servers("\ufeff" + json.dumps(_cli_file(apiKey="s3cret")))
    assert main["base_url"] == "http://gpu-box:8800"
    assert main["supports_tools"] is True and main["problem"] is None
    assert main["models"] == {"Qwen/Qwen2.5-Coder-32B-Instruct": {
        "name": "Qwen (main)", "context_tokens": 262144, "max_output_tokens": 16384,
        "efforts": ["low", "medium", "xhigh"], "tools": True}}
    assert main["has_key"] is True and "s3cret" not in json.dumps(main)
    assert second["models"] == {"plain": {"tools": False}} and second["supports_tools"] is False
    assert "azure" in other["problem"]


@pytest.mark.parametrize("text", ["", "{", "[]", "null", "{}", '{"providers": []}',
                                  '{"providers": "x"}', "[" * 100000])
def test_cli_file_that_is_not_one(text):
    with pytest.raises(cli_file.CLIFileError):
        cli_file.read_servers(text)


def test_cli_file_with_odd_values():
    text = json.dumps({"providers": [{"baseUrl": 5}, {"name": "a", "baseUrl": "http://x"}],
                       "models": [3, {"provider": "a", "id": 7},
                                  {"provider": "a", "id": "m", "maxOutputTokens": "many",
                                   "capabilities": []}]})
    first, second = cli_file.read_servers(text)
    assert first["problem"] and second["models"] == {"m": {}}


def test_cli_file_to_a_request(stub_server, tmp_path):
    """The whole way: read the file, save the server, ask with an effort level."""
    from fastapi.testclient import TestClient
    from backend.app import create_app
    auth = {"Authorization": "Bearer t"}
    path = tmp_path / "cli.json"
    path.write_text(json.dumps(_cli_file(stub_server + "/v1")), encoding="utf-8")
    model = "Qwen/Qwen2.5-Coder-32B-Instruct"
    with TestClient(create_app(token="t")) as c:
        r = c.post("/api/ai/cli-file", json={"path": str(path)}, headers=auth)
        s = r.json()["servers"][0]
        assert creds.get_endpoint("vllm") is None              # reading stores nothing
        body = {"base_url": s["base_url"], "supports_tools": s["supports_tools"]}
        v = c.put("/api/ai/providers/vllm/endpoint", json={**body, "models": s["models"]},
                  headers=auth).json()
        assert v["models"][0]["name"] == "Qwen (main)"
        assert v["models"][0]["context_tokens"] == 32768       # the server's, not the file's
        info = c.get("/api/ai/model-info", params={"provider_id": "vllm", "model": model},
                     headers=auth).json()
        assert info["efforts"] == ["low", "medium", "xhigh"] and info["tools"] is True

        # Saving again without a file keeps them; another address drops them.
        c.put("/api/ai/providers/vllm/endpoint", json=body, headers=auth)
        assert creds.get_endpoint("vllm")["models"] == s["models"]

        _Stub.script = [{"choices": [{"message": {"role": "assistant", "content": "Hi"}}]}]
        prov.generate_with_tools("vllm", model, [{"role": "user", "content": "x"}], tools=[],
                                 tool_executor=lambda n, a: "",
                                 options={"effort": "xhigh", "max_output_tokens": 99999})
        sent = [q[3] for q in _Stub.requests_seen if q[0] == "POST"][-1]
        assert sent["reasoning_effort"] == "xhigh" and sent["max_tokens"] == 16384

        c.put("/api/ai/providers/vllm/endpoint", json={"base_url": "http://127.0.0.1:9"},
              headers=auth)
        assert "models" not in creds.get_endpoint("vllm")

        for bad in (tmp_path / "missing.json", tmp_path):
            assert c.post("/api/ai/cli-file", json={"path": str(bad)},
                          headers=auth).status_code == 400
        path.write_bytes(b"\xff\xfe\x00\x01")
        assert c.post("/api/ai/cli-file", json={"path": str(path)}, headers=auth).status_code == 400


def test_vllm_tools_off_for_one_model():
    p = prov.get_provider("vllm")
    creds.set_endpoint("vllm", {"base_url": "http://x", "supports_tools": True,
                                "models": {"a": {"tools": False}, "b": {"tools": True}}})
    assert [p.supports_tools_for(m) for m in ("a", "b", "unknown")] == [False, True, True]
    creds.set_endpoint("vllm", {"base_url": "http://x", "supports_tools": False,
                                "models": {"b": {"tools": True}}})
    assert p.supports_tools_for("b") is False                  # the user's setting wins


@pytest.mark.parametrize("content,answer", [
    ("<think>maybe [READ: a.c]</think>\n\nIt is 5.", "It is 5."),
    ("maybe [READ: a.c]\n</think>\nIt is 5.", "It is 5."),
    ("It is 5.", "It is 5."),
    ("The tags are <think> and </think>.", "The tags are <think> and </think>."),
])
def test_vllm_thinking_is_not_the_answer(content, answer):
    data = {"choices": [{"message": {"content": content}}]}
    assert prov.get_provider("vllm").parse_response(data) == answer


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
