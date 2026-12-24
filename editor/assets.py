"""Find, download and validate overlay images.

Sources, tried in order per kind:
  logo  -> LobeHub icons (AI brands, MIT) / Simple Icons (CC0 brand SVGs), no key -> Exa
           "OpenAI, Claude, Gemini" (comma-separated) makes one card with all the logos
  photo -> Exa (news/product pages, image links) -> Pexels (stock)
  image -> the user's own screenshot (no network)

Every candidate is downloaded with limits, opened with Pillow, size-checked and de-duplicated
by perceptual hash, so the UI only ever offers images that will actually render.
"""

from __future__ import annotations

import io
import logging
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import httpx
from PIL import Image

from editor import cards
from editor.config import secret, settings
from editor.job import Job
from editor.models import Asset, Clip, Overlay

log = logging.getLogger(__name__)

UA = "ai-editor/0.1 (personal short-video tool)"
MAX_BYTES = 12 * 1024 * 1024
MAX_LOGOS = 4
LOBE = "https://cdn.jsdelivr.net/npm/@lobehub/icons-static-svg@1.107.0/icons"
# Spoken / written name -> LobeHub icon. Simple Icons has no OpenAI or Groq, and its "gemini"
# is a different company.
AI_BRANDS = {
    "openai": "openai", "chatgpt": "openai", "gpt": "openai", "claude": "claude", "claude code": "claude",
    "anthropic": "anthropic", "gemini": "gemini", "google gemini": "gemini", "groq": "groq", "grok": "grok",
    "xai": "xai", "perplexity": "perplexity", "deepseek": "deepseek", "mistral": "mistral", "qwen": "qwen",
    "copilot": "copilot", "github copilot": "githubcopilot", "midjourney": "midjourney", "meta ai": "metaai",
    "ollama": "ollama", "cursor": "cursor", "exa": "exa", "exa ai": "exa", "elevenlabs": "elevenlabs", "hugging face": "huggingface",
    "antigravity": "antigravity", "google antigravity": "antigravity",
}
# What "AI" in general looks like when no brand is named.
GENERIC_AI = "OpenAI, Claude, Gemini"


_exa = threading.BoundedSemaphore(4)            # searches at the same moment, over all videos


@dataclass
class Candidate:
    url: str
    source: str
    kind: str = "photo"
    title: str = ""
    credit: str = ""


def client() -> httpx.Client:
    """One place to build the HTTP client (tests swap in a mock transport)."""
    return httpx.Client(headers={"User-Agent": UA}, timeout=15, follow_redirects=True)


# ---- searching ---------------------------------------------------------------------------
def simpleicons_slugs(query: str) -> list[str]:
    def slug(s: str) -> str:
        s = s.lower().replace("+", "plus").replace(".", "dot").replace("&", "and")
        return re.sub(r"[^a-z0-9]", "", s)
    words = query.split()
    opts = [slug(query), slug(words[0]) if words else "", slug(" ".join(words[:2]))]
    return [s for s in dict.fromkeys(opts) if s]


def search_simpleicons(query: str) -> list[Candidate]:
    return [Candidate(url=f"https://cdn.simpleicons.org/{s}", source="simpleicons", kind="logo",
                      title=query, credit="Simple Icons (CC0)") for s in simpleicons_slugs(query)]


def search_lobe(query: str) -> list[Candidate]:
    slug = AI_BRANDS.get(" ".join(query.lower().split()))
    return [Candidate(url=f"{LOBE}/{slug}{v}.svg", source="lobehub", kind="logo", title=query,
                      credit="LobeHub Icons (MIT)") for v in ("-color", "")] if slug else []


def lobe_wordmark(query: str) -> Candidate | None:
    """The brand's official written-out name, where LobeHub has it."""
    slug = AI_BRANDS.get(" ".join(query.lower().split()))
    return Candidate(url=f"{LOBE}/{slug}-text.svg", source="lobehub", kind="logo", title=f"{query} (name)",
                     credit="LobeHub Icons (MIT)") if slug else None


def logo_lockup(query: str, http: httpx.Client) -> tuple[Candidate, Image.Image] | None:
    """Symbol with the brand name under it, so viewers know what a lesser-known symbol is."""
    symbols = search_lobe(query) or [c for c in search_simpleicons(query)
                                     if c.url.endswith("/" + simpleicons_slugs(query)[0])]
    for c in symbols:
        icon = download(c, http)
        if icon is None:
            continue
        mark = lobe_wordmark(query) if c.source == "lobehub" else None
        name = download(mark, http, max_aspect=12) if mark else None
        if name is None and len(query) > 20:
            return None
        return (Candidate(url=c.url + "#name", source=c.source, kind="logo", title=f"{query} (symbol + name)",
                          credit=c.credit), cards.lockup(icon, name or cards.name_image(query)))
    return None


def logo_names(query: str) -> list[str]:
    """"OpenAI, Claude, Gemini" -> three names (one name for a normal query)."""
    return list(dict.fromkeys(n.strip() for n in query.split(",") if n.strip()))[:MAX_LOGOS]


def search_exa(query: str, http: httpx.Client) -> list[Candidate]:
    key = secret("EXA_API_KEY")
    if not key:
        return []
    a = settings().assets
    body = {"query": query, "numResults": a.exa_results, "type": a.exa_type,
            "contents": {"extras": {"imageLinks": 3}}}
    for wait in (1, 3, None):       # many cards search at once: slow down when asked to
        with _exa:
            r = http.post("https://api.exa.ai/search", json=body, headers={"x-api-key": key})
        if r.status_code != 429 or wait is None:
            break
        time.sleep(wait)
    if r.status_code != 200:
        log.warning("Exa search failed %s: %s", r.status_code, r.text[:200])
        return []
    out = []
    for res in r.json().get("results", []):
        title, site = res.get("title") or "", res.get("url") or ""
        links = ([res["image"]] if res.get("image") else []) + list((res.get("extras") or {}).get("imageLinks") or [])
        for link in links:
            if isinstance(link, dict):
                link = link.get("url", "")
            if link and not re.search(r"\.(svg|ico|gif)(\?|$)", link, re.I):
                out.append(Candidate(url=link, source="exa", title=title, credit=site))
    return out


def search_pexels(query: str, http: httpx.Client) -> list[Candidate]:
    key = secret("PEXELS_API_KEY")
    if not key:
        return []
    r = http.get("https://api.pexels.com/v1/search", headers={"Authorization": key},
                 params={"query": query, "per_page": settings().assets.pexels_results,
                         "orientation": "landscape"})
    if r.status_code != 200:
        log.warning("Pexels search failed %s", r.status_code)
        return []
    return [Candidate(url=p["src"]["large"], source="pexels", title=p.get("alt") or query,
                      credit=f"Photo by {p.get('photographer', '')} on Pexels")
            for p in r.json().get("photos", [])]


def search(kind: str, query: str, http: httpx.Client) -> list[Candidate]:
    if kind == "logo":
        known = search_lobe(query)
        mark = lobe_wordmark(query)
        return ([mark] if mark else []) + (known or search_simpleicons(query)) + search_exa(f"{query} logo", http)
    return search_exa(query, http) + search_pexels(query, http)


# ---- downloading -------------------------------------------------------------------------
def ahash(img: Image.Image) -> int:
    if img.mode in ("RGBA", "LA", "P"):   # compare what is visible: all-black logos differ only in alpha
        img = img.convert("RGBA")
        flat = Image.new("RGBA", img.size, "white")
        flat.alpha_composite(img)
        img = flat
    small = img.convert("L").resize((8, 8), Image.BILINEAR)
    px = list(small.tobytes())
    avg = sum(px) / len(px)
    return sum(1 << i for i, v in enumerate(px) if v > avg)


def _hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def download(c: Candidate, http: httpx.Client, max_aspect: float = 3.2) -> Image.Image | None:
    try:
        r = http.get(c.url)
    except httpx.HTTPError as e:
        log.info("download failed %s: %s", c.url, e)
        return None
    if r.status_code != 200 or len(r.content) > MAX_BYTES or not r.content:
        return None
    ctype = r.headers.get("content-type", "")
    data = r.content
    if "svg" in ctype or data.lstrip()[:5] in (b"<svg ", b"<?xml"):
        try:
            import resvg_py
            data = resvg_py.svg_to_bytes(svg_string=data.decode("utf-8"), width=512)
        except Exception as e:  # noqa: BLE001 - any bad SVG is just a rejected candidate
            log.info("svg render failed %s: %s", c.url, e)
            return None
    elif not ctype.startswith("image/") and ctype:
        return None
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:  # noqa: BLE001
        return None
    w, h = img.size
    if c.kind != "logo" and min(w, h) < settings().assets.min_side:
        return None
    if max(w, h) / max(1, min(w, h)) > max_aspect:
        return None  # banners, sprites
    return img


def _downloaded(found: list[tuple[Candidate, Image.Image | None]], http: httpx.Client, batch: int):
    """(candidate, image or None) in search order, downloading a batch at a time in parallel."""
    with ThreadPoolExecutor(8) as ex:
        for i in range(0, len(found), max(1, batch)):
            part = found[i:i + max(1, batch)]
            yield from zip([c for c, _ in part], ex.map(lambda x: x[1] or download(x[0], http), part))


def _has_alpha(img: Image.Image) -> bool:
    return img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)


def _save(img: Image.Image, dest_base: Path) -> Path:
    if _has_alpha(img):
        p = dest_base.with_suffix(".png")
        img.convert("RGBA").save(p, "PNG")
    else:
        p = dest_base.with_suffix(".jpg")
        img.convert("RGB").save(p, "JPEG", quality=90)
    return p


# ---- job asset store ---------------------------------------------------------------------
def load(job: Job) -> list[Asset]:
    return job.load("assets.json", list[Asset]) if job.has("assets.json") else []


def save(job: Job, items: list[Asset]) -> None:
    job.save("assets.json", items)


def _next_id(items: list[Asset]) -> str:
    n = max((int(a.id[1:]) for a in items if a.id[1:].isdigit()), default=0) + 1
    return f"a{n}"


_stores: dict[str, threading.RLock] = {}


def _store(job: Job) -> threading.RLock:
    """Held while images get their ids and go into assets.json: cards are searched side by side."""
    return _stores.setdefault(str(job.dir), threading.RLock())


def _add(job: Job, ov: Overlay, found: list[tuple[Image.Image, dict]]) -> list[Asset]:
    new: list[Asset] = []
    with _store(job):
        items = load(job)
        for img, about in found:
            aid = _next_id(items + new)
            path = _save(img, job.dir / "assets" / aid)
            new.append(Asset(id=aid, overlay=ov.id, path=path.relative_to(job.dir).as_posix(),
                             width=img.width, height=img.height, **about))
        save(job, items + new)
    return new


def fetch(job: Job, ov: Overlay, query: str | None = None, keep: int | None = None) -> list[Asset]:
    """Search + download up to `keep` new candidates for an overlay. Returns the new assets."""
    keep = keep or settings().assets.per_overlay
    query = (query or ov.query).strip()
    if not query:
        return []
    hashes = []
    for a in load(job):
        if a.overlay == ov.id and (job.dir / a.path).exists():
            try:
                hashes.append(ahash(Image.open(job.dir / a.path)))
            except OSError:
                pass
    (job.dir / "assets").mkdir(exist_ok=True)
    new: list[tuple[Image.Image, dict]] = []
    if ov.kind == "logo" and len(logo_names(query)) > 1:
        return _fetch_logo_group(job, ov, logo_names(query))
    with client() as http:
        found: list[tuple[Candidate, Image.Image | None]] = [
            (c, None) for c in search(ov.kind if ov.kind in ("logo", "photo") else "photo", query, http)]
        if ov.kind == "logo" and keep > 1:
            named = logo_lockup(query, http)
            if named:
                own = sum(c.source != "exa" for c, _ in found)   # after the clean logos, before the web
                found.insert(own, named)
        for c, img in _downloaded(found, http, keep):
            if len(new) >= keep:
                break
            if img is None:
                continue
            hsh = ahash(img)
            if any(_hamming(hsh, h) <= 5 for h in hashes):
                continue
            hashes.append(hsh)
            new.append((img, dict(source=c.source, url=c.url, kind=c.kind, title=c.title[:120], credit=c.credit[:160])))
    return _add(job, ov, new)


def _fetch_logo_group(job: Job, ov: Overlay, names: list[str]) -> list[Asset]:
    """One card with all the logos, then each logo by itself as swap options."""
    found: list[tuple[str, Candidate, Image.Image]] = []
    with client() as http:
        for name in names:
            # Clean vector logos only: a web photo of a logo would look wrong next to the others.
            for c in search_lobe(name) or search_simpleicons(name):
                img = download(c, http)
                if img is not None:
                    found.append((name, c, img))
                    break
            else:
                log.info("No clean logo for %r, leaving it out of the group", name)
    if not found:
        return []
    new = [(img, dict(source=c.source, url=c.url, kind="logo", title=name, credit=c.credit)) for name, c, img in found]
    if len(found) > 1:
        new.insert(0, (cards.logo_row([i for _, _, i in found]),
                       dict(source="logos", kind="logos", title=" + ".join(n for n, _, _ in found),
                            credit="LobeHub (MIT) / Simple Icons (CC0)")))
    return _add(job, ov, new)


def from_clip(job: Job, ov: Overlay, clip: Clip) -> Asset:
    """Use one of the user's screenshots as an overlay card."""
    with _store(job):
        items = load(job)
        for a in items:
            if a.overlay == ov.id and a.source == "user" and a.url == clip.id:
                return a
        img = Image.open(job.dir / clip.media)
        a = Asset(id=_next_id(items), overlay=ov.id, source="user", url=clip.id, path=clip.media,
                  width=img.width, height=img.height, kind="image", title=Path(clip.src).name)
        save(job, items + [a])
        return a


def add_upload(job: Job, ov: Overlay, data: bytes, filename: str) -> Asset:
    img = Image.open(io.BytesIO(data))
    img.load()
    (job.dir / "assets").mkdir(exist_ok=True)
    kind = "logo" if _has_alpha(img) else "photo"
    return _add(job, ov, [(img, dict(source="upload", kind=kind, title=filename[:120]))])[0]


def purge_unused(job: Job, overlays: list[Overlay]) -> None:
    """Drop asset files no overlay references any more (after removing overlays)."""
    live = {c for ov in overlays for c in ov.candidates} | {ov.asset for ov in overlays if ov.asset}
    keep = []
    with _store(job):
        for a in load(job):
            if a.id in live:
                keep.append(a)
            elif a.source != "user":
                (job.dir / a.path).unlink(missing_ok=True)
        save(job, keep)
    shutil.rmtree(job.dir / "cards", ignore_errors=True)
