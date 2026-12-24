import numpy as np

from editor import faces, loudness
from editor.clean import clean, kept_ranges
from editor.models import Clip, Role, Word
from editor.timeline import place_words

CLIP = [Clip(id="c1", src="a", role=Role.talk, duration=12.0)]


def loud(*speech, length=12.0):
    """Quiet room (-62 dB) with speech (-22 dB) in the given spans."""
    db = np.full(int(length * 100), -62.0)
    for a, b in speech:
        db[int(a * 100):int(b * 100)] = -22
    return {"c1": loudness.analyse(db)}


def W(i, text, a, b, cut=False):
    return Word(id=i, clip="c1", text=text, start=a, end=b, cut=cut)


def covered(ranges, t):
    return any(r.start <= t <= r.end for r in ranges)


def test_pause_hidden_by_a_stretched_word_is_cut():
    # From a real recording: the transcriber stretched "hai?" over a 3 s pause and past "agar".
    lv = loud((0, 2.5), (5.7, 12))
    ws = [W(0, "karni", 2.0, 2.3), W(1, "hai?", 2.3, 6.4), W(2, "agar", 5.7, 6.1), W(3, "tumhe", 6.1, 6.5)]
    loudness.tighten_words(ws, lv)
    assert ws[1].end == 2.5
    r = kept_ranges(ws, CLIP, lv)
    assert not covered(r, 4.0) and covered(r, 2.45) and covered(r, 5.75)
    assert sum(x.duration for x in r) < 1.8


def test_silence_inside_a_word_is_cut_and_every_word_keeps_its_caption():
    lv = loud((0, 1.0), (3.0, 12))
    ws = [W(0, "web", 0.5, 3.4), W(1, "UI", 1.9, 2.1), W(2, "par", 3.4, 3.8)]
    r = kept_ranges(ws, CLIP, lv)
    assert not covered(r, 2.0)
    assert len(place_words(ws, r)) == 3


def test_removed_stutter_leaves_nothing_behind():
    # "and [especially] especially": the first one really starts before its timestamp.
    db = np.full(1200, -62.0)
    db[0:165] = -22; db[165:170] = -36; db[170:240] = -15; db[240:246] = -45; db[246:1200] = -20  # noqa: E702
    lv = {"c1": loudness.analyse(db)}
    ws = [W(0, "and", 1.35, 1.75), W(1, "especially", 1.75, 2.07), W(2, "especially", 2.55, 2.95), W(3, "ki", 2.95, 3.3)]
    clean(ws)
    assert ws[1].cut
    r = kept_ranges(ws, CLIP, lv)
    assert 1.6 <= r[0].end <= 1.71 and 2.39 <= r[1].start <= 2.47


def test_constant_noise_is_never_treated_as_silence():
    assert loudness.analyse(np.full(1000, -30.0)).silences == []


def test_card_never_covers_the_face():
    face = (200, 640, 900, 1300)
    # Fits above the head: moved up, full size.
    y, k = faces.place(352, 592, face, 96, 1270, 15)
    assert k == 1.0 and y + 352 <= 640 - 15
    # Too tall: shrunk to fit above the head.
    y, k = faces.place(690, 420, face, 96, 1270, 15)
    assert 0.5 <= k < 1 and y >= 96 and y + 690 * k <= 640
    # No face, or already clear of it: left alone.
    assert faces.place(352, 592, None, 96, 1270, 15) == (592, 1.0)
    assert faces.place(352, 192, face, 96, 1270, 15) == (192, 1.0)
    # Close-up with no room above: between chin and captions.
    y, k = faces.place(300, 592, (100, 100, 900, 900), 96, 1270, 15)
    assert y >= 900 and y + 300 * k <= 1270


def test_face_position_follows_crop_and_zoom():
    clip = Clip(id="c1", src="a", role=Role.talk, width=1080, height=1920)
    assert faces.to_output((.25, .25, .75, .5), clip, 1.0, 1080, 1920) == (270, 480, 810, 960)
    x0, y0, *_ = faces.to_output((.25, .25, .75, .5), clip, 1.2, 1080, 1920)
    assert x0 < 270 and y0 < 480


def test_a_lost_face_is_assumed_to_stay_put():
    from editor import faces
    still = [(t, (.3 + t / 1000, .3, .5 + t / 1000, .6)) for t in range(4, 16)]
    assert faces.usual(still) == [(.308, .3, .508, .6)]
    assert faces.usual(still[:4]) == []                                    # too few to be sure
    assert faces.usual([(t + 60, b) for t, b in still]) == []              # too long ago
    assert faces.usual([(t, (t / 20, .3, t / 20 + .2, .6)) for t in range(4, 16)]) == []    # moves around
