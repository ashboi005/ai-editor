"""One function for every LLM call: JSON in, schema-checked JSON out, with provider failover.

All providers (Groq, Gemini, Ollama) are called through their OpenAI-compatible
chat-completions endpoints, so adding a provider is a settings change, not code.
"""

from __future__ import annotations

import json
import logging
import re
import time

import httpx

from editor.config import secret, settings

log = logging.getLogger(__name__)


class LLMUnavailable(RuntimeError):
    pass


def available() -> list[str]:
    """Providers in the configured order that have a key (or need none)."""
    cfg = settings().llm
    out = []
    for name in cfg.order:
        p = cfg.get(name)
        if p and (not p.key_env or secret(p.key_env)):
            out.append(name)
    return out


def complete_json(system: str, user: str, schema: dict, name: str) -> tuple[dict, str]:
    """Return (parsed_json, provider_name). Raises LLMUnavailable if every provider fails."""
    cfg = settings().llm
    errors = []
    for prov in available():
        p = cfg[prov]
        body = {
            "model": p.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0.1,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": name, "schema": schema, "strict": bool(p.strict_schema)},
            },
            **dict(p.get("extra", {})),
        }
        headers = {"Content-Type": "application/json"}
        if p.key_env:
            headers["Authorization"] = f"Bearer {secret(p.key_env)}"
        try:
            r = httpx.post(f"{p.base_url}/chat/completions", json=body, headers=headers,
                           timeout=cfg.timeout)
            wait = _retry_after(r)
            if wait:
                log.info("%s per-minute limit reached, retrying in %.0fs", prov, wait)
                time.sleep(wait)
                r = httpx.post(f"{p.base_url}/chat/completions", json=body, headers=headers,
                               timeout=cfg.timeout)
            if r.status_code != 200:
                raise LLMUnavailable(f"HTTP {r.status_code}: {r.text[:300]}")
            content = r.json()["choices"][0]["message"]["content"]
            data = json.loads(content)
            _check_required(data, schema)
            return data, prov
        except (httpx.HTTPError, LLMUnavailable, KeyError, ValueError) as e:
            log.warning("LLM provider %s failed: %s", prov, e)
            errors.append(f"{prov}: {e}")
    raise LLMUnavailable("No LLM provider succeeded" + (":\n  " + "\n  ".join(errors) if errors
                                                         else " (no API keys configured)"))


def _retry_after(r: httpx.Response) -> float:
    """Seconds to wait if this is a short per-minute limit (0 = don't retry, use the next provider)."""
    if r.status_code != 429:
        return 0.0
    m = re.search(r"try again in (?:(\d+)m)?([\d.]+)s", r.text)
    s = (int(m.group(1) or 0) * 60 + float(m.group(2)) + 1.0) if m else 0.0
    return s if s <= 30 else 0.0


def _check_required(data: dict, schema: dict) -> None:
    if not isinstance(data, dict):
        raise ValueError("LLM returned non-object JSON")
    missing = [k for k in schema.get("required", []) if k not in data]
    if missing:
        raise ValueError(f"LLM JSON missing keys: {missing}")
