"""The small receipt page behind the WhatsApp "View order" button: /o/{token}.

The token is random (not the order number), so nobody can browse other people's orders.
Only what the customer already saw in WhatsApp is shown, and the M-Pesa number is masked.
"""

from html import escape

from app.business import Business
from app.cards import hex_to_rgb, when
from app.orders import CANCELLED, FAILED, PAID, Order, OrderItem
from app.texts import t


def kes(n: int) -> str:
    return f"KES {n:,}"


def mask_phone(phone: str | None) -> str:
    return f"+{phone[:4]}•••{phone[-3:]}" if phone and len(phone) >= 9 else ""


def receipt_html(business: Business, order: Order, items: list[OrderItem], lg: str, card_path: str,
                 pdf_path: str | None = None) -> str:
    r, g, b = hex_to_rgb(business.brand_color)
    brand = f"rgb({r},{g},{b})"
    paid = order.status == PAID
    badge_key, badge_class = {
        PAID: ("badge_paid", "paid"), CANCELLED: ("badge_cancelled", "bad"), FAILED: ("badge_failed", "bad"),
    }.get(order.status, ("badge_awaiting", "wait"))
    rows = "".join(
        f"<tr><td>{i.qty} × {escape(i.name)}</td><td>{kes(i.qty * i.unit_price_kes)}</td></tr>" for i in items
    )
    if order.delivery_name:
        rows += (f"<tr><td>{escape(t('delivery', lg))} · {escape(order.delivery_name)}</td>"
                 f"<td>{kes(order.delivery_kes)}</td></tr>")
    title = t("card_paid" if paid else "card_summary", lg)
    paid_line = (f'<p class="muted">{escape(t("page_mpesa", lg))} {escape(mask_phone(order.mpesa_phone))}</p>'
                 if paid and order.mpesa_phone else "")
    name_line = f'<p class="name">{escape(order.customer_name)}</p>' if order.customer_name else ""
    if order.delivery_km is not None or order.delivery_note:
        km = f"~{order.delivery_km:g} km" if order.delivery_km is not None else ""
        where = " · ".join(escape(p) for p in (order.delivery_place, km, order.delivery_note) if p)
        rows += f'<tr><td colspan="2" class="muted">📍 {where}</td></tr>'
    download = (f'<a class="btn" href="{escape(pdf_path)}" download>⬇ {escape(t("page_download", lg))}</a>'
                if paid and pdf_path else "")
    shop = escape(business.name)
    return f"""<!doctype html>
<html lang="{'sw' if lg == 'sw' else 'en'}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>{shop} · Order #{order.id}</title>
<meta property="og:title" content="{shop} · Order #{order.id}">
<meta property="og:image" content="{escape(card_path)}">
<style>
  :root {{ --brand: {brand}; --ink: #111827; --muted: #6b7280; --line: #e5e7eb; --bg: #f3f4f6; --card: #fff; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --ink: #f3f4f6; --muted: #9ca3af; --line: #374151; --bg: #0b0f14; --card: #161b22; }}
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: var(--bg); color: var(--ink);
         font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif; }}
  main {{ max-width: 480px; margin: 0 auto; padding: 24px 16px 48px; }}
  .card {{ background: var(--card); border-radius: 18px; overflow: hidden;
          box-shadow: 0 1px 3px rgba(0,0,0,.08), 0 8px 24px rgba(0,0,0,.06); border-top: 6px solid var(--brand); }}
  .head {{ padding: 20px 20px 12px; }}
  .shop {{ color: var(--brand); font-weight: 700; letter-spacing: .06em; font-size: 13px; text-transform: uppercase; }}
  .row {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; }}
  h1 {{ margin: 6px 0 2px; font-size: 26px; line-height: 1.2; }}
  .muted {{ color: var(--muted); margin: 0; font-size: 14px; }}
  .badge {{ border-radius: 999px; padding: 4px 12px; font-weight: 650; font-size: 13px; white-space: nowrap; }}
  .paid {{ background: #dcf5e4; color: #16793c; }} .wait {{ background: #fff1d6; color: #a15c00; }}
  .bad {{ background: #fee2e2; color: #b91c1c; }}
  table {{ width: 100%; border-collapse: collapse; }}
  td {{ padding: 12px 20px; border-top: 1px solid var(--line); vertical-align: top; }}
  td:last-child {{ text-align: right; font-weight: 600; white-space: nowrap; }}
  .total {{ display: flex; justify-content: space-between; align-items: center; padding: 18px 20px;
           background: color-mix(in srgb, var(--brand) 10%, var(--card)); }}
  .total strong {{ color: var(--brand); font-size: 26px; }}
  .foot {{ text-align: center; margin-top: 18px; }}
  .name {{ margin: 0 0 2px; font-weight: 600; }}
  .btn {{ display: block; margin: 18px 0 0; padding: 14px; border-radius: 14px; text-align: center;
         background: var(--brand); color: #fff; font-weight: 650; text-decoration: none; }}
</style>
</head>
<body>
<main>
  <div class="card">
    <div class="head">
      <div class="row"><span class="shop">{shop}</span><span class="badge {badge_class}">{escape(t(badge_key, lg))}</span></div>
      <h1>{escape(title)}</h1>
      {name_line}
      <p class="muted">Order #{order.id} · {escape(when(order.updated_at if paid else order.created_at))}</p>
      {paid_line}
    </div>
    <table>{rows}</table>
    <div class="total"><span class="muted">{escape(t("total", lg))}</span><strong>{kes(order.total_kes)}</strong></div>
  </div>
  {download}
  <p class="muted foot">{escape(t("page_questions", lg))}</p>
</main>
</body>
</html>"""
