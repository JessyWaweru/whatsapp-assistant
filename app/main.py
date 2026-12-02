"""FastAPI app: the WhatsApp webhook and the website chat. Run with: uvicorn app.main:app --port 8000"""

import asyncio
import base64
import hmac
import html as html_lib
import json
import logging
import re
from contextlib import asynccontextmanager, suppress

from fastapi import BackgroundTasks, FastAPI, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from app.assistant import Assistant
from app.business import load_business
from app.cards import when
from app.config import Settings, get_settings
from app.flow import Flow
from app.intent import AnthropicIntentExtractor, IntentExtractor
from app.llm import AnthropicResponder, Responder
from app.orders import OrderBook
from app.paystack import PaystackClient, verify_paystack_signature
from app.receipt_page import receipt_html
from app.retrieval import BM25Retriever
from app.shops import load_shops
from app.store import Store
from app.web import cors_origins, web_router
from app.whatsapp import IncomingMessage, WhatsAppClient, parse_messages, verify_signature

log = logging.getLogger(__name__)


def build_assistant(settings: Settings, llm: Responder | None = None, store: Store | None = None) -> Assistant:
    business = load_business(settings.business_file)
    if not business.real_products:
        log.warning("%s has no real products yet (only placeholders).", settings.business_file)
    return Assistant.from_files(
        business,
        BM25Retriever(business.real_products),
        store or Store(settings.database_url),
        llm or AnthropicResponder(settings.anthropic_api_key, settings.llm_model),
        settings.system_prompt_file,
        top_k=settings.top_k_products,
        history_limit=settings.history_limit,
        max_words=settings.max_reply_words,
    )


def create_app(
    settings: Settings | None = None,
    llm: Responder | None = None,
    whatsapp: WhatsAppClient | None = None,
    paystack: PaystackClient | None = None,
    extractor: IntentExtractor | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    llm = llm or AnthropicResponder(settings.anthropic_api_key, settings.llm_model)
    assistant = build_assistant(settings, llm)
    wa = whatsapp or WhatsAppClient(settings.whatsapp_token, settings.whatsapp_phone_number_id)
    ps = paystack or PaystackClient(settings.paystack_secret_key, settings.paystack_base_url)
    flow = Flow(
        assistant,
        OrderBook(assistant.store.engine),
        extractor or AnthropicIntentExtractor(llm, assistant.business),
        wa, ps, settings,
    )

    async def sweeper() -> None:
        while True:
            await asyncio.sleep(settings.payment_sweep_seconds)
            try:
                await flow.sweep()
            except Exception:  # keep sweeping whatever happens to one round
                log.exception("payment sweep failed")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        task = asyncio.create_task(sweeper()) if settings.payment_sweep_seconds > 0 else None
        yield
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await wa.aclose()
        await ps.aclose()

    app = FastAPI(title="whatsapp-assistant", lifespan=lifespan)
    app.state.assistant = assistant
    app.state.flow = flow

    # Website chat widget + demo pages: same store and model, one Assistant per shop file.
    shops = load_shops(settings.shops_dir, settings.demo_mode, assistant.store, llm, settings.system_prompt_file,
                       top_k=settings.top_k_products, history_limit=settings.history_limit,
                       max_words=settings.max_reply_words)
    app.state.shops = shops
    app.include_router(web_router(shops, settings))
    origins = cors_origins(shops, settings)
    if origins:
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST"],
                           allow_headers=["Content-Type"], max_age=600)

    async def handle(msg: IncomingMessage) -> None:
        await wa.mark_read(msg.id)
        text = msg.text if msg.type in ("text", "interactive") else None
        await flow.on_message(msg.sender, text, msg.type, msg.reply_id, msg.location)

    @app.get("/webhook")
    def verify(
        mode: str | None = Query(None, alias="hub.mode"),
        token: str | None = Query(None, alias="hub.verify_token"),
        challenge: str | None = Query(None, alias="hub.challenge"),
    ):
        if mode == "subscribe" and settings.whatsapp_verify_token and token == settings.whatsapp_verify_token:
            return PlainTextResponse(challenge or "")
        return Response(status_code=403)

    @app.post("/webhook")
    async def receive(request: Request, background: BackgroundTasks):
        body = await request.body()
        if not verify_signature(settings.whatsapp_app_secret, body, request.headers.get("X-Hub-Signature-256")):
            return Response(status_code=403)
        try:
            payload = json.loads(body)
        except ValueError:
            return Response(status_code=400)

        for msg in parse_messages(payload, settings.whatsapp_phone_number_id or None):
            if assistant.store.claim_message(msg.id):  # False = Meta retried, already handled
                background.add_task(handle, msg)
        return Response(status_code=200)  # answer Meta fast; replies go out in the background

    @app.post("/paystack/webhook")
    async def paystack_webhook(request: Request, background: BackgroundTasks):
        body = await request.body()
        if not verify_paystack_signature(settings.paystack_secret_key, body, request.headers.get("x-paystack-signature")):
            return Response(status_code=401)
        try:
            event = json.loads(body)
        except ValueError:
            log.warning("Paystack webhook: signed but not JSON")
            return Response(status_code=200)
        if event.get("event") == "charge.success":
            data = event.get("data") or {}
            background.add_task(flow.settle, data.get("reference"), data.get("amount"), data.get("currency"))
        return Response(status_code=200)  # answer Paystack fast; the work happens in the background

    def admin_ok(request: Request) -> bool:
        """ADMIN_TOKEN as a Bearer token, or as the password of HTTP Basic auth (any user name) for browsers."""
        auth = request.headers.get("Authorization", "")
        token = ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        elif auth.lower().startswith("basic "):
            with suppress(ValueError, UnicodeDecodeError):
                token = base64.b64decode(auth[6:].strip()).decode().partition(":")[2]
        return bool(settings.admin_token) and hmac.compare_digest(token.encode(), settings.admin_token.encode())

    @app.post("/admin/resume/{phone}")
    def admin_resume(phone: str, request: Request):
        if not admin_ok(request):
            return Response(status_code=401)
        phone = re.sub(r"\D", "", phone)
        was_handoff = flow.resume(phone)
        return JSONResponse({"ok": True, "phone": phone, "was_in_handoff": was_handoff})

    @app.get("/admin/leads/{shop_id}")
    def admin_leads(shop_id: str, request: Request, format: str = "html"):
        """Leads captured by an insurance shop (e.g. the elizabeth-insurance demo). Newest first."""
        if not admin_ok(request):
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="leads"', **receipt_headers})
        shop = shops.get(shop_id)
        if not shop or not shop.agent:
            return Response(status_code=404, headers=receipt_headers)
        leads = shop.agent.leads.captured(shop_id)
        if format == "json":
            return JSONResponse([{"id": x.id, "created_at": when(x.created_at), "name": x.name, "phone": x.phone,
                                  "cover": x.cover, "details": x.summary, "best_time": x.best_time} for x in leads],
                                headers=receipt_headers)
        return HTMLResponse(leads_html(shop.business.name, leads), headers=receipt_headers)

    receipt_headers = {"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store",
                       "Referrer-Policy": "no-referrer"}

    def _receipt_order(token: str):
        order = flow.orders.by_receipt_token(token) if re.fullmatch(r"[A-Za-z0-9_-]{16,64}", token) else None
        return order, (flow.orders.conversation(order.wa_phone).language if order else "en")

    @app.get("/o/{token}")
    def receipt_page(token: str):
        order, lg = _receipt_order(token)
        if not order:
            return Response(status_code=404)
        html = receipt_html(assistant.business, order, flow.orders.items(order.id), lg, f"/o/{token}/card.png",
                            pdf_path=f"/o/{token}/receipt.pdf")
        return HTMLResponse(html, headers=receipt_headers)

    @app.get("/o/{token}/card.png")
    async def receipt_card(token: str):
        order, lg = _receipt_order(token)
        if not order:
            return Response(status_code=404)
        png = await asyncio.to_thread(flow.card_png, order, lg)
        return Response(png, media_type="image/png", headers=receipt_headers)

    @app.get("/o/{token}/receipt.pdf")
    async def receipt_pdf(token: str):
        order, lg = _receipt_order(token)
        if not order or order.status != "paid":  # a receipt only exists once it's paid
            return Response(status_code=404)
        pdf = await asyncio.to_thread(flow.pdf_receipt, order, lg)
        return Response(pdf, media_type="application/pdf", headers={
            **receipt_headers, "Content-Disposition": f'attachment; filename="{flow.pdf_filename(order)}"'})

    @app.get("/health")
    def health():
        return {"ok": True, "business": assistant.business.name}

    return app


def leads_html(shop_name: str, leads: list) -> str:
    from app.insurance import COVER_LABELS

    e = html_lib.escape
    rows = "".join(
        f"<tr><td>{x.id}</td><td>{e(when(x.created_at))}</td><td>{e(x.name or '')}</td>"
        f"<td>{e(x.phone or '')}</td><td>{e(COVER_LABELS.get(x.cover, x.cover))}</td><td>{e(x.summary or '')}</td>"
        f"<td>{e(x.best_time or '')}</td></tr>" for x in leads
    ) or '<tr><td colspan="7">No leads yet.</td></tr>'
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex, nofollow">
<title>Leads: {e(shop_name)}</title>
<style>body{{font-family:system-ui,sans-serif;margin:24px 16px;color:#1c1c1c;background:#fff}}
table{{border-collapse:collapse;width:100%;font-size:.92rem}}th,td{{border-bottom:1px solid #ddd;padding:8px;
text-align:left;vertical-align:top}}th{{background:#f3f3f3}}.wrap{{overflow-x:auto}}</style></head><body>
<h1>Leads: {e(shop_name)}</h1><p>{len(leads)} captured, newest first. Demo data stays in this server's database.</p>
<div class="wrap"><table><tr><th>#</th><th>When</th><th>Name</th><th>Phone</th><th>Cover</th><th>Details</th>
<th>Best time</th></tr>{rows}</table></div></body></html>"""


def __getattr__(name: str):
    # `uvicorn app.main:app` builds the app on first access, so importing this module stays cheap.
    if name == "app":
        logging.basicConfig(level=logging.INFO)
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
