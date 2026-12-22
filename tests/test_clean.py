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
    assert all(i in reasons for i in (30, 31, 32, 33))              # "subscribe karna mat sorry"
    assert reasons[33] == "cue"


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
    assert not words[0].cut  # "Hello" is real speech: the LLM may not cut it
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


def test_llm_may_only_cut_fillers_and_flagged_retakes():
    from editor.models import Word
    from editor.polish import apply
    ws = [Word(id=0, clip="c1", text="Humbet", start=0, end=.3),
          Word(id=1, clip="c1", text="basically,", start=.3, end=.6),
          Word(id=2, clip="c1", text="price", start=.6, end=.9, maybe="retake")]
    apply(ws, {"display": [{"id": 0, "text": "hum baat"}], "cut": [0, 1, 2], "restore": []})
    assert [w.cut for w in ws] == [False, True, True]
    assert ws[0].display == "hum baat"


def _ws(text, gap=0.05):
    out, t = [], 0.0
    for i, tok in enumerate(text.split()):
        out.append(Word(id=i, clip="c1", text=tok, start=t, end=t + 0.3))
        t += 0.3 + gap
    return out


def test_mid_sentence_sorry_cuts_only_the_restart():
    from editor.clean import mark_retakes
    ws = _ws("so basically leak ke hisaab se iska price around $500 hoga iska price, sorry, "
             "iska price around $500 hoga aur NVIDIA ka naya card")
    mark_retakes(ws)
    cut = [w.text for w in ws if w.cut]
    assert cut == ["iska", "price,", "sorry,"]


def test_misaligned_llm_captions_are_rejected():
    from editor.polish import aligned_displays
    ws = _ws("Hey guys, Aajhumbate karenj Sony kanei PlayStation 6k baray main")
    shifted = [{"id": 2, "text": "aaj"}, {"id": 3, "text": "hum"}, {"id": 4, "text": "baate"},
               {"id": 5, "text": "karenge"}, {"id": 6, "text": "Sony"}, {"id": 7, "text": "PlayStation"},
               {"id": 8, "text": "6K"}, {"id": 9, "text": "baare"}]
    assert aligned_displays(ws, shifted) == {}
    good = [{"id": 2, "text": "aaj hum baat"}, {"id": 3, "text": "karenge"}, {"id": 5, "text": "ke naye"},
            {"id": 7, "text": "6K"}, {"id": 8, "text": "baare"}, {"id": 9, "text": "mein"}]
    assert aligned_displays(ws, good) == {i["id"]: i["text"] for i in good}


def test_caption_fix_never_changes_a_number():
    from editor.polish import aligned_displays, changes_number
    assert changes_number("six", "5") and changes_number("PS4", "PS5")
    assert not changes_number("six", "6") and not changes_number("rtx", "RTX")
    ws = _ws("PlayStation six aa raha")
    assert aligned_displays(ws, [{"id": 1, "text": "6"}]) == {1: "6"}
    assert 1 not in aligned_displays(ws, [{"id": 1, "text": "5"}])


def cut_text(words):
    return " ".join(w.text for w in words if w.cut)


def test_spoken_cancel_discards_the_attempt_before_it():
    # From a real recording: the retake cue is a sentence of its own.
    ws = _ws("Bas itna hi tha. Hopefully, yeh teen clips unhe record karni hain with retakes. "
             "Cancel wapas karenge. So I have recorded these two clips with retakes")
    clean(ws)
    assert cut_text(ws) == ("Hopefully, yeh teen clips unhe record karni hain with retakes. "
                            "Cancel wapas karenge.")


def test_cancel_cue_without_punctuation_is_still_found():
    ws = _ws("Toh dekho. yeh teen clips record karni hain cancel wapas karenge So I have two clips here")
    clean(ws)
    assert cut_text(ws) == "yeh teen clips record karni hain cancel wapas karenge"


def test_cancel_as_normal_content_stays():
    for line in ("Netflix ka subscription cancel karo aur paise bachao.",
                 "Order cancel karke wapas paise le lo.",
                 "Sony ne yeh game cancel kar diya hai. Ab kya hoga."):
        ws = _ws(line)
        clean(ws)
        assert not any(w.cut for w in ws), line


def test_chatter_after_a_cue_and_stutter():
    ws = _ws("So this is how retake... Sorry. It's ok. So this is my setup here")
    clean(ws)
    assert kept_text(ws) == "So this is my setup here"
    ws = _ws("and especially especially editing", gap=0.4)
    clean(ws)
    assert kept_text(ws) == "and especially editing"
    ws = _ws("sab log alag alag phone lete hain")
    clean(ws)
    assert not any(w.cut for w in ws)


def test_you_know_is_kept_in_a_real_sentence():
    ws = _ws("if you know what you're doing")
    clean(ws)
    assert not any(w.cut for w in ws)
    ws = _ws("it was you know really fast")
    clean(ws)
    assert kept_text(ws) == "it was really fast"


def test_hindi_verb_aa_is_not_a_filler():
    for text in ("mujhe yaad aa gayi", "bahut maza aa raha tha"):
        ws = [Word(id=i, clip="c1", text=t, start=i * 0.3, end=i * 0.3 + 0.28) for i, t in enumerate(text.split())]
        clean(ws)
        assert not any(w.cut for w in ws)
    ws = [Word(id=i, clip="c1", text=t, start=i * 0.3, end=i * 0.3 + 0.28) for i, t in enumerate("toh umm dekho aaa yeh".split())]
    clean(ws)
    assert [w.text for w in ws if w.cut] == ["umm", "aaa"]


def test_review_joins_split_words_completely_or_not_at_all(monkeypatch, tmp_path):
    from editor import review
    from editor.job import Job
    from editor.models import EditPlan
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path))
    job = Job.create("join")
    ws = [Word(id=i, clip="c1", text=t, start=i * 0.3, end=i * 0.3 + 0.28)
          for i, t in enumerate("diya 20 26 ko tail scale chalega".split())]
    job.save("words.json", ws)
    job.save("clips.json", CLIPS)
    job.save("plan.json", EditPlan(ranges=[]))

    def ops(*pairs):
        issue = {"ops": [{"op": "caption", "ids": [i], "text": t, "target": ""} for i, t in pairs]}
        return [(o["ids"][0], o["text"]) for o in review._validated(job, [issue])[0]["ops"]]
    assert ops((1, "2026"), (2, "")) == [(1, "2026"), (2, "")]
    assert ops((4, "Tailscale"), (5, "")) == [(4, "Tailscale"), (5, "")]
    assert ops((1, "2027"), (2, "")) == []       # a different number: nothing changes, nothing is hidden
    assert ops((3, "")) == [(3, "")]             # hiding one caption on purpose still works
