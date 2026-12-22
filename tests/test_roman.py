from editor import llm, roman
from editor.captions import group, write_ass, write_srt
from editor.models import Word
from editor.timeline import Placed


def W(i, t, **kw):
    return Word(id=i, clip="c1", text=t, start=i * .4, end=i * .4 + .3, **kw)


def test_dictionary_and_punctuation():
    assert roman.romanize("नहीं,") == "nahi,"
    assert roman.romanize("हैं.") == "hain."
    assert roman.romanize("क्योंकि") == "kyunki"
    assert roman.romanize("RTX") == "RTX"


def test_unknown_words_always_become_roman():
    for t in ("बहाने", "ज़िंदगी", "२०२६", "ॐ", "कंप्यूटर।", "लड़का", "क्ष्"):
        assert not roman.has_deva(roman.romanize(t)), t
    assert roman.romanize("बहाने") == "bahane"
    assert roman.romanize("२०२६") == "2026"


def test_llm_spelling_is_used_but_translations_are_not(monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: ["x"])
    answers = {"कंप्यूटर": "computer", "मुसीबत": "trouble"}

    def fake(system, user, schema, name):
        rows = [line.split("\t") for line in user.splitlines()]
        return {"items": [{"id": int(i), "roman": answers[w]} for i, w in rows]}, "x"
    monkeypatch.setattr(llm, "complete_json", fake)
    ws = [W(0, "मेरा"), W(1, "कंप्यूटर,"), W(2, "मुसीबत"), W(3, "NVIDIA")]
    assert roman.romanize_words(ws) == 3
    assert [w.text for w in ws] == ["mera", "computer,", "museebat", "NVIDIA"]
    assert ws[1].native == "कंप्यूटर," and ws[3].native is None


def test_captions_never_contain_hindi_script(tmp_path):
    # Even if an AI or a person puts Hindi script into a caption or the hook.
    ws = [W(0, "यह"), W(1, "web", display="बनाया"), W(2, "UI")]
    placed = [Placed(w, w.start, w.end) for w in ws]
    ass = write_ass(placed, group(placed, []), tmp_path / "a.ass", 2.0, hook="मेरा setup").read_text(encoding="utf-8")
    srt = write_srt(placed, group(placed, []), tmp_path / "a.srt").read_text(encoding="utf-8")
    assert not roman.has_deva(ass) and not roman.has_deva(srt)
    assert "BANAYA" in ass and "MERA SETUP" in ass
