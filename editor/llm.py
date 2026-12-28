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


_spent: dict[str, float] = {}     # model -> when it may be asked again; free quotas run out for the day


def gemini_vision(system: str, content: list[tuple[str, bytes | None]], schema: dict, name: str,
                  models: list[str] | None = None, timeout: float | None = None) -> tuple[dict, str]:
    """One request with images or sound to Gemini's API, trying the [review] gemini_models in order.
    `content` is (text, JPEG or WAV bytes or None) in reading order."""
    import base64

    from editor import agy  # late import: agy builds on this module
    key = secret("GEMINI_API_KEY")
    if not key:
        raise LLMUnavailable("GEMINI_API_KEY is not set")
    c = settings().get("review") or {}
    parts: list[dict] = []
    for text, jpeg in content:
        parts.append({"type": "text", "text": text})
        if jpeg and jpeg[:4] == b"RIFF":
            parts.append({"type": "input_audio", "input_audio": {"data": base64.b64encode(jpeg).decode(), "format": "wav"}})
        elif jpeg:
            parts.append({"type": "image_url", "image_url": {
                "url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}})
    errors = []
    models = models or c.get("gemini_models", ["gemini-3-flash-preview", "gemini-flash-latest", "gemini-3.1-flash-lite"])
    for model in [m for m in models if _spent.get(m, 0) < time.time()] or models:
        if errors and len(errors) > 1 and "timed out" in errors[-1].lower() and "timed out" in errors[-2].lower():
            break  # network trouble, not model trouble: stop burning time
        for attempt in range(2):
            try:
                r = httpx.post(
                    "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    timeout=timeout or float(c.get("gemini_timeout", 90)),
                    json={"model": model, "temperature": 0.2,
                          **({"reasoning_effort": c.get("gemini_reasoning", "low")}
                             if c.get("gemini_reasoning", "low") else {}),
                          "messages": [{"role": "system", "content": system},
                                       {"role": "user", "content": parts}],
                          "response_format": {"type": "json_schema", "json_schema": {
                              "name": name, "schema": schema, "strict": False}}})
            except httpx.HTTPError as e:
                log.warning("Gemini %s failed: %r", model, e)
                errors.append(f"{model}: {e!r}")
                break
            if r.status_code == 429 and "current quota" in r.text:
                _spent[model] = time.time() + 600
                log.warning("Gemini %s: quota used up, trying the next model", model)
                errors.append(f"{model}: quota used up")
                break
            if r.status_code in (429, 500, 503) and attempt == 0:
                time.sleep(4)
                continue
            if r.status_code != 200:
                log.warning("Gemini %s: HTTP %s %s", model, r.status_code, r.text[:150])
                errors.append(f"{model}: HTTP {r.status_code} {r.text[:150]}")
                break
            try:
                return agy.extract_json(r.json()["choices"][0]["message"]["content"], schema), f"gemini:{model}"
            except (KeyError, ValueError) as e:
                errors.append(f"{model}: {e}")
                break
    raise LLMUnavailable("Gemini vision failed: " + "; ".join(errors))
