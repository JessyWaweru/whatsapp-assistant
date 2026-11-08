import json

from tests.conftest import VERIFY_TOKEN, sign, text_message, webhook_payload


def post(client, payload: dict, signature: str | None = None):
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "X-Hub-Signature-256": signature or sign(body)}
    return client.post("/webhook", content=body, headers=headers)


# --- GET /webhook verification handshake ---

def test_verification_good_token_returns_challenge(client):
    r = client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "12345"})
    assert r.status_code == 200
    assert r.text == "12345"


def test_verification_bad_token_is_403(client):
    r = client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "12345"})
    assert r.status_code == 403


# --- POST /webhook signature check ---

def test_valid_signature_is_accepted_and_answered(client, fake_meta, fake_anthropic):
    r = post(client, webhook_payload(text_message("Do you have something for sleep?")))
    assert r.status_code == 200
    assert len(fake_meta.read_receipts) == 1
    assert fake_meta.read_receipts[0]["message_id"] == "wamid.TEST1"
    assert len(fake_meta.sent_texts) == 1
    sent = fake_meta.sent_texts[0]
    assert sent["to"] == "254712345678"
    assert sent["text"]["body"] == fake_anthropic.reply


def test_invalid_signature_is_403_and_nothing_sent(client, fake_meta, fake_anthropic):
    r = post(client, webhook_payload(text_message("hi")), signature=sign(b"something else"))
    assert r.status_code == 403
    r = post(client, webhook_payload(text_message("hi")), signature="sha256=deadbeef")
    assert r.status_code == 403
    assert fake_meta.requests == []
    assert fake_anthropic.requests == []


def test_missing_signature_is_403(client):
    r = client.post("/webhook", json=webhook_payload(text_message("hi")))
    assert r.status_code == 403


# --- dedupe, statuses, echoes, non-text ---

def test_duplicate_message_id_is_answered_once(client, fake_meta, fake_anthropic):
    payload = webhook_payload(text_message("Bei ya chai ni ngapi?", msg_id="wamid.DUP"))
    assert post(client, payload).status_code == 200
    assert post(client, payload).status_code == 200  # Meta retry
    assert len(fake_meta.sent_texts) == 1
    assert len(fake_anthropic.requests) == 1


def test_status_updates_are_ignored(client, fake_meta, fake_anthropic):
    payload = webhook_payload(statuses=[{"id": "wamid.OUT", "status": "delivered", "recipient_id": "254712345678"}])
    assert post(client, payload).status_code == 200
    assert fake_meta.requests == [] and fake_anthropic.requests == []


def test_own_echo_is_ignored(client, fake_meta):
    echo = text_message("our own reply", msg_id="wamid.ECHO", sender="15550001111")
    assert post(client, webhook_payload(echo)).status_code == 200
    assert fake_meta.requests == []


def test_non_text_message_gets_type_your_question(client, fake_meta, fake_anthropic):
    voice = {"from": "254712345678", "id": "wamid.VOICE", "timestamp": "1762600000", "type": "audio",
             "audio": {"id": "media123", "mime_type": "audio/ogg"}}
    assert post(client, webhook_payload(voice)).status_code == 200
    assert fake_meta.sent_texts[0]["text"]["body"] == "Please type your question."
    assert fake_anthropic.requests == []
