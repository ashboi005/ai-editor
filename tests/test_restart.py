import pytest

from editor import ai_edit, history, review
from editor.clean import clean
from editor.job import Job
from editor.models import Clip, EditPlan, Overlay, Range, Role, Word

CLIP = Clip(id="c1", src="a.mp4", role=Role.talk, width=1080, height=1920, duration=60)
TAKES = ["aaj main tumhe Unreal ke basics bataoonga.", "nahi ek kaam karo Unreal nahi",
         "dobara start karte hain Unreal nahi, Unity ke baare mein baat karte hain toh start karte hain.",
         "So aaj main tumhe Unity ke thode basics bataoonga.", "Unity ek game engine hai"]


def spoken(*lines):
    out, t = [], 0.0
    for line in lines:
        for x in line.split():
            out.append(Word(id=len(out), clip="c1", text=x, start=t, end=t + .28))
            t += .3
        t += 1.0
    return out


def kept(ws):
    return " ".join(w.text for w in ws if not w.cut)


def test_restart_announced_inside_a_longer_line():
    assert kept(clean(spoken(*TAKES))) == " ".join(TAKES[3:])


@pytest.mark.parametrize("lines", [
    # Restarting is the topic, and nothing is said twice.
    ("agar phone hang ho jaye", "toh usko dobara start karte hain", "phir battery check karni hai"),
    ("yeh game bahut accha hai", "main isko wapas start karunga kal", "graphics mein koi kami nahi"),
])
def test_restart_as_a_topic_stays(lines):
    assert kept(clean(spoken(*lines))) == " ".join(lines)


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path))
    j = Job.create("r")
    ws = spoken(*TAKES)
    j.save("words.json", ws)
    j.save("clips.json", [CLIP])
    first = next(w.id for w in ws if w.text == "Unity")
    j.save("plan.json", EditPlan(ranges=[Range(clip="c1", start=0, end=40)], overlays=[
        Overlay(id="o1", at_word=first, until_word=first + 4, kind="logo", query="Unity")]))
    return j


def words(j):
    return j.load("words.json", list[Word])


def cards(j):
    return [(o.id, o.at_word) for o in j.load("plan.json", EditPlan).overlays]


def test_card_follows_its_line_to_the_new_take(job):
    ws = words(job)
    new = [w.id for w in ws if w.text == "Unity"][1]
    old = cards(job)
    start = next(w.id for w in ws if w.text == "So")
    # The review cuts the first try and, as it did for real, throws the image away with it.
    issue = {"kind": "retake", "ops": [{"op": "cut", "ids": list(range(start)), "text": "", "target": ""},
                                       {"op": "remove_image", "ids": [], "text": "", "target": "o1"}]}
    ops = review._validated(job, [issue])[0]["ops"]
    assert [o["op"] for o in ops] == ["cut"]
    ai_edit.apply_ops(job, ops, "AI review fixes")
    assert cards(job) == [("o1", new)]
    assert history.entries(job) == ["AI review fixes"]
    from editor import edits
    edits.undo(job)
    assert cards(job) == old


def test_card_stays_put_when_the_new_take_has_one(job):
    ws, plan = words(job), job.load("plan.json", EditPlan)
    new = [w.id for w in ws if w.text == "Unity"][1]
    plan.overlays.append(Overlay(id="o2", at_word=new, until_word=new + 2, kind="logo", query="Unity"))
    job.save("plan.json", plan)
    old = cards(job)
    ai_edit.apply_ops(job, [{"op": "cut", "ids": list(range(new - 4))}], "cut")
    assert cards(job) == old


def test_review_can_move_a_card_and_still_remove_a_wrong_one(job):
    ops = [{"op": "move_image", "ids": [30, 33], "text": "", "target": "o1"}]
    assert [o["op"] for o in review._validated(job, [{"ops": ops}])[0]["ops"]] == ["move_image"]
    ops = [{"op": "remove_image", "ids": [], "text": "", "target": "o1"}]
    assert [o["op"] for o in review._validated(job, [{"ops": ops}])[0]["ops"]] == ["remove_image"]
    assert "move_image" in review.cfg()["auto_ops"]


def test_review_adds_a_few_images_but_never_over_an_existing_card():
    plan = EditPlan(ranges=[], overlays=[
        Overlay(id="o1", at_word=10, until_word=14, asset="a1"),
        Overlay(id="o2", at_word=20, until_word=24)])          # nothing was found for this one
    add = [{"ops": [{"op": "add_image", "ids": [a, a + 3]}]} for a in (12, 21, 30, 40, 50)]
    assert review._crowding_images(plan, add + [{"ops": [{"op": "cut", "ids": [1]}]}]) == {0, 4}
