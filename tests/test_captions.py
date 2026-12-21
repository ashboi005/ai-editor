from editor.captions import _ts, group, write_ass
from editor.models import Range, Word
from editor.timeline import place_words


def mk(texts, gap=0.05, start=0.0, clip="c1"):
    words, t = [], start
    for i, tx in enumerate(texts):
        words.append(Word(id=i, clip=clip, text=tx, start=t, end=t + 0.3))
        t += 0.3 + gap
    return words


def test_place_words_maps_onto_output_timeline():
    words = mk(["a", "b", "c", "d"])
    words[1].cut = True
    ranges = [Range(clip="c1", start=0.0, end=0.32), Range(clip="c1", start=0.68, end=1.4)]
    placed = place_words(words, ranges)
    assert [p.word.text for p in placed] == ["a", "c", "d"]
    # "c" starts at 0.70 in the source, 0.02 s into the second range (which begins at output 0.32).
    assert abs(placed[1].start - 0.34) < 1e-9


def test_group_respects_max_words_and_keep_together():
    words = mk(["yeh", "naya", "GTA", "6", "trailer", "hai"])
    placed = place_words(words, [Range(clip="c1", start=0, end=10)])
    groups = group(placed, keep_together=[[2, 3]])
    for g in groups:
        assert len(g) <= 3
        assert not (2 in g) ^ (3 in g)  # GTA and 6 always together


def test_group_breaks_on_pause():
    words = mk(["one", "two"], gap=1.0)
    placed = place_words(words, [Range(clip="c1", start=0, end=10)])
    assert group(placed, []) == [[0], [1]]


def test_ass_escapes_and_highlights(tmp_path):
    words = mk(["{weird}", "word"])
    placed = place_words(words, [Range(clip="c1", start=0, end=10)])
    out = write_ass(placed, [[0, 1]], tmp_path / "c.ass", total=2.0)
    text = out.read_text(encoding="utf-8")
    assert "(WEIRD)" in text           # braces neutralized, uppercased
    assert text.count("Dialogue:") == 2  # one line per active word
    assert "\\fscx112" in text


def test_ts_format():
    assert _ts(3725.456) == "1:02:05.46"
