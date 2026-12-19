"""Daily army stats image (dark theme), rendered with Pillow in the style of the legend cards.

Pure rendering: `render_army_chart(...) -> io.BytesIO` (PNG). No DB / network access.

One row per army category: rank, troop icons, signature-equipment icons, a share-of-attacks bar
(one hue: it is a single series), then attacks, average stars and 3-star rate. Whether a category
does better or worse than the chart average is shown with an arrow + colour (blue up / red down,
grey = about average) next to the average, so it never relies on colour alone.
"""
from __future__ import annotations

import io
import os
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont

from utils.legend_card import BG, PANEL, ROW, ROW_EMPTY, TEXT, MUTED, DIM, _rr, _star

# ------------------------------------------------------------------ palette / geometry
BAR = (51, 140, 237)            # single series (dark-mode blue)
TRACK = (58, 60, 66)
UP = (51, 140, 237)             # better than the chart average
DOWN = (235, 98, 99)            # worse than the chart average
NEUTRAL = (120, 124, 132)
TILE = (28, 29, 32)            # icon tiles: a dark inset that reads on both row shades

W = 1200
SS = 2
PAD = 24
ROW_H = 60
ROW_GAP = 6
TROOP_PX = 46
EQUIP_PX = 34
MAX_TROOPS = 3
MAX_EQUIPS = 3
BAND = 0.03                      # +/- stars around the chart average that count as "about average"

_FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fonts")
_FONTS = {w: os.path.join(_FONT_DIR, f) for w, f in
          (("regular", "NotoSans-Regular.ttf"), ("bold", "NotoSans-Bold.ttf"), ("black", "NotoSans-ExtraBold.ttf"))}
_font_cache: dict = {}
_icon_cache: dict = {}


@dataclass
class ArmyRow:
    label: str                       # shown only when there are no troop icons
    attacks: int
    avg_stars: float
    three_star_pct: float
    troop_icons: list = field(default_factory=list)    # [(path | None, fallback name)]
    equip_icons: list = field(default_factory=list)


def _font(size: int, weight: str = "bold") -> ImageFont.FreeTypeFont:
    key = (size, weight)
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(_FONTS[weight], size * SS)
    return _font_cache[key]


def _icon(path: str, px: int) -> Image.Image | None:
    key = (path, px)
    if key not in _icon_cache:
        try:
            im = Image.open(path).convert("RGBA")
            scale = px * SS / max(im.size)          # fit the tile (icons are 128px, may be scaled up or down)
            im = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))), Image.LANCZOS)
            _icon_cache[key] = im
        except Exception:
            _icon_cache[key] = None
    return _icon_cache[key]


class _Canvas:
    def __init__(self, h: int):
        self.img = Image.new("RGB", (W * SS, h * SS), BG)
        self.d = ImageDraw.Draw(self.img)

    def text(self, x, y_mid, s, size, fill, weight="bold", anchor="l"):
        """Draw text vertically centred on y_mid; anchor l / r / m horizontally."""
        self.d.text((x * SS, y_mid * SS), s, font=_font(size, weight), fill=fill, anchor=anchor + "m")

    def width(self, s, size, weight="bold") -> float:
        return self.d.textlength(s, font=_font(size, weight)) / SS

    def rr(self, box, r, fill):
        _rr(self.d, box, r, fill, SS)

    def tile(self, x, y_mid, px, path, fallback):
        """Rounded tile with the icon (or a short name if there is no picture)."""
        pad = 3
        self.rr((x, y_mid - px / 2 - pad, x + px + 2 * pad, y_mid + px / 2 + pad), 9, TILE)
        im = _icon(path, px) if path else None
        cx = x + pad + px / 2
        if im is not None:
            self.img.paste(im, (int(cx * SS - im.width / 2), int(y_mid * SS - im.height / 2)), im)
        else:
            short = "".join(w[0] for w in fallback.split())[:3]
            self.text(cx, y_mid, short, 13 if px > 40 else 11, MUTED, anchor="m")
        return px + 2 * pad

    def triangle(self, cx, cy, r, up: bool, fill):
        pts = [(cx, cy - r), (cx + r, cy + r * 0.8), (cx - r, cy + r * 0.8)] if up else \
              [(cx, cy + r), (cx + r, cy - r * 0.8), (cx - r, cy - r * 0.8)]
        self.d.polygon([(px * SS, py * SS) for px, py in pts], fill=fill)


def render_army_chart(title: str, subtitle: str, rows: list[ArmyRow], total_attacks: int,
                      max_rows: int = 15) -> io.BytesIO:
    rows = sorted(rows, key=lambda r: r.attacks, reverse=True)[:max_rows]
    counted = sum(r.attacks for r in rows)
    mean = (sum(r.avg_stars * r.attacks for r in rows) / counted) if counted else 0.0

    header_h = 96
    colhead_h = 34
    body_h = max(1, len(rows)) * (ROW_H + ROW_GAP) - ROW_GAP if rows else 90
    footer_h = 44
    H = PAD + header_h + 14 + colhead_h + body_h + 18 + footer_h
    c = _Canvas(H)

    # ---------------- header
    y = PAD
    c.rr((PAD, y, W - PAD, y + header_h), 16, PANEL)
    c.text(PAD + 26, y + 36, title, 30, TEXT, "black")
    c.text(PAD + 26, y + 70, subtitle, 17, MUTED, "regular")

    # ---------------- columns
    x_rank = PAD + 14
    x_troops = PAD + 54
    troops_w = MAX_TROOPS * (TROOP_PX + 6 + 6)
    x_equips = x_troops + troops_w + 8
    equips_w = MAX_EQUIPS * (EQUIP_PX + 6 + 4)
    x_bar = x_equips + equips_w + 18
    x_3s_r = W - PAD - 22                     # right edges of the numeric columns
    x_avg_r = x_3s_r - 120
    x_att_r = x_avg_r - 150
    bar_w = x_att_r - 175 - x_bar             # room for the % label after the bar

    y = PAD + header_h + 14
    ch_mid = y + colhead_h / 2
    for x, s, a in ((x_rank, "#", "l"), (x_troops, "ARMY", "l"), (x_equips, "EQUIPMENT", "l"),
                    (x_bar, "SHARE OF ATTACKS", "l"), (x_att_r, "ATTACKS", "r"),
                    (x_avg_r, "AVG STARS", "r"), (x_3s_r, "3-STAR", "r")):
        c.text(x, ch_mid, s, 13, DIM, "bold", anchor=a)
    y += colhead_h

    top_share = max((r.attacks / total_attacks for r in rows), default=0) if total_attacks else 0
    if not rows:
        c.rr((PAD, y, W - PAD, y + body_h), 12, ROW_EMPTY)
        c.text(W / 2, y + body_h / 2, "No army data", 18, MUTED, anchor="m")
    for i, r in enumerate(rows):
        mid = y + ROW_H / 2
        c.rr((PAD, y, W - PAD, y + ROW_H), 12, ROW if i % 2 == 0 else ROW_EMPTY)
        c.text(x_rank, mid, str(i + 1), 17, DIM)
        # troops (main troop first) or the name when no icon is known
        if r.troop_icons:
            x = x_troops
            for path, name in r.troop_icons[:MAX_TROOPS]:
                x += c.tile(x, mid, TROOP_PX, path, name) + 6
        else:
            c.text(x_troops, mid, r.label, 17, TEXT)
        x = x_equips
        for path, name in r.equip_icons[:MAX_EQUIPS]:
            x += c.tile(x, mid, EQUIP_PX, path, name) + 4
        # share bar: track + fill with a rounded data end, then the value
        share = r.attacks / total_attacks if total_attacks else 0
        bh = 14
        c.rr((x_bar, mid - bh / 2, x_bar + bar_w, mid + bh / 2), 4, TRACK)
        fill_w = max(6, bar_w * (share / top_share)) if top_share else 0
        if fill_w:
            c.rr((x_bar, mid - bh / 2, x_bar + fill_w, mid + bh / 2), 4, BAR)
        c.text(x_bar + bar_w + 12, mid, f"{share * 100:.1f}%", 19, TEXT, "black")
        # numbers
        c.text(x_att_r, mid, f"{r.attacks:,}", 18, MUTED, "bold", anchor="r")
        _star(c.d, x_avg_r - 9, mid, 8, True, SS)
        c.text(x_avg_r - 22, mid, f"{r.avg_stars:.2f}", 19, TEXT, "black", anchor="r")
        tw = c.width(f"{r.avg_stars:.2f}", 19, "black")
        ax = x_avg_r - 22 - tw - 14
        if r.avg_stars >= mean + BAND:
            c.triangle(ax, mid, 6, True, UP)
        elif r.avg_stars <= mean - BAND:
            c.triangle(ax, mid, 6, False, DOWN)
        else:
            c.rr((ax - 4, mid - 2, ax + 4, mid + 2), 2, NEUTRAL)
        c.text(x_3s_r, mid, f"{r.three_star_pct:.0f}%", 18, MUTED, "bold", anchor="r")
        y += ROW_H + ROW_GAP

    # ---------------- footer: what the arrows mean
    y += 18 - ROW_GAP
    mid = y + footer_h / 2
    x = PAD + 14
    c.triangle(x + 6, mid, 6, True, UP); x += 20
    c.text(x, mid, "above", 15, MUTED, "regular"); x += c.width("above", 15, "regular") + 16
    c.triangle(x + 6, mid, 6, False, DOWN); x += 20
    c.text(x, mid, "below", 15, MUTED, "regular"); x += c.width("below", 15, "regular") + 10
    c.text(x, mid, f"the chart average of {mean:.2f}", 15, MUTED, "regular")
    x += c.width(f"the chart average of {mean:.2f}", 15, "regular") + 14
    _star(c.d, x, mid, 7, True, SS)
    c.text(W - PAD - 14, mid, "Share = % of all attacks with army data", 15, DIM, "regular", anchor="r")

    out = c.img.resize((W, H), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    buf.seek(0)
    return buf
