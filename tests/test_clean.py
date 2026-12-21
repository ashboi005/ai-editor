import json
from pathlib import Path

from editor.clean import clean, kept_ranges
from editor.models import Clip, Role, Word
from editor.polish import apply
from editor.render import snap

FIXTURE = Path(__file__).parent / "fixtures" / "sample_words.json"


def load_words() -> list[Word]:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    words = []
    for cid in ["c1", "c2"]:
        for w in data[cid]:
            words.append(Word(id=len(words), clip=cid, **w))
    return words


CLIPS = [Clip(id="c1", src="a", role=Role.talk, duration=12.0),
         Clip(id="c2", src="b", role=Role.talk, duration=8.0)]


def kept_text(words):
    return " ".join(w.text for w in words if not w.cut)


def test_full_fixture_cleanup():
    words = clean(load_words())
    assert kept_text(words) == (
        "Hello doston, aaj hum baat karenge yeh naya phone बहुत fast hai. rtx 4050 wala laptop. "
        "aur iska price sirf fifty thousand hai. subscribe zaroor karna."
    )
    reasons = {w.id: w.reason for w in words if w.cut}
    assert reasons[2] == "filler"                                   # um
    assert {reasons[i] for i in (7, 8, 9)} == {"false_start"}       # first "yeh naya phone"
    assert {reasons[i] for i in (20, 21, 22)} == {"false_start"}    # "aur iska price" across clips
    assert {reasons[i] for i in (30, 31, 32, 33)} == {"cue"}        # "subscribe karna mat sorry"


def test_ranges_drop_cuts_and_tighten_silence():
    words = clean(load_words())
    ranges = kept_ranges(words, CLIPS)
    # The 2 s silence after "hai." (6.5 -> 8.5) must not survive as a long pause.
    c1 = [r for r in ranges if r.clip == "c1"]
    for a, b in zip(c1, c1[1:]):
        assert b.start >= a.end
    assert all(not (r.start < 7.5 < r.end) for r in c1)
    # The abandoned "aur iska price" at the end of c1 is gone.
    assert max(r.end for r in c1) < 10.6
    # Cue phrase in c2 (3.5-5.1) removed.
    assert all(not (r.start < 4.3 < r.end) for r in ranges if r.clip == "c2")


def test_snap_aligns_to_frames():
    words = clean(load_words())
    for r in snap(kept_ranges(words, CLIPS), 30):
        assert abs(r.start * 30 - round(r.start * 30)) < 1e-6
        assert abs(r.end * 30 - round(r.end * 30)) < 1e-6


def test_polish_apply_respects_ids():
    words = clean(load_words())
    apply(words, {"display": [{"id": 13, "text": "bahut"}, {"id": 999, "text": "x"}],
                  "cut": [0], "restore": [2], "keep_together": []})
    assert words[13].shown == "bahut"
    assert words[0].cut and words[0].reason == "llm"
    assert not words[2].cut  # restore works on rule cuts


def test_short_common_phrase_not_flagged():
    words = [Word(id=0, clip="c1", text="aur", start=0, end=0.2),
             Word(id=1, clip="c1", text="phir.", start=0.25, end=0.5),
             Word(id=2, clip="c1", text="aur", start=1.5, end=1.7),
             Word(id=3, clip="c1", text="dekho", start=1.75, end=2.0),
             Word(id=4, clip="c1", text="yeh", start=2.05, end=2.2),
             Word(id=5, clip="c1", text="kya", start=2.25, end=2.4),
             Word(id=6, clip="c1", text="hai.", start=2.45, end=2.7)]
    clean(words)
    assert not any(w.cut for w in words)
