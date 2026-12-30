"""The caption fonts to choose from: ones that are on this PC, each in the thicknesses it really has.

Fonts differ in how big their letters are at the same size, so every face carries a scale that makes
its capitals as tall as the default font's: "Normal" size looks equally big in all of them."""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from editor.config import settings
from editor.models import Look

DEFAULT, HINDI = "arial", "nirmala"

# id: (name, {thickness: (file, name inside the file, bold flag, index in a .ttc)}, Hindi: "" | "also" | "only")
FONTS: dict[str, tuple[str, dict[int, tuple], str]] = {
    "arial": ("Arial", {400: ("arial.ttf", "Arial"), 700: ("arialbd.ttf", "Arial", True)}, ""),   # 900: the settings' font
    "segoe": ("Segoe UI", {400: ("segoeui.ttf", "Segoe UI"), 600: ("seguisb.ttf", "Segoe UI Semibold"),
                           700: ("segoeuib.ttf", "Segoe UI", True), 900: ("seguibl.ttf", "Segoe UI Black")}, ""),
    "google": ("Google Sans", {400: ("GoogleSans-Regular.ttf", "Google Sans"), 500: ("GoogleSans-Medium.ttf", "Google Sans Medium"),
                               700: ("GoogleSans-Bold.ttf", "Google Sans", True)}, ""),
    "gilroy": ("Gilroy", {800: ("Gilroy ExtraBold.otf", "Gilroy-ExtraBold")}, ""),
    "garet": ("Garet", {300: ("Spacetype - Garet Book.otf", "Garet Book"), 800: ("Spacetype - Garet Heavy.otf", "Garet Heavy")}, ""),
    "montreal": ("Neue Montreal", {400: ("NeueMontreal-Regular.otf", "Neue Montreal"), 700: ("NeueMontreal-Bold.otf", "Neue Montreal", True)}, ""),
    "roboto": ("Roboto", {900: ("Roboto-Black.ttf", "Roboto Black")}, ""),
    "muli": ("Muli", {900: ("Muli Black.ttf", "Muli Black")}, ""),
    "opensans": ("Open Sans", {400: ("OpenSans-Regular.ttf", "Open Sans"), 700: ("OpenSans-Bold.ttf", "Open Sans", True)}, ""),
    "verdana": ("Verdana", {400: ("verdana.ttf", "Verdana"), 700: ("verdanab.ttf", "Verdana", True)}, ""),
    "bebas": ("Bebas Neue", {700: ("BebasNeue-Regular.ttf", "Bebas Neue")}, ""),
    "impact": ("Impact", {900: ("impact.ttf", "Impact")}, ""),
    "franklin": ("Franklin Gothic", {500: ("framd.ttf", "Franklin Gothic Medium"), 700: ("FRADM.TTF", "Franklin Gothic Demi"),
                                     900: ("FRAHV.TTF", "Franklin Gothic Heavy")}, ""),
    "rockwell": ("Rockwell", {400: ("ROCK.TTF", "Rockwell"), 700: ("ROCKB.TTF", "Rockwell", True), 800: ("ROCKEB.TTF", "Rockwell Extra Bold")}, ""),
    "georgia": ("Georgia", {400: ("georgia.ttf", "Georgia"), 700: ("georgiab.ttf", "Georgia", True)}, ""),
    "cooper": ("Cooper Black", {900: ("COOPBL.TTF", "Cooper Black")}, ""),
    "comic": ("Comic Sans", {400: ("comic.ttf", "Comic Sans MS"), 700: ("comicbd.ttf", "Comic Sans MS", True)}, ""),
    "pricedown": ("Pricedown (GTA)", {900: ("pricedow.ttf", "Pricedown")}, ""),
    "kalam": ("Kalam (handwritten)", {300: ("Kalam-Light.ttf", "Kalam Light"), 400: ("Kalam-Regular.ttf", "Kalam"),
                                      700: ("Kalam-Bold.ttf", "Kalam", True)}, "also"),
    "nirmala": ("Nirmala", {400: ("Nirmala.ttc", "Nirmala UI")}, "only"),                              # 700: the settings' Hindi font
    "mangal": ("Mangal", {400: ("mangal.ttf", "Mangal"), 700: ("mangalb.ttf", "Mangal", True)}, "only"),
}
THICKNESS = {300: "Thin", 400: "Normal", 500: "Medium", 600: "Semi-bold", 700: "Bold", 800: "Extra bold", 900: "Heaviest"}


@dataclass(frozen=True)
class Face:
    font: str
    weight: int
    name: str          # what the .ass file calls it
    file: str
    bold: bool = False
    index: int = 0


@lru_cache(maxsize=256)
def _find(file: str) -> str | None:
    for d in ("C:/Windows/Fonts", os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft/Windows/Fonts")):
        p = Path(d) / file      # an absolute file stays as it is
        if p.is_file():
            return p.as_posix()
    return None


def faces(font: str) -> dict[int, Face]:
    """The thicknesses of a font that are on this PC."""
    c = settings().captions
    listed = dict(FONTS[font][1]) if font in FONTS else {}
    if font == DEFAULT:
        listed[900] = (c.font_file, c.font_name)
    elif font == HINDI:
        listed[700] = (c.hindi_font_file, c.hindi_font_name, True, c.hindi_font_index)
    out = {}
    for w, (file, name, *more) in sorted(listed.items()):
        if path := _find(file):
            out[w] = Face(font, w, name, path, *more)
    return out


def face(look: Look, hindi: bool = False) -> Face:
    """The font file for a look: the nearest thickness the font has. Hindi needs a font with its letters."""
    c = settings().captions
    fits = look.font in FONTS and FONTS[look.font][2] in (("also", "only") if hindi else ("", "also"))
    font = look.font if fits else HINDI if hindi else DEFAULT
    have = faces(font) or faces(HINDI if hindi else DEFAULT)
    if not have:
        return Face(HINDI, 700, c.hindi_font_name, c.hindi_font_file, True, c.hindi_font_index) if hindi else Face(DEFAULT, 900, c.font_name, c.font_file)
    return have[min(have, key=lambda w: (abs(w - look.weight), -w))]


@lru_cache(maxsize=256)
def height(file: str, index: int = 0) -> float:
    """Line height of a font in ems, as libass counts it (Windows' own numbers in the OS/2 table,
    which can differ from what Pillow reports). ASS font sizes mean this height."""
    try:
        data = Path(file).read_bytes()
        at = struct.unpack_from(">I", data, 12 + 4 * index)[0] if data[:4] == b"ttcf" else 0
        tables = {data[i:i + 4]: struct.unpack_from(">I", data, i + 8)[0]
                  for i in range(at + 12, at + 12 + 16 * struct.unpack_from(">H", data, at + 4)[0], 16)}
        up, down = struct.unpack_from(">HH", data, tables[b"OS/2"] + 74)
        if up + down:
            return (up + down) / struct.unpack_from(">H", data, tables[b"head"] + 18)[0]
    except (OSError, KeyError, struct.error, ZeroDivisionError):
        pass
    try:
        from PIL import ImageFont
        return sum(ImageFont.truetype(file, 1000, index=index).getmetrics()) / 1000
    except OSError:
        return 1.4


@lru_cache(maxsize=256)
def _letter(file: str, index: int, letter: str) -> float:
    """How tall a letter is at ASS font size 1."""
    from PIL import ImageFont
    try:
        return -ImageFont.truetype(file, 1000, index=index).getbbox(letter, anchor="ls")[1] / 1000 / height(file, index)
    except OSError:
        return 0.0


def scale(f: Face, hindi: bool = False) -> float:
    c = settings().captions
    usual, letter, base = face(Look(font=HINDI if hindi else DEFAULT), hindi), "क" if hindi else "H", c.hindi_font_scale if hindi else 1.0
    a, b = _letter(usual.file, usual.index, letter), _letter(f.file, f.index, letter)
    return base * a / b if a and b else base


def listing() -> list[dict]:
    """For the page. em / hindi_em: the browser's font size for Normal, on a picture 1080 wide."""
    size, out = settings().captions.font_size, []
    for font, (name, _, hindi) in FONTS.items():
        have = faces(font)
        if have:
            out.append({"id": font, "name": name, "hindi": hindi, "default": font == DEFAULT, "weights": [
                {"weight": w, "name": THICKNESS[w], "em": size * scale(f) / height(f.file, f.index),
                 "hindi_em": size * scale(f, True) / height(f.file, f.index) if hindi else None} for w, f in have.items()]})
    return out
