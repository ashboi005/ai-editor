"""LLM pass #1: Roman-Hinglish display text, term casing, and decisions on ambiguous cuts.

The LLM only ever returns word ids and replacement text. It cannot change timings,
add words or reorder anything, so a bad answer can at worst produce a wrong caption.
"""

from __future__ import annotations

from editor import llm
from editor.config import read_list, settings
from editor.models import Word

SCHEMA = {
    "type": "object",
    "properties": {
        "display": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["id", "text"],
                "additionalProperties": False,
            },
        },
        "cut": {"type": "array", "items": {"type": "integer"}},
        "restore": {"type": "array", "items": {"type": "integer"}},
        "keep_together": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
    },
    "required": ["display", "cut", "restore", "keep_together"],
    "additionalProperties": False,
}

SYSTEM = """You clean word-level transcripts of short Hinglish (Hindi + English) tech and gaming videos for burned-in captions.

Each input line is: id<TAB>word<TAB>flag. Flags: KEEP, CUT:<reason> (already removed by rules), MAYBE:retake (you decide).

Return JSON with:
- display: ONLY words whose caption text should change. Rules:
  * Write Hindi words (including any Devanagari) in casual Roman Hinglish as Indian creators type it: "yeh", "kaafi", "hai", "nahi", "bahut", "accha".
  * Fix casing/spelling of brands, products, games and tech terms (use the glossary). Example: "rtx" -> "RTX", "ps five" -> "PS" "5".
  * Keep punctuation minimal. Never translate Hindi to English.
  * One output text per input word id. Never merge or split ids; if a term spans ids, give each id its part.
- cut: ids to remove. Include MAYBE:retake words that are an abandoned attempt of a later line, and pure filler uses of "matlab", "toh", "basically", "like", "na", "haan" (only when they add nothing).
- restore: ids flagged CUT that clearly should stay (rare; only for obvious rule mistakes).
- keep_together: groups of consecutive ids that form one term and must stay on the same caption (e.g. ["GTA","6"], ["Steam","Deck"]).

Be conservative: when unsure, do not cut. Return empty arrays when nothing applies."""


def _flag(w: Word) -> str:
    if w.cut:
        return f"CUT:{w.reason}"
    if w.maybe:
        return f"MAYBE:{w.maybe}"
    return "KEEP"


def polish(words: list[Word]) -> tuple[list[list[int]], str]:
    """Apply LLM suggestions in place. Returns (keep_together groups, provider used)."""
    glossary = read_list(settings().paths.glossary)
    lines = "\n".join(f"{w.id}\t{w.text}\t{_flag(w)}" for w in words)
    user = f"Glossary: {', '.join(glossary)}\n\nTranscript:\n{lines}"
    data, provider = llm.complete_json(SYSTEM, user, SCHEMA, "transcript_polish")
    apply(words, data)
    return _valid_groups(data.get("keep_together", []), words), provider


def apply(words: list[Word], data: dict) -> None:
    by_id = {w.id: w for w in words}
    for item in data.get("display", []):
        w = by_id.get(item.get("id"))
        text = str(item.get("text", "")).strip()
        if w and text:
            w.display = text
    for wid in data.get("cut", []):
        w = by_id.get(wid)
        if w and not w.cut:
            w.cut, w.reason = True, "llm"
    for wid in data.get("restore", []):
        w = by_id.get(wid)
        if w and w.cut and w.reason != "manual":
            w.cut, w.reason = False, None
    for w in words:
        w.maybe = None


def _valid_groups(groups: list[list[int]], words: list[Word]) -> list[list[int]]:
    ids = {w.id for w in words}
    out = []
    for g in groups:
        g = sorted(set(i for i in g if i in ids))
        if len(g) >= 2 and g[-1] - g[0] == len(g) - 1 and len(g) <= 4:
            out.append(g)
    return out
