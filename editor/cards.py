"""Turn an asset image into a ready-to-overlay card PNG (rounded corners, shadow; logos on white)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

# Card limits at final resolution (1080x1920).
MAX_W, MAX_H = 840, 640
RADIUS = 32
SHADOW = 26
LOGO_BOX = 300
LOGO_WIDE = 440      # written-out names may be wider than symbols
LOGO_PAD = 56
GROUP_BOX, GROUP_GAP = 190, 50   # each logo in a multi-logo card


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return mask


def _with_shadow(card: Image.Image) -> Image.Image:
    w, h = card.size
    out = Image.new("RGBA", (w + SHADOW * 2, h + SHADOW * 2), (0, 0, 0, 0))
    shadow = Image.new("RGBA", out.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (SHADOW, SHADOW + 10, SHADOW + w, SHADOW + h + 10), radius=RADIUS, fill=(0, 0, 0, 150))
    shadow = shadow.filter(ImageFilter.GaussianBlur(SHADOW / 2))
    out.alpha_composite(shadow)
    out.alpha_composite(card, (SHADOW, SHADOW))
    return out


def on_white(img: Image.Image) -> Image.Image:
    """A logo that is entirely white (Unity's, Apple's) would vanish on the white card: make it dark."""
    img = img.convert("RGBA")
    r, g, b, a = img.split()
    seen = a.point(lambda v: 255 if v > 128 else 0)
    darkest = ImageChops.darker(ImageChops.darker(r, g), b)
    hist = darkest.histogram(seen)
    n = sum(hist)
    if not n or sum(hist[225:]) < 0.99 * n:
        return img
    dark = Image.new("RGBA", img.size, (17, 17, 17, 255))
    dark.putalpha(a)
    return dark


def logo_row(logos: list[Image.Image]) -> Image.Image:
    """Several logos side by side at equal visual size, on a transparent strip."""
    w = len(logos) * GROUP_BOX + (len(logos) - 1) * GROUP_GAP
    row = Image.new("RGBA", (w, GROUP_BOX), (0, 0, 0, 0))
    for i, img in enumerate(logos):
        img = on_white(img)
        box = img.getchannel("A").getbbox()
        img = img.crop(box) if box else img
        k = GROUP_BOX / max(img.size)
        img = img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))), Image.LANCZOS)
        x = i * (GROUP_BOX + GROUP_GAP) + (GROUP_BOX - img.width) // 2
        row.alpha_composite(img, (x, (GROUP_BOX - img.height) // 2))
    return row


def name_image(name: str) -> Image.Image:
    """A brand name in plain dark type, for logos that only come as a symbol."""
    font = None
    for f in ("C:/Windows/Fonts/seguisb.ttf", "C:/Windows/Fonts/arialbd.ttf"):
        if Path(f).exists():
            font = ImageFont.truetype(f, 120)
            break
    font = font or ImageFont.load_default(120)
    x0, y0, x1, y1 = font.getbbox(name)
    img = Image.new("RGBA", (x1 - x0 + 4, y1 - y0 + 4), (0, 0, 0, 0))
    ImageDraw.Draw(img).text((2 - x0, 2 - y0), name, font=font, fill=(17, 17, 17, 255))
    return img


def lockup(symbol: Image.Image, name: Image.Image) -> Image.Image:
    """Symbol above its written name, on a transparent background."""
    def fit(img: Image.Image, w: int, h: int) -> Image.Image:
        img = on_white(img)
        img = img.crop(img.getchannel("A").getbbox() or (0, 0, *img.size))
        k = min(w / img.width, h / img.height)
        return img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))), Image.LANCZOS)
    s, n = fit(symbol, 420, 300), fit(name, 520, 110)
    out = Image.new("RGBA", (max(s.width, n.width), s.height + 56 + n.height), (0, 0, 0, 0))
    out.alpha_composite(s, ((out.width - s.width) // 2, 0))
    out.alpha_composite(n, ((out.width - n.width) // 2, s.height + 56))
    return out


def make_card(src: Path, dest: Path, kind: str) -> Path:
    img = Image.open(src)
    img.load()
    img = img.convert("RGBA")
    if kind in ("logo", "logos"):
        if kind == "logo":
            img.thumbnail((LOGO_WIDE, LOGO_BOX), Image.LANCZOS)
        else:
            img.thumbnail((MAX_W - LOGO_PAD * 2, MAX_H), Image.LANCZOS)
        w, h = img.width + LOGO_PAD * 2, img.height + LOGO_PAD * 2
        card = Image.new("RGBA", (w, h), (255, 255, 255, 255))
        card.alpha_composite(on_white(img), (LOGO_PAD, LOGO_PAD))
    else:
        img.thumbnail((MAX_W, MAX_H), Image.LANCZOS)
        card = Image.new("RGBA", img.size, (255, 255, 255, 255))  # flatten transparency on white
        card.alpha_composite(img)
    card.putalpha(_rounded_mask(card.size, RADIUS))
    out = _with_shadow(card)
    dest.parent.mkdir(parents=True, exist_ok=True)
    out.save(dest, "PNG")
    return dest


def circle_mask(size: int, dest: Path) -> Path:
    """White disc on black, for the facecam bubble."""
    m = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(m).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    m = m.resize((size, size), Image.LANCZOS)
    dest.parent.mkdir(parents=True, exist_ok=True)
    m.save(dest)
    return dest


def ring(size: int, width: int, dest: Path) -> Path:
    """Transparent PNG with a white ring around the bubble."""
    big = size * 4
    m = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    ImageDraw.Draw(m).ellipse((0, 0, big - 1, big - 1), outline=(255, 255, 255, 255), width=width * 4)
    m = m.resize((size, size), Image.LANCZOS)
    dest.parent.mkdir(parents=True, exist_ok=True)
    m.save(dest)
    return dest
