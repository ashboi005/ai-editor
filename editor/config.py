"""Settings (config/settings.toml) and secrets (.env in the project root)."""

from __future__ import annotations

import os
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from editor import ROOT


class Section(dict):
    """dict with attribute access, recursively."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as e:
            raise AttributeError(name) from e


def _wrap(value: Any) -> Any:
    if isinstance(value, dict):
        return Section({k: _wrap(v) for k, v in value.items()})
    return value


@lru_cache(maxsize=1)
def settings() -> Section:
    # Keys live in .env at the project root; config/.env is still read for older setups.
    # Real environment variables always win (override=False).
    load_dotenv(ROOT / ".env")
    load_dotenv(ROOT / "config" / ".env")
    with open(ROOT / "config" / "settings.toml", "rb") as f:
        return _wrap(tomllib.load(f))


def secret(name: str) -> str | None:
    settings()  # ensures .env is loaded
    value = os.environ.get(name, "").strip()
    return value or None


def path(rel: str) -> Path:
    p = Path(rel)
    return p if p.is_absolute() else ROOT / p


def read_list(rel: str) -> list[str]:
    """Read a one-item-per-line file, skipping blanks and # comments."""
    p = path(rel)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out
