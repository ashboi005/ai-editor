"""Antigravity CLI in headless mode (`agy -p`): one prompt in, schema-checked JSON out.

Runs on the user's own Antigravity sign-in. Used for the two jobs that need the best judgement:
planning the visuals and reviewing the edit. Callers fall back to API models when it fails.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from editor import llm
from editor.config import settings


def cfg():
    return settings().get("review") or {}


def exe() -> str | None:
    """On PATH, or the installer's default per-user folder (a server started before the
    install doesn't see the new PATH yet)."""
    name = cfg().get("agy_command", "agy")
    found = shutil.which(name)
    if found:
        return found
    default = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"
    return str(default) if default.exists() else None


class Slots:
    """At most `size` sessions at once, over all videos. Urgent ones get the next free place."""

    def __init__(self, size: int):
        self.free, self.urgent, self.turn = size, 0, threading.Condition()

    @contextmanager
    def take(self, urgent: bool = False):
        with self.turn:
            self.urgent += urgent
            try:
                self.turn.wait_for(lambda: self.free and (urgent or not self.urgent))
                self.free -= 1
            finally:
                self.urgent -= urgent
                self.turn.notify_all()
        try:
            yield
        finally:
            with self.turn:
                self.free += 1
                self.turn.notify_all()


@lru_cache(maxsize=1)
def _slots() -> Slots:
    return Slots(max(1, int(cfg().get("agy_sessions", 5))))


def extract_json(text: str, schema: dict) -> dict:
    """The first JSON object in `text` that has the schema's required keys. Copes with prose or
    a second object around it, code fences, and CLI wrappers holding the answer in a field."""
    required = set(schema.get("required", []))
    dec = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            data, end = dec.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        if isinstance(data, dict):
            if required <= set(data):
                return data
            for key in ("response", "result", "text", "output", "content"):
                v = data.get(key)
                if isinstance(v, dict) and required <= set(v):
                    return v
                if isinstance(v, str):
                    try:
                        return extract_json(v, schema)
                    except ValueError:
                        pass
        i = text.find("{", end)
    raise ValueError("no usable JSON object in the output")


def ask(prompt: str, instructions: str, context: str, schema: dict, workdir: Path, *,
        model: str, timeout: int, urgent: bool = False) -> tuple[dict, str]:
    """urgent: someone is waiting for the answer, so it goes before videos being processed.
    instructions.md, context.md and schema.json are written to workdir, where the CLI runs."""
    path = exe()
    if not path:
        raise llm.LLMUnavailable("Antigravity CLI (agy) is not installed")
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "context.md").write_text(context, encoding="utf-8")
    (workdir / "instructions.md").write_text(instructions, encoding="utf-8")
    schema_file = workdir / "schema.json"
    schema_file.write_text(json.dumps(schema), encoding="utf-8")
    args = [path, "-p", prompt + "\nDo not edit, create or delete any files and do not run commands.",
            "--output-format", "json", "--json-schema", str(schema_file),
            "--print-timeout", f"{timeout}s", "--disable-slash-commands"]
    if model:
        args += ["--model", model]
    try:
        with _slots().take(urgent):
            r = subprocess.run(args, cwd=workdir, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout + 30, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise llm.LLMUnavailable("Antigravity CLI timed out")
    if r.returncode != 0:
        raise llm.LLMUnavailable(f"Antigravity CLI exit {r.returncode}: {(r.stderr or r.stdout)[-300:]}")
    try:
        wrapper = json.loads(r.stdout)
    except ValueError:
        wrapper = None
    if isinstance(wrapper, dict) and wrapper.get("status") not in (None, "SUCCESS"):
        raise llm.LLMUnavailable(f"Antigravity CLI status {wrapper.get('status')}")
    try:
        return extract_json(r.stdout, schema), f"antigravity:{model or 'default'}"
    except ValueError as e:
        raise llm.LLMUnavailable(f"Antigravity CLI gave no usable JSON: {e}")
