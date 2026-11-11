"""Order cards: a receipt picture sent at the top of WhatsApp order messages.

WhatsApp has no built-in "card" layout, so we draw one (Pillow) and send it as the image
header of an interactive message. 1200 x 628 (1.91:1) so WhatsApp shows it uncropped.
"""

import io
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.config import TIMEZONE

FONT_FILE = Path(__file__).resolve().parent.parent / "assets/fonts/Inter.ttf"
W, H = 1200, 628
PAD = 64

INK = (17, 24, 39)
MUTED = (107, 114, 128)
LINE = (229, 231, 235)
WHITE = (255, 255, 255)

BADGES = {  # status -> (background, text)
    "paid": ((220, 245, 228), (22, 122, 60)),
    "awaiting": ((255, 241, 214), (161, 92, 0)),
    "failed": ((254, 226, 226), (185, 28, 28)),
}


@dataclass
class CardLine:
    left: str
    right: str


@dataclass
class CardData:
    shop: str
    title: str  # "Payment received"
    badge: str  # "Paid"
    status: str  # key in BADGES
    subtitle: str  # "Order #12 · 12 Nov 2026, 14:05"
    lines: list[CardLine]  # items, then delivery
    total_label: str
    total: str
    brand: tuple[int, int, int] = (31, 122, 77)


@lru_cache(maxsize=32)
def font(size: int, weight: int = 400) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(FONT_FILE), size)
    f.set_variation_by_axes([min(max(size, 14), 32), weight])  # optical size, weight
    return f


def hex_to_rgb(value: str | None, default=(31, 122, 77)) -> tuple[int, int, int]:
    try:
        v = (value or "").lstrip("#")
        return tuple(int(v[i:i + 2], 16) for i in (0, 2, 4)) if len(v) == 6 else default
    except ValueError:
        return default


def _fit(draw: ImageDraw.ImageDraw, text: str, f, max_width: int) -> str:
    if draw.textlength(text, font=f) <= max_width:
        return text
    while text and draw.textlength(text + "…", font=f) > max_width:
        text = text[:-1]
    return text.rstrip() + "…"


def _tint(rgb, amount: float) -> tuple[int, int, int]:
    """Mix a colour with white (amount 0..1 of the colour kept)."""
    return tuple(round(255 - (255 - c) * amount) for c in rgb)


def render_card(card: CardData, max_lines: int = 5) -> bytes:
    """Callers collapse long orders themselves (they know the totals); extra lines are dropped."""
    img = Image.new("RGB", (W, H), WHITE)
    d = ImageDraw.Draw(img)

    # brand stripe + shop name
    d.rectangle([0, 0, W, 10], fill=card.brand)
    d.text((PAD, 46), card.shop.upper(), font=font(24, 700), fill=card.brand)

    # status badge (top right)
    bg, fg = BADGES.get(card.status, BADGES["awaiting"])
    bf = font(26, 650)
    bw = d.textlength(card.badge, font=bf) + 48
    bx0, by0 = W - PAD - bw, 40
    d.rounded_rectangle([bx0, by0, W - PAD, by0 + 52], radius=26, fill=bg)
    d.text((bx0 + 24, by0 + 26), card.badge, font=bf, fill=fg, anchor="lm")

    # title + subtitle
    d.text((PAD, 92), _fit(d, card.title, font(58, 750), W - 2 * PAD), font=font(58, 750), fill=INK)
    d.text((PAD, 168), card.subtitle, font=font(28, 450), fill=MUTED)
    d.line([PAD, 224, W - PAD, 224], fill=LINE, width=2)

    # lines
    lines = card.lines[:max_lines]
    lf, rf = font(30, 450), font(30, 600)
    y = 250
    for line in lines:
        right_w = d.textlength(line.right, font=rf)
        d.text((PAD, y), _fit(d, line.left, lf, W - 2 * PAD - right_w - 40), font=lf, fill=INK)
        d.text((W - PAD, y), line.right, font=rf, fill=INK, anchor="ra")
        y += 52

    # total band
    band_top = H - 132
    d.rectangle([0, band_top, W, H], fill=_tint(card.brand, 0.10))
    d.text((PAD, band_top + 66), card.total_label, font=font(32, 600), fill=MUTED, anchor="lm")
    d.text((W - PAD, band_top + 66), card.total, font=font(56, 800), fill=card.brand, anchor="rm")

    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def when(dt: datetime | None) -> str:
    """Nairobi time for display. The database hands times back in UTC (naive ones are UTC too)."""
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TIMEZONE).strftime("%d %b %Y, %H:%M").lstrip("0")
