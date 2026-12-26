import subprocess

import numpy as np
import pytest

from editor import ai_edit, edits, zoom
from editor.job import Job
from editor.models import Clip, EditPlan, Range, Role, Segment, Word

W, H, FPS = 360, 640, 30


def box_sizes(move, n, tmp_path):
    """Render a grey frame with a white 60x60 box centred on the zoom target; box width per frame."""
    cx, cy = round(W * move.fx), round(H * move.fy)
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=gray:s={W}x{H}:r={FPS}:d={n / FPS}", "-vf",
         f"drawbox=x={cx - 30}:y={cy - 30}:w=60:h=60:color=white:t=fill,format=yuv420p,{move.filters(W, H, FPS)}",
         "-frames:v", str(n), "-pix_fmt", "gray", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    f = np.frombuffer(out, np.uint8).reshape(-1, H, W)
    assert len(f) == n
    xs = [np.flatnonzero(x[cy] > 190) for x in f]
    for x in xs:   # the target keeps its place on screen
        assert abs((x[0] + x[-1] + 1) / 2 - cx) <= 2
    return [len(x) for x in xs]


@pytest.mark.parametrize("style,first", [("impact", 0), ("slow_in", 0), ("slow_out", 0), ("slow_in", 20), ("cut", 0), ("smooth", 0), ("smooth", 10)])
def test_rendered_zoom_follows_the_curve(style, first, tmp_path):
    move = zoom.Zoom(z=1.4, style=style, fx=0.4, fy=0.3, frames=60, first=first)
    n = 60 - first
    got = box_sizes(move, n, tmp_path)
    want = [60 * move.level(i + first, FPS) for i in range(n)]
    assert max(abs(a - b) for a, b in zip(got, want)) <= 2.5


def test_smooth_zoom_glides_and_hands_over(tmp_path):
    z = zoom.Zoom(z=1.3, style="smooth", fx=.5, fy=.5, frames=90)
    lv = [z.level(i, 30) for i in range(90)]
    assert lv[0] < 1.01 and lv[-1] < 1.001 and max(lv) == lv[40] == 1.3
    assert max(abs(a - b) for a, b in zip(lv, lv[1:])) < .035        # never a jump
    first = zoom.Zoom(z=1.2, style="smooth", fx=.5, fy=.5, frames=45, stay=True)
    then = zoom.Zoom(z=1.4, style="smooth", fx=.5, fy=.5, frames=45, begin=1.2)
    assert abs(first.level(44, 30) - then.level(0, 30)) < .01
    assert abs(box_sizes(then, 45, tmp_path)[0] - 72) <= 2.5


def test_neighbouring_smooth_zooms_form_a_chain():
    from editor.timeline import Piece
    s = [Segment(id=f"s{i}", from_word=i, to_word=i, zoom=1.1 + i / 10) for i in range(4)]
    s[3].zoom_style = "impact"
    p = [Piece("c1", 0, 1, t, t + 1, seg) for t, seg in enumerate([s[0], s[1], None, s[2], s[3]])]
    assert [[x.id for x in zoom._chain(q, p)] for q in s] == [["s0", "s1"], ["s0", "s1"], ["s2"], ["s3"]]


def test_zoom_curves():
    z = zoom.Zoom(z=1.3, style="impact", fx=.5, fy=.5, frames=60)
    lv = [z.level(i, 30) for i in range(60)]
    assert lv[0] > 1.05 and 1.3 < max(lv[:8]) < 1.35 and abs(lv[20] - 1.3) < 1e-6 and lv[-1] < 1.001
    short = zoom.Zoom(z=1.3, style="impact", fx=.5, fy=.5, frames=15)
    assert abs(short.level(14, 30) - 1.3) < 1e-6      # too short to ease back
    # A box at the target stays centred, others move away from it.
    assert z.box((.5 * W, .5 * H, .5 * W, .5 * H), W, H)[:2] == (W / 2, H / 2)


def test_aim_centres_the_target_and_ignores_blurred_bars():
    # Webcam at the bottom right of a landscape recording that is letterboxed in a portrait frame.
    z = 2.5
    fx, fy = zoom.aim([.9, .85], z, (1920, 1080), 1080, 1920)
    x0, y0 = fx * (1 - 1 / z), fy * (1 - 1 / z)
    assert abs(x0 + 1 / z - 1) < 1e-6                      # up against the right edge, nothing cut off
    on_screen = .5 + .35 * 1080 * (1080 / 1920) / 1920     # where that spot is in the portrait frame
    assert abs(y0 + .5 / z - on_screen) < 1e-6             # vertically in the middle
    assert zoom.aim([.5, .5], 1.3, None, W, H) == pytest.approx((.5, .5))
    assert zoom.aim([0, 1], 1.3, None, W, H) == (0, 1)


def test_parse_focus():
    f = zoom.parse_focus
    assert f("") is None and f("face") is None and f("center") == [.5, .5]
    assert f("top left") == [0, 0] and f("bottom-right corner") == [1, 1] and f("right") == [1, .5]
    assert f("0.7,0.3") == [.7, .3] and f("70%, 30%") == [.7, .3]
    with pytest.raises(ValueError):
        f("the logo")


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    j = Job.create("zoom")
    j.save("words.json", [Word(id=i, clip="c1", text=f"w{i}", start=i * .5, end=i * .5 + .45) for i in range(1, 21)])
    j.save("clips.json", [Clip(id="c1", src="a.mp4", role=Role.talk, width=1080, height=1920, duration=11),
                          Clip(id="c2", src="rec.mp4", role=Role.broll, width=1920, height=1080, duration=30)])
    j.save("plan.json", EditPlan(ranges=[Range(clip="c1", start=0, end=11)], segments=[
        Segment(id="s1", from_word=5, to_word=12, layout="cutaway", media="c2", media_start=2.0)]))
    return j


def segs(j):
    return [(s.from_word, s.to_word, s.layout, s.zoom) for s in j.load("plan.json", EditPlan).segments]


def test_zoom_keeps_the_screen_recording_and_its_timing(job):
    edits.set_zoom(job, 8, 14, 1.5, "slow_in", "0.8,0.2")
    assert segs(job) == [(5, 7, "cutaway", 1.0), (8, 12, "cutaway", 1.5), (13, 14, "face", 1.5)]
    s = job.load("plan.json", EditPlan).segments
    assert [x.media_start for x in s[:2]] == [2.0, 3.5]          # word 8 starts 1.5 s after word 5
    assert s[1].zoom_at == [.8, .2] and s[1].zoom_style == "slow_in" and len({x.id for x in s}) == 3
    edits.set_zoom(job, 1, 20, 1.0)                               # "remove all zooms"
    assert segs(job) == [(5, 7, "cutaway", 1.0), (8, 12, "cutaway", 1.0)]
    edits.undo(job)
    assert segs(job)[1][3] == 1.5
    with pytest.raises(edits.EditError):
        edits.set_zoom(job, 1, 3, 1.0)
    edits.set_zoom(job, 9, 10, 1.2)                               # inside: the recording carries on after it
    s = [x for x in job.load("plan.json", EditPlan).segments if x.from_word == 11][0]
    assert s.media_start == 5.0 and s.zoom == 1.5


def test_ai_zoom_ops(job):
    ids = set(range(1, 21))
    good, notes = ai_edit.validate([
        {"op": "zoom", "ids": [2, 3], "text": "1.3 impact", "target": ""},
        {"op": "zoom", "ids": [15, 18], "text": "120% slow in", "target": "top right"},
        {"op": "zoom", "ids": [19, 20], "text": "9", "target": "that thing"},
        {"op": "remove_zoom", "ids": [2, 3]}], ids, {"c1"})
    assert [(o["op"], o.get("text"), o.get("target")) for o in good] == [
        ("zoom", "1.30 impact", ""), ("zoom", "1.20 slow_in", "top right"), ("zoom", "4.00 smooth", ""),
        ("remove_zoom", None, None)] and not notes
    assert ai_edit.apply_ops(job, good, "AI") == []
    assert segs(job) == [(5, 12, "cutaway", 1.0), (15, 18, "face", 1.2), (19, 20, "face", 4.0)]
    edits.undo(job)
    assert segs(job) == [(5, 12, "cutaway", 1.0)]
