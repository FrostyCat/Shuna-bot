"""Legend day image card (dark theme) rendered with Pillow.

Pure rendering: `render_legend_card(LegendCardData) -> io.BytesIO` (PNG). No DB / network access.

Fonts: the Latin UI font (Noto Sans, OFL) ships in assets/fonts. Pillow has no automatic
font fallback, so every string is split into runs by glyph coverage (fontTools cmap) across
a fallback chain of bundled + system fonts (Noto CJK / Arabic / Thai / symbols / emoji on
Ubuntu, Malgun / Yu Gothic / YaHei / Leelawadee / Segoe on Windows). Characters no font
covers are dropped instead of being drawn as tofu boxes.

Shaping: when Pillow's libraqm is usable (features.check("raqm"); the Linux wheels bundle it
and only need libfribidi0 from apt) every left-to-right run is laid out with RAQM, which
gives correct Thai tone-mark stacking, Indic conjuncts/matras and combining-mark placement.
Right-to-left text (Arabic/Hebrew) is shaped with arabic_reshaper + python-bidi (optional
deps) and drawn with the BASIC layout, so the run order is decided in one place. Without
raqm everything uses BASIC with a small Thai fix (tone marks above an upper vowel are
raised by hand). Emoji are drawn in colour from a COLR/CBDT font rendered at its native size
and scaled down.
"""
from __future__ import annotations

import glob
import io
import math
import os
import sys
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

try:
    from PIL import features as _features
    HAS_RAQM = bool(_features.check("raqm"))
except Exception:
    HAS_RAQM = False

try:
    import arabic_reshaper
    from bidi import get_display as _bidi_get_display
except Exception:  # optional: without it RTL names are drawn in logical order
    arabic_reshaper = None
    _bidi_get_display = None

try:
    from fontTools.ttLib import TTFont
except Exception:
    TTFont = None


# --------------------------------------------------------------------------- data

@dataclass
class LegendCardRow:
    name: str
    stars: int
    destruction: int
    trophies: int
    tag: str | None = None               # shown instead of the name when nothing in it is drawable


@dataclass
class LegendCardData:
    name: str
    tag: str
    day_label: str                       # "Today" / "Yesterday" / "3 days ago"
    day_date: str                        # "Tue, Dec 1, 2026"
    is_finished: bool                    # day_offset < 0
    attacks: list[LegendCardRow] = field(default_factory=list)   # chronological, max 8
    defenses: list[LegendCardRow] = field(default_factory=list)  # chronological, max 8
    filled_count: int = 0                # missing defenses auto-filled by the game (finished days)
    filled_per_slot: int = 0             # trophies per filled slot (<= 0)
    rank: int | None = None
    rank_start: int | None = None        # rank snapshot taken at the legend day reset
    start_trophies: int | None = None    # trophies at the start of the legend day
    end_trophies: int | None = None      # "Now" for today, "End of day" for finished days
    tracked_since: str | None = None


# --------------------------------------------------------------------------- palette / geometry

BG = (26, 27, 30)
PANEL = (43, 45, 49)
ROW = (49, 51, 56)
ROW_EMPTY = (37, 38, 42)
TEXT = (242, 243, 245)
MUTED = (181, 186, 193)
DIM = (140, 144, 152)
GOLD = (240, 178, 50)
GOLD_DARK = (176, 120, 20)
GREEN = (87, 242, 135)
RED = (237, 66, 69)                 # accents (bars, arrows)
TEXT_RED = (255, 123, 123)          # negative numbers (readable on the red-tinted rows)
STAR_EMPTY = (64, 66, 73)
STAR_EMPTY_EDGE = (140, 144, 152)
BURGUNDY_TOP = (122, 34, 52)
BURGUNDY_BOTTOM = (70, 18, 31)
BANNER_SUB = (236, 204, 212)        # secondary text on the burgundy banner
NET_POS = (180, 255, 200)
NET_NEG = (255, 170, 170)

W = 1100          # output width (px)
SS = 2            # supersampling factor for anti-aliased shapes
PAD = 24
GAP = 16
ROW_H = 62
ROW_GAP = 8
SLOTS = 8
EMPTY_PANEL_H = 120

_HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(os.path.dirname(_HERE), "assets", "fonts")

_BUNDLED = {
    "regular": os.path.join(FONT_DIR, "NotoSans-Regular.ttf"),
    "bold": os.path.join(FONT_DIR, "NotoSans-Bold.ttf"),
    "black": os.path.join(FONT_DIR, "NotoSans-ExtraBold.ttf"),
}

_WIN = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
_NOTO_TT = "/usr/share/fonts/truetype/noto"
_NOTO_OT = "/usr/share/fonts/opentype/noto"

# (path, ttc index) candidates in priority order, per weight. Missing files are skipped.
_SYSTEM_BOLD = [
    (f"{_NOTO_OT}/NotoSansCJK-Bold.ttc", 0),
    (f"{_NOTO_TT}/NotoSansArabic-Bold.ttf", 0),
    (f"{_NOTO_TT}/NotoSansThai-Bold.ttf", 0),
    (f"{_NOTO_TT}/NotoSansHebrew-Bold.ttf", 0),
    (os.path.join(_WIN, "segoeuib.ttf"), 0),
    (os.path.join(_WIN, "malgunbd.ttf"), 0),
    (os.path.join(_WIN, "YuGothB.ttc"), 0),
    (os.path.join(_WIN, "msyhbd.ttc"), 0),
    (os.path.join(_WIN, "LeelaUIb.ttf"), 0),
    (os.path.join(_WIN, "tahomabd.ttf"), 0),
    (os.path.join(_WIN, "Nirmala.ttc"), 1),
]
_SYSTEM_REGULAR = [
    (f"{_NOTO_OT}/NotoSansCJK-Regular.ttc", 0),
    (f"{_NOTO_TT}/NotoSansArabic-Regular.ttf", 0),
    (f"{_NOTO_TT}/NotoSansThai-Regular.ttf", 0),
    (f"{_NOTO_TT}/NotoSansHebrew-Regular.ttf", 0),
    (os.path.join(_WIN, "segoeui.ttf"), 0),
    (os.path.join(_WIN, "malgun.ttf"), 0),
    (os.path.join(_WIN, "YuGothM.ttc"), 0),
    (os.path.join(_WIN, "msyh.ttc"), 0),
    (os.path.join(_WIN, "LeelawUI.ttf"), 0),
    (os.path.join(_WIN, "tahoma.ttf"), 0),
    (os.path.join(_WIN, "Nirmala.ttc"), 0),
]
# Wide-coverage tail shared by all weights (other scripts, symbols, last resorts).
_SYSTEM_TAIL = [
    *[(p, 0) for p in sorted(glob.glob(f"{_NOTO_TT}/NotoSans*-Bold.ttf"))
      if not any(x in os.path.basename(p) for x in ("Mono", "Display", "UI-"))],
    (f"{_NOTO_TT}/NotoSansSymbols-Regular.ttf", 0),
    (f"{_NOTO_TT}/NotoSansSymbols2-Regular.ttf", 0),
    (f"{_NOTO_TT}/NotoSansMath-Regular.ttf", 0),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 0),
    (os.path.join(_WIN, "seguisym.ttf"), 0),
    (os.path.join(_WIN, "arialuni.ttf"), 0),
    (os.path.join(_WIN, "simsun.ttc"), 0),
]
_EMOJI = [
    ("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf", 0),
    (os.path.join(_WIN, "seguiemj.ttf"), 0),
]
EMOJI_NATIVE_SIZE = 109  # NotoColorEmoji (CBDT) only rasterises at its bitmap strike size


# --------------------------------------------------------------------------- font coverage

@lru_cache(maxsize=None)
def _cmap(path: str, index: int) -> frozenset[int]:
    if TTFont is None:
        return frozenset()
    try:
        f = TTFont(path, fontNumber=index, lazy=True)
        cmap = f.getBestCmap() or {}
        f.close()
        return frozenset(cmap)
    except Exception:
        return frozenset()


@lru_cache(maxsize=None)
def _font(path: str, index: int, size: int, shaped: bool = False) -> ImageFont.FreeTypeFont:
    layout = ImageFont.Layout.RAQM if shaped else ImageFont.Layout.BASIC
    return ImageFont.truetype(path, size, index=index, layout_engine=layout)


def _chain(weight: str) -> list[tuple[str, int]]:
    system = _SYSTEM_REGULAR if weight == "regular" else _SYSTEM_BOLD
    out = [(_BUNDLED[weight], 0)]
    if weight == "black":
        out.append((_BUNDLED["bold"], 0))
    out += system + _SYSTEM_TAIL
    seen, result = set(), []
    for p, i in out:
        if (p, i) not in seen and os.path.exists(p):
            seen.add((p, i))
            result.append((p, i))
    return result


@lru_cache(maxsize=None)
def _emoji_font() -> tuple[str, int] | None:
    for p, i in _EMOJI:
        if os.path.exists(p):
            return p, i
    return None


_RTL_RANGES = ((0x0590, 0x08FF), (0xFB1D, 0xFDFF), (0xFE70, 0xFEFF))


def _is_rtl(cp: int) -> bool:
    return any(a <= cp <= b for a, b in _RTL_RANGES)


# BMP code points whose default presentation is emoji (Emoji_Presentation=Yes).
_BMP_EMOJI = frozenset([
    0x231A, 0x231B, 0x23E9, 0x23EA, 0x23EB, 0x23EC, 0x23F0, 0x23F3, 0x25FD, 0x25FE, 0x2614, 0x2615,
    *range(0x2648, 0x2654), 0x267F, 0x2693, 0x26A1, 0x26AA, 0x26AB, 0x26BD, 0x26BE, 0x26C4, 0x26C5,
    0x26CE, 0x26D4, 0x26EA, 0x26F2, 0x26F3, 0x26F5, 0x26FA, 0x26FD, 0x2705, 0x270A, 0x270B, 0x2728,
    0x274C, 0x274E, 0x2753, 0x2754, 0x2755, 0x2757, 0x2795, 0x2796, 0x2797, 0x27B0, 0x27BF, 0x2B1B,
    0x2B1C, 0x2B50, 0x2B55,
])


def _is_emoji(cp: int) -> bool:
    return 0x1F000 <= cp <= 0x1FAFF or cp in _BMP_EMOJI


@lru_cache(maxsize=4096)
def _pick_font(cp: int, weight: str, prefer_emoji: bool) -> tuple[str, int] | None:
    """Returns (path, index) of the first font covering cp; ('EMOJI', 0) for the colour emoji font."""
    emoji = _emoji_font()
    if emoji and (prefer_emoji or _is_emoji(cp)) and cp in _cmap(*emoji):
        return ("EMOJI", 0)
    for p, i in _chain(weight):
        if cp in _cmap(p, i):
            return (p, i)
    if emoji and cp in _cmap(*emoji):
        return ("EMOJI", 0)
    return None


# --------------------------------------------------------------------------- text shaping / runs

_DROP_CATEGORIES = {"Cc", "Cf", "Co", "Cs", "Cn"}

# Thai: tone marks that stack above an upper vowel (BASIC layout has no mark-to-mark positioning).
_THAI_TONES = frozenset(range(0x0E48, 0x0E4D))
_THAI_UPPER_VOWELS = frozenset([0x0E31, 0x0E34, 0x0E35, 0x0E36, 0x0E37, 0x0E47])
_THAI_LEADING_VOWELS = frozenset(range(0x0E40, 0x0E45))


def _clean(text: str) -> list[tuple[str, bool]]:
    """Cleans a string and returns [(char, prefer_emoji)] in logical order."""
    text = unicodedata.normalize("NFC", text or "")
    chars: list[tuple[str, bool]] = []
    for ch in text:
        cp = ord(ch)
        if cp == 0xFE0F and chars:          # emoji presentation selector -> mark previous char
            chars[-1] = (chars[-1][0], True)
            continue
        if 0x1F3FB <= cp <= 0x1F3FF:        # skin-tone modifiers (no ZWJ/ligature support)
            continue
        if unicodedata.category(ch) in _DROP_CATEGORIES or 0xFE00 <= cp <= 0xFE0F:
            continue
        chars.append((ch, False))
    return chars


def _visual(chars: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    """Arabic shaping + bidi reordering (logical -> visual order) when RTL text is present."""
    if any(_is_rtl(ord(c)) for c, _ in chars) and arabic_reshaper and _bidi_get_display:
        try:
            emoji_pref = {c for c, pref in chars if pref}   # keep VS16 choices across reordering
            s = "".join(c for c, _ in chars)
            s = _bidi_get_display(arabic_reshaper.reshape(s))
            chars = [(c, _is_emoji(ord(c)) or c in emoji_pref) for c in s]
        except Exception:
            pass
    return chars


def _is_cut_point(chars: list[tuple[str, bool]], n: int) -> bool:
    """True when chars[:n] ends on a grapheme-cluster boundary (safe place to truncate)."""
    if n <= 0 or n >= len(chars):
        return True
    nxt, prev = chars[n][0], chars[n - 1][0]
    if unicodedata.category(nxt).startswith("M"):           # combining mark / matra belongs to prev
        return False
    if unicodedata.combining(prev) == 9:                     # virama: conjunct continues
        return False
    if ord(prev) in _THAI_LEADING_VOWELS:                    # Thai leading vowel needs its consonant
        return False
    if 0x1F1E6 <= ord(prev) <= 0x1F1FF:                       # don't split a flag pair
        ri = sum(1 for c, _ in chars[:n] if 0x1F1E6 <= ord(c) <= 0x1F1FF)
        if ri % 2:
            return False
    return True


@dataclass
class _Run:
    text: str
    font_key: tuple[str, int]

    @property
    def shaped(self) -> bool:
        """RAQM for LTR runs when available; RTL runs are already reshaped + reordered."""
        return HAS_RAQM and self.font_key[0] != "EMOJI" and not any(_is_rtl(ord(c)) for c in self.text)


def _runs(chars: list[tuple[str, bool]], weight: str) -> list[_Run]:
    runs: list[_Run] = []
    for ch, pref in chars:
        if ch.isspace():
            key = runs[-1].font_key if runs and runs[-1].font_key[0] != "EMOJI" else (_BUNDLED[weight], 0)
            ch = " "
        else:
            key = _pick_font(ord(ch), weight, pref)
            if key is None:
                continue  # nothing can draw it: drop rather than tofu
        if runs and runs[-1].font_key == key:
            runs[-1].text += ch
        else:
            runs.append(_Run(ch, key))
    return runs


def _has_visible(runs: list[_Run]) -> bool:
    return any(r.text.strip() for r in runs)


class TextRenderer:
    """Draws multi-font text runs on a supersampled canvas."""

    def __init__(self, img: Image.Image, scale: int):
        self.img = img
        self.draw = ImageDraw.Draw(img)
        self.s = scale

    def _font_for(self, run: _Run, size: int) -> ImageFont.FreeTypeFont:
        return _font(run.font_key[0], run.font_key[1], size * self.s, run.shaped)

    def _emoji_glyph(self, ch: str, size: int) -> Image.Image | None:
        return _emoji_bitmap(ch, size * self.s)

    def _run_width(self, run: _Run, size: int) -> float:
        if run.font_key[0] == "EMOJI":
            w = 0.0
            for ch in run.text:
                g = self._emoji_glyph(ch, size)
                w += (g.width if g else 0) + size * self.s * 0.06
            return w
        font = self._font_for(run, size)
        if run.shaped:
            return font.getlength(run.text, direction="ltr")
        return font.getlength(run.text)

    def _layout(self, chars, size, weight):
        runs = _runs(_visual(chars), weight)
        return runs, sum(self._run_width(r, size) for r in runs)

    def measure(self, text: str, size: int, weight: str = "bold") -> float:
        """Width in design (unscaled) px."""
        return self._layout(_clean(text), size, weight)[1] / self.s

    def _fit(self, chars, size, weight, max_w):
        runs, width = self._layout(chars, size, weight)
        if max_w is None or width <= max_w * self.s:
            return runs, width
        # Truncate in logical order (so RTL names keep their beginning) at grapheme boundaries;
        # bidi places the ellipsis.
        n = len(chars)
        while n > 0:
            n -= 1
            if not _is_cut_point(chars, n):
                continue
            cut = list(chars[:n])
            while cut and cut[-1][0].isspace():
                cut.pop()
            if not cut:
                continue
            runs, width = self._layout(cut + [("…", False)], size, weight)
            if width <= max_w * self.s:
                return runs, width
        return self._layout([("…", False)], size, weight)

    def text(self, x: float, baseline: float, text: str, size: int, fill, weight: str = "bold",
             align: str = "left", max_w: float | None = None, fallback: str | None = "?") -> float:
        """Draws text with its baseline at `baseline`; returns drawn width (design px).

        When nothing visible can be drawn (blank, control-only or unsupported glyphs only),
        `fallback` (e.g. the player tag, else '?') is drawn instead."""
        chars = _clean(text)
        runs, width = self._fit(chars, size, weight, max_w)
        if not _has_visible(runs) and fallback:
            for alt in (fallback, "?"):
                runs, width = self._fit(_clean(alt), size, weight, max_w)
                if _has_visible(runs):
                    break
        s = self.s
        if align == "right":
            cx = x * s - width
        elif align == "center":
            cx = x * s - width / 2
        else:
            cx = x * s
        by = baseline * s
        for run in runs:
            if run.font_key[0] == "EMOJI":
                for ch in run.text:
                    g = self._emoji_glyph(ch, size)
                    if g is None:
                        continue
                    top = int(by - size * s * 0.86)
                    self.img.paste(g, (int(cx), top), g)
                    cx += g.width + size * s * 0.06
                continue
            font = self._font_for(run, size)
            if run.shaped:
                self.draw.text((cx, by), run.text, font=font, fill=fill, anchor="ls", direction="ltr")
                cx += font.getlength(run.text, direction="ltr")
            else:
                self._draw_basic(font, cx, by, run.text, fill, size)
                cx += font.getlength(run.text)
        return width / s

    def _draw_basic(self, font, cx, by, text, fill, size):
        """BASIC layout draw; raises Thai tone marks that sit on an upper vowel (no GPOS)."""
        raised = [i for i, c in enumerate(text)
                  if ord(c) in _THAI_TONES and i > 0 and ord(text[i - 1]) in _THAI_UPPER_VOWELS]
        if not raised:
            self.draw.text((cx, by), text, font=font, fill=fill, anchor="ls")
            return
        base = "".join(c for i, c in enumerate(text) if i not in raised)
        self.draw.text((cx, by), base, font=font, fill=fill, anchor="ls")
        lift = size * self.s * 0.27
        for i in raised:
            prefix = "".join(c for j, c in enumerate(text[:i]) if j not in raised)
            self.draw.text((cx + font.getlength(prefix), by - lift), text[i], font=font, fill=fill, anchor="ls")


@lru_cache(maxsize=256)
def _emoji_bitmap(ch: str, px: int) -> Image.Image | None:
    emoji = _emoji_font()
    if not emoji:
        return None
    try:
        font = ImageFont.truetype(emoji[0], EMOJI_NATIVE_SIZE, index=emoji[1],
                                  layout_engine=ImageFont.Layout.BASIC)
        n = EMOJI_NATIVE_SIZE
        canvas = Image.new("RGBA", (n * 2, n * 2), (0, 0, 0, 0))
        ImageDraw.Draw(canvas).text((n // 2, n // 2), ch, font=font, embedded_color=True)
        bbox = canvas.getbbox()
        if not bbox:
            return None
        glyph = canvas.crop(bbox)
        target_h = max(1, int(px * 0.92))
        ratio = target_h / glyph.height
        return glyph.resize((max(1, int(glyph.width * ratio)), target_h), Image.LANCZOS)
    except Exception:
        return None


# --------------------------------------------------------------------------- shapes

def _rr(draw: ImageDraw.ImageDraw, box, r, fill, s: int, outline=None, width: int = 0):
    x0, y0, x1, y1 = box
    draw.rounded_rectangle((x0 * s, y0 * s, x1 * s, y1 * s), radius=r * s, fill=fill,
                           outline=outline, width=width * s)


def _star(draw: ImageDraw.ImageDraw, cx, cy, r, filled: bool, s: int):
    pts = []
    for k in range(10):
        ang = -math.pi / 2 + k * math.pi / 5
        rad = r if k % 2 == 0 else r * 0.47
        pts.append(((cx + rad * math.cos(ang)) * s, (cy + rad * math.sin(ang)) * s))
    if filled:
        draw.polygon(pts, fill=GOLD, outline=GOLD_DARK, width=max(1, int(1.2 * s)))
    else:
        draw.polygon(pts, fill=STAR_EMPTY, outline=STAR_EMPTY_EDGE, width=max(2, round(1.5 * s)))


def _trophy(draw: ImageDraw.ImageDraw, x, y, h, s: int, color=GOLD):
    """Simple trophy cup drawn from primitives; (x, y) = top-left, h = height."""
    def P(px, py):
        return ((x + px * h) * s, (y + py * h) * s)

    w = max(1, int(h * 0.09 * s))
    # handles
    draw.arc((*P(0.02, 0.10), *P(0.40, 0.50)), 90, 270, fill=color, width=w)
    draw.arc((*P(0.60, 0.10), *P(0.98, 0.50)), 270, 90, fill=color, width=w)
    # bowl
    draw.rectangle((*P(0.20, 0.04), *P(0.80, 0.22)), fill=color)
    draw.chord((*P(0.20, -0.20), *P(0.80, 0.64)), 0, 180, fill=color)
    # stem + base
    draw.rectangle((*P(0.45, 0.60), *P(0.55, 0.78)), fill=color)
    draw.rounded_rectangle((*P(0.28, 0.76), *P(0.72, 0.96)), radius=0.05 * h * s, fill=color)
    # shine
    draw.line((*P(0.32, 0.12), *P(0.34, 0.40)), fill=(255, 226, 150), width=max(1, int(h * 0.05 * s)))


def _vgradient(size, top, bottom) -> Image.Image:
    w, h = size
    grad = Image.new("RGB", (1, h))
    for yy in range(h):
        t = yy / max(1, h - 1)
        grad.putpixel((0, yy), tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)))
    return grad.resize((w, h))


def _blend(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _signed(n: int) -> str:
    return f"+{n}" if n > 0 else (f"−{abs(n)}" if n < 0 else "0")


def _trophy_color(n: int):
    return GREEN if n > 0 else (TEXT_RED if n < 0 else MUTED)


# --------------------------------------------------------------------------- render

def render_legend_card(d: LegendCardData) -> io.BytesIO:
    s = SS
    attacks = list(d.attacks[-SLOTS:])
    defenses = list(d.defenses[-SLOTS:])
    filled_count = min(d.filled_count, SLOTS - len(defenses)) if d.is_finished else 0
    filled_total = filled_count * d.filled_per_slot
    atk_total = sum(a.trophies for a in attacks)
    def_total = sum(x.trophies for x in defenses) + filled_total
    net = atk_total + def_total
    avg_stars = (sum(a.stars for a in attacks) / len(attacks)) if attacks else 0.0
    no_battles = not attacks and not defenses and not filled_count

    header_h = 112
    banner_h = 182
    rows_h = EMPTY_PANEL_H if no_battles else SLOTS * ROW_H + (SLOTS - 1) * ROW_GAP
    footer_h = 46
    H = PAD + header_h + GAP + banner_h + GAP + rows_h + 12 + footer_h

    img = Image.new("RGB", (W * s, H * s), BG)
    draw = ImageDraw.Draw(img)
    tr = TextRenderer(img, s)
    inner_l, inner_r = PAD, W - PAD

    # ---------------- header
    y0 = PAD
    _rr(draw, (inner_l, y0, inner_r, y0 + header_h), 16, PANEL, s)
    x = inner_l + 24
    line1 = y0 + 42
    cx = x
    if d.rank is not None:
        rank_txt = f"#{d.rank}"
        rw = tr.measure(rank_txt, 24, "bold")
        _rr(draw, (x, y0 + 15, x + rw + 24, y0 + 51), 9, (30, 31, 34), s)
        tr.text(x + 12, line1, rank_txt, 24, TEXT, "bold")
        cx = x + rw + 36
        if d.rank_start is not None and d.rank_start != d.rank:
            change = d.rank_start - d.rank      # positive = climbed
            up = change > 0
            col = GREEN if up else RED
            ax, ay = cx + 8, line1 - 9
            if up:
                tri = [(ax - 8, ay + 6), (ax + 8, ay + 6), (ax, ay - 7)]
            else:
                tri = [(ax - 8, ay - 6), (ax + 8, ay - 6), (ax, ay + 7)]
            draw.polygon([(px * s, py * s) for px, py in tri], fill=col)
            cx += 22
            cx += tr.text(cx, line1, f"{abs(change)}", 22, GREEN if up else TEXT_RED, "bold") + 8
            cx += tr.text(cx, line1, f"from #{d.rank_start}", 20, MUTED, "regular") + 18
    tr.text(cx, line1, d.tag, 24, MUTED, "regular")

    # trophy stat boxes (right side)
    stats = []
    if d.start_trophies is not None:
        stats.append(("START OF DAY", d.start_trophies))
    if d.end_trophies is not None:
        stats.append(("END OF DAY" if d.is_finished else "NOW", d.end_trophies))
    box_w = 170
    bx = inner_r - 16 - box_w * len(stats) - 10 * max(0, len(stats) - 1)
    name_max = (bx - 20 if stats else inner_r - 24) - x
    tr.text(x, y0 + 94, d.name, 38, TEXT, "black", max_w=name_max, fallback=d.tag)
    for label, val in stats:
        _rr(draw, (bx, y0 + 14, bx + box_w, y0 + header_h - 14), 12, (30, 31, 34), s)
        tr.text(bx + box_w / 2, y0 + 42, label, 16, MUTED, "bold", align="center")
        vw = tr.measure(str(val), 32, "black")
        tot = vw + 8 + 26
        vx = bx + (box_w - tot) / 2
        tr.text(vx, y0 + 82, str(val), 32, TEXT, "black")
        _trophy(draw, vx + vw + 8, y0 + 56, 27, s)
        bx += box_w + 10

    # ---------------- banner
    y1 = y0 + header_h + GAP
    grad = _vgradient(((inner_r - inner_l) * s, banner_h * s), BURGUNDY_TOP, BURGUNDY_BOTTOM)
    mask = Image.new("L", grad.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, grad.size[0] - 1, grad.size[1] - 1), radius=16 * s, fill=255)
    img.paste(grad, (inner_l * s, y1 * s), mask)
    # subtle diagonal texture
    tex = Image.new("RGBA", grad.size, (0, 0, 0, 0))
    td = ImageDraw.Draw(tex)
    step = 46 * s
    for k in range(-grad.size[1], grad.size[0], step):
        td.line((k, 0, k + grad.size[1], grad.size[1]), fill=(255, 255, 255, 10), width=2 * s)
        td.line((k + grad.size[1], 0, k, grad.size[1]), fill=(0, 0, 0, 18), width=2 * s)
    tex_mask = Image.new("L", grad.size, 0)
    tex_mask.paste(tex.getchannel("A"), (0, 0), mask)
    img.paste(tex.convert("RGB"), (inner_l * s, y1 * s), tex_mask)

    bl = inner_l + 26
    tr.text(bl, y1 + 48, d.day_label.upper() if d.day_label else "", 30, TEXT, "black")
    tr.text(bl, y1 + 80, d.day_date, 22, BANNER_SUB, "regular")
    # big net
    net_txt = _signed(net)
    nw = tr.measure(net_txt, 58, "black")
    right = inner_r - 30
    _trophy(draw, right - 46, y1 + 22, 50, s)
    net_col = NET_POS if net > 0 else (NET_NEG if net < 0 else TEXT)
    tr.text(right - 46 - 12, y1 + 72, net_txt, 58, net_col, "black", align="right")
    tr.text(right - 46 - 12 - nw - 16, y1 + 68, "NET", 20, BANNER_SUB, "bold", align="right")

    # sub panels: attacks / defenses
    col_w = (inner_r - inner_l - GAP) / 2
    sub_y0, sub_y1 = y1 + 100, y1 + banner_h - 14
    sub_base = sub_y0 + 44
    for ci in range(2):
        cx0 = inner_l + 14 + ci * (col_w + GAP)
        cx1 = (inner_l + col_w - 6) if ci == 0 else (inner_r - 14)
        _rr(draw, (cx0, sub_y0, cx1, sub_y1), 12, (40, 10, 18), s)
        lx = cx0 + 18
        if ci == 0:
            lx += tr.text(lx, sub_base, "Attacks", 24, TEXT, "bold") + 12
            lx += tr.text(lx, sub_base, f"{len(attacks)}/8", 22, BANNER_SUB, "bold") + 14
            if attacks:
                _star(draw, lx + 10, sub_base - 8, 10, True, s)
                tr.text(lx + 24, sub_base, f"{avg_stars:.2f} avg", 22, BANNER_SUB, "bold")
            val = atk_total
        else:
            lx += tr.text(lx, sub_base, "Defenses", 24, TEXT, "bold") + 12
            cnt = f"{len(defenses)}/8"
            if filled_count:
                cnt = f"{len(defenses)}+{filled_count} filled"
            tr.text(lx, sub_base, cnt, 22, BANNER_SUB, "bold")
            val = def_total
        _trophy(draw, cx1 - 18 - 26, sub_base - 25, 28, s)
        tr.text(cx1 - 18 - 26 - 8, sub_base + 1, _signed(val), 30, _trophy_color(val) if val else TEXT, "black",
                align="right")

    # ---------------- rows
    y2 = y1 + banner_h + GAP
    if no_battles:
        _rr(draw, (inner_l, y2, inner_r, y2 + EMPTY_PANEL_H), 14, ROW_EMPTY, s)
        msg = "No battles this legend day" if d.is_finished else "No battles yet this legend day"
        tr.text(W / 2, y2 + EMPTY_PANEL_H / 2 + 9, msg, 24, MUTED, "bold", align="center")
    for ci, (items, is_attack) in enumerate(((attacks, True), (defenses, False))):
        if no_battles:
            break
        cx0 = inner_l + ci * (col_w + GAP)
        cx1 = cx0 + col_w
        for slot in range(SLOTS):
            ry0 = y2 + slot * (ROW_H + ROW_GAP)
            ry1 = ry0 + ROW_H
            base = ry0 + ROW_H / 2 + 10
            if slot < len(items):
                r = items[slot]
                three = r.stars >= 3
                color = ROW
                if three:
                    color = _blend(ROW, GOLD, 0.22) if is_attack else _blend(ROW, RED, 0.16)
                _rr(draw, (cx0, ry0, cx1, ry1), 12, color, s)
                if three:
                    accent = GOLD if is_attack else RED
                    draw.rounded_rectangle((cx0 * s, ry0 * s, (cx0 + 6) * s, ry1 * s), radius=3 * s, fill=accent)
                # right to left: trophies, stars, percent, name
                right = cx1 - 16
                tr.text(right, base, _signed(r.trophies), 28, _trophy_color(r.trophies), "black", align="right")
                right -= 62
                star_r = 12.5
                for k in range(3):
                    scx = right - (2 - k) * 28 - star_r
                    _star(draw, scx, ry0 + ROW_H / 2, star_r, k < r.stars, s)
                right -= 3 * 28 + 10
                tr.text(right, base - 1, f"{r.destruction}%", 24, TEXT if r.destruction == 100 else MUTED,
                        "bold", align="right")
                right -= 72
                tr.text(cx0 + 20, base, r.name, 26, TEXT, "bold", max_w=right - (cx0 + 20) - 6,
                        fallback=r.tag or "?")
            elif not is_attack and slot < len(items) + filled_count:
                _rr(draw, (cx0, ry0, cx1, ry1), 12, ROW_EMPTY, s, outline=(78, 80, 88), width=1)
                lw = tr.text(cx0 + 20, base, "Auto-filled", 24, MUTED, "bold")
                hint = "(day avg)" if defenses else "(estimate)"
                tr.text(cx0 + 20 + lw + 12, base - 1, hint, 21, DIM, "regular")
                tr.text(cx1 - 16, base, _signed(d.filled_per_slot), 28, _trophy_color(d.filled_per_slot),
                        "black", align="right")
            else:
                _rr(draw, (cx0, ry0, cx1, ry1), 12, ROW_EMPTY, s)
                tr.text(cx0 + 20, base - 1, f"#{slot + 1}", 20, DIM, "bold")
                if slot == len(items):
                    if not d.is_finished:
                        hint = "no attack yet" if is_attack else "no defense yet"
                    else:
                        hint = "unused attack" if is_attack else ""
                    if hint:
                        tr.text((cx0 + cx1) / 2, base - 2, hint, 21, DIM, "regular", align="center")

    # ---------------- footer
    fy = y2 + rows_h + 12 + 30
    left_txt = "Legend day: 05:00–05:00 UTC"
    if d.tracked_since:
        left_txt = f"Tracked since {d.tracked_since}  ·  {left_txt}"
    tr.text(inner_l + 4, fy, left_txt, 20, DIM, "regular")
    tr.text(inner_r - 4, fy, "Shuna", 21, MUTED, "bold", align="right")

    out = img.resize((W, H), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


# --------------------------------------------------------------------------- ranked tournament card

@dataclass
class RankedCardRow:
    stars: int
    destruction: int
    trophies: int


@dataclass
class RankedCardData:
    name: str
    tag: str
    league: str | None                   # "Legend League II" (current week only)
    week_label: str                      # "This tournament" / "Last tournament"
    week_dates: str                      # "Mon 30.11 → Mon 07.12"
    is_finished: bool
    attacks: list[RankedCardRow] = field(default_factory=list)   # chronological
    defenses: list[RankedCardRow] = field(default_factory=list)  # chronological
    attack_slots: int | None = None      # attacks per tournament (L2 30, L3 24); None = unknown
    start_trophies: int | None = None
    end_trophies: int | None = None
    tracked_since: str | None = None


TILE_COLS = 5
TILE_H = 60
TILE_GAP = 8
RANKED_TOP = (58, 36, 120)               # violet banner (legend day is burgundy)
RANKED_BOTTOM = (31, 18, 70)
RANKED_SUB = (40, 22, 80)


def _banner(img: Image.Image, box, top, bottom, s: int):
    x0, y0, x1, y1 = box
    grad = _vgradient(((x1 - x0) * s, (y1 - y0) * s), top, bottom)
    mask = Image.new("L", grad.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, grad.size[0] - 1, grad.size[1] - 1), radius=16 * s, fill=255)
    img.paste(grad, (x0 * s, y0 * s), mask)
    tex = Image.new("RGBA", grad.size, (0, 0, 0, 0))
    td = ImageDraw.Draw(tex)
    step = 46 * s
    for k in range(-grad.size[1], grad.size[0], step):
        td.line((k, 0, k + grad.size[1], grad.size[1]), fill=(255, 255, 255, 10), width=2 * s)
        td.line((k + grad.size[1], 0, k, grad.size[1]), fill=(0, 0, 0, 18), width=2 * s)
    tex_mask = Image.new("L", grad.size, 0)
    tex_mask.paste(tex.getchannel("A"), (0, 0), mask)
    img.paste(tex.convert("RGB"), (x0 * s, y0 * s), tex_mask)


def render_ranked_card(d: RankedCardData) -> io.BytesIO:
    """Weekly ranked tournament card: up to 30 attacks and 30+ defenses as compact tiles
    (stars + trophies, no names), five per row, attacks left and defenses right."""
    s = SS
    attacks, defenses = list(d.attacks), list(d.defenses)
    atk_total = sum(a.trophies for a in attacks)
    def_total = sum(x.trophies for x in defenses)
    net = atk_total + def_total
    avg_stars = (sum(a.stars for a in attacks) / len(attacks)) if attacks else 0.0
    no_battles = not attacks and not defenses

    slots = max(d.attack_slots or 0, len(attacks), len(defenses), TILE_COLS)
    tile_rows = math.ceil(slots / TILE_COLS)

    header_h = 112
    banner_h = 182
    rows_h = EMPTY_PANEL_H if no_battles else tile_rows * TILE_H + (tile_rows - 1) * TILE_GAP
    footer_h = 46
    H = PAD + header_h + GAP + banner_h + GAP + rows_h + 12 + footer_h

    img = Image.new("RGB", (W * s, H * s), BG)
    draw = ImageDraw.Draw(img)
    tr = TextRenderer(img, s)
    inner_l, inner_r = PAD, W - PAD

    # ---------------- header
    y0 = PAD
    _rr(draw, (inner_l, y0, inner_r, y0 + header_h), 16, PANEL, s)
    x = inner_l + 24
    line1 = y0 + 42
    cx = x
    if d.league:
        lw = tr.measure(d.league, 22, "bold")
        _rr(draw, (x, y0 + 15, x + lw + 24, y0 + 51), 9, (30, 31, 34), s)
        tr.text(x + 12, line1, d.league, 22, (196, 181, 253), "bold")
        cx = x + lw + 36
    tr.text(cx, line1, d.tag, 24, MUTED, "regular")

    stats = []
    if d.start_trophies is not None:
        stats.append(("START", d.start_trophies))
    if d.end_trophies is not None:
        stats.append(("END" if d.is_finished else "NOW", d.end_trophies))
    box_w = 170
    bx = inner_r - 16 - box_w * len(stats) - 10 * max(0, len(stats) - 1)
    name_max = (bx - 20 if stats else inner_r - 24) - x
    tr.text(x, y0 + 94, d.name, 38, TEXT, "black", max_w=name_max, fallback=d.tag)
    for label, val in stats:
        _rr(draw, (bx, y0 + 14, bx + box_w, y0 + header_h - 14), 12, (30, 31, 34), s)
        tr.text(bx + box_w / 2, y0 + 42, label, 16, MUTED, "bold", align="center")
        vw = tr.measure(str(val), 32, "black")
        tot = vw + 8 + 26
        vx = bx + (box_w - tot) / 2
        tr.text(vx, y0 + 82, str(val), 32, TEXT, "black")
        _trophy(draw, vx + vw + 8, y0 + 56, 27, s)
        bx += box_w + 10

    # ---------------- banner
    y1 = y0 + header_h + GAP
    _banner(img, (inner_l, y1, inner_r, y1 + banner_h), RANKED_TOP, RANKED_BOTTOM, s)
    bl = inner_l + 26
    tr.text(bl, y1 + 48, d.week_label.upper(), 30, TEXT, "black")
    tr.text(bl, y1 + 80, d.week_dates, 22, BANNER_SUB, "regular")
    net_txt = _signed(net)
    nw = tr.measure(net_txt, 58, "black")
    right = inner_r - 30
    _trophy(draw, right - 46, y1 + 22, 50, s)
    net_col = NET_POS if net > 0 else (NET_NEG if net < 0 else TEXT)
    tr.text(right - 46 - 12, y1 + 72, net_txt, 58, net_col, "black", align="right")
    tr.text(right - 46 - 12 - nw - 16, y1 + 68, "NET", 20, BANNER_SUB, "bold", align="right")

    col_w = (inner_r - inner_l - GAP) / 2
    sub_y0, sub_y1 = y1 + 100, y1 + banner_h - 14
    sub_base = sub_y0 + 44
    for ci in range(2):
        cx0 = inner_l + 14 + ci * (col_w + GAP)
        cx1 = (inner_l + col_w - 6) if ci == 0 else (inner_r - 14)
        _rr(draw, (cx0, sub_y0, cx1, sub_y1), 12, RANKED_SUB, s)
        lx = cx0 + 18
        if ci == 0:
            lx += tr.text(lx, sub_base, "Attacks", 24, TEXT, "bold") + 12
            cnt = f"{len(attacks)}/{d.attack_slots}" if d.attack_slots else str(len(attacks))
            lx += tr.text(lx, sub_base, cnt, 22, BANNER_SUB, "bold") + 14
            if attacks:
                _star(draw, lx + 10, sub_base - 8, 10, True, s)
                tr.text(lx + 24, sub_base, f"{avg_stars:.2f} avg", 22, BANNER_SUB, "bold")
            val = atk_total
        else:
            lx += tr.text(lx, sub_base, "Defenses", 24, TEXT, "bold") + 12
            tr.text(lx, sub_base, str(len(defenses)), 22, BANNER_SUB, "bold")
            val = def_total
        _trophy(draw, cx1 - 18 - 26, sub_base - 25, 28, s)
        tr.text(cx1 - 18 - 26 - 8, sub_base + 1, _signed(val), 30, _trophy_color(val) if val else TEXT, "black",
                align="right")

    # ---------------- tiles
    y2 = y1 + banner_h + GAP
    if no_battles:
        _rr(draw, (inner_l, y2, inner_r, y2 + EMPTY_PANEL_H), 14, ROW_EMPTY, s)
        msg = "No ranked battles in this tournament" if d.is_finished else "No ranked battles yet this tournament"
        tr.text(W / 2, y2 + EMPTY_PANEL_H / 2 + 9, msg, 24, MUTED, "bold", align="center")
    else:
        tile_w = (col_w - (TILE_COLS - 1) * TILE_GAP) / TILE_COLS
        for ci, (items, is_attack) in enumerate(((attacks, True), (defenses, False))):
            col_x = inner_l + ci * (col_w + GAP)
            # Defenses have no fixed limit: the stored ones, then empty tiles to even out the grid.
            for slot in range(slots):
                r_i, c_i = divmod(slot, TILE_COLS)
                tx0 = col_x + c_i * (tile_w + TILE_GAP)
                ty0 = y2 + r_i * (TILE_H + TILE_GAP)
                tx1, ty1 = tx0 + tile_w, ty0 + TILE_H
                mid = (tx0 + tx1) / 2
                if slot < len(items):
                    r = items[slot]
                    three = r.stars >= 3
                    color = ROW
                    if three:
                        color = _blend(ROW, GOLD, 0.22) if is_attack else _blend(ROW, RED, 0.16)
                    _rr(draw, (tx0, ty0, tx1, ty1), 10, color, s)
                    if three:
                        accent = GOLD if is_attack else RED
                        draw.rounded_rectangle((tx0 * s, (ty1 - 5) * s, tx1 * s, ty1 * s), radius=3 * s, fill=accent)
                    tr.text(mid, ty0 + 30, _signed(r.trophies), 26, _trophy_color(r.trophies), "black", align="center")
                    star_r = 7.5
                    for k in range(3):
                        _star(draw, mid + (k - 1) * 19, ty0 + 44, star_r, k < r.stars, s)
                else:
                    _rr(draw, (tx0, ty0, tx1, ty1), 10, ROW_EMPTY, s)
                    if is_attack and (d.attack_slots is None or slot < d.attack_slots):
                        tr.text(mid, ty0 + TILE_H / 2 + 7, f"#{slot + 1}", 18, DIM, "bold", align="center")

    # ---------------- footer
    fy = y2 + rows_h + 12 + 30
    left_txt = "Tournament: Monday 05:00 → Monday 05:00 UTC"
    if d.tracked_since:
        left_txt = f"Tracked since {d.tracked_since}  ·  {left_txt}"
    tr.text(inner_l + 4, fy, left_txt, 20, DIM, "regular")
    tr.text(inner_r - 4, fy, "Shuna", 21, MUTED, "bold", align="right")

    out = img.resize((W, H), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


if __name__ == "__main__":  # quick manual preview: python -m utils.legend_card out.png
    demo = LegendCardData(
        name="Noobsty", tag="#9JVUQCG9", day_label="Today", day_date="Tue, Dec 1, 2026", is_finished=False,
        attacks=[LegendCardRow("Light Pink", 3, 100, 40), LegendCardRow("키타기와 마린", 2, 89, 29)],
        defenses=[LegendCardRow("「NVSQ」デスReaper", 3, 100, -40)],
        rank=6460, rank_start=8881, start_trophies=5021, end_trophies=5003,
    )
    path = sys.argv[1] if len(sys.argv) > 1 else "legend_card_demo.png"
    with open(path, "wb") as fh:
        fh.write(render_legend_card(demo).getvalue())
    print(path)
