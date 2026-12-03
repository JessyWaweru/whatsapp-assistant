"""The website channel: chat widget API, widget script and per-shop demo pages.

    POST /web/chat             {shop_id, session_id, message} -> {reply, handoff, whatsapp_url, whatsapp_label}
    GET  /web/config/{shop}    name, colour and greeting for the widget (+ logo, tagline, accent if the shop has them)
    GET  /static/widget.js     the embeddable chat bubble (static/widget.js)
    GET  /static/{dir}/{file}  shop images (logos, business cards) from static/<dir>/: png, jpg, webp only
    GET  /demo/{shop}          public demo page (DEMO_MODE only, shops with demo: true; noindex); ?open=0 starts closed

Same core as WhatsApp (app/core.py + Assistant.answer). The web never takes payments: demo shops say what
the live version would do, live shops hand the order summary over to WhatsApp with a prefilled wa.me link.
"""

import html
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from urllib.parse import quote

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

from app.config import Settings
from app.core import UNSURE, decide
from app.shops import Shop
from app.texts import guess_language, t

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
WIDGET_FILE = STATIC_DIR / "widget.js"
IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}
MAX_MESSAGE_CHARS = 1000
NOINDEX = {"X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer"}
WA_LABEL = "Continue on WhatsApp"
# A wa.me link in reply text (ours or one the model wrote), with a ":" or spaces just before it.
WA_IN_TEXT = re.compile(r"[ \t]*:?[ \t]*\b(?:https?://)?wa\.me/[^\s<>\"')]+", re.IGNORECASE)


class RateLimiter:
    """Sliding window, in memory (fine for one instance; a restart forgets it)."""

    def __init__(self, limit: int, window_seconds: float):
        self.limit, self.window = limit, window_seconds
        self._hits: dict[str, deque] = {}
        self._lock = Lock()

    def allow(self, *keys: str, now: float | None = None) -> bool:
        """Count one message against every key; False if any key is over the limit (nothing counted then)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            queues = []
            for key in keys:
                q = self._hits.setdefault(key, deque())
                while q and q[0] <= now - self.window:
                    q.popleft()
                queues.append(q)
            if any(len(q) >= self.limit for q in queues):
                return False
            for q in queues:
                q.append(now)
            if len(self._hits) > 10_000:  # forget idle keys now and then
                self._hits = {k: q for k, q in self._hits.items() if q and q[-1] > now - self.window}
            return True


class ChatIn(BaseModel):
    shop_id: str = Field(max_length=40)
    session_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)

    @field_validator("message")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("message is empty")
        return v.strip()


@dataclass
class WebReply:
    reply: str
    handoff: bool = False
    whatsapp_url: str | None = None
    whatsapp_label: str | None = None
    image: str | None = None  # a /static/... picture shown with the reply (e.g. a business card)
    image_alt: str | None = None

    def as_json(self) -> dict:
        out = {"reply": self.reply, "handoff": self.handoff,
               "whatsapp_url": self.whatsapp_url, "whatsapp_label": self.whatsapp_label}
        if self.image:
            out["image"], out["image_alt"] = self.image, self.image_alt or ""
        return out


def wa_link(shop: Shop, text: str) -> str | None:
    digits = shop.whatsapp_digits
    return f"https://wa.me/{digits}?text={quote(text, safe='')}" if digits else None


def without_raw_links(reply: WebReply, shop_link: str | None) -> WebReply:
    """Never show a raw wa.me URL (it spells out the phone number): take it out of the text and show the
    "Continue on WhatsApp" button instead. A link the model wrote itself is replaced by the shop's own link,
    so a made-up number never gets a button. The widget strips them too (static/widget.js)."""
    if not WA_IN_TEXT.search(reply.reply):
        return reply
    text = re.sub(r"[ \t]+\n", "\n", WA_IN_TEXT.sub("", reply.reply))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    url = reply.whatsapp_url or shop_link
    return WebReply(text, reply.handoff, url, WA_LABEL if url else None)


def client_ip(request: Request) -> str:
    """Render sits behind Cloudflare, which sets CF-Connecting-IP itself (a client can't fake it through
    Cloudflare). Otherwise the first X-Forwarded-For entry, then the socket address."""
    ip = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "").split(",")[0]
    return ip.strip() or (request.client.host if request.client else "unknown")


class WebChat:
    def __init__(self, shops: dict[str, Shop], settings: Settings):
        self.shops = shops
        self.settings = settings

    def shop(self, shop_id: str) -> Shop | None:
        shop = self.shops.get(shop_id)
        return shop if shop and shop.web_settings.web else None

    def _language(self, text: str, history: list[dict]) -> str:
        for candidate in [text, *(m["content"] for m in reversed(history) if m["role"] == "user")]:
            lang = guess_language(candidate)
            if lang:
                return lang
        return "en"

    def answer(self, shop: Shop, session_id: str, text: str) -> WebReply:
        """One website message -> one reply. Blocking (model calls), so FastAPI runs it in a thread."""
        key = f"web:{shop.id}:{session_id}"
        store = shop.assistant.store
        history = [{"role": m.role, "content": m.content} for m in store.recent_messages(key, limit=6)]
        lang = self._language(text, history)
        store.add_message(key, "user", text)
        history.append({"role": "user", "content": text})
        if shop.agent:  # insurance: lead capture, no orders and no WhatsApp handoff
            r = shop.agent.handle(key, text, history)
            store.add_message(key, "assistant", r.text)
            return WebReply(r.text, handoff=r.lead_started, image=r.image, image_alt=r.image_alt)

        decision = decide(text, history, shop.extractor, shop.business, self.settings.max_qty_per_item, lang)
        lang = decision.language or lang
        if decision.kind == "handoff":
            result = self._handoff(shop, lang)
        elif decision.kind == "order" and not decision.order.unclear:
            result = self._order(shop, decision.order, lang)
        else:  # a question, or an order that names nothing yet: let the assistant reply naturally
            reply = shop.assistant.answer(key, text, save_question=False, save_answer=False, channel="web")
            result = WebReply(reply.text)
            if reply.unsure:  # couldn't answer from the facts: offer a person too
                log.info("web handoff for %s: %s", shop.id, UNSURE)
                link = wa_link(shop, t("web_handoff_prefill", lang, shop=shop.business.name))
                if link:
                    result = WebReply(f"{reply.text}\n\n{t('web_unsure_link', lang)}", True, link, WA_LABEL)
        result = without_raw_links(result, wa_link(shop, t("web_handoff_prefill", lang, shop=shop.business.name)))
        store.add_message(key, "assistant", result.reply)
        return result

    def _handoff(self, shop: Shop, lang: str) -> WebReply:
        link = wa_link(shop, t("web_handoff_prefill", lang, shop=shop.business.name))
        if not link:
            return WebReply(shop.business.messages.get("fallback", lang), True)
        return WebReply(t("web_handoff", lang), True, link, WA_LABEL)

    def _order(self, shop: Shop, check, lang: str) -> WebReply:
        if check.error:
            return WebReply(check.error)
        lines, total, priced = [], 0, True
        for _sku, name, unit, qty in check.lines:
            product = shop.business.product_named(name)
            if product and product.price_text:
                priced = False
                lines.append(f"- {qty} × {name}: {product.price_text}")
            else:
                lines.append(f"- {qty} × {name}: KES {qty * unit:,}")
                total += qty * unit
        summary = "\n".join(lines) + (f"\n{t('web_items_total', lang, total=total)}" if priced else "")
        head = t("web_order_title", lang)
        if shop.demo:  # never a payment in demo mode
            return WebReply(f"{head}\n{summary}\n\n{t('web_order_demo', lang)}")
        link = wa_link(shop, f"{t('web_order_prefill', lang, shop=shop.business.name)}\n{summary}")
        if not link:
            return WebReply(f"{head}\n{summary}")
        return WebReply(f"{head}\n{summary}\n\n{t('web_order_live', lang)}", False, link, WA_LABEL)


def demo_page(shop: Shop, start_open: bool = True) -> str:
    """The demo page; ?open=0 starts with the chat closed (just the bubble), e.g. for recordings."""
    name = html.escape(shop.business.name)
    buttons = "\n".join(
        f'      <button type="button" class="q" data-q="{html.escape(q)}">{html.escape(q)}</button>'
        for q in shop.suggestions()
    )
    color = shop.color  # validated #rrggbb
    shop_attr = html.escape(shop.id)
    label = html.escape(shop.web_settings.assistant_label)
    intro = html.escape(shop.web_settings.demo_intro) if shop.web_settings.demo_intro else (
        f"Ask about products, prices and delivery, the way a customer would. It answers only from\n"
        f"  {name}'s own catalogue. This is a demo: no payments are taken, and chats aren't saved\n"
        f"  (they're deleted when you leave or reload the page).")
    brand, brand_css = "", ""
    ws = shop.web_settings
    if ws.logo:  # only shops with their own branding; other demo pages stay exactly as they were
        accent = ws.accent_color or color  # (the tagline goes in the chat header; the big logo already shows it)
        brand = (f'<header class="brand">\n  <img src="{html.escape(ws.logo)}" '
                 f'alt="{html.escape(ws.logo_alt or shop.business.name)}" width="300" height="137">\n'
                 '</header>\n  ')
        brand_css = f"""
  :root {{ --accent: {accent}; }}
  body {{ background: #f4f6fb; }}
  .brand {{ text-align: center; margin: -24px 0 28px; padding: 18px 16px; background: #fff;
            border-radius: 16px; border-bottom: 4px solid var(--accent); box-shadow: 0 2px 12px rgba(27,42,138,.08); }}
  .brand img {{ display: block; width: min(300px, 80%); height: auto; margin: 0 auto; }}
  .q {{ border-color: #d6dbee; }}
  .q:hover, .q:focus-visible {{ border-color: var(--brand); box-shadow: inset 4px 0 0 var(--accent); }}"""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<link rel="icon" href="data:,">
<title>{name}: your {label} (demo)</title>
<style>
  :root {{ --brand: {color}; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; color: #1c1c1c;
         background: #f7f5f0; min-height: 100vh; display: flex; flex-direction: column; }}
  main {{ flex: 1; max-width: 640px; margin: 0 auto; padding: 48px 16px 120px; }}
  h1 {{ font-size: clamp(1.6rem, 5vw, 2.3rem); line-height: 1.2; margin: 0 0 12px; }}
  h1 span {{ color: var(--brand); }}
  p {{ line-height: 1.55; color: #444; }}
  .qs {{ display: flex; flex-direction: column; gap: 10px; margin-top: 24px; }}
  .q {{ text-align: left; font: inherit; padding: 12px 16px; border-radius: 12px; cursor: pointer;
        border: 1px solid #ddd6c8; background: #fff; color: #1c1c1c; }}
  .q:hover, .q:focus-visible {{ border-color: var(--brand); outline: none; }}
  @media (min-width: 900px) {{ main, footer {{ margin-right: 410px; }} main {{ margin-left: auto; }} }}
  footer {{ text-align: center; padding: 20px 16px; font-size: .9rem; color: #666; }}
  footer a {{ color: inherit; }}{brand_css}
</style>
</head>
<body>
<main>
  {brand}<h1><span>{name}</span>: your {label} (demo)</h1>
  <p>{intro}</p>
  <div class="qs">
{buttons}
  </div>
</main>
<footer>Built by <a href="https://www.jbnmedia.org" rel="noopener">JBN Media</a> · <a href="https://jbnmedia.org/privacy" rel="noopener">Privacy</a></footer>
<script src="/static/widget.js" data-shop="{shop_attr}" data-open="{'true' if start_open else 'false'}" defer></script>
<script>
  document.querySelectorAll(".q").forEach(function (b) {{
    b.addEventListener("click", function () {{ if (window.JBNChat) window.JBNChat.ask(b.dataset.q); }});
  }});
</script>
</body>
</html>
"""


def web_router(shops: dict[str, Shop], settings: Settings) -> APIRouter:
    router = APIRouter()
    chat = WebChat(shops, settings)
    limiter = RateLimiter(settings.web_rate_limit, settings.web_rate_window_seconds)

    @router.post("/web/chat")
    def web_chat(body: ChatIn, request: Request):
        shop = chat.shop(body.shop_id)
        if not shop:
            return JSONResponse({"detail": "unknown shop"}, status_code=404)
        if not limiter.allow(f"s:{body.shop_id}:{body.session_id}", f"ip:{client_ip(request)}"):
            lang = guess_language(body.message) or "en"
            return JSONResponse(WebReply(t("web_rate_limited", lang)).as_json(), status_code=429)
        return chat.answer(shop, body.session_id, body.message).as_json()

    @router.get("/web/config/{shop_id}")
    def web_config(shop_id: str):
        shop = chat.shop(shop_id)
        if not shop:
            return JSONResponse({"detail": "unknown shop"}, status_code=404)
        greeting = shop.web_settings.greeting or (shop.agent.greeting() if shop.agent else
                                                  t("web_greeting", "en", shop=shop.business.name))
        cfg = {"shop_id": shop.id, "name": shop.business.name, "color": shop.color, "demo": shop.demo,
               "greeting": greeting, "demo_note": shop.web_settings.demo_note}
        ws = shop.web_settings
        if ws.logo:  # branding only for shops that set it; everyone else's config is unchanged
            cfg.update(logo=ws.logo, logo_alt=ws.logo_alt or shop.business.name, tagline=ws.tagline,
                       accent=ws.accent_color)
        return cfg

    @router.get("/static/widget.js")
    def widget_js():
        return FileResponse(WIDGET_FILE, media_type="text/javascript",
                            headers={"Cache-Control": "public, max-age=300"})

    @router.get("/static/{folder}/{filename}")
    def static_image(folder: str, filename: str):
        ext = filename.rsplit(".", 1)[-1].lower()
        path = (STATIC_DIR / folder / filename).resolve()
        if (not re.fullmatch(r"[a-z0-9_-]+", folder) or not re.fullmatch(r"[a-z0-9_-]+\.[a-z]+", filename)
                or ext not in IMAGE_TYPES or path.parent != (STATIC_DIR / folder).resolve() or not path.is_file()):
            return Response(status_code=404)
        return FileResponse(path, media_type=IMAGE_TYPES[ext], headers={"Cache-Control": "public, max-age=86400"})

    @router.get("/demo/{shop_id}")
    def demo(shop_id: str, open: str = "1"):
        shop = chat.shop(shop_id)
        if not settings.demo_mode or not shop or not shop.demo:
            return Response(status_code=404, headers=NOINDEX)
        return HTMLResponse(demo_page(shop, start_open=open != "0"), headers={**NOINDEX, "Cache-Control": "no-store"})

    return router


def cors_origins(shops: dict[str, Shop], settings: Settings) -> list[str]:
    """Origins from CORS_ORIGINS plus each live web shop's own domains."""
    origins = list(settings.cors_origin_list)
    for shop in shops.values():
        if shop.web_settings.web and not shop.demo:
            origins += shop.domains
    return sorted(set(origins))

