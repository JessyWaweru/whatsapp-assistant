"""Rider delivery by location pin (distance-based fee), customer names, and the PDF receipt."""

import json
import math

import pytest

from app.business import FeeBand, LatLng, RiderFees
from app.flow import clean_name
from app.geo import fee_for, straight_km
from tests.conftest import OWNER, sign, webhook_payload
from tests.test_orders import (
    CUSTOMER, _ids, body, button_ids, conv, last_to, orders, paystack_event, send, tap, texts_to, want,
)

ORIGIN = (-1.2838, 36.8228)  # Kimathi Street
BANDS = [(3, 150), (6, 200), (10, 250), (15, 300), (20, 400), (25, 500)]


def pin_at(road_km: float) -> tuple[float, float]:
    """A point due north of the origin whose estimated road distance is road_km."""
    straight = road_km / 1.3
    return ORIGIN[0] + straight / (2 * math.pi * 6371.0 / 360), ORIGIN[1]


@pytest.fixture(autouse=True)
def location_based_rider(client):
    b = client.app.state.flow.business
    b.pickup_location = LatLng(lat=ORIGIN[0], lng=ORIGIN[1])
    b.rider_fees = RiderFees(road_factor=1.3, bands=[FeeBand(up_to_km=k, price_kes=p) for k, p in BANDS])
    b.delivery[1].needs_location = True  # "Same-day Nairobi rider" in the test shop


def share_location(client, lat, lng, name=None, address=None, sender=CUSTOMER):
    loc = {"latitude": lat, "longitude": lng}
    if name:
        loc["name"] = name
    if address:
        loc["address"] = address
    msg = {"from": sender, "id": f"wamid.T{next(_ids)}", "timestamp": "1762600000", "type": "location", "location": loc}
    data = json.dumps(webhook_payload(msg)).encode()
    assert client.post("/webhook", content=data, headers={"X-Hub-Signature-256": sign(data)}).status_code == 200


def start_rider_order(client, fake_anthropic):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))  # KES 200
    send(client, "I want ginger tea")
    send(client, "2")


# --- the maths ---

def test_straight_line_distance():
    assert straight_km(0, 0, 0.1, 0) == pytest.approx(11.12, abs=0.01)
    assert straight_km(*ORIGIN, *ORIGIN) == 0


@pytest.mark.parametrize("km, fee", [
    (0.5, 150), (3, 150), (3.1, 200), (6, 200), (8, 250), (14.9, 300), (19, 400), (25, 500), (25.1, None), (60, None),
])
def test_fee_bands(km, fee):
    assert fee_for(km, BANDS) == fee


def test_pin_helper_is_accurate():
    lat, lng = pin_at(8)
    assert straight_km(*ORIGIN, lat, lng) * 1.3 == pytest.approx(8, abs=0.01)


# --- the flow ---

def test_rider_asks_for_location_pin(client, fake_anthropic, fake_meta):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "I want ginger tea")
    menu = last_to(fake_meta)["interactive"]["action"]["sections"][0]["rows"]
    assert menu[1]["description"] == "KES 150–500 · by distance"
    send(client, "2")
    m = last_to(fake_meta)["interactive"]
    assert m["type"] == "location_request_message" and m["action"] == {"name": "send_location"}
    assert "KES 150–500" in m["body"]["text"]
    assert conv(client).step == "ask_location"


def test_pin_sets_fee_landmark_and_name(client, fake_anthropic, fake_meta):
    start_rider_order(client, fake_anthropic)
    share_location(client, *pin_at(8), name="Yaya Centre", address="Argwings Kodhek Rd")
    msg = texts_to(fake_meta, CUSTOMER)[-1]
    assert "Yaya Centre, Argwings Kodhek Rd" in msg and "*8.0 km*" in msg and "*KES 250*" in msg
    order = orders(client)[-1]
    assert (order.delivery_kes, order.total_kes, order.delivery_km) == (250, 450, 8.0)
    assert button_ids(last_to(fake_meta)) == [f"skip:{order.id}"]

    send(client, "Blue gate opposite Shell")
    assert "full name" in texts_to(fake_meta, CUSTOMER)[-1]
    send(client, "jane wanjiku")
    summary = texts_to(fake_meta, CUSTOMER)[-1]
    assert "👤 Jane Wanjiku" in summary
    assert "📍 Yaya Centre, Argwings Kodhek Rd · ~8.0 km" in summary and "🏠 Blue gate opposite Shell" in summary
    assert "*Total: KES 450*" in summary
    order = orders(client)[-1]
    assert (order.customer_name, order.delivery_note) == ("Jane Wanjiku", "Blue gate opposite Shell")


def test_skip_landmark(client, fake_anthropic, fake_meta):
    start_rider_order(client, fake_anthropic)
    share_location(client, *pin_at(2))
    oid = orders(client)[-1].id
    tap(client, f"skip:{oid}", "Skip")
    assert conv(client).step == "ask_name" and orders(client)[-1].delivery_note is None
    assert orders(client)[-1].delivery_kes == 150


def test_too_far_offers_other_options(client, fake_anthropic, fake_meta):
    start_rider_order(client, fake_anthropic)
    share_location(client, *pin_at(40))
    m = last_to(fake_meta)["interactive"]
    assert "only cover Nairobi (up to 25 km)" in m["body"]["text"]
    assert [r["title"] for r in m["action"]["sections"][0]["rows"]] == ["Pick-up in town"]
    order = orders(client)[-1]
    assert (order.delivery_name, order.delivery_kes, order.total_kes) == (None, 0, 200)
    assert conv(client).step == "choose_delivery"
    send(client, "1")
    assert orders(client)[-1].total_kes == 250


def test_typed_address_asks_for_pin_again(client, fake_anthropic, fake_meta):
    start_rider_order(client, fake_anthropic)
    send(client, "Kilimani, Argwings Kodhek road")
    m = last_to(fake_meta)["interactive"]
    assert m["type"] == "location_request_message" and "I need your location *pin*" in m["body"]["text"]
    assert fake_anthropic.requests == []
    send(client, "1")  # changes their mind: pick-up
    assert conv(client).step == "ask_name" and orders(client)[-1].delivery_kes == 50


def test_location_refused_falls_back_to_instructions(client, fake_anthropic, fake_meta):
    fake_meta.fail_interactive = True
    start_rider_order(client, fake_anthropic)
    assert "tap 📎 (or +) → Location" in texts_to(fake_meta, CUSTOMER)[-1]


def test_location_when_not_needed(client, fake_meta):
    share_location(client, *pin_at(5))
    assert "I'll ask for it when you order rider delivery" in texts_to(fake_meta, CUSTOMER)[-1]


def test_bad_coordinates(client, fake_anthropic, fake_meta):
    start_rider_order(client, fake_anthropic)
    share_location(client, "abc", None)
    assert "didn't come through" in body(last_to(fake_meta))
    assert conv(client).step == "ask_location"


def test_swahili_location_messages(client, fake_anthropic, fake_meta):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "Nataka ginger moja")
    send(client, "2")
    assert "Rider akuletee wapi?" in body(last_to(fake_meta))
    share_location(client, *pin_at(4))
    assert "kwa hivyo rider ni *KES 200*" in texts_to(fake_meta, CUSTOMER)[-1]


# --- names ---

@pytest.mark.parametrize("text, expected", [
    ("Jane Wanjiku", "Jane Wanjiku"),
    ("jane wanjiku", "Jane Wanjiku"),
    ("JANE WANJIKU", "Jane Wanjiku"),
    ("Naitwa Jane Wanjiku", "Jane Wanjiku"),
    ("my name is John O'Brien", "John O'Brien"),
    ("Mary-Anne Achieng Otieno", "Mary-Anne Achieng Otieno"),
    ("Jane", None),
    ("0712345678", None),
    ("Jane 2", None),
    ("one two three four five six", None),
    ("how much is delivery?", None),
])
def test_clean_name(text, expected):
    assert clean_name(text) == expected


def test_single_name_is_refused(client, fake_anthropic, fake_meta):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "I want ginger tea")
    send(client, "1")
    send(client, "Jane")
    assert "full name (first and last name)" in texts_to(fake_meta, CUSTOMER)[-1]
    assert conv(client).step == "ask_name"


def test_question_during_name_step_is_answered(client, fake_anthropic, fake_meta):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "I want ginger tea")
    send(client, "1")
    fake_anthropic.intent = {"intent": "question", "items": []}
    fake_anthropic.reply = "Pick-up is at our shop in town."
    send(client, "Where is the pick-up point?")
    assert texts_to(fake_meta, CUSTOMER)[-1].startswith("Pick-up is at our shop in town.")
    assert texts_to(fake_meta, CUSTOMER)[-1].endswith("send your full name, or CANCEL.")


def test_name_is_remembered_for_next_order(client, fake_anthropic, fake_meta):
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "I want ginger tea")
    send(client, "1")
    send(client, "Jane Wanjiku")
    send(client, "cancel")
    send(client, "I want ginger tea")
    send(client, "1")
    oid = orders(client)[-1].id
    assert "Tap to use *Jane Wanjiku*" in texts_to(fake_meta, CUSTOMER)[-1]
    assert button_ids(last_to(fake_meta)) == [f"name:{oid}"]
    tap(client, f"name:{oid}", "✅ Jane Wanjiku")
    assert orders(client)[-1].customer_name == "Jane Wanjiku" and conv(client).step == "confirm"


# --- after payment: owner alert and PDF receipt ---

def pay_rider_order(client, fake_anthropic):
    start_rider_order(client, fake_anthropic)
    share_location(client, *pin_at(8), name="Yaya Centre")
    send(client, "Blue gate")
    send(client, "Jane Wanjiku")
    send(client, "yes")
    send(client, "yes")
    order = orders(client)[-1]
    paystack_event(client, order.paystack_reference, order.total_kes * 100)
    return orders(client)[-1]


def test_owner_alert_has_name_map_and_landmark(client, fake_anthropic, fake_meta):
    order = pay_rider_order(client, fake_anthropic)
    alert = texts_to(fake_meta, OWNER)[-1]
    lat, lng = pin_at(8)
    assert "👤 Jane Wanjiku · +254712345678" in alert
    assert f"https://maps.google.com/?q={lat:.6f},{lng:.6f}" in alert
    assert "🏠 Blue gate" in alert and f"New paid order #{order.id}" in alert


def test_pdf_receipt_is_sent_in_whatsapp(client, fake_anthropic, fake_meta):
    order = pay_rider_order(client, fake_anthropic)
    [doc] = [d for d in fake_meta.documents if d["to"] == CUSTOMER]
    assert doc["document"]["filename"] == f"Test-Herbs-receipt-{order.id}.pdf"
    assert doc["document"]["caption"] == f"🧾 Your receipt for order #{order.id}"
    assert any(b"%PDF" in u for u in fake_meta.uploads)


def test_pdf_download_from_receipt_page(client, fake_anthropic):
    order = pay_rider_order(client, fake_anthropic)
    r = client.get(f"/o/{order.receipt_token}/receipt.pdf")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == f'attachment; filename="Test-Herbs-receipt-{order.id}.pdf"'
    assert r.content.startswith(b"%PDF")
    page = client.get(f"/o/{order.receipt_token}").text
    assert "Jane Wanjiku" in page and f"/o/{order.receipt_token}/receipt.pdf" in page and "Blue gate" in page


def test_no_pdf_before_payment(client, fake_anthropic):
    start_rider_order(client, fake_anthropic)
    token = orders(client)[-1].receipt_token
    assert client.get(f"/o/{token}/receipt.pdf").status_code == 404
    assert "receipt.pdf" not in client.get(f"/o/{token}").text


def test_assistant_knows_the_rider_fee_bands(client, fake_anthropic):
    send(client, "How much is delivery to Kilimani?")
    system = fake_anthropic.requests[-1]["system"]
    assert "0-3 km: KES 150" in system and "20-25 km: KES 500" in system and "Beyond 25 km" in system


def test_old_database_gets_new_order_columns(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from app.orders import OrderBook
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE orders (id INTEGER PRIMARY KEY, wa_phone VARCHAR, status VARCHAR, "
                       "total_kes INTEGER, delivery_kes INTEGER, delivery_name VARCHAR, mpesa_phone VARCHAR, "
                       "paystack_reference VARCHAR, charged_at DATETIME, created_at DATETIME, updated_at DATETIME)"))
    OrderBook(engine)
    cols = {col["name"] for col in inspect(engine).get_columns("orders")}
    assert {"receipt_token", "customer_name", "delivery_lat", "delivery_km", "delivery_note"} <= cols


def test_yes_accepts_remembered_name(client, fake_anthropic):
    client.app.state.flow.orders.save_conversation(CUSTOMER, customer_name="Jane Wanjiku")
    want(fake_anthropic, ("Test Ginger Digest Tea", 1))
    send(client, "I want ginger tea")
    send(client, "1")
    send(client, "ndio")
    assert orders(client)[-1].customer_name == "Jane Wanjiku" and conv(client).step == "confirm"
