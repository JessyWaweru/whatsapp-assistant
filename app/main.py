"""FastAPI app: the WhatsApp webhook. Run with: uvicorn app.main:app --port 8000"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, Query, Request, Response
from fastapi.responses import PlainTextResponse

from app.assistant import Assistant
from app.business import load_business
from app.config import Settings, get_settings
from app.llm import AnthropicResponder, Responder
from app.retrieval import BM25Retriever
from app.store import Store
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
) -> FastAPI:
    settings = settings or get_settings()
    assistant = build_assistant(settings, llm)
    wa = whatsapp or WhatsAppClient(settings.whatsapp_token, settings.whatsapp_phone_number_id)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        await wa.aclose()

    app = FastAPI(title="whatsapp-assistant", lifespan=lifespan)
    app.state.assistant = assistant

    async def handle(msg: IncomingMessage) -> None:
        await wa.mark_read(msg.id)
        if msg.type != "text" or not msg.text:
            await wa.send_text(msg.sender, assistant.business.messages.non_text)
            return
        answer = await asyncio.to_thread(assistant.reply, msg.sender, msg.text)
        await wa.send_text(msg.sender, answer)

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

    @app.get("/health")
    def health():
        return {"ok": True, "business": assistant.business.name}

    return app


def __getattr__(name: str):
    # `uvicorn app.main:app` builds the app on first access, so importing this module stays cheap.
    if name == "app":
        logging.basicConfig(level=logging.INFO)
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
