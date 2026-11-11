"""Downloadable PDF receipt (A4), drawn with Pillow so no extra PDF library is needed.

Sent in WhatsApp as a document after payment, and downloadable from the receipt page.
"""

import io

from PIL import Image, ImageDraw

from app.cards import INK, LINE, MUTED, WHITE, _fit, _tint, font, hex_to_rgb, when
from app.orders import Order, OrderItem
from app.texts import t

DPI = 150
W, H = 1240, 1754  # A4 at 150 dpi
M = 110  # page margin


def kes(n: int) -> str:
    return f"KES {n:,}"


def mask_phone(phone: str | None) -> str:
    return f"+{phone[:4]}•••{phone[-3:]}" if phone and len(phone) >= 9 else "-"


def render_receipt_pdf(*, shop: str, order: Order, **kw) -> bytes:
    img = render_receipt_image(shop=shop, order=order, **kw)
    out = io.BytesIO()
    img.save(out, format="PDF", resolution=DPI, title=f"{shop} receipt #{order.id}", author=shop)
    return out.getvalue()


def render_receipt_image(*, shop: str, website: str | None, pickup_point: str | None, brand_color: str | None,
                         order: Order, items: list[OrderItem], lg: str, place_label: str | None) -> Image.Image:
    brand = hex_to_rgb(brand_color)
    img = Image.new("RGB", (W, H), WHITE)
    d = ImageDraw.Draw(img)

    # header band
    d.rectangle([0, 0, W, 200], fill=brand)
    d.text((M, 70), shop, font=font(56, 800), fill=WHITE)
    if website:
        d.text((M, 140), website.replace("https://", ""), font=font(24, 450), fill=_tint(WHITE, 1))
    d.text((W - M, 70), t("pdf_title", lg).upper(), font=font(44, 750), fill=WHITE, anchor="ra")
    d.text((W - M, 132), f"Order #{order.id}", font=font(28, 500), fill=WHITE, anchor="ra")

    # PAID stamp
    sf = font(30, 750)
    label = t("badge_paid", lg).upper()
    sw = d.textlength(label, font=sf) + 56
    d.rounded_rectangle([W - M - sw, 250, W - M, 306], radius=28, fill=(220, 245, 228))
    d.text((W - M - sw / 2, 278), label, font=sf, fill=(22, 122, 60), anchor="mm")

    # details block
    rows = [
        (t("pdf_customer", lg), order.customer_name or "-"),
        (t("pdf_date", lg), when(order.updated_at)),
        (t("pdf_mpesa", lg), mask_phone(order.mpesa_phone)),
        (t("pdf_reference", lg), order.paystack_reference or "-"),
    ]
    if order.delivery_name:
        rows.append((t("delivery", lg), order.delivery_name))
        if place_label:
            rows.append((t("pdf_deliver_to", lg), place_label))
        if order.delivery_note:
            rows.append((t("pdf_landmark", lg), order.delivery_note))
    y = 250
    for label_text, value in rows:
        d.text((M, y), label_text, font=font(24, 500), fill=MUTED)
        d.text((M, y + 32), _fit(d, value, font(30, 550), W - 2 * M - 300), font=font(30, 550), fill=INK)
        y += 86

    # items table
    y += 30
    d.line([M, y, W - M, y], fill=LINE, width=3)
    y += 28
    lf, rf = font(30, 450), font(30, 600)
    for i in items:
        amount = kes(i.qty * i.unit_price_kes)
        d.text((M, y), _fit(d, f"{i.qty} × {i.name}", lf, W - 2 * M - 260), font=lf, fill=INK)
        d.text((M, y + 40), f"{kes(i.unit_price_kes)} each", font=font(24, 450), fill=MUTED)
        d.text((W - M, y), amount, font=rf, fill=INK, anchor="ra")
        y += 96
        if y > H - 420:  # very long orders: keep the total on the page
            d.text((M, y), "…", font=lf, fill=MUTED)
            y += 50
            break
    if order.delivery_name:
        d.text((M, y), f"{t('delivery', lg)} · {order.delivery_name}", font=lf, fill=INK)
        d.text((W - M, y), kes(order.delivery_kes), font=rf, fill=INK, anchor="ra")
        y += 70
    d.line([M, y, W - M, y], fill=LINE, width=3)

    # total
    y += 30
    d.rounded_rectangle([M, y, W - M, y + 130], radius=24, fill=_tint(brand, 0.10))
    d.text((M + 40, y + 65), t("total", lg), font=font(36, 650), fill=MUTED, anchor="lm")
    d.text((W - M - 40, y + 65), kes(order.total_kes), font=font(60, 800), fill=brand, anchor="rm")

    d.text((W / 2, H - 110), t("pdf_thanks", lg), font=font(28, 550), fill=INK, anchor="mm")
    d.text((W / 2, H - 66), f"{shop} · {pickup_point}" if pickup_point else shop, font=font(22, 450),
           fill=MUTED, anchor="mm")

    return img
