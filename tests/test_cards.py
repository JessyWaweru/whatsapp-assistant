"""Order cards (receipt picture on top of WhatsApp messages) and the "View order" receipt page."""

import io

import pytest
from PIL import Image

from app.cards import CardData, CardLine, render_card
from tests.test_orders import CUSTOMER
from tests.test_orders import body, last_to, order_until_awaiting, orders, paystack_event, send, want

BASE = "https://shop.example"


@pytest.fixture(autouse=True)
def cards_on(settings):
    settings.order_cards = True
    settings.public_base_url = BASE


def interactive(m: dict) -> dict:
    assert m["type"] == "interactive", m
    return m["interactive"]


def test_card_is_a_png_of_the_right_size():
    png = render_card(CardData("Shop", "Payment received", "Paid", "paid", "Order #1 · 12 Nov 2026, 14:05",
                               [CardLine("2 × Tea", "KES 200")], "Total", "KES 200"))
    img = Image.open(io.BytesIO(png))
    assert img.format == "PNG" and img.size == (1200, 628)


def test_summary_has_card_and_pay_buttons(client, fake_anthropic, fake_meta):
    want(fake_anthropic, ("Test Chamomile Night Tea", 2))
    send(client, "I want two chamomile teas")
    send(client, "2")
    send(client, "Jane Wanjiku")
    msg = interactive(last_to(fake_meta))
    assert msg["type"] == "button"
    assert msg["header"] == {"type": "image", "image": {"id": "media-1"}}
    assert msg["body"]["text"].startswith("*Order #1* · Total *KES 350*")
    assert b"\x89PNG" in fake_meta.uploads[0]
    # the chat history keeps the full receipt (the owner sees it in handoff alerts)
    last = client.app.state.assistant.store.recent_messages(CUSTOMER, 1)[0].content
    assert "Test Chamomile Night Tea" in last and "*Total: KES 350*" in last


def test_paid_message_has_card_and_view_order_link(client, fake_anthropic, fake_meta):
    order = order_until_awaiting(client, fake_anthropic)
    paystack_event(client, order.paystack_reference, 35000)
    msg = interactive(last_to(fake_meta))
    assert msg["type"] == "cta_url"
    assert msg["header"]["type"] == "image"
    token = orders(client)[-1].receipt_token
    assert msg["action"]["parameters"] == {"display_text": "View order", "url": f"{BASE}/o/{token}"}
    assert "We've received *KES 350* for order #1" in msg["body"]["text"]


def test_receipt_page(client, fake_anthropic):
    order = order_until_awaiting(client, fake_anthropic)
    paystack_event(client, order.paystack_reference, 35000)
    token = orders(client)[-1].receipt_token
    assert token and token != str(order.id) and len(token) >= 20
    r = client.get(f"/o/{token}")
    assert r.status_code == 200 and r.headers["x-robots-tag"] == "noindex, nofollow"
    page = r.text
    assert "Payment received" in page and "Paid" in page and "KES 350" in page
    assert "2 × Test Chamomile Night Tea" in page and "+2547•••678" in page
    assert "254712345678" not in page  # M-Pesa number is masked
    png = client.get(f"/o/{token}/card.png")
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"


@pytest.mark.parametrize("token", ["nope", "A" * 22, "../../etc/passwd"])
def test_receipt_page_unknown_token_is_404(client, token):
    assert client.get(f"/o/{token}").status_code == 404


def test_names_are_escaped_on_receipt_page(client, fake_anthropic):
    from app.receipt_page import receipt_html
    flow = client.app.state.flow
    order = flow.orders.create_order(CUSTOMER, [("x", "<script>alert(1)</script>", 100, 1)], None, 0)
    html = receipt_html(flow.business, order, flow.orders.items(order.id), "en", "/c.png")
    assert "<script>alert" not in html and "&lt;script&gt;" in html


def test_without_public_url_paid_card_goes_as_image_with_caption(client, settings, fake_anthropic, fake_meta):
    settings.public_base_url = ""
    order = order_until_awaiting(client, fake_anthropic)
    paystack_event(client, order.paystack_reference, 35000)
    m = last_to(fake_meta)
    assert m["type"] == "image" and "We've received" in m["image"]["caption"]


def test_failed_upload_falls_back_to_text_receipt(client, fake_anthropic, fake_meta):
    fake_meta.fail_media = True
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "I want ginger tea")
    send(client, "1")
    send(client, "Jane Wanjiku")
    msg = interactive(last_to(fake_meta))
    assert "header" not in msg and "*Total: KES 250*" in msg["body"]["text"]


def test_swahili_card_and_link(client, fake_anthropic, fake_meta):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "Nataka ginger moja")
    flow = client.app.state.flow
    card = flow.card_for(orders(client)[-1], "sw")
    assert (card.title, card.badge) == ("Order yako", "Inangoja malipo")
    send(client, "1")
    send(client, "Jane Wanjiku")
    assert "Uko ready? Lipa na M-Pesa" in body(last_to(fake_meta))


def test_long_orders_collapse_but_keep_delivery(client):
    flow = client.app.state.flow
    lines = [(f"sku{i}", f"Product {i}", 100 * i, 1) for i in range(1, 6)]
    order = flow.orders.create_order(CUSTOMER, lines, "Pick-up in town", 50)
    card = flow.card_for(order, "en")
    assert [ln.left for ln in card.lines] == ["1 × Product 1", "1 × Product 2", "+3 more items",
                                             "Delivery · Pick-up in town"]
    assert card.lines[2].right == "KES 1,200"  # 300 + 400 + 500
    assert card.total == "KES 1,550"


def test_cards_off_sends_text(client, settings, fake_anthropic, fake_meta):
    settings.order_cards = False
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "I want ginger tea")
    send(client, "1")
    assert fake_meta.uploads == []


def test_times_show_in_nairobi_time():
    from datetime import datetime, timezone
    from app.cards import when
    assert when(datetime(2026, 11, 11, 22, 47, tzinfo=timezone.utc)) == "12 Nov 2026, 01:47"
    assert when(datetime(2026, 11, 11, 22, 47)) == "12 Nov 2026, 01:47"  # naive = UTC
