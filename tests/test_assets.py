import io
import json

import httpx
import pytest
from PIL import Image

from editor import assets, plan
from editor.job import Job
from editor.models import Clip, EditPlan, Overlay, Range, Role, Word

SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10" fill="#0070d1"/></svg>'


def png(w, h, color):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


def checker(w, h):
    img = Image.new("RGB", (w, h), "white")
    for x in range(0, w, 80):
        for y in range(0, h, 80):
            if (x // 80 + y // 80) % 2:
                img.paste((20, 20, 20), (x, y, x + 80, y + 80))
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    return buf.getvalue()


def handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if url.startswith("https://cdn.simpleicons.org/playstation"):
        return httpx.Response(200, content=SVG, headers={"content-type": "image/svg+xml"})
    if url.startswith("https://cdn.simpleicons.org/"):
        return httpx.Response(404)
    if url == "https://api.exa.ai/search":
        assert request.headers["x-api-key"] == "exa-test"
        body = json.loads(request.content)
        assert body["contents"]["extras"]["imageLinks"] == 3
        return httpx.Response(200, json={"results": [
            {"title": "PS6 leak", "url": "https://news.example/ps6", "image": "https://img.example/hero.jpg",
             "extras": {"imageLinks": ["https://img.example/tiny.png", "https://img.example/hero-copy.jpg",
                                       "https://img.example/icon.svg", "https://img.example/banner.png"]}},
        ]})
    if url == "https://img.example/hero.jpg" or url == "https://img.example/hero-copy.jpg":
        return httpx.Response(200, content=checker(1200, 800), headers={"content-type": "image/jpeg"})
    if url == "https://img.example/tiny.png":
        return httpx.Response(200, content=png(100, 100, "red"), headers={"content-type": "image/png"})
    if url == "https://img.example/banner.png":
        return httpx.Response(200, content=png(2000, 200, "blue"), headers={"content-type": "image/png"})
    if url.startswith("https://api.pexels.com/v1/search"):
        return httpx.Response(200, json={"photos": [
            {"src": {"large": "https://px.example/1.jpg"}, "alt": "console", "photographer": "A"}]})
    if url == "https://px.example/1.jpg":
        return httpx.Response(200, content=png(900, 600, "green"), headers={"content-type": "image/jpeg"})
    return httpx.Response(404)


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setenv("EDITOR_MUSIC_DIR", str(tmp_path / "music"))
    monkeypatch.setattr(assets, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(assets, "secret", lambda name: {"EXA_API_KEY": "exa-test", "PEXELS_API_KEY": "px"}.get(name))
    return Job.create("assets")


def test_logo_from_simple_icons(job):
    ov = Overlay(id="o1", at_word=1, until_word=2, kind="logo", query="PlayStation")
    new = assets.fetch(job, ov, keep=1)
    assert len(new) == 1 and new[0].source == "simpleicons" and new[0].kind == "logo"
    img = Image.open(job.dir / new[0].path)
    assert img.size == (512, 512)


def test_photo_search_filters_and_dedupes(job):
    ov = Overlay(id="o1", at_word=1, until_word=2, kind="photo", query="PS6 leak")
    new = assets.fetch(job, ov)
    # hero kept; tiny (too small), copy (duplicate), svg (skipped), banner (aspect) rejected; pexels added
    assert [a.source for a in new] == ["exa", "pexels"]
    assert new[0].credit == "https://news.example/ps6"
    saved = job.load("assets.json", list)
    assert len(saved) == 2
    # Searching again never re-adds an image we already have.
    again = assets.fetch(job, ov)
    assert again == []


def test_no_keys_means_no_photos(job, monkeypatch):
    monkeypatch.setattr(assets, "secret", lambda name: None)
    ov = Overlay(id="o1", at_word=1, until_word=2, kind="photo", query="x")
    assert assets.fetch(job, ov) == []


def words_and_plan():
    words = [Word(id=i, clip="c1", text=f"w{i}", start=i * 0.5, end=i * 0.5 + 0.4) for i in range(40)]
    words[5].cut = True
    p = EditPlan(ranges=[Range(clip="c1", start=0, end=2.4), Range(clip="c1", start=3.0, end=20.0)])
    clips = [Clip(id="c1", src="a.mp4", role=Role.talk, width=1080, height=1920, duration=20),
             Clip(id="c2", src="shot.png", role=Role.still, width=1280, height=720),
             Clip(id="c3", src="rec.mp4", role=Role.broll, width=1920, height=1080, duration=8)]
    return clips, words, p


def test_validate_drops_bad_llm_output():
    clips, words, p = words_and_plan()
    data = {
        "segments": [
            {"from_word": 2, "to_word": 8, "layout": "cutaway", "media": "c2", "zoom": 1.0},
            {"from_word": 7, "to_word": 9, "layout": "split", "media": "c3", "zoom": 1.0},     # overlaps
            {"from_word": 10, "to_word": 12, "layout": "cutaway", "media": "c1", "zoom": 1.0},  # talk clip
            {"from_word": 5, "to_word": 6, "layout": "face", "zoom": 1.1, "media": ""},       # cut word
            {"from_word": 14, "to_word": 16, "layout": "face", "media": "", "zoom": 1.0},      # no-op
            {"from_word": 20, "to_word": 24, "layout": "bubble", "media": "c3", "zoom": 1.0},
            {"from_word": 30, "to_word": 31, "layout": "face", "media": "", "zoom": 1.9},      # clamp
        ],
        "overlays": [
            {"at_word": 0, "until_word": 1, "kind": "logo", "query": "Sony", "media": "", "position": "top"},  # too early
            {"at_word": 3, "until_word": 4, "kind": "logo", "query": "Sony", "media": "", "position": "top"},  # on cutaway
            {"at_word": 26, "until_word": 27, "kind": "photo", "query": "PS6", "media": "", "position": "top"},
            {"at_word": 27, "until_word": 28, "kind": "logo", "query": "Sony", "media": "", "position": "top"},  # too close
            {"at_word": 35, "until_word": 36, "kind": "image", "query": "", "media": "c2", "position": "center"},
        ],
        "music": {"mood": "hype", "energy": "high"},
        "hook": "PS6 is coming",
    }
    plan.validate(data, clips, words, p)
    assert [(s.layout, s.from_word) for s in p.segments] == [("cutaway", 2), ("bubble", 20), ("face", 30)]
    assert p.segments[-1].zoom == 1.4
    assert [(o.kind, o.at_word) for o in p.overlays] == [("photo", 26), ("image", 35)]
    assert p.overlays[1].candidates == ["c2"]
    assert p.hook_text == "PS6 is coming" and p.music.mood == "hype"


def test_fallback_places_each_media_once():
    clips, words, p = words_and_plan()
    plan.fallback(clips, words, p)
    assert [s.media for s in p.segments] == ["c2", "c3"]
    assert all(s.layout == "cutaway" for s in p.segments)
    assert p.segments[0].to_word < p.segments[1].from_word


def test_make_plan_uses_llm_and_falls_back(job, monkeypatch):
    clips, words, p = words_and_plan()
    monkeypatch.setattr(plan.llm, "available", lambda: ["groq"])
    monkeypatch.setattr(plan.llm, "complete_json", lambda *a, **k: (
        {"segments": [], "overlays": [], "music": {"mood": "", "energy": "low"}, "hook": "Hi"}, "groq"))
    out, provider = plan.make_plan(job, clips, words, p)
    assert provider == "groq" and out.hook_text == "Hi"
    assert sorted(s.media for s in out.segments) == ["c2", "c3"]  # unused media placed anyway

    def boom(*a, **k):
        raise plan.llm.LLMUnavailable("down")
    monkeypatch.setattr(plan.llm, "complete_json", boom)
    out, provider = plan.make_plan(job, clips, words, p)
    assert provider == "rules" and len(out.segments) == 2


def test_place_unused_media_after_llm():
    clips, words, p = words_and_plan()
    plan.validate({"segments": [{"from_word": 2, "to_word": 8, "layout": "cutaway", "media": "c2", "zoom": 1.0}],
                   "overlays": [], "music": {"mood": "", "energy": "low"}, "hook": ""}, clips, words, p)
    plan.place_unused(clips, words, p)
    assert sorted(s.media for s in p.segments) == ["c2", "c3"]
    c3 = next(s for s in p.segments if s.media == "c3")
    assert c3.from_word > 10


def test_transcript_retry_without_keyterms():
    from pathlib import Path
    from editor.transcribe import _robust
    calls = []

    def fake(audio, kt):
        calls.append(list(kt))
        n = 5 if kt else 40
        return [{"text": "w", "start": i * 0.5, "end": i * 0.5 + 0.4} for i in range(n)]
    out = _robust(fake, Path("a.flac"), 20.0, ["PS5"])
    assert len(out) == 40 and calls == [["PS5"], []]
    calls.clear()
    _robust(lambda a, kt: calls.append(kt) or [{"text": "w", "start": 19, "end": 19.5}], Path("a.flac"), 20.0, ["x"])
    assert len(calls) == 1  # full coverage -> no retry


def test_several_logos_in_one_card(job, monkeypatch):
    def h(request):
        ok = any(request.url.path.endswith(s) for s in ("/openai.svg", "/claude-color.svg", "/gemini-color.svg"))
        return httpx.Response(200, content=SVG, headers={"content-type": "image/svg+xml"}) if ok else httpx.Response(404)
    monkeypatch.setattr(assets, "client", lambda: httpx.Client(transport=httpx.MockTransport(h)))
    ov = Overlay(id="o1", at_word=1, until_word=2, kind="logo", query="OpenAI, Claude, Gemini, Nosuchbrand")
    new = assets.fetch(job, ov)
    assert [a.kind for a in new] == ["logos", "logo", "logo", "logo"]
    assert new[0].title == "OpenAI + Claude + Gemini" and new[0].width == 3 * 190 + 2 * 50
    from editor import cards
    card = Image.open(cards.make_card(job.dir / new[0].path, job.dir / "c.png", "logos"))
    assert 700 < card.width < 1000 and card.height < 400


def test_generic_ai_gets_several_logos_but_named_brand_does_not():
    f = plan.generic_ai
    assert f("OpenAI", ["best", "AI", "tools"], ["AI", "tools"]) == assets.GENERIC_AI
    assert f("AI", ["AI"], ["AI"]) == assets.GENERIC_AI
    assert f("OpenAI", ["Open", "AI", "ka"], ["AI"]) == "OpenAI"
    assert f("ChatGPT", ["ChatGPT", "best", "AI"], ["AI"]) == "ChatGPT"
    assert f("Groq", ["GROQ", "wala"], ["GROQ"]) == "Groq"
    assert f("PlayStation", ["AI"], ["AI"]) == "PlayStation"


def test_antigravity_json_is_found_despite_extra_output():
    from editor.agy import extract_json
    schema = {"required": ["a", "b"]}
    good = '{"a": 1, "b": {"c": 2}}'
    assert extract_json(good + '\n{"done": true}', schema)["b"] == {"c": 2}
    assert extract_json('Here you go {x}: ```json\n' + good + "\n```", schema)["a"] == 1
    assert extract_json(json.dumps({"status": "SUCCESS", "response": good + "\n\n" + good}), schema)["a"] == 1
    with pytest.raises(ValueError):
        extract_json('{"a": 1}', schema)


def _pick(monkeypatch, *answers):
    """Vision model stub: returns the answers in turn, records the cards it was shown."""
    from editor import picker
    seen, left = [], list(answers)

    def ask(job, cards, quick):
        picker._sheet(job, cards)  # the sheet must render for whatever was downloaded
        seen.append([(c.overlay.id, len(c.options)) for c in cards])
        return {"cards": left.pop(0)}
    monkeypatch.setattr(picker, "_ask", ask)
    return seen


def _plan(kind, query):
    return EditPlan(ranges=[], overlays=[Overlay(id="o1", at_word=1, until_word=2, kind=kind, query=query)])


def test_wrong_image_is_rejected_and_best_comes_first(job, monkeypatch):
    seen = _pick(monkeypatch, [{"id": "o1", "best": [2], "bad": [1], "search": ""}])
    p = _plan("photo", "PS6 leak")
    plan.resolve_assets(job, [], p)
    by_id = {a.id: a for a in assets.load(job)}
    assert seen == [[("o1", 2)]]
    assert [by_id[i].source for i in p.overlays[0].candidates] == ["pexels"]
    assert by_id[p.overlays[0].asset].source == "pexels"


def test_no_fitting_image_searches_again_then_leaves_card_empty(job, monkeypatch):
    seen = _pick(monkeypatch, [{"id": "o1", "best": [], "bad": [1, 2], "search": "better query"}])
    p = _plan("photo", "PS6 leak")
    plan.resolve_assets(job, [], p)   # the second search finds only images already rejected
    assert len(seen) == 1 and p.overlays[0].asset is None and len(p.overlays[0].candidates) == 2


def test_nonsense_or_missing_answer_keeps_search_order(job, monkeypatch):
    _pick(monkeypatch, [{"id": "o9", "best": [1], "bad": [], "search": ""}])
    p = _plan("photo", "PS6 leak")
    plan.resolve_assets(job, [], p)
    assert len(p.overlays[0].candidates) == 2 and p.overlays[0].asset == p.overlays[0].candidates[0]
    _pick(monkeypatch, [{"id": "o1", "best": [9, "x", 2], "bad": [2, 0], "search": ""}])
    from editor import picker
    opts = assets.load(job)
    assert picker.ranked(job, p.overlays[0], opts) == [opts[1], opts[0]]


def test_black_logos_with_different_shapes_are_not_duplicates():
    from PIL import ImageDraw
    a, b = (Image.new("RGBA", (200, 200), (0, 0, 0, 0)) for _ in range(2))
    ImageDraw.Draw(a).ellipse((20, 20, 100, 180), fill="black")
    ImageDraw.Draw(b).rectangle((0, 120, 200, 200), fill="black")
    assert assets._hamming(assets.ahash(a), assets.ahash(b)) > 5


def test_symbol_only_logo_also_comes_with_its_name(job):
    ov = Overlay(id="o1", at_word=1, until_word=2, kind="logo", query="PlayStation")
    new = assets.fetch(job, ov, keep=2)
    assert [a.title for a in new] == ["PlayStation", "PlayStation (symbol + name)"]


def test_white_logos_stay_visible_on_the_white_card(tmp_path):
    from PIL import Image, ImageDraw
    from editor import cards
    white = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    ImageDraw.Draw(white).ellipse((40, 40, 160, 160), fill=(255, 255, 255, 255))
    assert cards.on_white(white).getpixel((100, 100)) == (17, 17, 17, 255)
    assert cards.on_white(white).getpixel((2, 2))[3] == 0
    two = white.copy()
    ImageDraw.Draw(two).rectangle((90, 90, 110, 110), fill=(200, 30, 30, 255))
    assert cards.on_white(two).getpixel((60, 100)) == (255, 255, 255, 255)      # has a colour of its own
    white.save(tmp_path / "w.png")
    card = Image.open(cards.make_card(tmp_path / "w.png", tmp_path / "c.png", "logo"))
    assert card.getpixel((card.width // 2, card.height // 2 - 5))[0] < 40


def test_cards_are_searched_and_judged_side_by_side(job, monkeypatch):
    """Ten cards at once: nobody's images get lost or share an id, and one failing group keeps its search order."""
    import threading

    from editor import picker
    seen, both, lock = [], threading.Barrier(3, timeout=10), threading.Lock()

    def ask(job, cards, quick):
        both.wait()                                 # all three groups are being judged at the same moment
        with lock:
            seen.append([c.overlay.id for c in cards])
        if cards[0].overlay.id == "o5":
            raise RuntimeError("no answer")
        return {"cards": [{"id": c.overlay.id, "best": [2], "bad": [1], "search": ""} for c in cards]}
    monkeypatch.setattr(picker, "_ask", ask)
    p = EditPlan(ranges=[], overlays=[Overlay(id=f"o{i}", at_word=i, until_word=i, kind="photo", query=f"PS6 leak {i}")
                                      for i in range(1, 11)])
    plan.resolve_assets(job, [], p)
    items = {a.id: a for a in assets.load(job)}
    assert sorted(map(len, seen)) == [2, 4, 4]
    assert len(items) == 20 and all((job.dir / a.path).exists() for a in items.values())
    assert len({a.path for a in items.values()}) == 20
    for ov in p.overlays:
        assert items[ov.asset].overlay == ov.id
        assert items[ov.asset].source == ("exa" if ov.id in ("o5", "o6", "o7", "o8") else "pexels")


def test_exa_is_asked_again_when_it_is_too_busy(job, monkeypatch):
    left, naps = [429, 429, 200], []
    monkeypatch.setattr(assets.time, "sleep", naps.append)

    def busy(req):
        if "exa.ai" in req.url.host and (code := left.pop(0)) != 200:
            return httpx.Response(code)
        return handler(req)
    with httpx.Client(transport=httpx.MockTransport(busy)) as http:
        assert assets.search_exa("PS6 leak", http) and naps == [1, 3]
