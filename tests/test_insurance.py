"""The elizabeth-insurance demo (GAISY Insurance Agency): estimates, fixed answers and lead capture.
Uses the real shop file, so the confirmed figures and insurer list are what's tested. The model is mocked."""

import base64

import httpx
import pytest
from fastapi.testclient import TestClient

from app.insurance import MotorRates, comprehensive_estimate, estimate_text, parse_amount
from app.main import create_app
from app.paystack import PaystackClient
from app.whatsapp import WhatsAppClient
from tests.conftest import ADMIN_TOKEN, PHONE_NUMBER_ID, ROOT

SHOP = "elizabeth-insurance"
SID = "ins-session-0123456789"
INSURERS = ["Pioneer Insurance", "Britam", "CIC Insurance", "Jubilee Insurance", "Old Mutual", "Directline"]
MOTOR = MotorRates(comprehensive_private_min_pct=3, comprehensive_private_max_pct=6,
                   comprehensive_private_minimum_kes=37500, third_party_private_kes=7574,
                   comprehensive_commercial_minimum_kes=50000)


@pytest.fixture
def web(settings, fake_anthropic, fake_meta, fake_paystack):
    s = settings.model_copy(update={"shops_dir": str(ROOT / "data/shops/demo"), "demo_mode": True})
    wa = WhatsAppClient(s.whatsapp_token, PHONE_NUMBER_ID, transport=httpx.MockTransport(fake_meta.handler))
    ps = PaystackClient(s.paystack_secret_key, transport=httpx.MockTransport(fake_paystack.handler))
    with TestClient(create_app(s, llm=fake_anthropic.responder(s), whatsapp=wa, paystack=ps)) as c:
        yield c


def say(c, message, session=SID) -> dict:
    r = c.post("/web/chat", json={"shop_id": SHOP, "session_id": session, "message": message})
    assert r.status_code == 200, r.text
    return r.json()


def leads(c) -> list[dict]:
    r = c.get(f"/admin/leads/{SHOP}?format=json", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert r.status_code == 200
    return r.json()


def finish_lead(c, name="Jane Wanjiru", phone="0712345678", when="Tomorrow morning", session=SID) -> str:
    say(c, name, session)
    say(c, phone, session)
    return say(c, when, session)["reply"]


def comprehensive_quote(c, value: str, session=SID) -> str:
    say(c, "I need comprehensive cover for my car", session)
    say(c, "Toyota Axio", session)
    say(c, "2016", session)
    return say(c, value, session)["reply"]


# ---------------------------------------------------------------- estimate maths

@pytest.mark.parametrize("value, expected", [
    (1_200_000, (37_500, 72_000)),  # 3% = 36,000, lifted to the minimum
    (2_000_000, (60_000, 120_000)),
    (500_000, (37_500, 37_500)),
    (625_000, (37_500, 37_500)),
])
def test_comprehensive_estimate(value, expected):
    assert comprehensive_estimate(value, MOTOR) == expected


def test_estimate_text_says_from_minimum_when_both_ends_are_the_minimum():
    assert estimate_text(500_000, MOTOR) == "from KES 37,500 (the minimum premium)"
    assert estimate_text(2_000_000, MOTOR) == "about KES 60,000 to KES 120,000"


@pytest.mark.parametrize("text, value", [
    ("1,200,000", 1_200_000), ("1.2m", 1_200_000), ("KES 1.2 million", 1_200_000), ("800k", 800_000),
    ("ksh 950000", 950_000), ("about 2016", None), ("0712345678", None), ("not sure", None),
])
def test_parse_amount(text, value):
    assert parse_amount(text) == value


# ---------------------------------------------------------------- chat, through the real endpoint

def test_greeting_names_the_agency_and_lists_the_covers(web, fake_anthropic):
    cfg = web.get(f"/web/config/{SHOP}").json()
    reply = say(web, "Hi")["reply"]
    for text in (cfg["greeting"], reply):
        assert "GAISY Insurance Agency" in text
        assert ("We arrange Motor, General, Health, Life, Travel and Business insurance, and Investment plans."
                in text)
    assert cfg["name"] == "GAISY Insurance Agency"
    assert "lead list" in cfg["demo_note"]
    assert fake_anthropic.requests == []


@pytest.mark.parametrize("value, expected", [
    ("1,200,000", "KES 37,500 to KES 72,000"),
    ("2,000,000", "KES 60,000 to KES 120,000"),
    ("500,000", "from KES 37,500"),
])
def test_comprehensive_estimate_in_chat(web, fake_anthropic, value, expected):
    reply = comprehensive_quote(web, value)
    assert expected in reply
    assert "estimate, final premium confirmed by Elizabeth" in reply
    assert "What's your name?" in reply  # straight into lead capture
    assert fake_anthropic.requests == []  # figures never come from the model


def test_small_car_gets_no_range(web):
    reply = comprehensive_quote(web, "500k")
    assert "from KES 37,500 (the minimum premium)" in reply
    assert " to KES" not in reply


def test_comprehensive_asks_for_the_value_instead_of_guessing(web):
    say(web, "comprehensive for my 2015 Mazda Demio please")
    assert "worth" in say(web, "Mazda Demio")["reply"]  # year was in the first message
    reply = say(web, "not sure")["reply"]
    assert "value in KES" in reply and "KES 3" not in reply


def test_comprehensive_lead_is_captured_with_the_estimate(web):
    comprehensive_quote(web, "1.2m")
    reply = finish_lead(web)
    assert "Jane Wanjiru" in reply and "+254 712 345 678" in reply and "Tomorrow morning" in reply
    assert "Elizabeth from GAISY Insurance Agency will call you" in reply
    [lead] = leads(web)
    assert lead["cover"] == "motor_comprehensive"
    assert "Toyota Axio" in lead["details"] and "KES 37,500 to KES 72,000" in lead["details"]


def test_third_party_private_is_7574(web, fake_anthropic):
    reply = say(web, "How much is third party for my car?")["reply"]
    assert "KES 7,574" in reply
    say(web, "Nissan Note 2014")
    finish_lead(web)
    assert leads(web)[0]["cover"] == "motor_third_party"
    assert fake_anthropic.requests == []


def test_commercial_mentions_minimum_asks_tonnage_and_captures_a_lead(web):
    reply = say(web, "I need insurance for my lorry")["reply"]
    assert "KES 50,000" in reply and "tonnage" in reply.lower()
    say(web, "7 tonnes")
    reply = say(web, "Carrying goods")["reply"]
    reply = say(web, "Isuzu FRR 2018")["reply"]
    assert "KES" not in reply
    finish_lead(web)
    [lead] = leads(web)
    assert lead["cover"] == "motor_commercial" and "7 tonnes" in lead["details"]


def test_tonnage_in_the_first_message_is_not_asked_again(web):
    reply = say(web, "Quote for a 10 tonne truck")["reply"]
    assert "used for" in reply and "tonnage?" not in reply


def test_medical_gives_no_figure_and_captures_a_lead(web, fake_anthropic):
    replies = [say(web, m)["reply"] for m in ("I want medical cover", "Me, my wife and 2 kids", "38, 35, 6 and 3",
                                              "Inpatient and outpatient")]
    replies.append(finish_lead(web))
    assert "tailor-made" in replies[0]
    assert not any("KES" in r for r in replies)
    [lead] = leads(web)
    assert lead["cover"] == "medical" and "Inpatient and outpatient" in lead["details"]
    assert fake_anthropic.requests == []


@pytest.mark.parametrize("cover, first", [("travel", "I need travel insurance"),
                                          ("investments", "I'd like to invest for my kids"),
                                          ("general_insurance", "Domestic package for my house"),
                                          ("general_insurance", "I need general insurance"),
                                          ("life", "I'd like life insurance"),
                                          ("business", "Business insurance for my salon")])
def test_other_covers_ask_three_questions_then_capture(web, cover, first):
    replies = [say(web, m)["reply"] for m in (first, "answer one", "answer two", "answer three")]
    assert "What's your name?" in replies[-1]
    assert not any("KES" in r for r in replies)
    finish_lead(web)
    assert leads(web)[0]["cover"] == cover


def test_guaranteed_claim_gets_no_promise_and_is_handed_off(web, fake_anthropic):
    r = say(web, "Will you guarantee my claim is paid?")
    assert r["handoff"] is True
    reply = r["reply"].lower()
    assert "can't promise" in reply and "let me have elizabeth confirm that for you" in reply
    assert "will be paid" not in reply and "guaranteed" not in reply
    finish_lead(web)
    [lead] = leads(web)
    assert lead["cover"] == "claim" and "guarantee" in lead["details"]
    assert fake_anthropic.requests == []


def test_claim_question_gives_general_first_steps_only(web):
    reply = say(web, "What happens in a claim?")["reply"]
    for step in ("safe", "police abstract", "photos", "Don't admit liability", "Contact Elizabeth"):
        assert step in reply
    assert "KES" not in reply and "days" not in reply
    assert leads(web) == []
    say(web, "Yes")  # accepts the call back
    finish_lead(web)
    assert leads(web)[0]["cover"] == "claim"


def test_insurer_list_is_exactly_the_six(web):
    from app.shops import read_shop_yaml
    assert read_shop_yaml(ROOT / "data/shops/demo/elizabeth-insurance.yaml")["insurance"]["insurers"] == INSURERS
    reply = say(web, "Which companies do you work with?")["reply"]
    assert reply.startswith("Elizabeth works with Pioneer Insurance, Britam, CIC Insurance, Jubilee Insurance, "
                            "Old Mutual and Directline.")
    for word in ("best", "cheapest", "better", "recommend"):
        assert word not in reply.lower()


def test_difference_between_third_party_and_comprehensive(web):
    reply = say(web, "What's the difference between third party and comprehensive?")["reply"]
    assert "damage or injury you cause to other people" in reply
    assert "accident, theft and fire" in reply
    assert "Elizabeth will share the policy details" in reply


def test_side_question_mid_enquiry_repeats_the_pending_question(web):
    say(web, "comprehensive please")
    reply = say(web, "Which insurers do you work with?")["reply"]
    assert "Directline" in reply and "make and model" in reply


def test_cover_status_is_never_confirmed(web):
    reply = say(web, "Is my cover active?")["reply"]
    assert "can't confirm" in reply and "What's your name?" in reply


def test_cancel_drops_the_enquiry(web):
    say(web, "I want medical cover")
    assert "No problem" in say(web, "cancel")["reply"]
    assert leads(web) == []


def test_off_topic_goes_to_the_model_with_the_insurance_rules(web, fake_anthropic):
    fake_anthropic.reply = ("I can only help with insurance through GAISY Insurance Agency. "
                            "Which cover are you looking for?")
    r = say(web, "Can you recommend a good restaurant in Westlands?")
    assert r["reply"] == fake_anthropic.reply and r["handoff"] is False
    system = fake_anthropic.requests[-1]["system"]
    assert "GAISY Insurance Agency" in system and "never quote a final premium" in system
    assert "KES 7,574" in system
    assert leads(web) == []


def test_model_reply_with_an_unconfirmed_figure_is_replaced(web, fake_anthropic):
    fake_anthropic.reply = "Medical cover is about KES 25,000 a year for a family."
    r = say(web, "Roughly what would a family plan cost per year?")
    assert "25,000" not in r["reply"]
    assert "Let me have Elizabeth confirm that for you" in r["reply"] and r["handoff"] is True


def test_model_failure_falls_back_to_elizabeth(web, fake_anthropic):
    fake_anthropic.status = 500
    r = say(web, "Do you do pet insurance?")
    assert "Let me have Elizabeth confirm that for you" in r["reply"]


def test_lead_phone_must_be_kenyan(web):
    say(web, "call me please")
    say(web, "Otieno")
    assert "Kenyan mobile number" in say(web, "12345")["reply"]
    assert "best time" in say(web, "+254 701 234 567")["reply"]


def test_leads_view_needs_the_admin_token(web):
    comprehensive_quote(web, "2,000,000")
    finish_lead(web, name="Test Lead")
    assert web.get(f"/admin/leads/{SHOP}").status_code == 401
    assert web.get(f"/admin/leads/{SHOP}", headers={"Authorization": "Bearer wrong"}).status_code == 401
    basic = base64.b64encode(f"elizabeth:{ADMIN_TOKEN}".encode()).decode()
    r = web.get(f"/admin/leads/{SHOP}", headers={"Authorization": f"Basic {basic}"})
    assert r.status_code == 200 and "Test Lead" in r.text and "noindex" in r.headers["X-Robots-Tag"]
    assert web.get("/admin/leads/goherbal", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}).status_code == 404


def test_demo_page(web):
    r = web.get(f"/demo/{SHOP}")
    assert r.status_code == 200
    assert "GAISY Insurance Agency</span>: your insurance assistant (demo)" in r.text
    assert "Which insurance companies do you work with?" in r.text
    assert "lead list" in r.text


# ---------------------------------------------------------------- questions mid-flow, and ages (phone test bugs)

def medical_to_phone(c, ages=("12,13,16 and my wife", "41")) -> None:
    say(c, "I want medical cover")
    say(c, "Family of 4")
    for a in ages:
        say(c, a)
    say(c, "Both")
    assert "What number should Elizabeth call you on?" in say(c, "Jessy")["reply"]


def test_repro_cost_question_while_asked_for_phone(web, fake_anthropic):
    medical_to_phone(web)
    reply = say(web, "Wait how much will it cost")["reply"]
    assert "Medical cover is tailor-made, so the cost depends on who's covered, their ages and the benefits" in reply
    assert "Kenyan mobile number" not in reply
    assert not any(ch.isdigit() for ch in reply)  # no figure at all
    assert reply.endswith("What number should Elizabeth call you on?")
    assert "When is the best time" in say(web, "0712 345 678")["reply"]
    finish = say(web, "Evening")["reply"]
    assert "Jessy" in finish and "+254 712 345 678" in finish
    [lead] = leads(web)
    assert lead["cover"] == "medical" and "Ages: 12,13,16 and my wife (wife: 41)" in lead["details"]
    assert fake_anthropic.requests == []  # the cost answer never comes from the model


def test_short_phone_still_gets_the_format_hint(web):
    medical_to_phone(web)
    assert "Please send a Kenyan mobile number" in say(web, "0712")["reply"]


def test_motor_question_at_the_value_step_is_answered_then_value_reasked(web):
    say(web, "comprehensive cover please")
    say(web, "Toyota Axio")
    say(web, "2016")
    reply = say(web, "Do you cover theft?")["reply"]
    assert "theft and fire" in reply and "Please send" not in reply
    assert reply.endswith("And roughly what's the car worth today, in KES? e.g. 1,200,000")
    assert "KES 37,500 to KES 72,000" in say(web, "1.2m")["reply"]


def test_cost_question_at_the_value_step_uses_confirmed_rates_only(web):
    say(web, "comprehensive cover please")
    say(web, "Toyota Axio")
    say(web, "2016")
    reply = say(web, "How much would it be?")["reply"]
    assert "3% to 6%" in reply and "KES 37,500" in reply and "worth today" in reply


def test_name_step_question_is_not_taken_as_a_name(web):
    say(web, "call me please")
    reply = say(web, "Which insurers do you work with?")["reply"]
    assert "Directline" in reply and reply.endswith("What's your name?")


def test_model_answer_mid_medical_flow_never_has_a_figure(web, fake_anthropic):
    fake_anthropic.reply = "Yes, maternity is covered after a 12 month waiting period."
    say(web, "I want medical cover")
    reply = say(web, "Does it include maternity?")["reply"]
    assert "12" not in reply and "Let me have Elizabeth confirm that for you" in reply
    assert reply.endswith("Who should the cover include: just you, or your family too?")


def test_family_of_4_with_3_ages_asks_only_for_the_missing_one(web):
    say(web, "I want medical cover")
    say(web, "Family of 4")
    assert say(web, "12,13,16 and my wife")["reply"] == "Thanks! And how old is your wife?"
    assert "Inpatient only" in say(web, "41")["reply"]


@pytest.mark.parametrize("ages", ["12, 13, 16, 41", "kids 12 13 16, wife 41"])
def test_family_of_4_with_4_ages_moves_on(web, ages):
    say(web, "I want medical cover")
    say(web, "Family of 4")
    assert "Inpatient only" in say(web, ages)["reply"]


def test_unnamed_missing_age_asks_for_the_rest_once_then_skip_is_fine(web):
    say(web, "I want medical cover")
    say(web, "Family of 4")
    reply = say(web, "12, 13")["reply"]
    assert "2 of 4 ages" in reply and "other 2 ages" in reply and "Include your own" in reply
    assert "Inpatient only" in say(web, "skip")["reply"]  # asked once, then moves on
    say(web, "Inpatient only")
    finish_lead(web)
    assert "ages to confirm on call" in leads(web)[0]["details"]


def test_just_me_with_one_age(web):
    say(web, "I want medical cover")
    say(web, "Just me")
    assert "Inpatient only" in say(web, "me 44")["reply"]


def test_out_of_range_age_is_reasked(web):
    say(web, "I want medical cover")
    say(web, "Family of 2")
    assert "between 0 and 100" in say(web, "40, 140")["reply"]
    assert "Inpatient only" in say(web, "40, 14")["reply"]


def test_counts_that_dont_add_up_are_confirmed_once(web):
    say(web, "I want medical cover")
    reply = say(web, "Family of 4: me, my wife and 4 kids")["reply"]
    assert reply == "Just to confirm, is that 6 people in total including you?"
    assert "ages" in say(web, "Yes")["reply"]
    assert "Thanks! I have 4 of 6 ages" in say(web, "40, 38, 10, 8")["reply"]


# ---------------------------------------------------------------- Elizabeth's contacts and business card

CARD = "/static/gaisy/business-card.jpg"
CONTACT_LINES = ("Elizabeth Kihuna, Insurance Consultant, GAISY Insurance Agency\n"
                 "WhatsApp/Call: +254 722 680 858\n"
                 "Email: kihunaelizabeth4@gmail.com")


def test_contact_details_come_from_the_shop_file():
    from app.shops import read_shop_yaml
    contact = read_shop_yaml(ROOT / "data/shops/demo/elizabeth-insurance.yaml")["insurance"]["contact"]
    assert contact["phone"] == "+254 722 680 858" and contact["email"] == "kihunaelizabeth4@gmail.com"
    assert contact["card_image"] == CARD
    # nowhere else in the code
    for path in (ROOT / "app").glob("*.py"):
        assert "722 680" not in path.read_text() and "kihunaelizabeth4" not in path.read_text(), path


@pytest.mark.parametrize("message", [
    "What are your contacts?",
    "contacts",
    "Can I get Elizabeth's phone number?",
    "How can I reach Elizabeth?",
    "What's her email?",
    "Send me your business card please",
    "How do I get in touch with her?",
    "namba yako",
    "Nipe namba ya simu ya Elizabeth",
    "Nitakupata aje?",
    "Elizabeth anapatikana wapi?",
    "Nitumie mawasiliano yako",
])
def test_contact_question_gets_the_card_and_the_exact_details(web, fake_anthropic, message):
    r = say(web, message)
    assert r["image"] == CARD and "business card" in r["image_alt"]
    assert CONTACT_LINES in r["reply"]
    assert fake_anthropic.requests == []  # never from the model
    assert leads(web) == []


def test_card_image_is_served_small(web):
    r = web.get(CARD)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert len(r.content) < 250_000
    logo = web.get("/static/gaisy/logo.png")
    assert logo.status_code == 200 and logo.headers["content-type"] == "image/png" and len(logo.content) < 60_000


@pytest.mark.parametrize("path", ["/static/gaisy/missing.png", "/static/gaisy/notes.txt", "/static/../app/main.py",
                                  "/static/gaisy/..%2F..%2F.env", "/static/GAISY/logo.png"])
def test_static_images_only(web, path):
    assert web.get(path).status_code == 404


def test_contact_question_mid_enquiry_shows_the_card_then_reasks(web):
    say(web, "comprehensive please")
    r = say(web, "what's Elizabeth's number?")
    assert r["image"] == CARD and CONTACT_LINES in r["reply"]
    assert r["reply"].endswith("What's the car's make and model? e.g. Toyota Axio")
    assert "What year" in say(web, "Toyota Axio")["reply"]  # the enquiry carries on


@pytest.mark.parametrize("message", ["call me please", "My number is 0712 345 678", "Hi"])
def test_not_a_contact_question(web, message):
    assert "image" not in say(web, message)


def test_own_number_at_the_phone_step_is_not_a_contact_question(web):
    say(web, "call me please")
    say(web, "Otieno")
    r = say(web, "my phone number is 0712 345 678")
    assert "image" not in r and "best time" in r["reply"]


def test_captured_lead_offers_the_card(web):
    say(web, "I need travel insurance")
    for answer in ("Dubai", "10 to 20 January", "2 adults"):
        say(web, answer)
    say(web, "Wanjiru")
    say(web, "0712345678")
    r = say(web, "Evenings")
    assert "Here's Elizabeth's card in case you'd like to save her contact" in r["reply"]
    assert CONTACT_LINES in r["reply"] and r["image"] == CARD
    assert leads(web)[0]["cover"] == "travel"


def test_model_reply_with_a_made_up_contact_is_replaced(web, fake_anthropic):
    fake_anthropic.reply = "Sure! You can reach the office on 0700 111 222 or office@gaisy.co.ke."
    r = say(web, "Do you have an office I can visit?")
    assert "0700" not in r["reply"] and "@" not in r["reply"]
    assert "Let me have Elizabeth confirm that for you" in r["reply"]


# ---------------------------------------------------------------- products without set rates never get a price

UNRATED = [("general_insurance", "How much is general insurance for my property?"),
           ("life", "How much is life insurance?"),
           ("business", "What does business insurance cost?"),
           ("medical", "How much is health insurance for my family?"),
           ("travel", "Price of travel insurance?"),
           ("investments", "How much is an investment plan?")]


@pytest.mark.parametrize("cover, question", UNRATED)
def test_unrated_product_cost_question_gets_no_price(web, fake_anthropic, cover, question):
    first = say(web, question)["reply"]
    assert "quote" in first or "investment plans" in first
    mid = say(web, "how much will it cost?")["reply"]
    assert "tailor-made" in mid
    for reply in (first, mid):
        assert "KES" not in reply and "%" not in reply
        assert not any(ch.isdigit() for ch in reply)
    assert fake_anthropic.requests == []


def test_model_cannot_put_a_motor_figure_on_another_product(web, fake_anthropic):
    fake_anthropic.reply = "Our life plans start from KES 37,500 a year."
    r = say(web, "What's your cheapest plan?")
    assert "37,500" not in r["reply"] and "Let me have Elizabeth confirm that for you" in r["reply"]


def test_model_side_answer_for_an_unrated_product_never_has_a_figure(web, fake_anthropic):
    fake_anthropic.reply = "Yes, it pays out within 30 days."
    say(web, "I'd like life insurance")
    reply = say(web, "Does it cover accidental death?")["reply"]
    assert "30" not in reply and "Let me have Elizabeth confirm that for you" in reply


def test_products_in_the_model_prompt_match_the_card(web, fake_anthropic):
    fake_anthropic.reply = "I can only help with insurance through GAISY Insurance Agency."
    say(web, "Tell me a joke")
    system = fake_anthropic.requests[-1]["system"]
    for product in ("Motor insurance (comprehensive and third party)", "General insurance (property, assets and "
                    "liability)", "Health insurance (individual and family)", "Life insurance", "Travel insurance",
                    "Business insurance", "Investment plans"):
        assert product in system
    assert "Only motor has set rates" in system
    assert "37,500" in system and "50,000" in system  # the existing minimums are still the only rates


# ---------------------------------------------------------------- branding, and the other demos untouched

def test_gaisy_branding_in_config_and_demo_page(web):
    cfg = web.get(f"/web/config/{SHOP}").json()
    assert cfg["logo"] == "/static/gaisy/logo.png" and cfg["logo_alt"] == "GAISY Insurance Agency"
    assert cfg["tagline"] == "Your Security, Our Priority"
    assert cfg["color"] == "#1B2A8A" and cfg["accent"] == "#E8B400"
    page = web.get(f"/demo/{SHOP}").text
    assert '<img src="/static/gaisy/logo.png" alt="GAISY Insurance Agency"' in page
    assert "--accent: #E8B400" in page
    assert "How can I reach Elizabeth?" in page


@pytest.mark.parametrize("shop", ["goherbal", "jbnmedia"])
def test_other_demos_have_no_branding_or_card(web, fake_anthropic, shop):
    cfg = web.get(f"/web/config/{shop}").json()
    assert set(cfg) == {"shop_id", "name", "color", "demo", "greeting", "demo_note"}
    page = web.get(f"/demo/{shop}").text
    assert 'class="brand"' not in page and "gaisy" not in page.lower() and "--accent" not in page
    fake_anthropic.reply = "You can reach us on WhatsApp."
    r = web.post("/web/chat", json={"shop_id": shop, "session_id": SID, "message": "namba yako"}).json()
    assert set(r) == {"reply", "handoff", "whatsapp_url", "whatsapp_label"}
    assert "722 680" not in r["reply"]
