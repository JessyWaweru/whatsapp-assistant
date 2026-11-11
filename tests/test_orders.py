"""Day 2: orders, M-Pesa via Paystack (mocked), verify fallback and human handoff. No real network."""

import hashlib
import hmac
import itertools
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.main import create_app
from app.orders import AWAITING_PAYMENT, CANCELLED, FAILED, HANDOFF, PAID, Order, _now
from app.paystack import PaystackClient, verify_paystack_signature
from app.phone import normalise_mpesa_phone
from app.whatsapp import WhatsAppClient
from tests.conftest import ADMIN_TOKEN, OWNER, PAYSTACK_SECRET, PHONE_NUMBER_ID, sign, text_message, webhook_payload

CUSTOMER = "254712345678"
_ids = itertools.count(1)


def send(client, text: str, sender: str = CUSTOMER):
    body = json.dumps(webhook_payload(text_message(text, msg_id=f"wamid.T{next(_ids)}", sender=sender))).encode()
    r = client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sign(body)})
    assert r.status_code == 200


def paystack_event(client, reference: str, amount: int, currency: str = "KES", signature: str | None = None):
    body = json.dumps({"event": "charge.success",
                       "data": {"reference": reference, "amount": amount, "currency": currency, "status": "success"}}).encode()
    sig = signature or hmac.new(PAYSTACK_SECRET.encode(), body, hashlib.sha512).hexdigest()
    return client.post("/paystack/webhook", content=body, headers={"x-paystack-signature": sig})


def body(m: dict) -> str:
    if m["type"] == "image":
        return m["image"].get("caption", "")
    return m["text"]["body"] if m["type"] == "text" else m["interactive"]["body"]["text"]


def texts_to(fake_meta, phone: str) -> list[str]:
    return [body(m) for m in fake_meta.sent_messages if m["to"] == phone]


def last_to(fake_meta, phone: str = CUSTOMER) -> dict:
    return [m for m in fake_meta.sent_messages if m["to"] == phone][-1]


def button_ids(m: dict) -> list[str]:
    return [b["reply"]["id"] for b in m["interactive"]["action"]["buttons"]]


def orders(client) -> list[Order]:
    with Session(client.app.state.flow.orders.engine) as s:
        return list(s.exec(select(Order).order_by(Order.id)).all())


def conv(client, phone=CUSTOMER):
    return client.app.state.flow.orders.conversation(phone)


def want(fake_anthropic, *items):
    fake_anthropic.intent = {"intent": "order", "items": [{"product": p, "quantity": q} for p, q in items]}


def order_until_awaiting(client, fake_anthropic):
    """2 x Test Chamomile Night Tea (KES 100) + rider (KES 150) = KES 350, charged to the WhatsApp number."""
    want(fake_anthropic, ("Test Chamomile Night Tea", 2))
    send(client, "I want two chamomile teas")
    send(client, "2")
    send(client, "Jane Wanjiku")
    send(client, "YES")
    send(client, "yes")
    order = orders(client)[-1]
    assert order.status == AWAITING_PAYMENT
    return order


# --- catalogue prices, never the LLM's ---

def test_total_comes_from_catalogue_not_llm(client, fake_anthropic, fake_meta):
    fake_anthropic.reply = "Sure, that's KES 5 total!"  # a wrong price from the model must never matter
    want(fake_anthropic, ("Test Chamomile Night Tea", 2), ("Test Moringa Powder", 1))
    send(client, "I want 2 chamomile and a moringa")
    assert "1. Pick-up in town: KES 50" in texts_to(fake_meta, CUSTOMER)[-1]
    send(client, "1")
    send(client, "Jane Wanjiku")
    summary = texts_to(fake_meta, CUSTOMER)[-1]
    assert "*Test Chamomile Night Tea*\n      2 × KES 100 = KES 200" in summary
    assert "🚚 *Pick-up in town*\n      KES 50" in summary
    assert "*Total: KES 650*" in summary
    order = orders(client)[-1]
    assert button_ids(last_to(fake_meta)) == [f"pay:{order.id}", f"cancel:{order.id}"]
    assert (order.total_kes, order.delivery_kes) == (650, 50)
    # the extraction schema only lets the model name catalogue products and quantities: no price field
    schema = fake_anthropic.intent_requests[0]["output_config"]["format"]["schema"]
    assert set(schema["properties"]["items"]["items"]["properties"]) == {"product", "quantity"}
    assert fake_anthropic.requests == []  # the reply model never wrote any order message


def test_rider_fee_is_150_with_top_up_note(client, fake_anthropic, fake_meta):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "ginger tea please")
    assert "2. Same-day Nairobi rider: KES 150 (far areas may need a top-up" in texts_to(fake_meta, CUSTOMER)[-1]
    send(client, "2")
    assert orders(client)[-1].total_kes == 350


@pytest.mark.parametrize("product, qty, expected", [
    ("Imaginary Tea", 1, "couldn't find"),
    ("Test Arnica Muscle Balm", 1, "out of stock"),
    ("Test Ginger Digest Tea", 500, "1 to 20"),
    ("Test Ginger Digest Tea", 0, "1 to 20"),
])
def test_invalid_order_lines_create_no_order(client, fake_anthropic, fake_meta, product, qty, expected):
    want(fake_anthropic, (product, qty))
    send(client, "order")
    assert expected in texts_to(fake_meta, CUSTOMER)[-1]
    assert orders(client) == []


# --- phone normalisation ---

@pytest.mark.parametrize("raw, expected", [
    ("0712345678", "254712345678"),
    ("0712 345 678", "254712345678"),
    ("+254 712-345-678", "254712345678"),
    ("254712345678", "254712345678"),
    ("712345678", "254712345678"),
    ("0110123456", "254110123456"),
    ("+254110123456", "254110123456"),
    ("0812345678", None),       # not a Kenyan mobile prefix
    ("071234567", None),        # too short
    ("+255712345678", None),    # Tanzania
    ("15551234567", None),      # US
    ("07123456789", None),      # too long
    ("hello", None),
    ("", None),
])
def test_normalise_mpesa_phone(raw, expected):
    assert normalise_mpesa_phone(raw) == expected


def test_other_mpesa_number_is_normalised_and_bad_one_rejected(client, fake_anthropic, fake_meta, fake_paystack):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "ginger")
    send(client, "1")
    send(client, "Jane Wanjiku")
    send(client, "yes")
    assert "Tap below to use *+254712345678*" in texts_to(fake_meta, CUSTOMER)[-1]
    send(client, "0812 345 678")
    assert "doesn't look like a Kenyan M-Pesa number" in texts_to(fake_meta, CUSTOMER)[-1]
    assert fake_paystack.charges == []
    send(client, "0110 123 456")
    assert fake_paystack.charges[0]["mobile_money"]["phone"] == "+254110123456"


def test_non_kenyan_whatsapp_number_must_give_mpesa_number(client, fake_anthropic, fake_meta, fake_paystack):
    foreign = "15550009999"
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    for t in ("ginger", "1", "Jane Wanjiku", "yes"):
        send(client, t, sender=foreign)
    assert "Send a Kenyan number" in texts_to(fake_meta, foreign)[-1]
    send(client, "yes", sender=foreign)  # no default to fall back on
    assert fake_paystack.charges == []


# --- the charge ---

def test_charge_request_and_awaiting_payment(client, fake_anthropic, fake_meta, fake_paystack):
    order = order_until_awaiting(client, fake_anthropic)
    [charge] = fake_paystack.charges
    assert charge == {
        "email": "254712345678@customers.jbnmedia.org",
        "amount": 35000,
        "currency": "KES",
        "reference": order.paystack_reference,
        "mobile_money": {"phone": "+254712345678", "provider": "mpesa"},
    }
    assert order.paystack_reference.startswith(f"JBN-{order.id}-")
    assert "Check your phone" in texts_to(fake_meta, CUSTOMER)[-1]


def test_failed_charge_is_retryable_with_new_reference(client, fake_anthropic, fake_meta, fake_paystack):
    fake_paystack.charge_status_code = 400
    fake_paystack.charge_response = {"status": False, "message": "Charge attempted",
                                     "data": {"status": "failed", "gateway_response": "Declined"}}
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    for t in ("ginger", "1", "Jane Wanjiku", "yes", "yes"):
        send(client, t)
    first = orders(client)[-1]
    assert first.status == FAILED
    assert button_ids(last_to(fake_meta)) == [f"retry:{first.id}", f"cancel:{first.id}"]

    fake_paystack.charge_status_code = 200
    fake_paystack.charge_response = {"status": True, "data": {"status": "pay_offline"}}
    send(client, "RETRY")
    second = orders(client)[-1]
    assert second.id == first.id and second.status == AWAITING_PAYMENT
    refs = [c["reference"] for c in fake_paystack.charges]
    assert len(refs) == 2 and refs[0] != refs[1] and refs[1] == second.paystack_reference


# --- Paystack webhook ---

def test_webhook_bad_signature_is_401(client, fake_anthropic, fake_meta):
    order = order_until_awaiting(client, fake_anthropic)
    sent_before = len(fake_meta.sent_texts)
    assert paystack_event(client, order.paystack_reference, 35000, signature="0" * 128).status_code == 401
    r = client.post("/paystack/webhook", json={"event": "charge.success", "data": {}})
    assert r.status_code == 401
    assert orders(client)[-1].status == AWAITING_PAYMENT
    assert len(fake_meta.sent_texts) == sent_before


def test_live_paystack_key_is_refused():
    assert not PaystackClient("sk_live_whatever").configured


def test_signature_helper_rejects_empty_secret():
    assert not verify_paystack_signature("", b"{}", hmac.new(b"", b"{}", hashlib.sha512).hexdigest())


def test_charge_success_with_matching_amount_marks_paid(client, fake_anthropic, fake_meta):
    order = order_until_awaiting(client, fake_anthropic)
    assert paystack_event(client, order.paystack_reference, 35000).status_code == 200
    assert orders(client)[-1].status == PAID
    confirmation = texts_to(fake_meta, CUSTOMER)[-1]
    assert "Payment received" in confirmation and "Total: KES 350" in confirmation
    [alert] = texts_to(fake_meta, OWNER)
    assert f"New paid order #{order.id}" in alert and "+254712345678" in alert and "KES 350" in alert
    assert conv(client).step == "idle"


def test_mismatched_amount_is_not_paid_and_hands_off(client, fake_anthropic, fake_meta):
    order = order_until_awaiting(client, fake_anthropic)
    assert paystack_event(client, order.paystack_reference, 100).status_code == 200
    assert orders(client)[-1].status == HANDOFF
    assert conv(client).mode == "handoff"
    [alert] = texts_to(fake_meta, OWNER)
    assert "Payment problem" in alert and "100 KES" in alert and "35000" in alert
    assert "Payment received" not in " ".join(texts_to(fake_meta, CUSTOMER))


def test_wrong_currency_is_not_paid(client, fake_anthropic):
    order = order_until_awaiting(client, fake_anthropic)
    paystack_event(client, order.paystack_reference, 35000, currency="NGN")
    assert orders(client)[-1].status == HANDOFF


def test_duplicate_webhook_is_idempotent(client, fake_anthropic, fake_meta):
    order = order_until_awaiting(client, fake_anthropic)
    paystack_event(client, order.paystack_reference, 35000)
    sent = len(fake_meta.sent_texts)
    assert paystack_event(client, order.paystack_reference, 35000).status_code == 200
    assert len(fake_meta.sent_texts) == sent
    assert orders(client)[-1].status == PAID


def test_duplicate_mismatch_webhook_alerts_once(client, fake_anthropic, fake_meta):
    order = order_until_awaiting(client, fake_anthropic)
    paystack_event(client, order.paystack_reference, 100)
    paystack_event(client, order.paystack_reference, 100)
    assert len(texts_to(fake_meta, OWNER)) == 1


def test_unknown_reference_alerts_owner(client, fake_meta):
    assert paystack_event(client, "JBN-999-nope", 35000).status_code == 200
    assert "matches no open order" in texts_to(fake_meta, OWNER)[0]


def test_payment_after_cancel_is_not_marked_paid(client, fake_anthropic):
    order = order_until_awaiting(client, fake_anthropic)
    send(client, "cancel")
    paystack_event(client, order.paystack_reference, 35000)
    assert orders(client)[-1].status == HANDOFF  # money arrived for a cancelled order: a human sorts it out


# --- verify fallback ---

async def _sweep(client, minutes: float):
    await client.app.state.flow.sweep(now=_now() + timedelta(minutes=minutes))


def run_sweep(client, minutes: float):
    client.portal.call(_sweep, client, minutes)


def test_no_verify_before_timeout(client, fake_anthropic, fake_paystack):
    order_until_awaiting(client, fake_anthropic)
    run_sweep(client, 1)
    assert fake_paystack.verifies == []


def test_verify_fallback_marks_paid_after_timeout(client, fake_anthropic, fake_meta, fake_paystack):
    order = order_until_awaiting(client, fake_anthropic)
    fake_paystack.verify_response = {"status": True, "data": {"status": "success", "amount": 35000, "currency": "KES"}}
    run_sweep(client, 4)
    assert fake_paystack.verifies == [order.paystack_reference]
    assert orders(client)[-1].status == PAID
    assert "Payment received" in texts_to(fake_meta, CUSTOMER)[-1]
    # a late webhook after verify changes nothing
    sent = len(fake_meta.sent_texts)
    paystack_event(client, order.paystack_reference, 35000)
    assert len(fake_meta.sent_texts) == sent


def test_verify_fallback_mismatch_hands_off(client, fake_anthropic, fake_paystack):
    order_until_awaiting(client, fake_anthropic)
    fake_paystack.verify_response = {"status": True, "data": {"status": "success", "amount": 50, "currency": "KES"}}
    run_sweep(client, 4)
    assert orders(client)[-1].status == HANDOFF


def test_timed_out_pending_charge_becomes_retryable(client, fake_anthropic, fake_meta, fake_paystack):
    order_until_awaiting(client, fake_anthropic)
    fake_paystack.verify_response = {"status": True, "data": {"status": "ongoing"}}
    run_sweep(client, 4)
    assert orders(client)[-1].status == FAILED
    assert "didn't go through" in texts_to(fake_meta, CUSTOMER)[-1]
    assert button_ids(last_to(fake_meta))[0].startswith("retry:")
    send(client, "retry")
    assert orders(client)[-1].status == AWAITING_PAYMENT and len(fake_paystack.charges) == 2


def test_verify_network_error_leaves_order_waiting(client, fake_anthropic, fake_paystack):
    order_until_awaiting(client, fake_anthropic)
    fake_paystack.verify_status_code = 500
    fake_paystack.verify_response = {"status": False, "message": "boom"}
    run_sweep(client, 4)
    assert orders(client)[-1].status == AWAITING_PAYMENT  # try again on the next sweep


def test_customer_says_paid_triggers_verify(client, fake_anthropic, fake_meta, fake_paystack):
    order = order_until_awaiting(client, fake_anthropic)
    send(client, "I've paid")
    assert fake_paystack.verifies == [order.paystack_reference]
    assert "haven't received the payment yet" in texts_to(fake_meta, CUSTOMER)[-1]
    assert orders(client)[-1].status == AWAITING_PAYMENT
    fake_paystack.verify_response = {"status": True, "data": {"status": "success", "amount": 35000, "currency": "KES"}}
    send(client, "nimelipa")
    assert orders(client)[-1].status == PAID


# --- CANCEL ---

def test_cancel_during_confirmation(client, fake_anthropic, fake_meta, fake_paystack):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "ginger")
    send(client, "1")
    send(client, "CANCEL")
    assert orders(client)[-1].status == CANCELLED
    assert "cancelled" in texts_to(fake_meta, CUSTOMER)[-1]
    assert conv(client).step == "idle"
    send(client, "yes")  # a stray YES after cancelling charges nothing
    assert fake_paystack.charges == []


def test_cancel_while_awaiting_payment(client, fake_anthropic, fake_meta):
    order_until_awaiting(client, fake_anthropic)
    send(client, "cancel please")
    assert orders(client)[-1].status == CANCELLED
    assert "ignore it" in texts_to(fake_meta, CUSTOMER)[-1]


def test_cancel_with_nothing_open(client, fake_meta):
    send(client, "cancel")
    assert "no open order" in texts_to(fake_meta, CUSTOMER)[-1]


def test_question_mid_order_keeps_the_order(client, fake_anthropic, fake_meta):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "ginger")
    send(client, "1")
    send(client, "Jane Wanjiku")
    fake_anthropic.intent = {"intent": "question", "items": []}
    fake_anthropic.reply = "Pick-up is KES 50."
    send(client, "how much is pick-up?")
    assert texts_to(fake_meta, CUSTOMER)[-1].endswith("reply YES to pay with M-Pesa, or CANCEL.")
    send(client, "yes")
    assert "Which M-Pesa number" in texts_to(fake_meta, CUSTOMER)[-1]


def test_order_state_survives_restart(settings, fake_anthropic, fake_meta, fake_paystack):
    def make_client():
        wa = WhatsAppClient("t", PHONE_NUMBER_ID, transport=httpx.MockTransport(fake_meta.handler))
        ps = PaystackClient(PAYSTACK_SECRET, transport=httpx.MockTransport(fake_paystack.handler))
        return TestClient(create_app(settings, llm=fake_anthropic.responder(settings), whatsapp=wa, paystack=ps))

    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    with make_client() as c:
        send(c, "ginger")
        send(c, "1")
        send(c, "Jane Wanjiku")
    with make_client() as c:  # "restart"
        send(c, "yes")
        send(c, "yes")
    assert fake_paystack.charges[0]["amount"] == 25000


# --- human handoff ---

def test_handoff_alerts_owner_and_customer_sees_only_a_short_message(client, fake_anthropic, fake_meta):
    send(client, "Bei ya chai?")
    send(client, "Nataka kuongea na mtu")
    alert = last_to(fake_meta, OWNER)
    text = body(alert)
    assert "Customer needs a person" in text and "+254712345678" in text and "Customer asked for a person" in text
    assert "Customer: Bei ya chai?" in text and "Customer: Nataka kuongea na mtu" in text
    assert "https://wa.me/254712345678" in text and "POST" not in text
    assert button_ids(alert) == [f"resolve:{CUSTOMER}"]
    customer_side = everything_sent_to(fake_meta)
    assert "Reason" not in customer_side and "wa.me" not in customer_side and "Last messages" not in customer_side
    assert texts_to(fake_meta, CUSTOMER)[-1].startswith("Sure! I've passed this to the team")


def test_bot_keeps_helping_during_a_handoff(client, fake_anthropic, fake_meta):
    send(client, "agent")
    fake_anthropic.reply = "Our chamomile tea is KES 100."
    send(client, "How much is the chamomile tea?")
    assert texts_to(fake_meta, CUSTOMER)[-1] == "Our chamomile tea is KES 100."
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "I want one ginger tea")  # ordering still works too
    assert orders(client)[-1].status == "draft"
    assert len(texts_to(fake_meta, OWNER)) == 1  # nothing new for the owner


def test_second_human_need_during_open_case_is_forwarded_not_reopened(client, fake_anthropic, fake_meta):
    send(client, "agent")
    fake_anthropic.reply = "Hmm, let me check with the team on that."
    send(client, "Can you deliver to Kisumu tomorrow?")
    assert texts_to(fake_meta, CUSTOMER)[-1].startswith("I've already passed this to the team")
    alerts = texts_to(fake_meta, OWNER)
    assert len(alerts) == 2 and "More for the open case" in alerts[1]
    assert "Customer: Can you deliver to Kisumu tomorrow?" in alerts[1]
    assert texts_to(fake_meta, CUSTOMER).count(texts_to(fake_meta, CUSTOMER)[0]) == 1  # no second handoff message


def test_handoff_mid_order_keeps_the_order(client, fake_anthropic, fake_meta):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "I want ginger tea")
    send(client, "1")
    send(client, "Jane Wanjiku")
    send(client, "I want a refund for my last order")
    assert texts_to(fake_meta, CUSTOMER)[-1].endswith("reply YES to pay with M-Pesa, or CANCEL.")
    send(client, "yes")
    assert "Which M-Pesa number" in texts_to(fake_meta, CUSTOMER)[-1]


def test_owner_resolves_case_with_button(client, fake_anthropic, fake_meta):
    send(client, "agent")
    tap(client, f"resolve:{CUSTOMER}", "✅ Resolved", sender=OWNER)
    assert conv(client).mode == "bot"
    assert texts_to(fake_meta, OWNER)[-1] == "✅ Case closed for +254712345678."
    send(client, "agent")  # a new problem later opens a new case
    assert "Customer needs a person" in texts_to(fake_meta, OWNER)[-1]


def test_owner_resolves_case_by_typing(client, fake_meta):
    send(client, "agent")
    send(client, "Resolved +254 712 345 678", sender=OWNER)
    assert conv(client).mode == "bot"
    send(client, "resolved 254712345678", sender=OWNER)
    assert "no open case" in texts_to(fake_meta, OWNER)[-1]


def test_customer_cannot_close_their_own_case(client, fake_meta):
    send(client, "agent")
    tap(client, f"resolve:{CUSTOMER}", "✅ Resolved")
    send(client, f"resolved {CUSTOMER}")
    assert conv(client).mode == "handoff"


def test_owner_can_also_chat_as_a_customer(client, fake_anthropic, fake_meta):
    send(client, "Do you have something for sleep?", sender=OWNER)  # testing from the owner phone
    assert texts_to(fake_meta, OWNER)[-1] == fake_anthropic.reply


@pytest.mark.parametrize("text", ["agent", "I want a human", "I need a refund", "I have a complaint"])
def test_handoff_keywords(client, fake_meta, fake_anthropic, text):
    send(client, text)
    assert conv(client).mode == "handoff"
    assert len(texts_to(fake_meta, OWNER)) == 1
    assert fake_anthropic.requests == [] and fake_anthropic.intent_requests == []


def test_llm_flags_complaint(client, fake_anthropic):
    fake_anthropic.intent = {"intent": "complaint", "items": []}
    send(client, "Mzigo ilifika imeharibika")
    assert conv(client).mode == "handoff" and conv(client).handoff_reason == "Complaint or refund mentioned"


def test_unsure_answer_hands_off(client, fake_anthropic, fake_meta):
    fake_anthropic.reply = "Hmm, let me check with the team on that."
    send(client, "Do you ship to Uganda?")
    assert conv(client).mode == "handoff"
    assert "couldn't answer" in texts_to(fake_meta, OWNER)[0]
    assert texts_to(fake_meta, CUSTOMER) == [client.app.state.assistant.business.messages.handoff]


def test_llm_outage_hands_off(client, fake_anthropic):
    fake_anthropic.status = 500
    send(client, "Bei ya chai?")
    assert conv(client).mode == "handoff"


def test_admin_resume_requires_token(client, fake_meta):
    send(client, "agent")
    assert client.post(f"/admin/resume/{CUSTOMER}").status_code == 401
    assert client.post(f"/admin/resume/{CUSTOMER}", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.post(f"/admin/resume/{CUSTOMER}", headers={"X-Admin-Token": ADMIN_TOKEN}).status_code == 401
    assert conv(client).mode == "handoff"

    r = client.post("/admin/resume/+254712345678", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert r.status_code == 200 and r.json() == {"ok": True, "phone": CUSTOMER, "was_in_handoff": True}
    assert conv(client).mode == "bot"


def test_admin_resume_disabled_without_admin_token(settings, fake_anthropic):
    settings.admin_token = ""
    with TestClient(create_app(settings, llm=fake_anthropic.responder(settings))) as c:
        assert c.post(f"/admin/resume/{CUSTOMER}", headers={"Authorization": "Bearer "}).status_code == 401


# --- buttons and list taps ---

def tap(client, reply_id: str, title: str, kind: str = "button_reply", sender: str = CUSTOMER):
    msg = {"from": sender, "id": f"wamid.T{next(_ids)}", "timestamp": "1762600000", "type": "interactive",
           "interactive": {"type": kind, kind: {"id": reply_id, "title": title}}}
    body = json.dumps(webhook_payload(msg)).encode()
    assert client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sign(body)}).status_code == 200


def test_whole_order_by_tapping(client, fake_anthropic, fake_meta, fake_paystack):
    want(fake_anthropic, ("Test Chamomile Night Tea", 2))
    send(client, "I want two chamomile teas")
    menu = last_to(fake_meta)["interactive"]
    assert menu["type"] == "list" and menu["action"]["button"] == "Choose delivery"
    rows = menu["action"]["sections"][0]["rows"]
    order_id = orders(client)[-1].id
    assert [r["id"] for r in rows] == [f"dlv:{order_id}:1", f"dlv:{order_id}:2"]
    assert rows[1]["description"] == "KES 150 · far areas may need a top-up"

    tap(client, f"dlv:{order_id}:2", "Same-day Nairobi rider", kind="list_reply")
    assert "full name" in texts_to(fake_meta, CUSTOMER)[-1]
    send(client, "Jane Wanjiku")
    assert "*Total: KES 350*" in texts_to(fake_meta, CUSTOMER)[-1]
    tap(client, f"pay:{order_id}", "💳 Pay with M-Pesa")
    assert button_ids(last_to(fake_meta))[0] == f"usenum:{order_id}"
    tap(client, f"usenum:{order_id}", "✅ Use this number")
    assert fake_paystack.charges[0]["amount"] == 35000
    assert button_ids(last_to(fake_meta)) == [f"paid:{order_id}", f"cancel:{order_id}"]
    # the history shows what the customer saw, not our internal ids
    history = [m.content for m in client.app.state.assistant.store.recent_messages(CUSTOMER, 20) if m.role == "user"]
    assert "💳 Pay with M-Pesa" in history and "YES" not in history
    assert fake_anthropic.requests == []  # no reply-model calls for any tap


def test_double_tap_on_pay_cannot_skip_the_number_question(client, fake_anthropic, fake_meta, fake_paystack):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "ginger")
    send(client, "1")
    send(client, "Jane Wanjiku")
    oid = orders(client)[-1].id
    tap(client, f"pay:{oid}", "💳 Pay with M-Pesa")
    sent = len(fake_meta.sent_messages)
    tap(client, f"pay:{oid}", "💳 Pay with M-Pesa")  # second tap while we're asking for the number
    assert fake_paystack.charges == [] and len(fake_meta.sent_messages) == sent
    assert conv(client).step == "ask_phone"


def test_button_from_an_older_order_does_nothing(client, fake_anthropic, fake_meta, fake_paystack):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "ginger")
    send(client, "1")
    old = orders(client)[-1].id
    send(client, "cancel")
    send(client, "ginger")  # new order
    send(client, "1")
    send(client, "Jane Wanjiku")
    tap(client, f"pay:{old}", "💳 Pay with M-Pesa")
    assert "older order" in texts_to(fake_meta, CUSTOMER)[-1]
    assert conv(client).step == "confirm" and fake_paystack.charges == []


def test_cancel_and_retry_buttons(client, fake_anthropic, fake_meta, fake_paystack):
    fake_paystack.charge_status_code = 400
    fake_paystack.charge_response = {"status": False, "data": {"status": "failed"}}
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    for t in ("ginger", "1", "Jane Wanjiku", "yes", "yes"):
        send(client, t)
    oid = orders(client)[-1].id
    fake_paystack.charge_status_code = 200
    fake_paystack.charge_response = {"status": True, "data": {"status": "pay_offline"}}
    tap(client, f"retry:{oid}", "🔁 Retry")
    assert orders(client)[-1].status == AWAITING_PAYMENT and len(fake_paystack.charges) == 2
    tap(client, f"cancel:{oid}", "❌ Cancel")
    assert orders(client)[-1].status == CANCELLED


def test_paid_button_triggers_verify(client, fake_anthropic, fake_paystack):
    order = order_until_awaiting(client, fake_anthropic)
    fake_paystack.verify_response = {"status": True, "data": {"status": "success", "amount": 35000, "currency": "KES"}}
    tap(client, f"paid:{order.id}", "✅ I've paid")
    assert orders(client)[-1].status == PAID


def test_buttons_refused_falls_back_to_typed_instructions(client, fake_anthropic, fake_meta):
    fake_meta.fail_interactive = True
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "ginger")
    assert texts_to(fake_meta, CUSTOMER)[-1].endswith("Reply with the number.")
    send(client, "1")
    send(client, "Jane Wanjiku")
    assert texts_to(fake_meta, CUSTOMER)[-1].endswith("Or type YES to pay, CANCEL to stop")


def test_parse_interactive_reply():
    from app.whatsapp import parse_messages
    msg = {"from": CUSTOMER, "id": "wamid.X", "type": "interactive",
           "interactive": {"type": "list_reply", "list_reply": {"id": "dlv:3:1", "title": "Pick-up in town"}}}
    [m] = parse_messages(webhook_payload(msg))
    assert (m.type, m.text, m.reply_id) == ("interactive", "Pick-up in town", "dlv:3:1")


# --- one language per customer ---

SWAHILI_MARKERS = ("Utapataje", "Lipa na M-Pesa", "Cheki simu", "Malipo", "imecancel", "Chagua")
ENGLISH_MARKERS = ("How would you like", "Pay with M-Pesa", "Check your phone", "Payment received", "is cancelled")


def everything_sent_to(fake_meta, phone=CUSTOMER) -> str:
    parts = []
    for m in fake_meta.sent_messages:
        if m["to"] != phone:
            continue
        parts.append(body(m))
        if m["type"] == "interactive":
            inter = m["interactive"]
            parts.append(inter.get("footer", {}).get("text", ""))
            action = inter["action"]
            parts += [b["reply"]["title"] for b in action.get("buttons", [])]
            parts.append(action.get("button", ""))
    return "\n".join(parts)


def test_swahili_customer_gets_only_swahili(client, fake_anthropic, fake_meta, fake_paystack):
    want(fake_anthropic, ("Test Chamomile Night Tea", 2))
    send(client, "Nataka chamomile mbili")
    assert last_to(fake_meta)["interactive"]["action"]["button"] == "Chagua delivery"
    send(client, "1")
    send(client, "Jane Wanjiku")
    assert [b["reply"]["title"] for b in last_to(fake_meta)["interactive"]["action"]["buttons"]] == \
        ["💳 Lipa na M-Pesa", "❌ Cancel"]
    send(client, "ndio")
    send(client, "ndio")
    assert fake_paystack.charges  # NDIO works like YES
    paystack_event(client, orders(client)[-1].paystack_reference, 25000)
    sent = everything_sent_to(fake_meta)
    assert "Malipo yamefika" in sent and "Cheki simu yako" in sent
    assert not any(marker in sent for marker in ENGLISH_MARKERS), sent
    assert " / " not in sent  # never both languages glued together


def test_english_customer_gets_only_english(client, fake_anthropic, fake_meta):
    order_until_awaiting(client, fake_anthropic)
    send(client, "cancel")
    sent = everything_sent_to(fake_meta)
    assert "Check your phone" in sent and "is cancelled" in sent
    assert not any(marker in sent for marker in SWAHILI_MARKERS), sent


def test_language_follows_the_customer(client, fake_anthropic, fake_meta):
    send(client, "Mko na kitu ya kulala?")
    assert conv(client).language == "sw"
    send(client, "1")  # short replies give no signal: language stays
    assert conv(client).language == "sw"
    send(client, "Actually, can you tell me about delivery options?")
    assert conv(client).language == "en"


def test_model_language_overrides_the_word_list(client, fake_anthropic):
    fake_anthropic.intent = {"intent": "question", "items": [], "language": "sw"}
    send(client, "Yo, what's good with the lavender fam")  # Sheng-ish, no listed Swahili words
    assert conv(client).language == "sw"


def test_ghairi_cancels(client, fake_anthropic, fake_meta):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "Nataka ginger")
    send(client, "ghairi")
    assert orders(client)[-1].status == CANCELLED
    assert "imecancel" in texts_to(fake_meta, CUSTOMER)[-1]


@pytest.mark.parametrize("text, expected", [
    ("Nataka moringa mbili", "sw"),
    ("Bei ya chai ni ngapi?", "sw"),
    ("Niaje msee", "sw"),
    ("I would like two moringa please", "en"),
    ("1", None),
    ("yes", None),
    ("ok thanks", None),
])
def test_guess_language(text, expected):
    from app.texts import guess_language
    assert guess_language(text) == expected


def test_old_database_gets_language_column(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from app.orders import OrderBook
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as c:  # the day-2 table as it was before languages
        c.execute(text("CREATE TABLE conversation (phone VARCHAR PRIMARY KEY, mode VARCHAR, step VARCHAR, "
                       "order_id INTEGER, handoff_reason VARCHAR, updated_at DATETIME)"))
        c.execute(text("INSERT INTO conversation VALUES ('254700000000', 'bot', 'idle', NULL, NULL, NULL)"))
    book = OrderBook(engine)
    assert "language" in {col["name"] for col in inspect(engine).get_columns("conversation")}
    assert book.conversation("254700000000").language == "en"
