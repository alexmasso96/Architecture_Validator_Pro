"""Model servers from the file GitHub Copilot CLI uses for its own providers.

A company that runs its own models often hands out that file. It names servers
("providers") and what each of their models can do ("models"). The app takes the
address and the limits from it, never a key: a file that has one is reported, so
the user can enter the key where it is stored encrypted.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

from Application_Logic import Logic_AI_Providers as providers

MAX_FILE_BYTES = 1_000_000
_KEY_FIELDS = ("apiKey", "api_key", "bearerToken", "headers")


class CLIFileError(ValueError):
    """The file can't be used; the message is for the user."""


def _dict(v: Any) -> Dict:
    return v if isinstance(v, dict) else {}


def _dicts(v: Any) -> List[Dict]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def clean_limits(m: Dict) -> Dict:
    """What the app keeps of one model, with anything unusable left out."""
    out: Dict = {}
    if isinstance(m.get("name"), str) and m["name"].strip():
        out["name"] = m["name"].strip()[:200]
    for key in ("context_tokens", "max_output_tokens"):
        n = providers._count(m.get(key))
        if n:
            out[key] = n
    if isinstance(m.get("efforts"), list):
        out["efforts"] = [e for e in providers.EFFORT_LEVELS if e in m["efforts"]]
    if isinstance(m.get("tools"), bool):
        out["tools"] = m["tools"]
    return out


def read_servers(text: str) -> List[Dict]:
    """The servers in the file: {name, base_url, models: {model id: limits},
    supports_tools, has_key, problem}. ``problem`` says why the app can't use
    one, else it is None. Raises CLIFileError when there is no server in it."""
    try:
        data = json.loads(text.lstrip("\ufeff"))
    except (ValueError, RecursionError) as e:
        raise CLIFileError("This isn't a valid JSON file.") from e
    entries = _dicts(_dict(data).get("providers"))
    if not entries:
        raise CLIFileError('This file has no "providers" list, so it isn\'t a Copilot CLI '
                           "file with your own model servers.")
    out = []
    for i, p in enumerate(entries):
        name = str(p.get("name") or f"Server {i + 1}")
        url = p.get("baseUrl") if isinstance(p.get("baseUrl"), str) else ""
        models = {}
        for m in _dicts(_dict(data).get("models")):
            # The server knows a model by its wireModel; "id" is the CLI's own name.
            wire = m.get("wireModel") or m.get("id")
            if m.get("provider") != p.get("name") or not isinstance(wire, str):
                continue
            supports = _dict(_dict(m.get("capabilities")).get("supports"))
            models[wire] = clean_limits({
                "name": m.get("name"),
                "context_tokens": m.get("maxContextWindowTokens"),
                "max_output_tokens": m.get("maxOutputTokens"),
                "efforts": supports.get("reasoning_effort"),
                "tools": supports.get("toolCalls"),
            })
        problem = providers.validate_base_url(url)
        if str(p.get("type") or "openai").lower() != "openai":
            problem = f"The app can't use servers of the type {p.get('type')!r}."
        out.append({
            "name": name,
            "base_url": providers.normalize_base_url(url),
            "models": models,
            "supports_tools": any(m.get("tools") for m in models.values()),
            "has_key": any(p.get(k) for k in _KEY_FIELDS),
            "problem": problem,
        })
    return out
