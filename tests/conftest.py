import hashlib
import hmac
import json
from pathlib import Path

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.llm import AnthropicResponder
from app.main import build_assistant, create_app
from app.paystack import PaystackClient
from app.whatsapp import WhatsAppClient

ROOT = Path(__file__).resolve().parent.parent
APP_SECRET = "test-app-secret"
VERIFY_TOKEN = "test-verify-token"
PHONE_NUMBER_ID = "111111111111111"
PAYSTACK_SECRET = "sk_test_fake_for_pytest_only"
OWNER = "254799000111"
ADMIN_TOKEN = "test-admin-token"


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        whatsapp_token="test-wa-token",
        whatsapp_phone_number_id=PHONE_NUMBER_ID,
        whatsapp_verify_token=VERIFY_TOKEN,
        whatsapp_app_secret=APP_SECRET,
        anthropic_api_key="test-anthropic-key",
        business_file=str(ROOT / "tests/fixtures/business.yaml"),
        system_prompt_file=str(ROOT / "prompts/system.md"),
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        paystack_secret_key=PAYSTACK_SECRET,
        owner_whatsapp=OWNER,
        admin_token=ADMIN_TOKEN,
        payment_sweep_seconds=0,  # tests call flow.sweep() themselves
        order_cards=False,  # text receipts by default; tests/test_cards.py turns cards on
        public_base_url="",
        render_external_url="",
    )


class FakeAnthropic:
    """Mocks the Anthropic Messages API over HTTP. Set `.reply` / `.status` per test."""

    def __init__(self):
        self.reply = "Karibu! Our chamomile tea is KES 100. Would you like rider delivery?"
        self.status = 200
        self.requests: list[dict] = []  # normal replies
        # Order-intent extraction (structured output). Tests set this to steer the flow.
        self.intent: dict = {"intent": "question", "items": []}
        self.intent_requests: list[dict] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        if "format" in (body.get("output_config") or {}):
            self.intent_requests.append(body)
            return httpx2.Response(200, json={
                "id": "msg_intent", "type": "message", "role": "assistant", "model": body["model"],
                "content": [{"type": "text", "text": json.dumps(self.intent)}],
                "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 10},
            })
        self.requests.append(body)
        if self.status != 200:
            return httpx2.Response(self.status, json={"type": "error", "error": {"type": "api_error", "message": "boom"}})
        return httpx2.Response(200, json={
            "id": "msg_test", "type": "message", "role": "assistant", "model": body["model"],
            "content": [{"type": "text", "text": self.reply}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 10},
        })

    def responder(self, settings: Settings) -> AnthropicResponder:
        client = httpx2.Client(transport=httpx2.MockTransport(self.handler))
        r = AnthropicResponder(settings.anthropic_api_key, settings.llm_model, http_client=client)
        r.client = r.client.with_options(max_retries=0)
        return r


class FakeMeta:
    """Mocks graph.facebook.com and records what we sent."""

    def __init__(self):
        self.requests: list[dict] = []
        self.uploads: list[bytes] = []  # media uploads (order card PNGs)
        self.fail_interactive = False  # simulate WhatsApp refusing buttons/lists
        self.fail_media = False  # simulate a failed media upload

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "graph.facebook.com"
        if request.url.path == f"/v21.0/{PHONE_NUMBER_ID}/media":
            if self.fail_media:
                return httpx.Response(500, json={"error": {"message": "upload failed (test)"}})
            content = request.read()
            assert b'name="messaging_product"' in content
            assert b"image/png" in content or b"application/pdf" in content
            self.uploads.append(content)
            return httpx.Response(200, json={"id": f"media-{len(self.uploads)}"})
        assert request.url.path == f"/v21.0/{PHONE_NUMBER_ID}/messages"
        body = json.loads(request.content)
        if self.fail_interactive and body.get("type") == "interactive":
            return httpx.Response(400, json={"error": {"message": "interactive refused (test)"}})
        self.requests.append(body)
        return httpx.Response(200, json={"messages": [{"id": "wamid.out"}]})

    @property
    def sent_texts(self) -> list[dict]:
        return [r for r in self.requests if r.get("type") == "text"]

    @property
    def sent_messages(self) -> list[dict]:
        """Texts, interactive (button / list / link) and image messages, in order."""
        return [r for r in self.requests if r.get("type") in ("text", "interactive", "image")]

    @property
    def documents(self) -> list[dict]:
        return [r for r in self.requests if r.get("type") == "document"]

    @property
    def read_receipts(self) -> list[dict]:
        return [r for r in self.requests if r.get("status") == "read"]


class FakePaystack:
    """Mocks api.paystack.co. Set `.charge_response` / `.verify_response` per test."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.charge_status_code = 200
        self.charge_response: dict = {"status": True, "message": "Charge attempted",
                                      "data": {"status": "pay_offline", "display_text": "Please complete on your phone"}}
        self.verify_status_code = 200
        self.verify_response: dict = {"status": True, "data": {"status": "ongoing"}}

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.paystack.co"
        assert request.headers["Authorization"] == f"Bearer {PAYSTACK_SECRET}"
        self.requests.append(request)
        if request.method == "POST" and request.url.path == "/charge":
            return httpx.Response(self.charge_status_code, json=self.charge_response)
        if request.method == "GET" and request.url.path.startswith("/transaction/verify/"):
            return httpx.Response(self.verify_status_code, json=self.verify_response)
        return httpx.Response(404, json={"status": False, "message": "unexpected"})

    @property
    def charges(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests if r.url.path == "/charge"]

    @property
    def verifies(self) -> list[str]:
        return [r.url.path.rsplit("/", 1)[1] for r in self.requests if r.url.path.startswith("/transaction/verify/")]


@pytest.fixture
def fake_paystack():
    return FakePaystack()


@pytest.fixture
def fake_anthropic():
    return FakeAnthropic()


@pytest.fixture
def fake_meta():
    return FakeMeta()


@pytest.fixture
def assistant(settings, fake_anthropic):
    return build_assistant(settings, llm=fake_anthropic.responder(settings))


@pytest.fixture
def client(settings, fake_anthropic, fake_meta, fake_paystack):
    wa = WhatsAppClient(settings.whatsapp_token, PHONE_NUMBER_ID, transport=httpx.MockTransport(fake_meta.handler))
    ps = PaystackClient(settings.paystack_secret_key, transport=httpx.MockTransport(fake_paystack.handler))
    app = create_app(settings, llm=fake_anthropic.responder(settings), whatsapp=wa, paystack=ps)
    with TestClient(app) as c:
        yield c


def sign(body: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def webhook_payload(message: dict | None = None, statuses: list | None = None) -> dict:
    value = {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": "15550001111", "phone_number_id": PHONE_NUMBER_ID},
    }
    if message:
        value["contacts"] = [{"profile": {"name": "Wanjiku"}, "wa_id": message["from"]}]
        value["messages"] = [message]
    if statuses:
        value["statuses"] = statuses
    return {"object": "whatsapp_business_account",
            "entry": [{"id": "WABA_ID", "changes": [{"field": "messages", "value": value}]}]}


def text_message(body: str, msg_id: str = "wamid.TEST1", sender: str = "254712345678") -> dict:
    return {"from": sender, "id": msg_id, "timestamp": "1762600000", "type": "text", "text": {"body": body}}
