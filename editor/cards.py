"""Turn an asset image into a ready-to-overlay card PNG (rounded corners, shadow; logos on white)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

# Card limits at final resolution (1080x1920).
MAX_W, MAX_H = 840, 640
RADIUS = 32
SHADOW = 26
LOGO_BOX = 300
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


def logo_row(logos: list[Image.Image]) -> Image.Image:
    """Several logos side by side at equal visual size, on a transparent strip."""
    w = len(logos) * GROUP_BOX + (len(logos) - 1) * GROUP_GAP
    row = Image.new("RGBA", (w, GROUP_BOX), (0, 0, 0, 0))
    for i, img in enumerate(logos):
        img = img.convert("RGBA")
        box = img.getchannel("A").getbbox()
        img = img.crop(box) if box else img
        k = GROUP_BOX / max(img.size)
        img = img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))), Image.LANCZOS)
        x = i * (GROUP_BOX + GROUP_GAP) + (GROUP_BOX - img.width) // 2
        row.alpha_composite(img, (x, (GROUP_BOX - img.height) // 2))
    return row


def make_card(src: Path, dest: Path, kind: str) -> Path:
    img = Image.open(src)
    img.load()
    img = img.convert("RGBA")
    if kind in ("logo", "logos"):
        if kind == "logo":
            img.thumbnail((LOGO_BOX, LOGO_BOX), Image.LANCZOS)
        else:
            img.thumbnail((MAX_W - LOGO_PAD * 2, MAX_H), Image.LANCZOS)
        w, h = img.width + LOGO_PAD * 2, img.height + LOGO_PAD * 2
        card = Image.new("RGBA", (w, h), (255, 255, 255, 255))
        card.alpha_composite(img, (LOGO_PAD, LOGO_PAD))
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
