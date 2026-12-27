"""
AI Provider Adapters
====================
A small, uniform interface over several AI backends so the rest of the app can
ask for a completion without caring which provider/model is behind it.

Providers (see AI_INTEGRATION_PLAN.md, Phase 2):
  * CopilotProvider  — GitHub Copilot via OAuth device-flow + the (undocumented)
                       copilot_internal token exchange. Ported faithfully from a
                       known-working reference implementation. Masquerades as the
                       VS Code Copilot Chat client (required to pass the
                       "approved clients" check).
  * AnthropicProvider — Claude direct, by API key (api.anthropic.com).
  * OpenAIProvider    — GPT direct, by API key (api.openai.com).
  * GeminiProvider    — Google Gemini, by API key (generativelanguage.googleapis).
  * OllamaProvider    — self-hosted Ollama via its native /api/chat (base URL;
                        context size configurable — see the class docstring).
  * VLLMProvider      — self-hosted vLLM via its OpenAI-compatible API (base
                        URL + optional key).

Secrets come from Logic_AI_Credentials (encrypted per-user store) — never from
the project DB.

Phase 2 scope: NON-streaming generate (stream=False). SSE streaming is added in
Phase 5. The request-building and response-parsing are split into pure methods
so they can be unit-tested without any network access.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

import requests
import urllib3

from .Logic_App_Log import logged_agent
from . import Logic_AI_Credentials as creds

# ---------------------------------------------------------------------------
# Endpoints / constants
# ---------------------------------------------------------------------------

DEVICE_CODE_URL = "https://github.com/login/device/code"
OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"
COPILOT_TOKEN_URL = "https://api.github.com/copilot_internal/v2/token"
COPILOT_API_BASE_DEFAULT = "https://api.githubcopilot.com"
GITHUB_HOST_DEFAULT = "github.com"

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models"
ANTHROPIC_VERSION = "2023-06-01"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_MODELS_URL = "https://api.openai.com/v1/models"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"

# Substrings identifying non-chat models to hide from the picker.
_NON_CHAT = ("embedding", "whisper", "tts", "dall", "audio", "image",
             "moderation", "realtime", "transcribe", "search",
             "trajectory", "compaction")

# Per-model context windows (Phase 12, locked decision #5: conservative default).
DEFAULT_CONTEXT_WINDOW = 128_000
MODEL_CONTEXT_WINDOWS = {
    "gpt-4o": 128_000, "gpt-4o-mini": 128_000, "gpt-4.1": 1_000_000,
    "o3-mini": 200_000, "o1": 200_000,
    "claude-opus-4": 200_000, "claude-sonnet-4": 200_000,
    "claude-3-5-sonnet-latest": 200_000, "claude-3-5-haiku-latest": 200_000,
    "gemini-1.5-pro": 2_000_000, "gemini-1.5-flash": 1_000_000,
    "gemini-2.0-flash": 1_000_000,
}


def context_window_for(model: str) -> int:
    """Best-effort context window (tokens) for a model id; conservative default
    for unknown ids. Substring match tolerates dated/snapshot suffixes."""
    if model in MODEL_CONTEXT_WINDOWS:
        return MODEL_CONTEXT_WINDOWS[model]
    low = model.lower()
    for key, win in MODEL_CONTEXT_WINDOWS.items():
        if low.startswith(key.lower()):
            return win
    return DEFAULT_CONTEXT_WINDOW


# ---------------------------------------------------------------------------
# Tool / function-calling model (Phase 9)
# ---------------------------------------------------------------------------

@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict = field(default_factory=lambda: {"type": "object", "properties": {}})


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Per-request options (chat settings) and token usage
# ---------------------------------------------------------------------------
# A chat turn may carry {"effort": str, "num_ctx": int, "max_output_tokens": int}.
# Each provider maps them onto its own request body in apply_options(); a value
# a model can't take is left out rather than sent and refused.

EFFORT_LEVELS = ("none", "low", "medium", "high", "xhigh", "max")
_BASIC_EFFORTS = ["low", "medium", "high"]

# Thinking-token budgets for the providers that take a budget, not a level.
_ANTHROPIC_THINKING_BUDGET = {"low": 2048, "medium": 8192, "high": 16384,
                              "xhigh": 32000, "max": 64000}
_GEMINI_THINKING_BUDGET = {"none": 0, "low": 1024, "medium": 8192, "high": 24576,
                           "xhigh": 32768, "max": 32768}


def _effort(options: Optional[Dict]) -> Optional[str]:
    """The requested effort level, or None for the model's default."""
    e = (options or {}).get("effort")
    return e if e in EFFORT_LEVELS else None


def _max_output(options: Optional[Dict]) -> Optional[int]:
    try:
        n = int((options or {}).get("max_output_tokens") or 0)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _count(v) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0


def parse_usage(data: Dict) -> Dict[str, float]:
    """The usage of one raw response, whatever the provider (OpenAI/Copilot/vLLM
    chat, Responses API, Anthropic, Gemini, Ollama):

    * ``input_tokens`` — the whole prompt, cached part included
    * ``output_tokens``
    * ``cached_tokens`` — the part of the prompt read from the provider's cache,
      which costs a fraction of new input (left out when 0)
    * ``cache_write_tokens`` — the part written to it (Anthropic; left out when 0)
    * ``credits`` — what Copilot charged for this request, when it says so

    An unknown shape gives {}."""
    if not isinstance(data, dict):
        return {}
    out: Dict[str, float] = {}
    cached = written = 0
    u = data.get("usage")
    g = data.get("usageMetadata")
    if isinstance(u, dict) and u:
        if "prompt_tokens" in u or "completion_tokens" in u:
            cached = _count((u.get("prompt_tokens_details") or {}).get("cached_tokens"))
            out = {"input_tokens": _count(u.get("prompt_tokens")),
                   "output_tokens": _count(u.get("completion_tokens"))}
        elif "input_tokens_details" in u:
            # Responses API: the cached tokens are part of input_tokens.
            cached = _count((u.get("input_tokens_details") or {}).get("cached_tokens"))
            out = {"input_tokens": _count(u.get("input_tokens")),
                   "output_tokens": _count(u.get("output_tokens"))}
        else:
            # Anthropic counts cached prompt tokens apart from input_tokens.
            cached = _count(u.get("cache_read_input_tokens"))
            written = _count(u.get("cache_creation_input_tokens"))
            out = {"input_tokens": _count(u.get("input_tokens")) + cached + written,
                   "output_tokens": _count(u.get("output_tokens"))}
    elif isinstance(g, dict):
        cached = _count(g.get("cachedContentTokenCount"))
        out = {"input_tokens": _count(g.get("promptTokenCount")),
               "output_tokens": _count(g.get("candidatesTokenCount"))
               + _count(g.get("thoughtsTokenCount"))}
    elif "prompt_eval_count" in data or "eval_count" in data:
        cached = _count(data.get("prompt_eval_cached_count"))
        out = {"input_tokens": _count(data.get("prompt_eval_count")),
               "output_tokens": _count(data.get("eval_count"))}
    if cached:
        out["cached_tokens"] = min(cached, int(out["input_tokens"]))
    if written:
        out["cache_write_tokens"] = written
    credits = _copilot_credits(data)
    if credits is not None:
        out["credits"] = credits
    return out


def _copilot_credits(data: Dict) -> Optional[float]:
    """The AI credits Copilot charged for one request: it reports the exact cost
    as copilot_usage.total_nano_aiu (a billionth of a credit), next to or inside
    the usage. None when the reply doesn't say."""
    for holder in (data, data.get("usage"), data.get("response")):
        cost = holder.get("copilot_usage") if isinstance(holder, dict) else None
        nano = cost.get("total_nano_aiu") if isinstance(cost, dict) else None
        if isinstance(nano, (int, float)) and not isinstance(nano, bool) and nano >= 0:
            return nano / 1_000_000_000
    return None


# C source, JSON and file paths run at about 3 characters a token (4 is English
# prose), so 4 made the context meter show a third less than the model counted.
_CHARS_PER_TOKEN = 3


def estimate_tokens(value) -> int:
    """Rough token count of text or of any JSON-able value — for the context
    meter before a provider reports real usage. See token_scale()."""
    if value is None:
        return 0
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return (len(text) + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN


# (provider, model) → how many tokens the model really counts per estimated one,
# learnt from each reply's usage.
_token_scales: Dict[Tuple[str, str], float] = {}


def token_scale(provider_id: str, model: str) -> float:
    return _token_scales.get((provider_id, model), 1.0)


def _learn_token_scale(provider_id: str, model: str, estimated: int, counted: float) -> None:
    # A short prompt is mostly the chat template, which says little.
    if estimated >= 500 and counted > 0:
        _token_scales[(provider_id, model)] = min(2.0, max(0.5, counted / estimated))


def _estimate_body(body: Dict) -> int:
    """Estimated prompt tokens of a request body, in any provider's shape."""
    return sum(estimate_tokens(body[k]) for k in
               ("system", "instructions", "systemInstruction", "messages", "input",
                "contents", "tools") if body.get(k))


def _openai_reasoning_model(model: str) -> bool:
    low = model.lower()
    return low.startswith(("o1", "o3", "o4", "gpt-5", "gpt-6"))


def _anthropic_thinking_model(model: str) -> bool:
    """Claude models that take extended thinking (3.7 and 4+, incl. the 5 family)."""
    low = model.lower()
    if "claude-3-5" in low or "claude-3-haiku" in low or "claude-3-opus" in low \
            or "claude-3-sonnet" in low:
        return False
    return low.startswith("claude")


def _gemini_thinking_model(model: str) -> bool:
    low = model.lower()
    return low.startswith("gemini") and not re.match(r"gemini-(1\.|2\.0)", low)


# Well-known VS Code / Copilot-Chat OAuth app client id (same one editor plugins
# and community tools use; not org-specific).
GITHUB_CLIENT_ID = "Iv1.b507a08c87ecfe98"

# Editor masquerade headers required by the copilot_internal endpoint.
_VSCODE_HEADERS = {
    "Editor-Version": "vscode/1.100.0",
    "Editor-Plugin-Version": "copilot-chat/0.25.0",
    "User-Agent": "GitHubCopilotChat/0.25.0",
}

# Cloud providers' discovered model lists: re-queried at most this often, so
# opening AI Settings or the chat doesn't hit every provider's API each time.
_CLOUD_DISCOVERY_TTL = 600.0
_CLOUD_DISCOVERY_FAIL_TTL = 60.0

_DEFAULT_MAX_TOKENS = 16384
_DEFAULT_TEMPERATURE = 0.2
# Seconds to connect, and to wait for a reply. A reasoning model can think for
# minutes before its first byte, and a self-hosted one may first have to load and
# then read a long prompt: giving up early threw the whole answer away.
_CONNECT_TIMEOUT = 15
_HTTP_TIMEOUT = 300
_SELF_HOSTED_TIMEOUT = 1800
# A busy or restarting service: worth asking again.
_RETRY_STATUS = (429, 500, 502, 503, 504, 529)
_RETRY_WAITS = (2.0, 6.0)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class AIError(Exception):
    """Base class for provider errors."""


class AIAuthError(AIError):
    """Authentication / authorization failure (not signed in, bad key, 401/403)."""


class AIGenerationError(AIError):
    """The model request failed or returned no usable content."""


class AIContextTooLong(AIGenerationError):
    """The request is larger than the model's context window."""


class AIStopped(AIError):
    """Generation aborted by the caller's stop_check."""


def _post_stoppable(stop_check: Optional[Callable[[], bool]], url: str, **kw):
    """requests.post that gives up as soon as ``stop_check`` says so. A server
    sends nothing while it loads a model or reads a long prompt, which can take
    many minutes; the abandoned reply is closed when it does come, which also
    ends the generation on the server."""
    if stop_check is None:
        return requests.post(url, **kw)
    done = threading.Event()
    lock = threading.Lock()
    box: Dict = {}

    def run():
        try:
            resp = requests.post(url, **kw)
        except BaseException as e:  # noqa: BLE001 — raised again by the caller
            box["error"] = e
        else:
            with lock:
                box["resp"] = resp
                if box.get("abandoned"):
                    resp.close()
        done.set()

    threading.Thread(target=run, name="ai-request", daemon=True).start()
    while not done.wait(0.2):
        if stop_check():
            with lock:
                box["abandoned"] = True
                if "resp" in box:
                    box["resp"].close()
            raise AIStopped("Stopped.")
    if "error" in box:
        raise box["error"]
    return box["resp"]


# A unified message is {"role": "system"|"user"|"assistant", "content": str}.
Message = Dict[str, str]
StreamCb = Optional[Callable[[str], None]]
StopCheck = Optional[Callable[[], bool]]


def _split_system(messages: List[Message], system_prompt: Optional[str]) -> Tuple[str, List[Message]]:
    """Separate a leading/explicit system prompt from the conversational turns.

    Non-system messages are passed through VERBATIM (not reconstructed) so that
    provider-native keys added during a tool loop — OpenAI `tool_calls`/
    `tool_call_id`, Anthropic content-block arrays, Gemini `parts` — survive into
    build_request on later turns.
    """
    sys_parts: List[str] = []
    if system_prompt:
        sys_parts.append(system_prompt)
    convo: List[Message] = []
    for m in messages:
        if m.get("role") == "system":
            if m.get("content"):
                sys_parts.append(m["content"])
        else:
            convo.append(m)
    return "\n\n".join(sys_parts), convo


# ---------------------------------------------------------------------------
# Base provider
# ---------------------------------------------------------------------------

class AIProvider:
    id: str = ""
    label: str = ""
    # Static fallback model catalogue; providers may override list_models() to
    # discover dynamically.
    _models: List[Dict] = []

    def is_configured(self) -> bool:
        raise NotImplementedError

    # (fetched_at, fingerprint, models) of the last live discovery, per instance.
    _cloud_cache: Optional[Tuple[float, str, List[Dict]]] = None

    def _discovery_fingerprint(self) -> str:
        """Changes whenever the account behind discovery changes (new key,
        sign-in, other host), so a cached list from the old one isn't reused."""
        return hashlib.sha256((creds.get_key(self.id) or "").encode()).hexdigest()

    def list_models(self) -> List[Dict]:
        """The models this account can actually use, discovered live and cached;
        the static catalogue when signed out or discovery fails."""
        if not self.is_configured():
            return list(self._models)
        fp = self._discovery_fingerprint()
        cached = self._cloud_cache
        if cached and cached[1] == fp:
            at, _, models = cached
            ttl = _CLOUD_DISCOVERY_TTL if models else _CLOUD_DISCOVERY_FAIL_TTL
            if time.time() - at < ttl:
                return list(models or self._models)
        found = self.discover_models()
        self._cloud_cache = (time.time(), fp, found)
        return list(found or self._models)

    def refresh_models(self) -> List[Dict]:
        """Drop the cached discovery and query the provider again now."""
        self._cloud_cache = None
        return self.list_models()

    def discover_models(self) -> List[Dict]:
        """Query the provider for the models actually available to this account.

        Returns a list of {id, name, context_tokens}. Returns [] on any failure
        so callers can fall back to list_models(). Overridden per provider.
        """
        return []

    # --- tool / function calling (Phase 9) ---
    # True only for providers verified to accept native function-calling. Copilot
    # stays False and is driven via the text-fallback grammar (locked decision #2).
    SUPPORTS_TOOLS: bool = False

    def build_tools_param(self, tools: "List[Tool]"):
        """Provider-native representation of the tool list (or None)."""
        return None

    def parse_tool_calls(self, data: Dict) -> "List[ToolCall]":
        """Extract tool calls from a raw response dict (default: none)."""
        return []

    def format_tool_results(self, results: "Dict[str, tuple]") -> List[Dict]:
        """Turn {tool_call_id: (name, output)} into the provider's follow-up
        message(s) (default: none)."""
        return []

    def capture_assistant_turn(self, data: Dict) -> Dict:
        """The assistant message to replay before tool results. Default flattens
        to text; providers needing verbatim content blocks (Anthropic) override."""
        return {"role": "assistant", "content": self.parse_response(data)}

    def forbid_tools(self, body: Dict) -> None:
        """Make a request that must be answered in text. The tool definitions
        stay where the API allows it: the conversation refers to them, and they
        are part of the cached prompt."""
        body.pop("tools", None)

    def supports_tools_for(self, model: str) -> bool:
        """Native tool calling for this model (default: the provider's flag)."""
        return bool(self.SUPPORTS_TOOLS)

    # --- chat settings ---
    def efforts_for(self, model: str) -> List[str]:
        """The effort levels this model takes ([] = no effort setting)."""
        return []

    def model_info(self, model: str) -> Dict:
        """What the chat settings need to know about one model: context window,
        output cap, effort levels and native tool support."""
        entry = next((m for m in self.list_models() if m.get("id") == model), {}) or {}
        return {
            "id": model,
            "context_tokens": int(entry.get("context_tokens") or 0) or context_window_for(model),
            "max_output_tokens": int(entry.get("max_output_tokens") or 0) or None,
            "efforts": list(entry.get("efforts") or self.efforts_for(model)),
            "tools": self.supports_tools_for(model),
            "configurable_context": False,
        }

    def apply_options(self, body: Dict, model: str, options: Optional[Dict]) -> None:
        """Map chat options (effort, output cap, context size) onto a request
        body built by build_request. Default: nothing to map."""
        return None

    # --- pure, unit-testable ---
    def build_request(self, messages: List[Message], model: str,
                      system_prompt: Optional[str], tools_param=None) -> Tuple[str, Dict, Dict]:
        """Return (url, headers, json_body). No network."""
        raise NotImplementedError

    def parse_response(self, data: Dict) -> str:
        """Extract assistant text from a decoded JSON response. No network."""
        raise NotImplementedError

    # --- network ---
    def _post_and_json(self, url: str, headers: Dict, body: Dict,
                       stop_check: StopCheck = None) -> Dict:
        """Shared POST + error-handling, returning the raw decoded dict. Used by
        both generate() and the agentic loop (which needs the raw response that
        generate() discards)."""
        resp = self._send(url, headers, body, stop_check, timeout=_HTTP_TIMEOUT)
        self._raise_for_status(resp)
        try:
            return resp.json()
        except ValueError:
            raise AIGenerationError(f"{self.label} returned a non-JSON response.")

    def _send(self, url: str, headers: Dict, body: Dict, stop_check: StopCheck,
              timeout: float, **kw):
        """POST, asking again when the service is busy or the connection drops
        before a reply. A timeout isn't repeated: the model was working on it."""
        def too_slow(e):
            return AIGenerationError(
                f"{self.label} didn't answer within {int(timeout // 60)} minutes. Try a "
                "lower effort, a smaller context or a faster model.")

        for wait in (*_RETRY_WAITS, None):
            if stop_check and stop_check():
                raise AIStopped("Stopped before request.")
            try:
                resp = _post_stoppable(stop_check, url, headers=headers, json=body,
                                       timeout=(_CONNECT_TIMEOUT, timeout), **kw)
            except requests.ReadTimeout as e:
                raise too_slow(e) from e
            except requests.ConnectionError as e:
                # A timeout while the reply is being read comes as this too.
                if e.args and isinstance(e.args[0], urllib3.exceptions.ReadTimeoutError):
                    raise too_slow(e) from e
                if wait is None:
                    raise AIGenerationError(self._unreachable(e)) from e
            except requests.RequestException as e:
                raise AIGenerationError(self._unreachable(e)) from e
            else:
                if resp.status_code not in _RETRY_STATUS or wait is None:
                    return resp
            deadline = time.time() + wait
            while time.time() < deadline:
                if stop_check and stop_check():
                    raise AIStopped("Stopped before request.")
                time.sleep(0.2)

    def _unreachable(self, e: Exception) -> str:
        return f"Network error contacting {self.label}: {e}"

    def generate(self, messages: List[Message], model: str,
                 system_prompt: Optional[str] = None,
                 stream_cb: StreamCb = None, stop_check: StopCheck = None) -> str:
        url, headers, body = self.build_request(messages, model, system_prompt)
        data = self._post_and_json(url, headers, body, stop_check=stop_check)
        text = self.parse_response(data)
        if not text:
            raise AIGenerationError(f"{self.label} returned no content.")
        if stream_cb:
            stream_cb(text)
        return text

    def _raise_for_status(self, resp) -> None:
        if resp.status_code in (401, 403):
            raise AIAuthError(
                f"{self.label}: authentication failed (HTTP {resp.status_code}). "
                f"Check your credentials / subscription."
            )
        if resp.status_code >= 400:
            snippet = (resp.text or "")[:300]
            error = AIContextTooLong if _too_long(resp.status_code, resp.text or "") \
                else AIGenerationError
            raise error(f"{self.label}: HTTP {resp.status_code}. {snippet}")


_TOO_LONG_RE = re.compile(
    r"context[_ ]length|context window|prompt is too long|prompt_tokens_exceeded|"
    r"maximum context|exceed context limit|too many tokens|input token count|model_max_prompt_tokens", re.I)


def _too_long(status: int, text: str) -> bool:
    return status in (400, 413, 422) and _TOO_LONG_RE.search(text) is not None


# ---------------------------------------------------------------------------
# Copilot
# ---------------------------------------------------------------------------

_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def normalize_github_host(text: str) -> str:
    """The host the user typed, without a scheme, path or port: a pasted
    ``https://acme.ghe.com/`` becomes ``acme.ghe.com``. Empty means github.com.
    Raises ValueError for anything that isn't a host name."""
    host = (text or "").strip().lower()
    if "://" in host:
        host = host.split("://", 1)[1]
    host = host.split("/", 1)[0].split(":", 1)[0]
    if not host:
        return GITHUB_HOST_DEFAULT
    if not _HOST_RE.match(host):
        raise ValueError(f"{text.strip()!r} isn't a host name, such as acme.ghe.com.")
    return host


def github_host() -> str:
    """Where Copilot signs in: github.com, or a GitHub Enterprise host."""
    cfg = creds.get_endpoint("copilot") or {}
    return cfg.get("host") or GITHUB_HOST_DEFAULT


def github_urls(host: str) -> Dict[str, str]:
    """Copilot's sign-in and token endpoints on ``host``. A GitHub Enterprise
    host with data residency (``acme.ghe.com``) serves its API from ``api.<host>``
    and Copilot from ``copilot-api.<host>``, as VS Code's Copilot does."""
    if host == GITHUB_HOST_DEFAULT:
        return {"device_code": DEVICE_CODE_URL, "oauth_token": OAUTH_TOKEN_URL,
                "copilot_token": COPILOT_TOKEN_URL, "api_base": COPILOT_API_BASE_DEFAULT,
                "verification": "https://github.com/login/device"}
    return {"device_code": f"https://{host}/login/device/code",
            "oauth_token": f"https://{host}/login/oauth/access_token",
            "copilot_token": f"https://api.{host}/copilot_internal/v2/token",
            "api_base": f"https://copilot-api.{host}",
            "verification": f"https://{host}/login/device"}


class CopilotProvider(AIProvider):
    id = "copilot"
    label = "GitHub Copilot"
    _models = [
        {"id": "claude-opus-4", "name": "Claude Opus 4 (Copilot)", "context_tokens": 32000},
        {"id": "claude-sonnet-4", "name": "Claude Sonnet 4 (Copilot)", "context_tokens": 32000},
        {"id": "gpt-4.1", "name": "GPT-4.1 (Copilot)", "context_tokens": 32000},
        {"id": "gpt-4o", "name": "GPT-4o (Copilot)", "context_tokens": 32000},
        {"id": "gpt-4o-mini", "name": "GPT-4o mini (Copilot)", "context_tokens": 16000},
        {"id": "o3-mini", "name": "o3-mini (Copilot)", "context_tokens": 16000},
    ]

    # cached short-lived copilot token
    _cp_token: str = ""
    _cp_expires: float = 0
    _cp_api_base: str = COPILOT_API_BASE_DEFAULT

    def is_configured(self) -> bool:
        return bool(creds.get_copilot_oauth_token())

    def _discovery_fingerprint(self) -> str:
        raw = f"{github_host()}\n{creds.get_copilot_oauth_token() or ''}"
        return hashlib.sha256(raw.encode()).hexdigest()

    # --- where to sign in ---
    @classmethod
    def set_host(cls, text: str) -> str:
        """Signs in to github.com or a GitHub Enterprise host from now on. A
        token from the old host is no use on the new one, so it's dropped."""
        host = normalize_github_host(text)
        if host == github_host():
            return host
        if host == GITHUB_HOST_DEFAULT:
            creds.clear_endpoint("copilot")
        else:
            creds.set_endpoint("copilot", {"host": host})
        creds.clear_copilot_oauth_token()
        cls._cp_token = ""
        cls._cp_expires = 0
        cls._cp_api_base = COPILOT_API_BASE_DEFAULT
        return host

    # --- device flow ---
    @staticmethod
    def start_device_flow() -> Dict:
        host = github_host()
        try:
            resp = requests.post(
                github_urls(host)["device_code"],
                headers={"Accept": "application/json"},
                data={"client_id": GITHUB_CLIENT_ID, "scope": "copilot"},
                timeout=15,
            )
        except requests.ConnectionError as e:
            raise AIAuthError(f"Couldn't reach {host}. Check the host name and the "
                              "proxy in Preferences → Network.") from e
        if resp.status_code != 200:
            raise AIAuthError(f"Failed to start device flow on {host} (HTTP {resp.status_code}).")
        data = resp.json()
        if "device_code" not in data:
            raise AIAuthError("Unexpected device-flow response.")
        data.setdefault("verification_uri", github_urls(host)["verification"])
        return data

    @staticmethod
    def poll_for_token(device_code: str, interval: int = 5, expires_in: int = 900,
                       stop_check: StopCheck = None) -> str:
        deadline = time.time() + expires_in
        while time.time() < deadline:
            if stop_check and stop_check():
                raise AIStopped("Sign-in cancelled.")
            time.sleep(interval)
            resp = requests.post(
                github_urls(github_host())["oauth_token"],
                headers={"Accept": "application/json"},
                data={
                    "client_id": GITHUB_CLIENT_ID,
                    "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
                timeout=15,
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
            err = data.get("error")
            if err == "authorization_pending":
                continue
            if err == "slow_down":
                interval += 5
                continue
            if err == "expired_token":
                raise AIAuthError("Sign-in expired. Please try again.")
            if err == "access_denied":
                raise AIAuthError("Access denied by user.")
            if err:
                raise AIAuthError(f"OAuth error: {err}")
            token = data.get("access_token", "")
            if token:
                creds.set_copilot_oauth_token(token)
                return token
        raise AIAuthError("Sign-in timed out.")

    def sign_out(self) -> None:
        creds.clear_copilot_oauth_token()
        type(self)._cp_token = ""
        type(self)._cp_expires = 0

    # --- copilot token exchange ---
    def _fresh_copilot_token(self) -> str:
        cls = type(self)
        if cls._cp_token and cls._cp_expires > time.time() + 60:
            return cls._cp_token
        oauth = creds.get_copilot_oauth_token()
        if not oauth:
            raise AIAuthError("Not signed in to GitHub Copilot.")
        urls = github_urls(github_host())
        headers = {"Authorization": f"token {oauth}", "Accept": "application/json", **_VSCODE_HEADERS}
        resp = requests.get(urls["copilot_token"], headers=headers, timeout=15)
        if resp.status_code == 401:
            raise AIAuthError("Copilot OAuth token expired — sign in again.")
        if resp.status_code == 403:
            raise AIAuthError("This GitHub account has no Copilot subscription/access.")
        if resp.status_code == 404 and github_host() != GITHUB_HOST_DEFAULT:
            raise AIAuthError(f"{github_host()} doesn't offer Copilot. Copilot needs "
                              "GitHub Enterprise Cloud; GitHub Enterprise Server isn't supported.")
        if resp.status_code != 200:
            raise AIAuthError(f"Copilot token exchange failed (HTTP {resp.status_code}).")
        data = resp.json()
        cls._cp_token = data.get("token", "")
        cls._cp_expires = data.get("expires_at", 0)
        cls._cp_api_base = data.get("endpoints", {}).get("api", urls["api_base"])
        if not cls._cp_token:
            raise AIAuthError("Copilot token exchange returned no token.")
        return cls._cp_token

    # Models Copilot serves only through OpenAI's Responses API (/responses),
    # not /chat/completions — learnt from each model's supported_endpoints in
    # discovery, or from the API's own "unsupported_api_for_model" refusal.
    _responses_only: set = set()
    # Per-model capabilities from discovery: {model: {"efforts": [...], "tools": bool}}.
    _caps: Dict[str, Dict] = {}

    # Copilot's chat models take OpenAI-style tool calls on both endpoints.
    SUPPORTS_TOOLS = True

    def _uses_responses(self, model: str) -> bool:
        return model in type(self)._responses_only

    def supports_tools_for(self, model: str) -> bool:
        caps = type(self)._caps.get(model)
        return True if caps is None else bool(caps.get("tools", True))

    def efforts_for(self, model: str) -> List[str]:
        caps = type(self)._caps.get(model)
        if caps is not None:
            return list(caps.get("efforts") or [])
        return list(_BASIC_EFFORTS) if _openai_reasoning_model(model) else []

    def build_request(self, messages, model, system_prompt, tools_param=None):
        api_token = self._fresh_copilot_token()
        system, convo = _split_system(messages, system_prompt)
        msgs = ([{"role": "system", "content": system}] if system else []) + list(convo)
        headers = {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
            "Openai-Intent": "conversation-panel",
            "Copilot-Integration-Id": "vscode-chat",
            **_VSCODE_HEADERS,
        }
        base = type(self)._cp_api_base
        if self._uses_responses(model):
            return (f"{base}/responses", headers,
                    _responses_body(model, system, convo, tools_param))
        body = {"model": model, "messages": msgs, "stream": False}
        if tools_param:
            body["tools"] = tools_param
        # Reasoning models (o-series) reject temperature/max_tokens.
        if model.startswith("o"):
            body["max_completion_tokens"] = _DEFAULT_MAX_TOKENS
        else:
            body["temperature"] = _DEFAULT_TEMPERATURE
            body["max_tokens"] = _DEFAULT_MAX_TOKENS
        return f"{base}/chat/completions", headers, body

    def apply_options(self, body, model, options):
        effort = _effort(options)
        cap = _max_output(options)
        responses = "input" in body and "messages" not in body
        if effort and effort in self.efforts_for(model):
            if responses:
                body["reasoning"] = {"effort": effort}
            else:
                body["reasoning_effort"] = effort
                # A reasoning request takes no temperature.
                body.pop("temperature", None)
        if cap:
            for key in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
                if key in body:
                    body[key] = cap

    def _post_and_json(self, url, headers, body, stop_check=None):
        return _merge_choices(self._post_either_api(url, headers, body, stop_check))

    def _post_either_api(self, url, headers, body, stop_check=None):
        try:
            return super()._post_and_json(url, headers, body, stop_check=stop_check)
        except AIGenerationError as e:
            # A model we didn't know was Responses-only (static list, or one
            # added since discovery): remember it and send the turn there.
            if not (url.endswith("/chat/completions") and "unsupported_api_for_model" in str(e)):
                raise
            model = body.get("model", "")
            type(self)._responses_only.add(model)
            msgs = body.get("messages", [])
            system = "\n\n".join(m.get("content", "") for m in msgs if m.get("role") == "system")
            convo = [m for m in msgs if m.get("role") != "system"]
            url = url[: -len("/chat/completions")] + "/responses"
            rbody = _responses_body(model, system, convo, body.get("tools"))
            if body.get("reasoning_effort"):
                rbody["reasoning"] = {"effort": body["reasoning_effort"]}
            if body.get("tool_choice"):
                rbody["tool_choice"] = body["tool_choice"]
            return super()._post_and_json(url, headers, rbody, stop_check=stop_check)

    def parse_response(self, data):
        if isinstance(data, dict) and "output" in data and "choices" not in data:
            return _responses_text(data)
        try:
            return data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            return ""

    # --- tool calling: OpenAI chat format is the canonical in-conversation
    # shape; _responses_body converts it for the Responses API. ---
    def forbid_tools(self, body):
        if body.get("tools"):
            body["tool_choice"] = "none"

    def build_tools_param(self, tools):
        return OpenAIProvider.build_tools_param(self, tools)

    def parse_tool_calls(self, data):
        if isinstance(data, dict) and "output" in data and "choices" not in data:
            out = []
            for item in data.get("output") or []:
                if isinstance(item, dict) and item.get("type") == "function_call":
                    try:
                        args = json.loads(item.get("arguments") or "{}")
                    except (ValueError, TypeError):
                        args = {}
                    out.append(ToolCall(id=item.get("call_id") or item.get("id", ""),
                                        name=item.get("name", ""), input=args))
            return out
        return OpenAIProvider.parse_tool_calls(self, data)

    def capture_assistant_turn(self, data):
        if isinstance(data, dict) and "output" in data and "choices" not in data:
            calls = [{"id": item.get("call_id") or item.get("id", ""), "type": "function",
                      "function": {"name": item.get("name", ""),
                                   "arguments": item.get("arguments") or "{}"}}
                     for item in data.get("output") or []
                     if isinstance(item, dict) and item.get("type") == "function_call"]
            turn = {"role": "assistant", "content": _responses_text(data)}
            if calls:
                turn["tool_calls"] = calls
            return turn
        return OpenAIProvider.capture_assistant_turn(self, data)

    def format_tool_results(self, results):
        return OpenAIProvider.format_tool_results(self, results)

    def discover_models(self):
        try:
            token = self._fresh_copilot_token()
            base = type(self)._cp_api_base
            resp = requests.get(
                f"{base}/models",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                         "Copilot-Integration-Id": "vscode-chat", **_VSCODE_HEADERS},
                timeout=15)
            if resp.status_code != 200:
                return []
            data = resp.json()
            items = data.get("data", data) if isinstance(data, dict) else data
            items = _copilot_chat_models(items)
            for m in items:
                eps = m.get("supported_endpoints")
                if isinstance(eps, list) and eps and "/chat/completions" not in eps \
                        and "/responses" in eps:
                    type(self)._responses_only.add(m.get("id", ""))
                supports = (m.get("capabilities") or {}).get("supports") or {}
                efforts = supports.get("reasoning_effort")
                type(self)._caps[m.get("id", "")] = {
                    "efforts": [e for e in efforts if isinstance(e, str)]
                    if isinstance(efforts, list) else [],
                    "tools": bool(supports.get("tool_calls", True)),
                }
            return _models_from_openai_list(items)
        except (requests.RequestException, ValueError, AIError):
            return []

    # --- plan quota (credits) ---
    def quota(self) -> Dict:
        """This account's Copilot plan and what's left of its monthly quotas,
        as VS Code's Copilot status shows them. Raises AIAuthError when signed
        out or refused."""
        oauth = creds.get_copilot_oauth_token()
        if not oauth:
            raise AIAuthError("Not signed in to GitHub Copilot.")
        url = github_urls(github_host())["copilot_token"].replace("/v2/token", "/user")
        try:
            resp = requests.get(url, headers={"Authorization": f"token {oauth}",
                                              "Accept": "application/json", **_VSCODE_HEADERS},
                                timeout=15)
        except requests.RequestException as e:
            raise AIGenerationError(f"Couldn't reach {github_host()}: {e}") from e
        if resp.status_code in (401, 403):
            raise AIAuthError("Copilot refused the quota request — sign in again.")
        if resp.status_code != 200:
            raise AIGenerationError(f"Copilot quota request failed (HTTP {resp.status_code}).")
        try:
            return parse_copilot_quota(resp.json())
        except ValueError as e:              # e.g. a proxy's sign-in page
            raise AIGenerationError("Copilot returned an unreadable quota reply.") from e


def _merge_choices(data: Dict) -> Dict:
    """One message out of a reply whose parts came as separate choices: Copilot
    can return a Claude model's text in the first choice and its tool calls in
    the next, and reading only the first took "Let me look…" for the answer."""
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or len(choices) < 2:
        return data
    messages = [c.get("message") for c in choices if isinstance(c, dict)]
    messages = [m for m in messages if isinstance(m, dict)]
    if not messages:
        return data
    merged = dict(messages[0])
    merged["content"] = "\n\n".join(m["content"] for m in messages
                                    if isinstance(m.get("content"), str) and m["content"])
    calls = [c for m in messages for c in m.get("tool_calls") or []]
    if calls:
        merged["tool_calls"] = calls
    return {**data, "choices": [{**choices[0], "message": merged}]}


def parse_copilot_quota(data: Dict) -> Dict:
    """Normalise copilot_internal/user into {plan, reset_date, quotas: {id: {...}}}.
    Each quota: entitlement, remaining, used, unlimited, percent_remaining.
    Older replies carry only limited_user_quotas / monthly_quotas."""
    data = data if isinstance(data, dict) else {}
    quotas: Dict[str, Dict] = {}
    for qid, q in (data.get("quota_snapshots") or {}).items():
        if not isinstance(q, dict):
            continue
        ent = float(q.get("entitlement") or 0)
        # quota_remaining has the fraction that remaining rounds away.
        exact = q.get("quota_remaining")
        rem = float((exact if exact is not None else q.get("remaining")) or 0)
        used = q.get("credits_used")
        over = float(q.get("overage_count") or 0)
        quotas[qid] = {
            "entitlement": ent,
            "remaining": rem,
            "used": float(used) if isinstance(used, (int, float)) else max(0.0, ent - rem) + over,
            "unlimited": bool(q.get("unlimited")),
            "percent_remaining": float(q.get("percent_remaining") or 0),
            "has_quota": bool(q.get("has_quota", ent > 0 or q.get("unlimited"))),
            "overage_count": over,
        }
    if not quotas:
        monthly = data.get("monthly_quotas") or {}
        left = data.get("limited_user_quotas") or {}
        for qid in monthly:
            ent = float(monthly.get(qid) or 0)
            rem = float(left.get(qid, ent) or 0)
            quotas[qid] = {"entitlement": ent, "remaining": rem, "used": max(0.0, ent - rem),
                           "unlimited": False,
                           "percent_remaining": (rem / ent * 100) if ent else 0.0,
                           "has_quota": ent > 0, "overage_count": 0.0}
    return {
        "plan": data.get("copilot_plan") or "",
        "sku": data.get("access_type_sku") or "",
        "reset_date": data.get("quota_reset_date") or data.get("limited_user_reset_date") or "",
        "token_based_billing": bool(data.get("token_based_billing")),
        "quotas": quotas,
    }


def _responses_tools(tools_param) -> List[Dict]:
    """OpenAI chat-format tool definitions → Responses API function tools."""
    out = []
    for t in tools_param or []:
        fn = (t or {}).get("function") if isinstance(t, dict) else None
        if fn:
            out.append({"type": "function", "name": fn.get("name", ""),
                        "description": fn.get("description", ""),
                        "parameters": fn.get("parameters") or {"type": "object", "properties": {}}})
        elif isinstance(t, dict):
            out.append(t)
    return out


def _responses_body(model: str, system: str, convo: List[Message], tools_param=None) -> Dict:
    """An OpenAI Responses API request. The conversation is kept in OpenAI chat
    format (as the tool loop builds it); assistant tool calls become
    function_call items and tool results function_call_output items.
    No temperature: the Responses-only models are reasoning models, which
    reject it."""
    items: List[Dict] = []
    for m in convo:
        role = m.get("role", "user")
        if role == "tool":
            items.append({"type": "function_call_output", "call_id": m.get("tool_call_id", ""),
                          "output": str(m.get("content", ""))})
            continue
        if role == "assistant" and m.get("tool_calls"):
            if m.get("content"):
                items.append({"role": "assistant", "content": m["content"]})
            for tc in m["tool_calls"]:
                fn = tc.get("function") or {}
                items.append({"type": "function_call", "call_id": tc.get("id", ""),
                              "name": fn.get("name", ""),
                              "arguments": fn.get("arguments") or "{}"})
            continue
        items.append({"role": role, "content": m.get("content", "")})
    body = {
        "model": model,
        "input": items,
        "stream": False,
        "max_output_tokens": _DEFAULT_MAX_TOKENS,
    }
    if system:
        body["instructions"] = system
    tools = _responses_tools(tools_param)
    if tools:
        body["tools"] = tools
    return body


def _responses_text(data: Dict) -> str:
    """The assistant text of a Responses API reply (its message items'
    output_text parts; reasoning items are skipped)."""
    if isinstance(data.get("output_text"), str) and data["output_text"]:
        return data["output_text"]
    parts = []
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for c in item.get("content") or []:
            if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                parts.append(c.get("text", ""))
    return "".join(parts)


def _copilot_chat_models(items) -> list:
    """Keep the Copilot models VS Code's picker offers: chat models, not
    hidden from the picker, and not disabled by the account's/org's policy.
    (A model whose policy is 'unconfigured' is kept — it's one the user can
    still turn on in their Copilot settings.)"""
    if not isinstance(items, list):
        return []
    out = []
    for m in items:
        if not isinstance(m, dict):
            continue
        kind = (m.get("capabilities") or {}).get("type")
        if kind and kind != "chat":
            continue
        if m.get("model_picker_enabled") is False:
            continue
        if ((m.get("policy") or {}).get("state")) == "disabled":
            continue
        out.append(m)
    return out


def _models_from_openai_list(items) -> List[Dict]:
    """Parse an OpenAI-style model list ({data:[{id,...}]}) into our shape,
    dropping non-chat models and de-duplicating by id."""
    out, seen = [], set()
    if not isinstance(items, list):
        return []
    for m in items:
        if not isinstance(m, dict):
            continue
        mid = m.get("id", "")
        if not mid or mid in seen:
            continue
        low = mid.lower()
        if any(tok in low for tok in _NON_CHAT):
            continue
        seen.add(mid)
        ctx = out_cap = 0
        cap = m.get("capabilities") or {}
        limits = cap.get("limits") or {}
        if isinstance(limits, dict):
            ctx = (limits.get("max_context_window_tokens")
                   or limits.get("max_prompt_tokens") or 0)
            out_cap = limits.get("max_output_tokens", 0) or 0
        entry = {"id": mid, "name": m.get("name", mid), "context_tokens": ctx}
        if out_cap:
            entry["max_output_tokens"] = out_cap
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# Anthropic (direct)
# ---------------------------------------------------------------------------

class AnthropicProvider(AIProvider):
    id = "anthropic"
    label = "Anthropic Claude"
    SUPPORTS_TOOLS = True
    _models = [
        {"id": "claude-opus-4-20250514", "name": "Claude Opus 4", "context_tokens": 200000},
        {"id": "claude-sonnet-4-20250514", "name": "Claude Sonnet 4", "context_tokens": 200000},
        {"id": "claude-3-5-sonnet-latest", "name": "Claude 3.5 Sonnet", "context_tokens": 200000},
        {"id": "claude-3-5-haiku-latest", "name": "Claude 3.5 Haiku", "context_tokens": 200000},
    ]

    def is_configured(self) -> bool:
        return bool(creds.get_key(self.id))

    def build_request(self, messages, model, system_prompt, tools_param=None):
        key = creds.get_key(self.id)
        if not key:
            raise AIAuthError("No Anthropic API key configured.")
        system, convo = _split_system(messages, system_prompt)
        headers = {
            "x-api-key": key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        body = {
            "model": model,
            "max_tokens": 8192,
            # Each request of a tool loop repeats the ones before it: cached, that
            # part costs a tenth. The API moves the cache point along by itself.
            "cache_control": {"type": "ephemeral"},
            # content may be a string OR a content-block array (tool_use / tool_result).
            "messages": [{"role": m["role"], "content": m.get("content", "")} for m in convo],
        }
        if system:
            body["system"] = system
        if tools_param:
            body["tools"] = tools_param
        return ANTHROPIC_URL, headers, body

    def efforts_for(self, model):
        return ["none", "low", "medium", "high"] if _anthropic_thinking_model(model) else []

    def apply_options(self, body, model, options):
        cap = _max_output(options)
        if cap:
            body["max_tokens"] = cap
        effort = _effort(options)
        if effort and effort != "none" and effort in self.efforts_for(model):
            budget = _ANTHROPIC_THINKING_BUDGET[effort]
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            # The answer needs room beyond the thinking budget.
            body["max_tokens"] = max(int(body.get("max_tokens") or 0), budget + 8192)
            body.pop("temperature", None)

    def parse_response(self, data):
        try:
            blocks = data.get("content", [])
            texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
            return "".join(texts)
        except (KeyError, IndexError, TypeError, AttributeError):
            return ""

    # --- tool calling (Anthropic 'tools' / tool_use blocks) ---
    def build_tools_param(self, tools):
        return [{"name": t.name, "description": t.description,
                 "input_schema": t.input_schema} for t in tools]

    def parse_tool_calls(self, data):
        out = []
        for b in (data.get("content", []) or []):
            if isinstance(b, dict) and b.get("type") == "tool_use":
                out.append(ToolCall(id=b.get("id", ""), name=b.get("name", ""),
                                    input=b.get("input", {}) or {}))
        return out

    def forbid_tools(self, body):
        if body.get("tools"):
            body["tool_choice"] = {"type": "none"}

    def capture_assistant_turn(self, data):
        # MUST replay the assistant's full content-block array verbatim (text +
        # tool_use, in order) or the API 400s on the following tool_result turn.
        return {"role": "assistant", "content": data.get("content", [])}

    def format_tool_results(self, results):
        return [{"role": "user",
                 "content": [{"type": "tool_result", "tool_use_id": cid, "content": out}
                             for cid, (_name, out) in results.items()]}]

    def discover_models(self):
        key = creds.get_key(self.id)
        if not key:
            return []
        try:
            resp = requests.get(
                ANTHROPIC_MODELS_URL,
                headers={"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION},
                timeout=15)
            if resp.status_code != 200:
                return []
            out = []
            for m in resp.json().get("data", []):
                mid = m.get("id", "")
                if mid:
                    out.append({"id": mid, "name": m.get("display_name", mid),
                                "context_tokens": 200000})
            return out
        except (requests.RequestException, ValueError):
            return []


# ---------------------------------------------------------------------------
# OpenAI (direct)
# ---------------------------------------------------------------------------

class OpenAIProvider(AIProvider):
    id = "openai"
    label = "OpenAI"
    SUPPORTS_TOOLS = True
    _models = [
        {"id": "gpt-4.1", "name": "GPT-4.1", "context_tokens": 128000},
        {"id": "gpt-4o", "name": "GPT-4o", "context_tokens": 128000},
        {"id": "gpt-4o-mini", "name": "GPT-4o mini", "context_tokens": 128000},
        {"id": "o3-mini", "name": "o3-mini (reasoning)", "context_tokens": 200000},
    ]

    def is_configured(self) -> bool:
        return bool(creds.get_key(self.id))

    def build_request(self, messages, model, system_prompt, tools_param=None):
        key = creds.get_key(self.id)
        if not key:
            raise AIAuthError("No OpenAI API key configured.")
        system, convo = _split_system(messages, system_prompt)
        msgs = ([{"role": "system", "content": system}] if system else []) + list(convo)
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        body = {"model": model, "messages": msgs}
        if tools_param:
            body["tools"] = tools_param
        # o-series reasoning models reject temperature/max_tokens.
        if model.startswith("o"):
            body["max_completion_tokens"] = _DEFAULT_MAX_TOKENS
        else:
            body["temperature"] = _DEFAULT_TEMPERATURE
            body["max_tokens"] = _DEFAULT_MAX_TOKENS
        return OPENAI_URL, headers, body

    def parse_response(self, data):
        try:
            return data["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError, AttributeError):
            return ""

    def efforts_for(self, model):
        return list(_BASIC_EFFORTS) if _openai_reasoning_model(model) else []

    def apply_options(self, body, model, options):
        effort = _effort(options)
        if effort and effort in self.efforts_for(model):
            body["reasoning_effort"] = effort
            body.pop("temperature", None)
        cap = _max_output(options)
        if cap:
            for key in ("max_completion_tokens", "max_tokens"):
                if key in body:
                    body[key] = cap

    # --- tool calling (OpenAI 'tools' / 'tool_calls') ---
    def build_tools_param(self, tools):
        return [{"type": "function",
                 "function": {"name": t.name, "description": t.description,
                              "parameters": t.input_schema}} for t in tools]

    def parse_tool_calls(self, data):
        out = []
        try:
            for tc in (data["choices"][0]["message"].get("tool_calls") or []):
                try:
                    args = json.loads(tc["function"].get("arguments") or "{}")
                except (ValueError, TypeError):
                    args = {}
                out.append(ToolCall(id=tc.get("id", ""), name=tc["function"]["name"], input=args))
        except (KeyError, IndexError, TypeError):
            pass
        return out

    def forbid_tools(self, body):
        if body.get("tools"):
            body["tool_choice"] = "none"

    def capture_assistant_turn(self, data):
        # Replay the assistant message verbatim (carries tool_calls).
        try:
            return dict(data["choices"][0]["message"])
        except (KeyError, IndexError, TypeError):
            return {"role": "assistant", "content": ""}

    def format_tool_results(self, results):
        return [{"role": "tool", "tool_call_id": cid, "content": out}
                for cid, (_name, out) in results.items()]

    def discover_models(self):
        key = creds.get_key(self.id)
        if not key:
            return []
        try:
            resp = requests.get(
                OPENAI_MODELS_URL,
                headers={"Authorization": f"Bearer {key}"}, timeout=15)
            if resp.status_code != 200:
                return []
            items = resp.json().get("data", [])
            # Keep only chat-capable families (gpt*, o*-reasoning, chatgpt*).
            chat = [m for m in items if isinstance(m, dict)
                    and str(m.get("id", "")).lower().startswith(("gpt", "o1", "o3", "o4", "chatgpt"))]
            return _models_from_openai_list(chat)
        except (requests.RequestException, ValueError):
            return []


# ---------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------

class GeminiProvider(AIProvider):
    id = "gemini"
    label = "Google Gemini"
    SUPPORTS_TOOLS = True
    _models = [
        {"id": "gemini-2.0-flash", "name": "Gemini 2.0 Flash", "context_tokens": 1000000},
        {"id": "gemini-1.5-pro", "name": "Gemini 1.5 Pro", "context_tokens": 2000000},
        {"id": "gemini-1.5-flash", "name": "Gemini 1.5 Flash", "context_tokens": 1000000},
    ]

    def is_configured(self) -> bool:
        return bool(creds.get_key(self.id))

    def build_request(self, messages, model, system_prompt, tools_param=None):
        key = creds.get_key(self.id)
        if not key:
            raise AIAuthError("No Gemini API key configured.")
        system, convo = _split_system(messages, system_prompt)
        # Gemini uses contents/parts and roles 'user'/'model'. Messages that
        # already carry 'parts' (assistant turn / functionResponse) pass through.
        contents = []
        for m in convo:
            if "parts" in m:
                contents.append({"role": m["role"], "parts": m["parts"]})
            else:
                role = "model" if m.get("role") == "assistant" else "user"
                contents.append({"role": role, "parts": [{"text": m.get("content", "")}]})
        body: Dict = {"contents": contents}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools_param:
            body["tools"] = tools_param
        url = f"{GEMINI_BASE}/{model}:generateContent"
        # Not in the URL: error texts and proxies' logs repeat that.
        headers = {"Content-Type": "application/json", "x-goog-api-key": key}
        return url, headers, body

    def efforts_for(self, model):
        return ["none", "low", "medium", "high"] if _gemini_thinking_model(model) else []

    def apply_options(self, body, model, options):
        cfg = body.setdefault("generationConfig", {})
        cap = _max_output(options)
        if cap:
            cfg["maxOutputTokens"] = cap
        effort = _effort(options)
        if effort and effort in self.efforts_for(model):
            cfg["thinkingConfig"] = {"thinkingBudget": _GEMINI_THINKING_BUDGET[effort]}
        if not cfg:
            body.pop("generationConfig", None)

    def parse_response(self, data):
        try:
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts if "text" in p)
        except (KeyError, IndexError, TypeError):
            return ""

    # --- tool calling (Gemini functionDeclarations / functionCall) ---
    def build_tools_param(self, tools):
        return [{"functionDeclarations": [
            {"name": t.name, "description": t.description, "parameters": t.input_schema}
            for t in tools]}]

    def parse_tool_calls(self, data):
        out = []
        try:
            for p in data["candidates"][0]["content"]["parts"]:
                fc = p.get("functionCall") if isinstance(p, dict) else None
                if fc:
                    # Gemini has no per-call id; use the function name as the id.
                    out.append(ToolCall(id=fc.get("name", ""), name=fc.get("name", ""),
                                        input=fc.get("args", {}) or {}))
        except (KeyError, IndexError, TypeError):
            pass
        return out

    def forbid_tools(self, body):
        if body.get("tools"):
            body["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}

    def capture_assistant_turn(self, data):
        try:
            return {"role": "model", "parts": data["candidates"][0]["content"]["parts"]}
        except (KeyError, IndexError, TypeError):
            return {"role": "model", "parts": [{"text": ""}]}

    def format_tool_results(self, results):
        # functionResponse must echo the function name.
        return [{"role": "user", "parts": [
            {"functionResponse": {"name": name, "response": {"result": out}}}
            for _cid, (name, out) in results.items()]}]

    def discover_models(self):
        key = creds.get_key(self.id)
        if not key:
            return []
        try:
            resp = requests.get(GEMINI_MODELS_URL, headers={"x-goog-api-key": key}, timeout=15)
            if resp.status_code != 200:
                return []
            out = []
            for m in resp.json().get("models", []):
                methods = m.get("supportedGenerationMethods", [])
                if "generateContent" not in methods:
                    continue
                name = str(m.get("name", "")).replace("models/", "")
                if not name:
                    continue
                out.append({"id": name,
                            "name": m.get("displayName", name),
                            "context_tokens": m.get("inputTokenLimit", 0)})
            return out
        except (requests.RequestException, ValueError):
            return []


# ---------------------------------------------------------------------------
# Self-hosted (Ollama / vLLM)
# ---------------------------------------------------------------------------
# Configured per machine with a base URL instead of an API account. Source sent
# to a self-hosted model stays on infrastructure the user controls — the reason
# these exist alongside the cloud providers.

_DISCOVERY_TIMEOUT = 3      # an unreachable server must not stall the settings UI
_DISCOVERY_TTL = 60.0       # seconds a discovered model list is reused
_DISCOVERY_FAIL_TTL = 15.0  # an unreachable server is retried at most this often


def normalize_base_url(url: str) -> str:
    """Strip whitespace, trailing slashes and a trailing /v1 so callers can
    append API paths uniformly (users paste both forms)."""
    u = (url or "").strip().rstrip("/")
    if u.endswith("/v1"):
        u = u[:-3]
    return u


def validate_base_url(url: str) -> Optional[str]:
    """Error message for an unusable base URL, or None when it is fine."""
    u = normalize_base_url(url)
    if not re.match(r"^https?://[^\s/]+", u):
        return "Base URL must start with http:// or https:// (e.g. http://localhost:11434)."
    return None


class SelfHostedProvider(AIProvider):
    """Shared plumbing: endpoint config from the credential store, optional
    API key, opt-in native tool calling, proxy bypass, live model discovery."""
    default_base_url = ""

    def __init__(self) -> None:
        # (fetched_at, models); fetched_at 0 = never fetched. Empty results are
        # cached too (shorter TTL) so a down server doesn't cost the full
        # discovery timeout on every provider-list request.
        self._model_cache: Tuple[float, List[Dict]] = (0.0, [])

    # --- config ---
    def endpoint(self) -> Dict:
        return creds.get_endpoint(self.id) or {}

    def base_url(self) -> str:
        return normalize_base_url(self.endpoint().get("base_url") or self.default_base_url)

    def is_configured(self) -> bool:
        return bool(self.endpoint().get("base_url"))

    @property
    def SUPPORTS_TOOLS(self) -> bool:  # type: ignore[override]
        # Off by default: Ollama models without tool support and vLLM servers
        # started without --enable-auto-tool-choice reject a tools param with
        # HTTP 400. The bracket-tag text fallback works with any model.
        return bool(self.endpoint().get("supports_tools"))

    def _headers(self) -> Dict:
        h = {"Content-Type": "application/json"}
        key = creds.get_key(self.id)
        if key:
            h["Authorization"] = f"Bearer {key}"
        return h

    def _proxies(self) -> Optional[Dict]:
        # Default: connect directly. A model server on the company LAN is
        # internal; the corporate proxy usually only routes to the internet.
        # Empty strings (not None) are kept by requests' env merge and select
        # "no proxy" for both schemes.
        if self.endpoint().get("use_proxy"):
            return None
        return {"http": "", "https": ""}

    # --- network ---
    def _unreachable(self, e):
        return f"Cannot reach {self.label} at {self.base_url()}: {e}"

    def _require_configured(self) -> None:
        if not self.is_configured():
            raise AIAuthError(f"{self.label} is not configured — set its base URL "
                              "in Preferences → AI Settings.")

    def _post_and_json(self, url, headers, body, stop_check=None):
        self._require_configured()
        resp = self._send(url, headers, body, stop_check, timeout=_SELF_HOSTED_TIMEOUT,
                          proxies=self._proxies())
        self._raise_for_status(resp)
        try:
            return resp.json()
        except ValueError:
            raise AIGenerationError(f"{self.label} returned a non-JSON response.")

    def _get_json(self, path: str, timeout: float = _DISCOVERY_TIMEOUT):
        resp = requests.get(self.base_url() + path, headers=self._headers(),
                            timeout=timeout, proxies=self._proxies())
        self._raise_for_status(resp)
        return resp.json()

    def list_models(self) -> List[Dict]:
        """Live, cached: a self-hosted server's models are whatever is
        installed, so a static catalogue would be wrong."""
        if not self.is_configured():
            return []
        at, cached = self._model_cache
        ttl = _DISCOVERY_TTL if cached else _DISCOVERY_FAIL_TTL
        if at and time.time() - at < ttl:
            return list(cached)
        found = self.discover_models()
        self._model_cache = (time.time(), found)
        return list(found)

    def refresh_models(self) -> List[Dict]:
        self._model_cache = (0.0, [])
        return self.list_models()


class OllamaProvider(SelfHostedProvider):
    """Ollama via its native /api/chat — NOT the OpenAI-compatible endpoint,
    which cannot set the context size: Ollama would silently truncate prompts
    to its small default window, breaking mind-map-grounded chat."""
    id = "ollama"
    label = "Ollama (self-hosted)"
    default_base_url = "http://localhost:11434"
    # Sent only when the server has no size for the model: Ollama's own default
    # can be as small as 4096, which cuts the mind map and the tools off.
    DEFAULT_NUM_CTX = 16384

    def chosen_num_ctx(self) -> Optional[int]:
        """The context size set in AI Settings, or None to use the server's.
        Before V3.5.0-beta.3 the settings always saved 16384, chosen or not, so
        that value alone doesn't count as a choice."""
        ep = self.endpoint()
        try:
            n = int(ep.get("num_ctx") or 0)
        except (TypeError, ValueError):
            return None
        if n <= 0 or (n == 16384 and not ep.get("num_ctx_chosen")):
            return None
        return max(2048, n)

    def resolve_num_ctx(self, model: str, ask: bool = False) -> Tuple[int, str]:
        """(context size, where it comes from) for a model:
        "settings" — set in AI Settings; "server" — the model's own num_ctx, or
        the server's default for models without one; "app" — the server's
        default is unknown or too small for the agent, so the app's.

        A server's default (OLLAMA_CONTEXT_LENGTH) can only be learnt by loading
        a model, so that is done with ``ask``, when a chat is about to load it
        anyway."""
        show = self._show(model)
        largest = show.get("context_length") or 1_048_576
        chosen = self.chosen_num_ctx()
        if chosen:
            return min(chosen, largest), "settings"
        if show.get("num_ctx"):
            return min(show["num_ctx"], largest), "server"
        default = self._server_default(model, ask)
        if default >= min(self.DEFAULT_NUM_CTX, largest):
            return min(default, largest), "server"
        return min(self.DEFAULT_NUM_CTX, largest), "app"

    def _server_default(self, model: str, ask: bool) -> int:
        """The context size the server gives a model when a request names none;
        0 when not known. What /api/ps shows for a model that is already loaded
        is no answer: it is mostly the size this app asked for last."""
        known = self.__dict__.setdefault("_default_cache", {})
        key = (self.base_url(), model)
        if key in known or not ask or not self.is_configured():
            return known.get(key, 0)
        size = 0
        try:
            resp = requests.post(self.base_url() + "/api/generate", headers=self._headers(),
                                 json={"model": model}, proxies=self._proxies(),
                                 timeout=(_CONNECT_TIMEOUT, _HTTP_TIMEOUT))
            if resp.status_code == 200:
                for m in (self._get_json("/api/ps") or {}).get("models") or []:
                    if model in (m.get("name"), m.get("model")):
                        size = _count(m.get("context_length"))
        except (requests.RequestException, ValueError, AIError):
            return 0                         # asked again next time
        known[key] = size
        return size

    def build_request(self, messages, model, system_prompt, tools_param=None):
        system, convo = _split_system(messages, system_prompt)
        msgs = ([{"role": "system", "content": system}] if system else []) + list(convo)
        body = {"model": model, "messages": msgs, "stream": False,
                "options": {"temperature": _DEFAULT_TEMPERATURE,
                            "num_ctx": self.resolve_num_ctx(model)[0],
                            # Without a cap a model stuck in a loop never ends.
                            "num_predict": _DEFAULT_MAX_TOKENS}}
        if tools_param:
            body["tools"] = tools_param
        return self.base_url() + "/api/chat", self._headers(), body

    def parse_response(self, data):
        try:
            return (data.get("message") or {}).get("content") or ""
        except AttributeError:
            return ""

    def _post_and_json(self, url, headers, body, stop_check=None):
        """Streamed, though the answer is returned whole: a slow model then has no
        time limit once it has started to write, and Stop ends the generation on
        the server too."""
        self._require_configured()
        resp = self._send(url, headers, {**body, "stream": True}, stop_check,
                          timeout=_SELF_HOSTED_TIMEOUT, proxies=self._proxies(), stream=True)
        try:
            self._raise_for_status(resp)
            return self._read_stream(resp, stop_check)
        finally:
            resp.close()

    def _read_stream(self, resp, stop_check) -> Dict:
        message: Dict = {"role": "assistant", "content": ""}
        parts, thinking, calls = [], [], []
        last: Dict = {}
        count = 0
        try:
            for line in resp.iter_lines():
                if stop_check and stop_check():
                    raise AIStopped("Stopped.")
                if not line:
                    continue
                last = json.loads(line)
                if not isinstance(last, dict):
                    raise ValueError("not an object")
                if last.get("error"):
                    raise AIGenerationError(f"{self.label}: {last['error']}")
                count += 1
                m = last.get("message") or {}
                parts.append(m.get("content") or "")
                thinking.append(m.get("thinking") or "")
                calls += m.get("tool_calls") or []
        except requests.RequestException as e:
            raise AIGenerationError(
                f"The connection to {self.label} was lost before the answer was complete.") from e
        except ValueError as e:
            raise AIGenerationError(f"{self.label} returned a non-JSON response.") from e
        if last.get("done") is False or (count > 1 and not last.get("done")):
            raise AIGenerationError(f"{self.label} stopped before the answer was complete.")
        message["content"] = "".join(parts)
        if any(thinking):
            message["thinking"] = "".join(thinking)
        if calls:
            message["tool_calls"] = calls
        return {**last, "message": message}

    def _raise_for_status(self, resp):
        try:
            super()._raise_for_status(resp)
        except AIGenerationError as e:
            if "memory" in str(e).lower():
                raise AIGenerationError(f"{e} — pick a smaller Context for this model.") from e
            raise

    def refresh_models(self):
        self.__dict__.pop("_show_cache", None)
        self.__dict__.pop("_default_cache", None)
        return super().refresh_models()

    # --- per-model capabilities (/api/show), for the chat settings ---
    _SHOW_TTL = 600.0
    _SHOW_RETRY = 5.0

    def _show(self, model: str) -> Dict:
        """/api/show of one model: {capabilities: [...], context_length: int (the
        largest window it takes), num_ctx: int (the size set for it on the server)}.
        Cached; {} when the server can't say (older Ollama, unreachable)."""
        if not self.is_configured():
            return {}
        cache = self.__dict__.setdefault("_show_cache", {})
        hit = cache.get(model)
        if hit and time.time() - hit[0] < self._SHOW_TTL:
            return hit[1]
        info: Dict = {}
        answered = False
        try:
            resp = requests.post(self.base_url() + "/api/show", headers=self._headers(),
                                 json={"model": model}, timeout=_DISCOVERY_TIMEOUT + 5,
                                 proxies=self._proxies())
            answered = resp.status_code in (200, 404)
            if resp.status_code == 200:
                data = resp.json() or {}
                info["capabilities"] = [c for c in data.get("capabilities") or []
                                        if isinstance(c, str)]
                for k, v in (data.get("model_info") or {}).items():
                    if k.endswith(".context_length") and isinstance(v, int):
                        info["context_length"] = v
                        break
                size = re.search(r"^\s*num_ctx\s+(\d+)", str(data.get("parameters") or ""), re.M)
                if size:
                    info["num_ctx"] = int(size[1])
        except (requests.RequestException, ValueError):
            answered = False
        if not answered:
            # Busy or unreachable just now: keep what was known, and ask again soon.
            info = hit[1] if hit else {}
            cache[model] = (time.time() - self._SHOW_TTL + self._SHOW_RETRY, info)
            return info
        cache[model] = (time.time(), info)
        return info

    def supports_tools_for(self, model: str) -> bool:
        if self.SUPPORTS_TOOLS:
            return True
        return "tools" in (self._show(model).get("capabilities") or [])

    def efforts_for(self, model: str) -> List[str]:
        if "thinking" in (self._show(model).get("capabilities") or []):
            return ["none", "low", "medium", "high"]
        return []

    def model_info(self, model: str) -> Dict:
        show = self._show(model)
        size, source = self.resolve_num_ctx(model)
        return {
            "id": model,
            "context_tokens": size,
            "context_source": source,
            "max_context_tokens": show.get("context_length"),
            "max_output_tokens": None,
            "efforts": self.efforts_for(model),
            "tools": self.supports_tools_for(model),
            "configurable_context": True,
        }

    def apply_options(self, body, model, options):
        opts = body.setdefault("options", {})
        try:
            n = int((options or {}).get("num_ctx") or 0)
        except (TypeError, ValueError):
            n = 0
        if n:
            limit = self._show(model).get("context_length") or 1_048_576
            opts["num_ctx"] = max(2048, min(n, limit))
        cap = _max_output(options)
        if cap:
            opts["num_predict"] = cap
        effort = _effort(options)
        if effort and effort in self.efforts_for(model):
            # gpt-oss takes a level; other thinking models take on/off.
            if "gpt-oss" in model.lower():
                body["think"] = "low" if effort == "none" else effort
            else:
                body["think"] = effort != "none"

    # Ollama takes OpenAI-style tool definitions; calls come back with
    # arguments as an object (not a JSON string) and usually without ids.
    def build_tools_param(self, tools):
        return [{"type": "function",
                 "function": {"name": t.name, "description": t.description,
                              "parameters": t.input_schema}} for t in tools]

    def parse_tool_calls(self, data):
        out = []
        calls = ((data or {}).get("message") or {}).get("tool_calls") or []
        for i, tc in enumerate(calls):
            fn = (tc or {}).get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args or "{}")
                except ValueError:
                    args = {}
            if fn.get("name"):
                out.append(ToolCall(id=tc.get("id") or f"call_{i}",
                                    name=fn["name"], input=args))
        return out

    def capture_assistant_turn(self, data):
        msg = dict((data or {}).get("message") or {})
        msg.setdefault("role", "assistant")
        msg.setdefault("content", "")
        return msg

    def format_tool_results(self, results):
        return [{"role": "tool", "content": out, "tool_name": name}
                for _cid, (name, out) in results.items()]

    def discover_models(self):
        try:
            data = self._get_json("/api/tags")
        except (requests.RequestException, ValueError, AIError):
            return []
        out = []
        for m in (data or {}).get("models", []) or []:
            name = (m or {}).get("name") or (m or {}).get("model")
            if not name or "embed" in name.lower():
                continue
            # The size is asked per model, when one is picked (model_info).
            out.append({"id": name, "name": name, "context_tokens": self.chosen_num_ctx() or 0})
        return out


class VLLMProvider(SelfHostedProvider):
    """vLLM's OpenAI-compatible server (/v1/chat/completions)."""
    id = "vllm"
    label = "vLLM (self-hosted)"
    default_base_url = "http://localhost:8000"

    def build_request(self, messages, model, system_prompt, tools_param=None):
        system, convo = _split_system(messages, system_prompt)
        msgs = ([{"role": "system", "content": system}] if system else []) + list(convo)
        # No max_tokens: vLLM rejects requests whose prompt + max_tokens exceed
        # the model's max_model_len, and its default already uses what's left.
        body = {"model": model, "messages": msgs,
                "temperature": _DEFAULT_TEMPERATURE}
        if tools_param:
            body["tools"] = tools_param
        return self.base_url() + "/v1/chat/completions", self._headers(), body

    def parse_response(self, data):
        """A server started without --reasoning-parser sends the model's thinking
        in the answer. It isn't part of it, and a lookup the model only thought
        about must not run. The opening tag can be missing: it is often part of
        the prompt."""
        text = OpenAIProvider.parse_response(self, data)
        head, closed, answer = text.partition("</think>")
        if closed and (head.lstrip().startswith("<think>") or "<think>" not in head):
            return answer.lstrip()
        return text

    # --- what an imported file says about the models (Logic_AI_CLI_File) ---
    def _limits(self, model: str) -> Dict:
        known = self.endpoint().get("models")
        entry = known.get(model) if isinstance(known, dict) else None
        return entry if isinstance(entry, dict) else {}

    def supports_tools_for(self, model: str) -> bool:
        return self.SUPPORTS_TOOLS and self._limits(model).get("tools") is not False

    def efforts_for(self, model: str) -> List[str]:
        return list(self._limits(model).get("efforts") or [])

    def apply_options(self, body, model, options):
        effort = _effort(options)
        if effort and effort in self.efforts_for(model):
            body["reasoning_effort"] = effort
        cap = _max_output(options)
        if cap:
            body["max_tokens"] = min(cap, self._limits(model).get("max_output_tokens") or cap)

    # Same wire format as OpenAI for tool calls.
    build_tools_param = OpenAIProvider.build_tools_param
    parse_tool_calls = OpenAIProvider.parse_tool_calls
    capture_assistant_turn = OpenAIProvider.capture_assistant_turn
    format_tool_results = OpenAIProvider.format_tool_results
    forbid_tools = OpenAIProvider.forbid_tools

    def discover_models(self):
        try:
            data = self._get_json("/v1/models")
        except (requests.RequestException, ValueError, AIError):
            return []
        out = []
        for m in (data or {}).get("data", []) or []:
            mid = (m or {}).get("id")
            if mid:
                known = self._limits(mid)
                entry = {"id": mid, "name": known.get("name") or mid,
                         # What the server runs with counts, not what a file says.
                         "context_tokens": int(m.get("max_model_len") or 0)
                         or known.get("context_tokens") or 0}
                if known.get("max_output_tokens"):
                    entry["max_output_tokens"] = known["max_output_tokens"]
                out.append(entry)
        return out


# ---------------------------------------------------------------------------
# Registry / dispatch
# ---------------------------------------------------------------------------

_REGISTRY: Dict[str, AIProvider] = {
    p.id: p for p in (
        CopilotProvider(),
        AnthropicProvider(),
        OpenAIProvider(),
        GeminiProvider(),
        OllamaProvider(),
        VLLMProvider(),
    )
}


def list_providers() -> List[AIProvider]:
    return list(_REGISTRY.values())


def get_provider(provider_id: str) -> AIProvider:
    p = _REGISTRY.get(provider_id)
    if p is None:
        raise AIError(f"Unknown AI provider: {provider_id!r}")
    return p


def context_window(provider_id: str, model: str, num_ctx: Optional[int] = None,
                   starting: bool = False) -> int:
    """The context window (tokens) a request to this model runs with. ``num_ctx``:
    the size picked for an Ollama model. ``starting``: a request is about to
    follow, so an Ollama server may be made to load the model to learn its size."""
    try:
        provider = get_provider(provider_id)
        ollama = isinstance(provider, OllamaProvider)
        if starting and ollama and not num_ctx:
            provider.resolve_num_ctx(model, ask=True)
        info = provider.model_info(model)
    except Exception:  # noqa: BLE001 — an unknown model still gets a size
        return context_window_for(model)
    if ollama and num_ctx:
        # The size picked for one model can be more than another takes.
        return max(2048, min(int(num_ctx), int(info.get("max_context_tokens") or num_ctx)))
    return int(info.get("context_tokens") or 0) or context_window_for(model)


def generate(provider_id: str, model: str, messages: List[Message],
             system_prompt: Optional[str] = None,
             stream_cb: StreamCb = None, stop_check: StopCheck = None) -> str:
    """Top-level convenience dispatch."""
    return get_provider(provider_id).generate(
        messages, model, system_prompt, stream_cb=stream_cb, stop_check=stop_check
    )


# ===========================================================================
# Agentic tool-calling loop (Phase 9)
# ===========================================================================

# Bracket-tag grammar for the text-fallback path (locked decision #2 — Copilot).
# The model emits e.g. [READ: path/to/file.c] when it wants to inspect code.
# A tag without an argument counts only alone on its line: `s_tab[list]` and
# `buf[diff]` are C.
_FALLBACK_NAMES = (r"FIND|FUNCTION|REFERENCES|CALLGRAPH|PORTS|READ|LIST|SEARCH|MINDMAP|"
                   r"REQUIREMENTS|DIFF")
_FALLBACK_TAG_RE = re.compile(
    rf"\[({_FALLBACK_NAMES}):[ \t]*([^\]\n]*)\]|^[ \t]*\[({_FALLBACK_NAMES})\][ \t]*$",
    re.IGNORECASE | re.MULTILINE)
_FALLBACK_TAG_TOOL = {
    "READ": "read_file", "LIST": "list_files", "SEARCH": "search_code",
    "MINDMAP": "get_mind_map", "REQUIREMENTS": "get_requirements", "DIFF": "get_diff",
    "FUNCTION": "get_function", "CALLGRAPH": "get_call_graph", "FIND": "find_symbols",
    "REFERENCES": "find_references", "PORTS": "get_ports",
}
_FALLBACK_ARG_KEY = {
    "read_file": "path", "list_files": "pattern", "search_code": "query",
    "get_diff": "file_path", "get_function": "names", "get_call_graph": "name",
    "find_symbols": "query", "find_references": "name", "get_ports": "filter",
}


def _fallback_tool_catalogue(tools: "List[Tool]") -> str:
    lines = ["You can inspect the codebase by emitting ONE bracket tag on its own "
             "line when you need information; I will reply with the result and you "
             "continue. Available tags:"]
    tag_for = {v: k for k, v in _FALLBACK_TAG_TOOL.items()}
    for t in tools:
        tag = tag_for.get(t.name, t.name.upper())
        arg = _FALLBACK_ARG_KEY.get(t.name)
        sample = f"[{tag}: <{arg}>]" if arg else f"[{tag}]"
        lines.append(f"  {sample} — {t.description}")
    lines.append("[READ: path/file.c:120-180] reads only those lines.")
    lines.append("Emit a tag only when you need it; otherwise give your final answer.")
    return "\n".join(lines)


def _parse_fallback_calls(text: str) -> "List[ToolCall]":
    calls = []
    for i, m in enumerate(_FALLBACK_TAG_RE.finditer(text or "")):
        tag = (m.group(1) or m.group(3)).upper()
        arg = (m.group(2) or "").strip()
        name = _FALLBACK_TAG_TOOL[tag]
        key = _FALLBACK_ARG_KEY.get(name)
        calls.append(ToolCall(id=f"fb{i}", name=name, input=({key: arg} if key and arg else {})))
    return calls


_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def _text_json_calls(text: str, tool_names) -> "List[ToolCall]":
    """Tool calls a model wrote as JSON text ({"name": ..., "arguments": {...}},
    bare or in a ```json block) — only for names that are real tools."""
    if not text or "{" not in text:
        return []
    blobs = _JSON_BLOCK_RE.findall(text) or [text.strip()]
    calls = []
    for i, blob in enumerate(blobs):
        try:
            obj = json.loads(blob)
        except (ValueError, TypeError):
            continue
        for j, item in enumerate(obj if isinstance(obj, list) else [obj]):
            if not isinstance(item, dict):
                continue
            name = item.get("name") or (item.get("function") or {}).get("name")
            args = item.get("arguments", item.get("parameters", {}))
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            if name in tool_names:
                calls.append(ToolCall(id=f"tj{i}_{j}", name=name,
                                      input=args if isinstance(args, dict) else {}))
    return calls


# What the model is told when it has to answer without more lookups.
_ANSWER_NOW = ("You can't make any more lookups for this question. Answer it now from what "
               "you have found so far, and say plainly what you couldn't check.")
_EMPTY_REPLY = "Your last reply was empty. Write your answer now, or call a tool."
_NOT_RUN = "(Not run: the limit of lookups for one question was reached.)"
# Must never invite a repeat: Target Tests' tools can flash and write to an ECU.
_REMOVED = ("(This result was removed to free context; the call was made and finished. Look code "
            "up again if you need it, but don't repeat a call that saves, writes, runs or "
            "flashes something.)")
# Shorter results stay: removing them frees nothing, and they are confirmations.
_KEEP_RESULT = 400
_CUT = "\n(The rest was removed to free context.)"
_FALLBACK_RESULTS = "TOOL RESULTS:\n"


def _result_slots(messages: List[Message]) -> List[Tuple[Callable[[], str], Callable[[str], None]]]:
    """(get, set) of every tool result in the messages a tool loop added,
    oldest first, in any provider's shape."""
    slots = []

    def slot(holder, key):
        if isinstance(holder.get(key), str):
            slots.append((lambda: holder[key], lambda v: holder.__setitem__(key, v)))

    for m in messages:
        content = m.get("content")
        if m.get("role") == "tool":
            slot(m, "content")
        elif isinstance(content, list):                     # Anthropic
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    slot(block, "content")
        elif isinstance(content, str) and content.startswith(_FALLBACK_RESULTS):
            slot(m, "content")
        for part in m.get("parts") or ():                   # Gemini
            response = (part.get("functionResponse") or {}).get("response") \
                if isinstance(part, dict) else None
            if isinstance(response, dict):
                slot(response, "result")
    return slots


def _free_context(added: List[Message], tokens: float, scale: float) -> bool:
    """Free about ``tokens`` in the messages a tool loop added: the oldest tool
    results are removed first; the ones the model hasn't seen yet (after its
    last message) are only shortened. True if anything changed."""
    last_turn = max((i for i, m in enumerate(added) if m.get("role") in ("assistant", "model")),
                    default=0)
    changed = False
    drop = tokens / scale * _CHARS_PER_TOKEN            # characters still to free

    def replace(text: str, short: str, put) -> None:
        nonlocal drop, changed
        if len(short) < len(text):
            put(short)
            drop -= len(text) - len(short)
            changed = True

    for get, put in _result_slots(added[:last_turn]):
        if drop <= 0:
            return changed
        text = get()
        if len(text) <= _KEEP_RESULT:
            continue
        prefix = _FALLBACK_RESULTS if text.startswith(_FALLBACK_RESULTS) else ""
        replace(text, prefix + _REMOVED, put)
    fresh = _result_slots(added[last_turn:])
    size = sum(len(get()) for get, _put in fresh)
    if drop > 0 and size:
        share = min(1.0, drop / size)
        for get, put in fresh:
            text = get()
            keep = max(800, int(len(text) * (1 - share)) - len(_CUT))
            replace(text, text[:keep] + _CUT, put)
    return changed


@logged_agent
def generate_with_tools(provider_id: str, model: str, messages: List[Message],
                        tools: "List[Tool]", tool_executor,
                        system_prompt: Optional[str] = None,
                        max_turns: int = 30, max_tool_calls: int = 80,
                        max_tool_output_chars: int = 2_000_000,
                        on_tool_call=None, on_text=None,
                        stop_check: StopCheck = None,
                        options: Optional[Dict] = None,
                        on_usage=None, on_tool_result=None,
                        context_window: Optional[int] = None,
                        on_context_freed: Optional[Callable[[], None]] = None) -> str:
    """Run an agentic loop: the model may request read-only tools; we execute
    them locally and feed results back until it returns a final answer.

    Native tool-calling where the model has it; a bracket-tag text fallback for
    the rest. `tool_executor(name, input) -> str` runs a tool (and should itself
    cap its output).

    The work done is never thrown away: at a limit (``max_turns`` requests,
    ``max_tool_calls``, ``max_tool_output_chars``) the model is asked once more,
    without tools, to answer from what it has found. When the conversation nears
    ``context_window`` tokens (what the model really runs with), or the service says it is too long, the oldest
    tool results are removed (``on_context_freed`` is then called).
    """
    provider = get_provider(provider_id)
    convo: List[Message] = list(messages)
    given = len(convo)
    total_calls = 0
    total_chars = 0
    answer_now = False
    nudged = False

    def _run_calls(calls: "List[ToolCall]") -> Dict[str, tuple]:
        nonlocal total_calls, total_chars, answer_now
        results: Dict[str, tuple] = {}
        for n, call in enumerate(calls):
            if stop_check and stop_check():
                raise AIStopped("Stopped during tool execution.")
            # Gemini has no call ids, so two calls of one tool share theirs.
            key = call.id if call.id not in results else f"{call.id}#{n}"
            if answer_now or total_calls >= max_tool_calls:
                answer_now = True
                results[key] = (call.name, _NOT_RUN)
                continue
            total_calls += 1
            if on_tool_call:
                on_tool_call(call.name, call.input)
            try:
                out = tool_executor(call.name, call.input)
            except Exception as e:  # tool errors are returned to the model, not fatal
                out = f"ERROR: {e}"
            out = "" if out is None else str(out)
            total_chars += len(out)
            if total_chars > max_tool_output_chars:
                answer_now = True
                out = out[:max(0, len(out) - (total_chars - max_tool_output_chars))] + _CUT
            results[key] = (call.name, out)
            if on_tool_result:
                on_tool_result(call.name, call.input, out)
        return results

    native = provider.supports_tools_for(model) if tools else False
    tools_param = provider.build_tools_param(tools) if native else None
    effective_system = system_prompt
    if not native and tools:
        cat = _fallback_tool_catalogue(tools)
        effective_system = (system_prompt + "\n\n" + cat) if system_prompt else cat
    # Room for the answer, which shares the window with the prompt.
    limit = context_window - min(8192, context_window // 4) if context_window else None

    def _build(final: bool):
        url, headers, body = provider.build_request(convo, model, effective_system, tools_param)
        provider.apply_options(body, model, options)
        if final and tools:
            provider.forbid_tools(body)
        return url, headers, body

    def _free(tokens: float) -> bool:
        if not _free_context(convo[given:], tokens, token_scale(provider_id, model)):
            return False
        if on_context_freed:
            on_context_freed()
        return True

    def _request(final: bool) -> Dict:
        url, headers, body = _build(final)
        if limit:
            needed = _estimate_body(body) * token_scale(provider_id, model)
            # Down to two thirds, so this doesn't happen (and undo the provider's
            # prompt cache) at every step from here on.
            if needed > limit and _free(needed - limit * 2 / 3):
                url, headers, body = _build(final)
        while True:
            try:
                data = provider._post_and_json(url, headers, body, stop_check=stop_check)
                break
            except AIContextTooLong:
                # Ends by itself: at some point nothing is left to free.
                if not _free(_estimate_body(body) / 2):
                    raise
                url, headers, body = _build(final)
        usage = parse_usage(data)
        _learn_token_scale(provider_id, model, _estimate_body(body), usage.get("input_tokens", 0))
        if on_usage:
            on_usage(usage)
        return data

    turn = 0
    while True:
        turn += 1
        if stop_check and stop_check():
            raise AIStopped("Stopped before turn.")
        final = (answer_now or turn >= max_turns) and turn > 1
        if final:
            convo.append({"role": "user", "content": _ANSWER_NOW})
        data = _request(final)
        text = provider.parse_response(data)

        calls: "List[ToolCall]" = []
        as_text = not native
        if tools and not final:
            if native:
                calls = provider.parse_tool_calls(data)
                if not calls:
                    # Some small models (qwen2.5-coder on Ollama) write the call as
                    # JSON text instead of a tool call: run it if it names a tool.
                    calls = _text_json_calls(text, {t.name for t in tools})
                    as_text = bool(calls)
            else:
                calls = _parse_fallback_calls(text)
        if final and tools and not native:
            # Asked for an answer, it may still write tags that nothing will run.
            text = _FALLBACK_TAG_RE.sub("", text or "").strip()
        if not calls:
            if not (text or "").strip() and not final and turn < max_turns and tools:
                # A thinking model can use its whole output on thinking. Ask again,
                # then for the answer alone.
                if nudged:
                    answer_now = True
                else:
                    nudged = True
                    convo.append({"role": "user", "content": _EMPTY_REPLY})
                continue
            if final and not (text or "").strip():
                raise AIGenerationError(
                    f"{provider.label} made {total_calls} lookups but wrote no answer. "
                    "Ask a narrower question, or try another model.")
            if on_text and text:
                on_text(text)
            return text
        if as_text:
            # Record the message that asked, then feed the results back as text.
            convo.append({"role": "assistant", "content": text})
            blob = "\n\n".join(f"[{name} result]\n{out}"
                                for _cid, (name, out) in _run_calls(calls).items())
            convo.append({"role": "user", "content": _FALLBACK_RESULTS + blob})
        else:
            convo.append(provider.capture_assistant_turn(data))
            convo.extend(provider.format_tool_results(_run_calls(calls)))
