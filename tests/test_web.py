"""Website chat widget, demo pages and CORS. The model, Meta and Paystack are all mocked."""

from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.paystack import PaystackClient
from app.web import RateLimiter
from app.whatsapp import WhatsAppClient
from tests.conftest import PHONE_NUMBER_ID, ROOT

SHOPS = ROOT / "tests/fixtures/shops"
SID = "sess-0123456789abcdef"
CHAMOMILE = "Test Chamomile Night Tea"


def make_client(settings, fake_anthropic, fake_meta, fake_paystack, **overrides):
    s = settings.model_copy(update={"shops_dir": str(SHOPS), "demo_mode": True,
                                    "cors_origins": "https://jbnmedia.org,http://localhost:5173", **overrides})
    wa = WhatsAppClient(s.whatsapp_token, PHONE_NUMBER_ID, transport=httpx.MockTransport(fake_meta.handler))
    ps = PaystackClient(s.paystack_secret_key, transport=httpx.MockTransport(fake_paystack.handler))
    return TestClient(create_app(s, llm=fake_anthropic.responder(s), whatsapp=wa, paystack=ps))


@pytest.fixture
def web(settings, fake_anthropic, fake_meta, fake_paystack):
    with make_client(settings, fake_anthropic, fake_meta, fake_paystack) as c:
        yield c


def chat(c, message, shop="demo-herbs", session=SID, **headers):
    return c.post("/web/chat", json={"shop_id": shop, "session_id": session, "message": message}, headers=headers)


# ---------------------------------------------------------------- chat

def test_happy_path_answers_from_the_model(web, fake_anthropic):
    r = chat(web, "Do you have something for sleep?")
    assert r.status_code == 200
    assert r.json() == {"reply": fake_anthropic.reply, "handoff": False, "whatsapp_url": None, "whatsapp_label": None}
    system = fake_anthropic.requests[-1]["system"]
    assert "website chat assistant for Test Herbs" in system
    assert CHAMOMILE in system  # retrieval over that shop's catalogue
    assert "Never claim to be a human" in system  # same guardrails as WhatsApp
    assert "never say a product treats, cures or prevents a disease" in system.lower()


def test_history_is_kept_per_session_with_the_whatsapp_limit(web, fake_anthropic, settings):
    for i in range(8):
        chat(web, f"question number {i} about tea")
    sent = fake_anthropic.requests[-1]["messages"]
    assert len(sent) <= settings.history_limit
    assert sent[-1] == {"role": "user", "content": "question number 7 about tea"}
    assert {"role": "assistant", "content": fake_anthropic.reply} in sent

    chat(web, "hello from someone else", session="other-session-123")
    assert fake_anthropic.requests[-1]["messages"] == [{"role": "user", "content": "hello from someone else"}]


def test_same_session_id_in_another_shop_is_a_separate_chat(web, fake_anthropic):
    chat(web, "first question about tea", shop="demo-herbs")
    chat(web, "hi there friend", shop="live-herbs")
    assert fake_anthropic.requests[-1]["messages"] == [{"role": "user", "content": "hi there friend"}]


def test_unknown_or_switched_off_shop_is_404(web, fake_anthropic):
    assert chat(web, "hi", shop="no-such-shop").status_code == 404
    assert chat(web, "hi", shop="off-herbs").status_code == 404
    assert chat(web, "hi", shop="Bad_Name").status_code == 404  # bad file name was skipped
    assert web.get("/web/config/no-such-shop").status_code == 404
    assert web.get("/web/config/off-herbs").status_code == 404
    assert fake_anthropic.requests == []


@pytest.mark.parametrize("message", ["", "   ", "x" * 1001])
def test_message_length_is_validated(web, fake_anthropic, message):
    assert chat(web, message).status_code == 422
    assert fake_anthropic.requests == []


def test_1000_characters_is_allowed(web):
    assert chat(web, "a" * 1000).status_code == 200


@pytest.mark.parametrize("session", ["short", "has spaces in it", "x" * 65, "<script>alert(1)</script>"])
def test_session_id_is_validated(web, session):
    assert chat(web, "hello", session=session).status_code == 422


def test_rate_limit_per_session(settings, fake_anthropic, fake_meta, fake_paystack):
    with make_client(settings, fake_anthropic, fake_meta, fake_paystack, web_rate_limit=3) as c:
        assert [chat(c, f"q {i} tea").status_code for i in range(3)] == [200, 200, 200]
        r = chat(c, "one more")
        assert r.status_code == 429
        assert "wait a few minutes" in r.json()["reply"]
        assert len(fake_anthropic.requests) == 3  # the blocked message never reached the model


def test_rate_limit_per_ip_across_sessions(settings, fake_anthropic, fake_meta, fake_paystack):
    with make_client(settings, fake_anthropic, fake_meta, fake_paystack, web_rate_limit=2) as c:
        ip = {"cf-connecting-ip": "203.0.113.9"}
        assert chat(c, "a tea", session="session-aaaaaaaa", **ip).status_code == 200
        assert chat(c, "b tea", session="session-bbbbbbbb", **ip).status_code == 200
        assert chat(c, "c tea", session="session-cccccccc", **ip).status_code == 429
        assert chat(c, "d tea", session="session-dddddddd", **{"cf-connecting-ip": "203.0.113.10"}).status_code == 200


def test_rate_limiter_window_slides():
    rl = RateLimiter(2, 600)
    assert rl.allow("k", now=0) and rl.allow("k", now=1)
    assert not rl.allow("k", now=599)
    assert rl.allow("k", now=601)


# ---------------------------------------------------------------- handoff

def test_asking_for_a_human_returns_a_wa_me_link(web, fake_anthropic):
    r = chat(web, "I want to talk to a human please")
    body = r.json()
    assert body["handoff"] is True
    assert body["whatsapp_url"].startswith("https://wa.me/254700000001?text=")
    assert body["whatsapp_label"] == "Continue on WhatsApp"
    assert "wa.me" not in body["reply"] and "254700000001" not in body["reply"]  # a button, not raw text
    assert fake_anthropic.requests == []  # decided by the word list, like WhatsApp


def test_complaint_from_the_model_hands_off(web, fake_anthropic):
    fake_anthropic.intent = {"intent": "complaint", "items": []}
    body = chat(web, "the parcel came damaged").json()
    assert body["handoff"] is True and body["whatsapp_url"].startswith("https://wa.me/254700000001?")
    assert "wa.me" not in body["reply"]


def test_unsure_answer_hands_off_with_the_answer_kept(web, fake_anthropic):
    fake_anthropic.reply = "Good question! Let me check with the team on that."
    body = chat(web, "Do you ship to Uganda?").json()
    assert body["handoff"] is True
    assert body["reply"].startswith("Good question! Let me check with the team")
    assert body["reply"].endswith("tap Continue on WhatsApp below.") and "wa.me" not in body["reply"]
    assert body["whatsapp_url"].startswith("https://wa.me/254700000001?")


def test_a_wa_me_link_written_by_the_model_becomes_the_shops_button(web, fake_anthropic):
    fake_anthropic.reply = "We deliver there! For the exact fee, chat with us: https://wa.me/254799999999?text=Hi."
    body = chat(web, "Do you deliver to Westlands?").json()
    assert body["reply"] == "We deliver there! For the exact fee, chat with us"
    assert "254799999999" not in body["reply"] and "wa.me" not in body["reply"]
    assert body["whatsapp_url"].startswith("https://wa.me/254700000001?")  # the shop's number, not the model's
    assert body["whatsapp_label"] == "Continue on WhatsApp"


def test_model_failure_hands_off(web, fake_anthropic):
    fake_anthropic.status = 500
    body = chat(web, "what teas do you have").json()
    assert body["handoff"] is True
    assert "Let me check with the team" in body["reply"]


def test_handoff_link_defaults_to_the_shops_handoff_phone(web):
    body = chat(web, "agent", shop="live-herbs").json()
    assert body["whatsapp_url"].startswith("https://wa.me/254700000000?")  # handoff_phone in business.yaml


# ---------------------------------------------------------------- orders

def test_demo_order_never_calls_paystack(web, fake_anthropic, fake_paystack):
    fake_anthropic.intent = {"intent": "order", "items": [{"product": CHAMOMILE, "quantity": 2}]}
    body = chat(web, "I want 2 chamomile").json()
    assert "2 × Test Chamomile Night Tea: KES 200" in body["reply"]
    assert "Items total: KES 200" in body["reply"]
    assert "In the live version this sends an M-Pesa prompt" in body["reply"]
    assert body["whatsapp_url"] is None and body["handoff"] is False
    assert fake_paystack.requests == []


def test_live_order_continues_on_whatsapp_with_the_order_prefilled(web, fake_anthropic, fake_paystack):
    fake_anthropic.intent = {"intent": "order", "items": [{"product": CHAMOMILE, "quantity": 3}]}
    body = chat(web, "nataka tatu chamomile", shop="live-herbs").json()
    assert body["whatsapp_label"] == "Continue on WhatsApp"
    url = body["whatsapp_url"]
    assert url.startswith("https://wa.me/254700000000?text=")
    prefilled = unquote(url.split("text=", 1)[1])
    assert "Live Herbs" in prefilled and "3 × Test Chamomile Night Tea: KES 300" in prefilled
    assert "Continue on WhatsApp" in body["reply"] and "demo" not in body["reply"]
    assert fake_paystack.requests == []


def test_order_problems_use_the_shared_catalogue_checks(web, fake_anthropic):
    fake_anthropic.intent = {"intent": "order", "items": [{"product": CHAMOMILE, "quantity": 50}]}
    body = chat(web, "50 chamomile").json()
    assert "1 to 20" in body["reply"] and "M-Pesa" not in body["reply"]


# ---------------------------------------------------------------- config, widget, demo pages, CORS

def test_config_for_the_widget(web):
    cfg = web.get("/web/config/demo-herbs").json()
    assert cfg["name"] == "Test Herbs" and cfg["demo"] is True
    assert cfg["color"] == "#1f7a4d"  # no brand_color: default
    assert cfg["greeting"] == "Hi! I'm Test Herbs's assistant. Ask me about products, prices or delivery."


def test_widget_is_served_small_and_never_uses_innerhtml(web):
    r = web.get("/static/widget.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]
    assert len(r.content) < 15 * 1024
    assert "innerHTML" not in r.text and "insertAdjacentHTML" not in r.text and "document.write" not in r.text
    assert "attachShadow" in r.text and "data-shop" in r.text
    assert "Chats aren't saved" in r.text  # demo notice in the widget


def test_demo_page(web):
    r = web.get("/demo/demo-herbs")
    assert r.status_code == 200
    html = r.text
    assert "<title>Test Herbs: your shop assistant (demo)</title>" in html
    assert '<meta name="robots" content="noindex, nofollow">' in html
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    assert html.count('class="q"') == 3
    assert f"What is {CHAMOMILE} good for?" in html
    assert 'data-shop="demo-herbs" data-open="true"' in html
    closed = web.get("/demo/demo-herbs?open=0").text  # for recordings: starts with just the bubble
    assert 'data-shop="demo-herbs" data-open="false"' in closed
    assert '<a href="https://www.jbnmedia.org" rel="noopener">JBN Media</a>' in html
    assert "chats aren't saved" in html


def test_demo_has_no_public_list_and_only_demo_shops_get_pages(web):
    assert web.get("/demo").status_code == 404
    assert web.get("/demo/").status_code == 404
    assert web.get("/demo/live-herbs").status_code == 404
    assert web.get("/demo/no-such-shop").status_code == 404


def test_without_demo_mode_demo_shops_are_not_loaded(settings, fake_anthropic, fake_meta, fake_paystack):
    with make_client(settings, fake_anthropic, fake_meta, fake_paystack, demo_mode=False) as c:
        assert c.get("/demo/demo-herbs").status_code == 404
        assert chat(c, "hi", shop="demo-herbs").status_code == 404
        assert chat(c, "hi there friend", shop="live-herbs").status_code == 200


def test_no_shops_dir_means_no_web_chat(client):
    assert chat(client, "hi").status_code == 404
    assert client.get("/health").json()["ok"] is True


def test_cors_allows_only_configured_origins_and_live_shop_domains(web):
    def preflight(origin):
        return web.options("/web/chat", headers={"Origin": origin, "Access-Control-Request-Method": "POST",
                                                 "Access-Control-Request-Headers": "content-type"})
    assert preflight("https://jbnmedia.org").headers.get("access-control-allow-origin") == "https://jbnmedia.org"
    assert preflight("https://live-herbs.example").status_code == 200
    assert preflight("http://localhost:5173").status_code == 200
    bad = preflight("https://evil.example")
    assert bad.status_code == 400 and "access-control-allow-origin" not in bad.headers
    r = chat(web, "hello there", **{"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers


# ---------------------------------------------------------------- real shop files

@pytest.mark.parametrize("folder,shop_id,demo,web_on", [
    ("data/shops/demo", "goherbal", True, True),
    ("data/shops/demo", "jbnmedia", False, True),
    ("data/shops/goherbal", "goherbal", False, False),
])
def test_real_shop_files_load(settings, fake_anthropic, folder, shop_id, demo, web_on):
    from app.shops import load_shops
    from app.store import Store
    shops = load_shops(str(ROOT / folder), demo_mode=True, store=Store(settings.database_url),
                       llm=fake_anthropic.responder(settings), prompt_file=settings.system_prompt_file)
    shop = shops[shop_id]
    assert shop.demo is demo and shop.web_settings.web is web_on
    if folder.endswith("demo"):  # demo instance: strangers reach Jessy, not the shop
        assert shop.whatsapp_digits == "254115393779"


def test_goherbal_service_refuses_demo_shop_files(settings, fake_anthropic):
    from app.shops import load_shops
    from app.store import Store
    shops = load_shops(str(ROOT / "data/shops/demo"), demo_mode=False, store=Store(settings.database_url),
                       llm=fake_anthropic.responder(settings), prompt_file=settings.system_prompt_file)
    assert "goherbal" not in shops and "jbnmedia" in shops


def test_whatsapp_prompt_wording_is_unchanged_by_the_web_channel(assistant):
    prompt = assistant.build_system_prompt("chamomile for sleep")
    assert prompt.startswith("You are the WhatsApp assistant for Test Herbs. You chat with customers on WhatsApp.")
    assert "The website checkout also works." in prompt
    assert "Traditionally used for:" in prompt



def test_business_notes_reach_the_prompt():
    from app.business import Business
    b = Business(name="X", notes=["Projects start with a 50% deposit."])
    assert "Other facts:\n- Projects start with a 50% deposit." in b.facts_text()
    assert "Other facts" not in Business(name="Y").facts_text()


def test_unclear_order_gets_a_normal_answer_not_the_canned_question(web, fake_anthropic):
    fake_anthropic.intent = {"intent": "order", "items": []}
    body = chat(web, "I want something for my shop").json()
    assert body["reply"] == fake_anthropic.reply
    assert "how many" not in body["reply"].lower()
    assert fake_anthropic.requests  # went to the model


def test_whatsapp_still_asks_which_product_for_an_unclear_order():
    from app.core import check_items
    from app.business import Business
    check = check_items([], Business(name="X"), 20, "en")
    assert check.unclear and check.error == "Which product would you like, and how many?"
