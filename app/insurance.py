"""Insurance agent demo: lead capture instead of a product checkout.

A shop file with an `insurance:` block (e.g. data/shops/demo/elizabeth-insurance.yaml) gets an InsuranceAgent
instead of the order flow. Every number the customer sees is worked out here from the confirmed rates in that
file; the model never computes or quotes a figure. The model only answers questions outside the scripted paths,
and a reply with an unknown figure is thrown away and handed to the agent instead.

Serious enquiries end in a lead (name, phone, cover, details, best time to call), saved in the `lead` table
of the same database and listed at GET /admin/leads/<shop>. Nothing is sent anywhere else.
"""

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel, Field as PField
from sqlmodel import Field, Session, SQLModel, select

from app.config import TIMEZONE
from app.llm import LLMError, Responder
from app.phone import normalise_mpesa_phone

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(TIMEZONE)


# ---------------------------------------------------------------- config (from the shop YAML)

class MotorRates(BaseModel):
    comprehensive_private_min_pct: float  # % of the car's value
    comprehensive_private_max_pct: float
    comprehensive_private_minimum_kes: int
    third_party_private_kes: int
    comprehensive_commercial_minimum_kes: int


class InsuranceProduct(BaseModel):
    name: str  # "Motor insurance", "Investment plans"
    detail: str = ""  # "comprehensive and third party"


STATIC_PATH = r"/static/[a-z0-9_-]+/[a-z0-9_-]+\.(?:png|jpe?g|webp)"


class ContactCard(BaseModel):
    """The agent's own contact details: the ONLY ones the assistant ever gives out."""
    name: str
    title: str = ""
    phone: str
    email: str
    card_image: str | None = PField(default=None, pattern=rf"^{STATIC_PATH}$")
    card_alt: str = "Business card"


class InsuranceConfig(BaseModel):
    agent_name: str
    products: list[InsuranceProduct]
    insurers: list[str]
    motor: MotorRates
    contact: ContactCard | None = None

    def allowed_figures(self) -> set[float]:
        """The only numbers the model may write (KES amounts and percentages)."""
        m = self.motor
        return {m.comprehensive_private_min_pct, m.comprehensive_private_max_pct, m.comprehensive_private_minimum_kes,
                m.third_party_private_kes, m.comprehensive_commercial_minimum_kes}


def kes(amount: float) -> str:
    return f"KES {int(round(amount)):,}"


def comprehensive_estimate(value: float, motor: MotorRates) -> tuple[int, int]:
    """Indicative private comprehensive premium: value x min% to value x max%, each lifted to the minimum."""
    floor = motor.comprehensive_private_minimum_kes
    low = max(round(value * motor.comprehensive_private_min_pct / 100), floor)
    high = max(round(value * motor.comprehensive_private_max_pct / 100), floor)
    return low, high


def estimate_text(value: float, motor: MotorRates) -> str:
    low, high = comprehensive_estimate(value, motor)
    if low == high:
        return f"from {kes(low)} (the minimum premium)"
    return f"about {kes(low)} to {kes(high)}"


# ---------------------------------------------------------------- reading what the customer typed

_AMOUNT = re.compile(
    r"(?<![\d.])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(million|mil|mn|m|thousand|k)?\b", re.IGNORECASE)
_VALUE_CUES = re.compile(r"\b(worth|valued?|value|kes|ksh|kshs|sh|shillings|million|mil|mn)\b|\d\s*[mk]\b", re.I)
_YEAR = re.compile(r"\b(19[5-9]\d|20[0-4]\d)\b")
_TONNAGE = re.compile(r"\b(\d+(?:\.\d+)?)\s*-?\s*(t|tons?|tonnes?)\b", re.IGNORECASE)


def parse_amount(text: str) -> int | None:
    """A KES amount like 1,200,000 / 1.2m / 1.2 million / 800k / KES 950000. None if there isn't a clear one.
    Years and phone numbers are not amounts."""
    best = None
    for m in _AMOUNT.finditer(text):
        raw, unit = m.group(1), (m.group(2) or "").lower()
        if not unit and re.fullmatch(r"0\d{9}|254\d{9}", raw):  # a phone number
            continue
        n = float(raw.replace(",", ""))
        if unit in ("million", "mil", "mn", "m"):
            n *= 1_000_000
        elif unit in ("thousand", "k"):
            n *= 1_000
        elif _YEAR.fullmatch(raw):
            continue
        if n >= 10_000 and (best is None or n > best):
            best = int(round(n))
    return best


def parse_year(text: str) -> str | None:
    m = _YEAR.search(text)
    return m.group(1) if m else None


def parse_tonnage(text: str) -> str | None:
    m = _TONNAGE.search(text)
    return f"{m.group(1)} tonnes" if m else None


def pretty_phone(digits: str) -> str:
    return f"+{digits[:3]} {digits[3:6]} {digits[6:9]} {digits[9:]}"


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9']+", text.lower()))


def _has(text: str, *phrases: str) -> bool:
    low = f" {' '.join(re.findall(r'[a-z0-9]+', text.lower()))} "
    return any(f" {p} " in low for p in phrases)


YES = {"yes", "yeah", "yep", "sure", "ok", "okay", "please", "ndio", "sawa", "y"}
CANCEL_PHRASES = ("cancel", "stop", "no thanks", "no thank you", "never mind", "nevermind", "forget it", "not now")
GREETINGS = {"hi", "hello", "hey", "hallo", "habari", "mambo", "niaje", "sasa", "jambo", "morning", "afternoon",
             "evening", "good", "start", "menu", "there", "hii", "helo", "day"}

COMMERCIAL = ("commercial", "lorry", "lorries", "truck", "trucks", "tonnage", "tonnes", "tons", "matatu", "psv",
              "canter", "trailer", "bus", "fleet")
MOTOR = ("motor", "car", "cars", "vehicle", "vehicles", "comprehensive", "third party", "3rd party", "auto")


def detect_cover(text: str) -> str | None:
    """Which cover a message asks about, or None. Motor is split into its three kinds when it can tell."""
    if _has(text, *COMMERCIAL) or _TONNAGE.search(text):
        return "motor_commercial"
    if _has(text, "third party", "3rd party", "thirdparty", "tp only"):
        return "motor_third_party"
    if _has(text, "comprehensive", "comp cover"):
        return "motor_comprehensive"
    if _has(text, *MOTOR):
        return "motor"
    if _has(text, "medical", "health", "hospital", "inpatient", "outpatient", "maternity", "dental"):
        return "medical"
    if _has(text, "life insurance", "life cover", "life assurance", "life policy", "whole life", "term life",
            "last expense", "funeral cover", "funeral insurance", "bima ya maisha"):
        return "life"
    if _has(text, "travel", "trip", "abroad", "holiday", "schengen", "visa"):
        return "travel"
    if _has(text, "investment", "investments", "invest", "investing", "savings", "saving", "education policy",
            "retirement", "pension"):
        return "investments"
    if _has(text, "business insurance", "business cover", "my business", "our business", "my shop", "our shop",
            "shop insurance", "company insurance", "office insurance", "sme", "stock cover", "wiba",
            "work injury", "employees", "staff cover", "fidelity", "bima ya biashara"):
        return "business"
    if _has(text, "general insurance", "property", "assets", "liability", "public liability", "domestic",
            "household", "contents", "home insurance", "home cover", "house insurance", "house cover", "my house",
            "my home", "building insurance", "equipment"):
        return "general_insurance"
    return None


RATED_COVERS = ("motor", "motor_comprehensive", "motor_third_party", "motor_commercial")


_CONTACT_PHRASES = (
    "contact", "contacts", "contact details", "contact info", "your number", "her number", "phone number",
    "mobile number", "whatsapp number", "your phone", "her phone", "your whatsapp", "her whatsapp", "email",
    "e mail", "email address", "reach you", "reach her", "get in touch", "business card", "your card", "her card",
    "call you", "call her", "can i call", "how do i call", "where can i find you",
    # Swahili / Sheng
    "namba yako", "namba yake", "namba ya simu", "nambari yako", "nambari yake", "nambari ya simu", "nipe namba",
    "tuma namba", "number yako", "number yake", "simu yako", "simu yake", "mawasiliano", "nitakupata",
    "nitampata", "unapatikana", "anapatikana", "kadi yako", "kadi yake", "barua pepe", "nikupigie", "nimpigie",
)
_NOT_CONTACT = ("contact me", "contacts me", "call me", "my number", "my phone", "my email", "my contact", "my contacts",
                "namba yangu", "nambari yangu", "nipigie")


def asks_contact(text: str, agent_name: str = "") -> bool:
    """Someone asking how to reach the agent: her number, email, contacts or business card. A message that has a
    phone number in it is an answer (theirs), not a question about hers."""
    if re.search(r"\+?\d[\d\s-]{8,14}\d", text) or _has(text, *_NOT_CONTACT):
        return False
    agent = " ".join(re.findall(r"[a-z0-9]+", agent_name.lower()))
    own = ()
    if agent:
        own = tuple(p.format(a=agent) for p in (
            "reach {a}", "contact {a}", "call {a}", "{a} s number", "{a} number", "{a} s contact", "{a} contact",
            "{a} s email", "{a} email", "{a} s card", "{a} card", "{a} s phone", "{a} phone", "namba ya {a}",
            "nambari ya {a}", "simu ya {a}", "kumpata {a}", "nitampata {a}"))
    return _has(text, *_CONTACT_PHRASES, *own)


def asks_insurers(text: str) -> bool:
    return _has(text, "which companies", "what companies", "which insurers", "what insurers", "which insurance companies",
                "what insurance companies", "companies do you work", "insurers do you work", "underwriters",
                "partners", "companies you work", "insurance companies", "which insurance company", "insurers")


def asks_difference(text: str) -> bool:
    w = _words(text)
    both = ("third" in w or "3rd" in w) and ("comprehensive" in w or "comp" in w)
    return both and bool(w & {"difference", "different", "vs", "versus", "between", "compare", "or", "which", "what"})


def asks_guarantee(text: str) -> bool:
    if _has(text, "guarantee", "guaranteed", "guarantees", "promise", "assure me", "for sure"):
        return True
    return _has(text, "claim", "claims") and _has(
        text, "will be paid", "is paid", "get paid", "will you pay", "will they pay", "how much will", "how long",
        "how many days", "how soon", "payout", "pay out", "approved", "rejected")


def asks_claim_steps(text: str) -> bool:
    return _has(text, "claim", "claims", "had an accident", "was in an accident", "was stolen", "got stolen",
                "been stolen", "crashed", "was hit", "got hit")


def asks_cover_status(text: str) -> bool:
    return _has(text, "am i covered", "is my cover", "is my policy", "cover active", "policy active", "still covered",
                "cover still", "policy still", "my cover valid", "cover expired", "policy expired")


def asks_person(text: str) -> bool:
    return _has(text, "talk to", "speak to", "speak with", "talk with", "call me", "human", "real person")


_FILLER = r"(?:wait|sorry|but|ok|okay|hmm+|um+|and|so|actually|also|oh|hey|quick question|one question|first)"
_QUESTION_START = re.compile(
    rf"^(?:{_FILLER}[\s,.!:-]+)*(?:how|what|whats|when|where|why|which|who|can|could|do|does|did|is|are|will|"
    r"would|should|shall|may|am|any|tell me)\b", re.IGNORECASE)


def is_question(text: str) -> bool:
    return "?" in text or bool(_QUESTION_START.match(text.strip())) or _has(text, "how much", "how long")


def looks_like_phone_attempt(text: str) -> bool:
    """Mostly digits: a phone number that failed validation, not a sentence."""
    compact = re.sub(r"[\s+\-().]", "", text)
    digits = sum(ch.isdigit() for ch in compact)
    return digits >= 3 and digits >= 0.6 * len(compact)


def asks_cost(text: str) -> bool:
    return _has(text, "how much", "cost", "costs", "price", "prices", "pricing", "premium", "premiums", "charge",
                "charges", "rate", "rates", "expensive", "cheap", "cheaper", "fee", "fees", "quote")


def asks_motor_scope(text: str) -> bool:
    return _has(text, "theft", "stolen", "fire", "accident", "accidents", "own car", "my car")


# ---- counting people and ages (medical)

_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
              "ten": 10}
_N = r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)"
_GROUP = re.compile(rf"\b{_N}\s+(?:\w+\s+)?(kids|children|sons|daughters|dependants|dependents|kid|child)\b", re.I)
_TOTAL = re.compile(rf"(?:family of|total of|we are|we're|there are|in total)\s+{_N}\b|\b{_N}\s+(?:people|persons|"
                    r"members|of us|in total)\b", re.I)
_SINGLES = ("wife", "husband", "spouse", "partner", "mum", "mom", "mother", "dad", "father", "son", "daughter",
            "child", "kid", "baby")


def _num(word: str) -> int:
    return int(word) if word.isdigit() else _NUM_WORDS[word.lower()]


def count_people(text: str) -> tuple[int | None, int | None, bool]:
    """(stated total, people listed one by one, customer included). "Family of 4" -> (4, None, True);
    "Me, my husband and our two kids" -> (None, 4, True)."""
    low = text.lower()
    total = None
    if m := _TOTAL.search(low):
        total = _num(m.group(1) or m.group(2))
    rest = _GROUP.sub(" ", low)
    listed = sum(_num(m.group(1)) for m in _GROUP.finditer(low))
    me = bool(re.search(r"\b(me|myself|i'm|i am)\b", low)) or (total is not None and "family" in low)
    listed += bool(re.search(r"\b(me|myself)\b", low))
    listed += sum(len(re.findall(rf"\b{w}\b", rest)) for w in _SINGLES)
    return total, (listed or None), me


def parse_ages(text: str) -> tuple[list[int], list[str], list[int]]:
    """(ages 0-100, people named without an age, out-of-range numbers). "12,13,16 and my wife" ->
    ([12, 13, 16], ["your wife"], [])."""
    ages, missing, bad = [], [], []
    for seg in re.split(r",|;|&|\n|\band\b|\bplus\b", text, flags=re.I):
        nums = [int(n) for n in re.findall(r"(?<![\d.])\d{1,3}(?!\d|\.\d)", seg)]
        for n in nums:
            (ages if 0 <= n <= 100 else bad).append(n)
        if not nums:
            w = re.search(rf"\b(me|myself|my\s+(?:{'|'.join(_SINGLES)})|(?:{'|'.join(_SINGLES)}))\b", seg, re.I)
            if w:
                who = w.group(1).lower()
                missing.append("you" if who in ("me", "myself") else re.sub(r"^(my\s+)?", "your ", who))
    return ages, missing, bad


# ---------------------------------------------------------------- leads table

class Lead(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    shop_id: str = Field(index=True)
    conversation: str = Field(index=True)  # "web:<shop>:<session>" or a WhatsApp number
    status: str = "open"  # open (still collecting) / captured / cancelled
    cover: str = ""  # key, e.g. "motor_comprehensive"
    step: str = ""  # the question we're waiting on
    details: str = "{}"  # JSON: answers to the qualifying questions
    name: str | None = None
    phone: str | None = None
    best_time: str | None = None
    summary: str | None = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)

    @property
    def data(self) -> dict:
        return json.loads(self.details or "{}")


class LeadBook:
    def __init__(self, engine):
        self.engine = engine
        SQLModel.metadata.create_all(engine, tables=[Lead.__table__])

    def open_lead(self, conversation: str) -> Lead | None:
        with Session(self.engine) as s:
            return s.exec(select(Lead).where(Lead.conversation == conversation, Lead.status == "open")
                          .order_by(Lead.id.desc())).first()

    def save(self, lead: Lead) -> Lead:
        lead.updated_at = _now()
        with Session(self.engine) as s:
            s.add(lead)
            s.commit()
            s.refresh(lead)
        return lead

    def captured(self, shop_id: str, limit: int = 200) -> list[Lead]:
        with Session(self.engine) as s:
            return list(s.exec(select(Lead).where(Lead.shop_id == shop_id, Lead.status == "captured")
                               .order_by(Lead.id.desc()).limit(limit)).all())


# ---------------------------------------------------------------- the conversation

# Qualifying questions per cover: (detail key, question, label in the summary).
QUESTIONS: dict[str, list[tuple[str, str, str]]] = {
    "motor_comprehensive": [
        ("make_model", "What's the car's make and model? e.g. Toyota Axio", "Car"),
        ("year", "What year was it made?", "Year"),
        ("value", "And roughly what's the car worth today, in KES? e.g. 1,200,000", "Value"),
    ],
    "motor_third_party": [
        ("car", "What's the car's make, model and year? e.g. Toyota Axio 2016", "Car"),
    ],
    "motor_commercial": [
        ("tonnage", "What's the vehicle's tonnage? e.g. 3 tonnes", "Tonnage"),
        ("use", "What is it used for? e.g. carrying goods, PSV/matatu, deliveries", "Use"),
        ("make_year", "What's the make, model and year?", "Vehicle"),
    ],
    "medical": [
        ("who", "Who should the cover include: just you, or your family too?", "Who's covered"),
        ("ages", "What are their ages?", "Ages"),
        ("type", "Inpatient only, or inpatient and outpatient?", "Inpatient/outpatient"),
    ],
    "travel": [
        ("destination", "Where are you travelling to?", "Destination"),
        ("dates", "What are your travel dates?", "Dates"),
        ("travellers", "How many people are travelling, and their ages?", "Travellers"),
    ],
    "investments": [
        ("goal", "What are you saving or investing for? e.g. education, retirement", "Goal"),
        ("amount", "Roughly how much would you like to put in, and how often?", "Contribution"),
        ("years", "For how many years?", "Period"),
    ],
    "general_insurance": [
        ("what", "What would you like to cover? e.g. your home or its contents, a building, equipment, or "
                 "liability to others", "Cover for"),
        ("where", "Where is it? Town and area is enough.", "Location"),
        ("worth", "Roughly what is it worth? (Say skip if it's liability cover.)", "Approx. value"),
    ],
    "life": [
        ("who", "Who would the cover be for: just you, or your family too?", "Who's covered"),
        ("age", "How old are you?", "Age"),
        ("goal", "What would you like it to do? e.g. support your family, pay off a loan, last expense",
         "Purpose"),
    ],
    "business": [
        ("business", "What kind of business is it? e.g. retail shop, salon, restaurant, office", "Business"),
        ("where", "Where is it? Town and area is enough.", "Location"),
        ("what", "What would you like to cover? e.g. stock, equipment, premises, staff (WIBA), liability",
         "Cover for"),
    ],
}

COVER_LABELS = {
    "motor": "Motor",
    "motor_comprehensive": "Motor comprehensive (private)",
    "motor_third_party": "Motor third party (private)",
    "motor_commercial": "Motor (commercial)",
    "medical": "Health (medical)",
    "life": "Life",
    "travel": "Travel",
    "investments": "Investment plans",
    "general_insurance": "General (property, assets, liability)",
    "business": "Business",
    "domestic": "Domestic package",  # older leads
    "claim": "Claim help",
    "policy_check": "Policy question",
    "general": "General enquiry",
}

LEAD_STEPS = ("name", "phone", "best_time")

# Covers with no set rates: the intro says so, and no figure is ever shown for them.
UNRATED_INTROS = {
    "general_insurance": "General insurance covers property, assets and liability. It's tailor-made, so {agent} "
                         "will prepare a quote for you. A few quick questions first.",
    "life": "Life cover is tailor-made, so {agent} will prepare a quote for you. A few quick questions first.",
    "travel": "Happy to help with travel cover. {agent} will prepare a quote; a few quick questions first.",
    "investments": "{agent} will take you through the investment plans. A few quick questions first.",
    "business": "Happy to help with business insurance. It's tailor-made, so {agent} will prepare a quote for "
                "you. A few quick questions first.",
}


@dataclass
class AgentReply:
    text: str
    lead_started: bool = False  # this reply hands the enquiry to the agent (now collecting contact details)
    lead: Lead | None = None  # set once a lead is captured
    image: str | None = None  # a picture shown above the text (website chat), e.g. the business card
    image_alt: str | None = None


class InsuranceAgent:
    def __init__(self, shop_id: str, shop_name: str, config: InsuranceConfig, leads: LeadBook, llm: Responder,
                 prompt_template: str, demo: bool = False, max_words: int = 80):
        self.shop_id, self.shop_name, self.cfg = shop_id, shop_name, config
        self.leads, self.llm, self.prompt_template = leads, llm, prompt_template
        self.demo, self.max_words = demo, max_words

    # ---- fixed texts

    @property
    def agent(self) -> str:
        return self.cfg.agent_name

    def products_text(self) -> str:
        """"Motor, General, Health, Life, Travel and Business insurance, and Investment plans"."""
        names = [p.name for p in self.cfg.products]
        short = [n.removesuffix(" insurance") for n in names if n.lower().endswith(" insurance")]
        other = [n for n in names if not n.lower().endswith(" insurance")]
        parts = []
        if short:
            parts.append((", ".join(short[:-1]) + " and " if len(short) > 1 else "") + f"{short[-1]} insurance")
        parts += other
        return ", ".join(parts[:-1]) + f", and {parts[-1]}" if len(parts) > 1 else parts[0]

    def greeting(self) -> str:
        return (f"Hi, welcome to {self.shop_name} 👋 I'm {self.agent}'s assistant. We arrange "
                f"{self.products_text()}. What are you looking for today?")

    # ---- the agent's contact details (only ever from the config)

    def contact_text(self) -> str:
        c = self.cfg.contact
        who = ", ".join(x for x in (c.name, c.title, self.shop_name) if x)
        return f"{who}\nWhatsApp/Call: {c.phone}\nEmail: {c.email}"

    def contact_reply(self, follow_up: str = "") -> AgentReply:
        c = self.cfg.contact
        if not c:
            return AgentReply(f"{self.agent} will call you back. {follow_up}".strip())
        text = f"Here's how to reach {self.agent}:\n{self.contact_text()}"
        if follow_up:
            text += f"\n\n{follow_up}"
        return AgentReply(text, image=c.card_image, image_alt=c.card_alt if c.card_image else None)

    def insurers_fact(self) -> str:
        names = ", ".join(self.cfg.insurers[:-1]) + f" and {self.cfg.insurers[-1]}"
        return f"{self.agent} works with {names}."

    def insurers_text(self) -> str:
        return f"{self.insurers_fact()} Which cover are you looking for?"

    def difference_fact(self) -> str:
        return ("Third party covers damage or injury you cause to other people and their property. It doesn't "
                "cover your own car.\nComprehensive covers all of that, plus your own car against accident, theft "
                f"and fire.\nFor exact exclusions, {self.agent} will share the policy details.")

    def difference_text(self) -> str:
        return f"{self.difference_fact()} Would you like a quote for comprehensive or third party?"

    def claim_text(self) -> str:
        return ("If something happens, the general first steps are:\n1. Make sure everyone is safe.\n"
                "2. For an accident or theft, report to the police and get a police abstract.\n"
                "3. Take clear photos of the scene and the damage.\n4. Don't admit liability.\n"
                f"5. Contact {self.agent} straight away so she guides your claim with the insurer.\n"
                f"Do you need help with a claim now? Reply Yes and {self.agent} will call you.")

    NO_PROMISE = ("I can't promise whether or when a claim is paid, or how much: the insurer decides that under "
                  "the policy terms.")

    def no_promise_text(self) -> str:
        return f"{self.NO_PROMISE} Let me have {self.agent} confirm that for you."

    def unsure_text(self) -> str:
        return f"Let me have {self.agent} confirm that for you."

    # ---- entry point

    def handle(self, conversation: str, text: str, history: list[dict] | None = None,
               known_phone: str | None = None) -> AgentReply:
        """One customer message -> one reply. `known_phone` is the WhatsApp number when there is one."""
        lead = self.leads.open_lead(conversation)
        if asks_contact(text, self.agent) and self.cfg.contact:
            if lead and lead.step == "offer":  # the call-back offer simply lapses
                lead.status = "cancelled"
                self.leads.save(lead)
                lead = None
            follow_up = self._question(lead, known_phone) if lead else "Or tell me which cover you need and I'll help."
            return self.contact_reply(follow_up)
        if lead and _has(text, *CANCEL_PHRASES):
            lead.status = "cancelled"
            self.leads.save(lead)
            return AgentReply(f"No problem. If you need cover later, just say which one. "
                              f"{self.agent} is happy to help 🙂")
        if lead and lead.step == "offer":  # we offered a call back; only "yes" carries on
            if _words(text) & YES:
                return self._ask_contact(lead, prefix="Great.")
            lead.status = "cancelled"
            self.leads.save(lead)
            lead = None
        if lead:
            return self._answer_step(lead, text, known_phone, history or [])
        return self._route(conversation, text, history or [], known_phone)

    # ---- new message, no enquiry in progress

    def _route(self, conversation: str, text: str, history: list[dict], known_phone: str | None) -> AgentReply:
        if asks_guarantee(text):
            lead = self._new(conversation, "claim", {"question": text})
            return self._ask_contact(lead, prefix=self.no_promise_text())
        if asks_cover_status(text):
            lead = self._new(conversation, "policy_check", {"question": text})
            return self._ask_contact(lead, prefix=f"I can't confirm whether cover is active here. {self.unsure_text()}")
        if asks_insurers(text):
            return AgentReply(self.insurers_text())
        if asks_difference(text):
            return AgentReply(self.difference_text())
        if asks_claim_steps(text):
            self._new(conversation, "claim", {"question": text}, step="offer")
            return AgentReply(self.claim_text())
        cover = detect_cover(text)
        if cover:
            return self._begin(self._new(conversation, cover), text, known_phone)
        if asks_person(text):
            lead = self._new(conversation, "general", {"question": text})
            return self._ask_contact(lead, prefix=f"Sure, {self.agent} will give you a call.")
        if _words(text) and _words(text) <= GREETINGS:
            return AgentReply(self.greeting())
        return self._model_answer(conversation, text, history, known_phone)

    def cost_text(self, lead: Lead) -> str:
        """What a cost question gets in the middle of an enquiry: confirmed figures only."""
        m, data = self.cfg.motor, lead.data
        if lead.cover == "medical":
            return ("Medical cover is tailor-made, so the cost depends on who's covered, their ages and the benefits "
                    f"you choose. {self.agent} will prepare an exact quote for you on the call.")
        if lead.cover in UNRATED_INTROS:
            label = {"general_insurance": "General insurance", "life": "Life cover", "travel": "Travel cover",
                     "investments": "An investment plan", "business": "Business insurance"}[lead.cover]
            return (f"{label} is tailor-made, so the cost depends on your details. {self.agent} will prepare "
                    "an exact quote for you on the call.")
        if lead.cover == "motor_comprehensive":
            if data.get("value"):
                return (f"For a car valued at {kes(data['value'])}, comprehensive comes to "
                        f"{estimate_text(data['value'], m)} (estimate, final premium confirmed by {self.agent}).")
            return (f"Comprehensive for a private car is {m.comprehensive_private_min_pct:g}% to "
                    f"{m.comprehensive_private_max_pct:g}% of the car's value, with a minimum premium of "
                    f"{kes(m.comprehensive_private_minimum_kes)}. I'll work out your estimate once I have the value.")
        if lead.cover == "motor_third_party":
            return f"Third party cover for a private car is {kes(m.third_party_private_kes)}."
        if lead.cover == "motor_commercial":
            return (f"Comprehensive cover for commercial vehicles starts from "
                    f"{kes(m.comprehensive_commercial_minimum_kes)}; {self.agent} will confirm your exact premium.")
        if lead.cover == "motor":
            return (f"Third party for a private car is {kes(m.third_party_private_kes)}. Comprehensive is "
                    f"{m.comprehensive_private_min_pct:g}% to {m.comprehensive_private_max_pct:g}% of the car's value "
                    f"(minimum {kes(m.comprehensive_private_minimum_kes)}).")
        return self.unsure_text()

    def _side_answer(self, lead: Lead, text: str, history: list[dict]) -> str:
        """Answer a question asked in the middle of an enquiry, by the same rules as anywhere else."""
        if asks_guarantee(text):
            return f"{self.NO_PROMISE} {self.agent} will go through it with you when she calls."
        if asks_cover_status(text):
            return f"I can't confirm whether cover is active here. {self.agent} will check that on the call."
        if asks_insurers(text):
            return self.insurers_fact()
        if asks_difference(text) or (lead.cover.startswith("motor") and asks_motor_scope(text)):
            return self.difference_fact()
        if asks_cost(text):
            return self.cost_text(lead)
        reply = self._model_text(lead.conversation, text, history)
        if lead.cover not in RATED_COVERS and re.search(r"\d", reply):
            return self.unsure_text()  # never a figure for a cover without set rates, whatever it is
        return reply

    def _aside(self, lead: Lead, text: str, history: list[dict], known_phone: str | None) -> AgentReply:
        """Answer first, then repeat the question we're waiting on in one line."""
        return AgentReply(f"{self._side_answer(lead, text, history)}\n\n{self._question(lead, known_phone)}")

    def _new(self, conversation: str, cover: str, details: dict | None = None, step: str = "") -> Lead:
        return self.leads.save(Lead(shop_id=self.shop_id, conversation=conversation, cover=cover, step=step,
                                    details=json.dumps(details or {})))

    def _begin(self, lead: Lead, text: str, known_phone: str | None) -> AgentReply:
        """Start the questions for this lead's cover, keeping anything the first message already said."""
        if lead.cover == "motor":
            lead.step = "motor_type"
            self.leads.save(lead)
            return AgentReply(self._question(lead, known_phone))
        lead.details = json.dumps(self._extras(lead.cover, text, lead.data))
        intro = {
            "motor_third_party": (f"Third party cover for a private car is {kes(self.cfg.motor.third_party_private_kes)}. "
                                  f"{self.agent} will confirm everything before cover starts."),
            "motor_commercial": (f"Comprehensive cover for commercial vehicles starts from "
                                 f"{kes(self.cfg.motor.comprehensive_commercial_minimum_kes)}; {self.agent} will "
                                 "confirm your exact premium. A few quick questions first."),
            "medical": f"Medical cover is tailor-made, so {self.agent} will prepare a quote for you. A few quick questions first.",
            "motor_comprehensive": "Sure, let's get you a comprehensive estimate.",
        }.get(lead.cover) or UNRATED_INTROS[lead.cover].format(agent=self.agent)
        return self._next(lead, known_phone, prefix=intro)

    @staticmethod
    def _extras(cover: str, text: str, data: dict) -> dict:
        """Facts a customer gave before we asked: year and value for comprehensive, tonnage for commercial."""
        if cover == "motor_comprehensive":
            if "year" not in data and (year := parse_year(text)):
                data["year"] = year
            if "value" not in data and _VALUE_CUES.search(text) and (value := parse_amount(text)):
                data["value"] = value
        if cover == "motor_commercial" and "tonnage" not in data and (tons := parse_tonnage(text)):
            data["tonnage"] = tons
        return data

    # ---- an enquiry in progress

    def _question(self, lead: Lead, known_phone: str | None) -> str:
        if lead.step == "motor_type":
            return ("Happy to help with motor cover 🚗 Is it:\n1. Comprehensive (private car)\n"
                    "2. Third party (private car)\n3. A commercial vehicle")
        if lead.step == "name":
            return "What's your name?"
        if lead.step == "phone":
            if known_phone:
                return f"Can {self.agent} call you on {pretty_phone(known_phone)}? Reply Yes, or send another number."
            return f"What number should {self.agent} call you on?"
        if lead.step == "best_time":
            return "When is the best time to call you?"
        for key, question, _ in QUESTIONS.get(lead.cover, []):
            if key == lead.step:
                return question
        return lead.data.get("_ask") or self.greeting()

    def _next(self, lead: Lead, known_phone: str | None, prefix: str = "") -> AgentReply:
        """Ask the first unanswered qualifying question; when they're all answered, move on to contact details."""
        data = lead.data
        for key, question, _ in QUESTIONS.get(lead.cover, []):
            if key not in data:
                lead.step = key
                self.leads.save(lead)
                return AgentReply(f"{prefix}\n{question}".strip())
        if lead.cover == "motor_comprehensive":
            est = estimate_text(data["value"], self.cfg.motor)
            data["estimate"] = est.replace("about ", "")
            lead.details = json.dumps(data)
            car = data.get("make_model", "car")
            if data.get("year") and data["year"] not in car:
                car = f"{data['year']} {car}"
            prefix = (f"Thanks! For a {car} valued at {kes(data['value'])}, comprehensive cover comes to {est} "
                      f"(estimate, final premium confirmed by {self.agent}).")
        return self._ask_contact(lead, prefix=prefix)

    def _ask_contact(self, lead: Lead, prefix: str = "") -> AgentReply:
        lead.step = "name"
        self.leads.save(lead)
        return AgentReply(f"{prefix}\n{self.agent} will call you to take it from here. What's your name?".strip(),
                          lead_started=True)

    def _answer_step(self, lead: Lead, text: str, known_phone: str | None, history: list[dict]) -> AgentReply:
        """A message while we wait on `lead.step`. A valid answer moves on; a question (or anything that clearly
        isn't an answer) is answered and the step is asked again. Format hints only for near-miss answers."""
        data, step, answer = lead.data, lead.step, text.strip()
        aside = lambda: self._aside(lead, answer, history, known_phone)  # noqa: E731
        if step == "motor_type":
            w = _words(answer)
            cover = ("motor_comprehensive" if w & {"1", "comprehensive", "comp"} else
                     "motor_third_party" if w & {"2", "third", "3rd", "tp"} else
                     "motor_commercial" if w & {"3", "commercial", *COMMERCIAL} else None)
            if cover and not is_question(answer):
                lead.cover = cover
                return self._begin(lead, answer, known_phone)
            if is_question(answer):
                return aside()
            return AgentReply("Sorry, I didn't get that. " + self._question(lead, known_phone))
        if step == "phone":
            digits = normalise_mpesa_phone(answer) or (
                known_phone if known_phone and _words(answer) & YES else None)
            if not digits and (found := re.search(r"\+?\d[\d\s-]{8,14}\d", answer)):
                digits = normalise_mpesa_phone(found.group(0))
            if digits:
                lead.phone = pretty_phone(digits)
                lead.step = "best_time"
                self.leads.save(lead)
                return AgentReply(self._question(lead, known_phone))
            if looks_like_phone_attempt(answer):
                return AgentReply("Please send a Kenyan mobile number, e.g. 0712 345 678.")
            return aside()
        if step == "value":
            value = None if is_question(answer) and not re.search(r"\d", answer) else parse_amount(answer)
            if not value:
                return aside() if is_question(answer) else AgentReply(
                    "Please send the car's current value in KES, e.g. 1,200,000.")
            data["value"] = value
        elif step == "year":
            year = parse_year(answer)
            if not year:
                return aside() if is_question(answer) else AgentReply("Please send the year it was made, e.g. 2016.")
            data["year"] = year
            if _VALUE_CUES.search(answer) and (value := parse_amount(answer)):
                data["value"] = value
        elif is_question(answer):
            return aside()
        elif step == "name":
            name = re.sub(r"^(my name is|my name's|i am|i'm|im|it's|its|this is|name:?)\s+", "", answer, flags=re.I)
            name = name.strip(" .!,")
            if not 2 <= len(name) <= 60:
                return AgentReply("What's your name? Just your first name is fine.")
            lead.name = name
            lead.step = "phone"
            self.leads.save(lead)
            return AgentReply(f"Thanks, {name.split()[0]}. {self._question(lead, known_phone)}")
        elif step == "best_time":
            lead.best_time = answer[:100]
            return self._capture(lead)
        elif lead.cover == "medical" and step in ("who", "people_confirm", "ages", "ages_missing"):
            return self._medical_people(lead, data, step, answer, known_phone)
        else:
            data[step] = answer[:200]
        lead.details = json.dumps(self._extras(lead.cover, answer, data))
        return self._next(lead, known_phone)

    def _special(self, lead: Lead, data: dict, step: str, question: str) -> AgentReply:
        """Wait on a follow-up that isn't one of the cover's standard questions."""
        data["_ask"] = question
        lead.step, lead.details = step, json.dumps(data)
        self.leads.save(lead)
        return AgentReply(question)

    def _medical_people(self, lead: Lead, data: dict, step: str, answer: str, known_phone: str | None) -> AgentReply:
        """Who's covered and their ages. A missing age is asked for once, then left for the call."""
        data.pop("_ask", None)
        if step == "who":
            data["who"] = answer[:200]
            total, listed, me = count_people(answer)
            data["_me"] = me
            if total and listed and total != listed:
                data["_people_options"] = [total, listed]
                return self._special(lead, data, "people_confirm",
                                     f"Just to confirm, is that {listed} people in total including you?")
            if total or listed:
                data["_people"] = total or listed
        elif step == "people_confirm":
            total, listed = data.pop("_people_options")
            nums = re.findall(r"\d{1,2}", answer)
            data["_people"] = int(nums[0]) if nums else (listed if _words(answer) & YES else total)
        elif step == "ages":
            ages, missing, bad = parse_ages(answer)
            if bad:
                return self._special(lead, data, "ages", "Ages should be between 0 and 100. Could you check and "
                                                         "send them again?")
            people = data.get("_people")
            short = max((people or 0) - len(ages), len(missing) if not people else 0)
            if _words(answer) & {"skip"}:
                data["ages"] = "to confirm on call"
            elif short > 0 or not ages:
                data["_ages_given"] = answer[:150]
                data["_ages_for"] = [("self" if m == "you" else m.removeprefix("your ")) for m in missing]
                return self._special(lead, data, "ages_missing", self._missing_ages_question(ages, missing, people,
                                                                                             data.get("_me")))
            else:
                data["ages"] = answer[:200]
        elif step == "ages_missing":
            ages, _, bad = parse_ages(answer)
            if bad:
                data["_ask"] = "Ages should be between 0 and 100. Could you check and send them again?"
                lead.details = json.dumps(data)
                self.leads.save(lead)
                return AgentReply(data["_ask"])
            given, named = data.pop("_ages_given", ""), data.pop("_ages_for", [])
            if ages and not _words(answer) & {"skip"}:
                data["ages"] = f"{given} ({' and '.join(named) or 'others'}: {answer[:100]})"
            else:
                data["ages"] = f"{given} (ages to confirm on call)"
        lead.details = json.dumps(data)
        return self._next(lead, known_phone)

    @staticmethod
    def _missing_ages_question(ages: list[int], missing: list[str], people: int | None, me: bool | None) -> str:
        if not ages:
            return "Could you send their ages? e.g. 41, 38, 12 (or say skip and Elizabeth will ask on the call)."
        if missing and (not people or len(missing) >= people - len(ages)):
            if missing == ["you"]:
                return "Thanks! And how old are you?"
            who = missing[0] if len(missing) == 1 else ", ".join(missing[:-1]) + f" and {missing[-1]}"
            return f"Thanks! And how old {'is' if len(missing) == 1 else 'are'} {who}?"
        k = people - len(ages)
        own = " Include your own if you're covered." if me else ""
        other = "the other age" if k == 1 else f"the other {k} ages"
        return f"Thanks! I have {len(ages)} of {people} ages. What's {other}?{own} (Or say skip.)"

    def _capture(self, lead: Lead) -> AgentReply:
        lead.summary = self.details_line(lead)
        lead.status, lead.step = "captured", ""
        self.leads.save(lead)
        log.info("lead %s captured for %s (%s)", lead.id, self.shop_id, lead.cover)
        text = (f"Here's what I've noted:\n• Name: {lead.name}\n• Phone: {lead.phone}\n"
                f"• Cover: {COVER_LABELS.get(lead.cover, lead.cover)}\n"
                + (f"• Details: {lead.summary}\n" if lead.summary else "")
                + f"• Best time to call: {lead.best_time}\n"
                f"{self.agent} from {self.shop_name} will call you then. Thank you! 🙏")
        if self.demo:
            text += "\n(Demo: this lead is saved only to the demo's own lead list.)"
        c = self.cfg.contact
        if c:
            text += f"\n\nHere's {self.agent}'s card in case you'd like to save her contact:\n{self.contact_text()}"
            return AgentReply(text, lead=lead, image=c.card_image, image_alt=c.card_alt if c.card_image else None)
        return AgentReply(text, lead=lead)

    def details_line(self, lead: Lead) -> str:
        data = lead.data
        parts = []
        for key, _, label in QUESTIONS.get(lead.cover, []):
            if key in data:
                value = kes(data[key]) if key == "value" else data[key]
                parts.append(f"{label}: {value}")
        if data.get("estimate"):
            parts.append(f"Estimate: {data['estimate']}")
        if data.get("question"):
            parts.append(f"Asked: \"{data['question'][:150]}\"")
        return "; ".join(parts)

    # ---- anything else: the model, with the insurance rules and a check on every figure

    def system_prompt(self) -> str:
        m = self.cfg.motor
        facts = "\n".join([
            f"- Agency: {self.shop_name}, run by insurance agent {self.agent}.",
            "- Products: " + "; ".join(f"{p.name} ({p.detail})" if p.detail else p.name for p in self.cfg.products)
            + ".",
            f"- Insurers {self.agent} works with: {', '.join(self.cfg.insurers)}.",
            f"- Private car comprehensive: {m.comprehensive_private_min_pct:g}% to {m.comprehensive_private_max_pct:g}% "
            f"of the car's value depending on its value, minimum premium {kes(m.comprehensive_private_minimum_kes)}.",
            f"- Private car third party: {kes(m.third_party_private_kes)}.",
            f"- Commercial vehicle comprehensive: from {kes(m.comprehensive_commercial_minimum_kes)}, depends on tonnage.",
            "- Only motor has set rates. Every other product is tailor-made with no figures at all: never give a "
            f"price for it; {self.agent} prepares the quote after a call.",
        ])
        return self.prompt_template.format(shop_name=self.shop_name, agent_name=self.agent, facts=facts)

    def figures_ok(self, reply: str) -> bool:
        """True if every KES amount and percentage in the reply is one of the confirmed figures."""
        allowed = self.cfg.allowed_figures()
        for m in re.finditer(r"\b(?:kes|kshs?|sh)\.?\s*(\d[\d,]*(?:\.\d+)?)", reply, re.I):
            if float(m.group(1).replace(",", "")) not in allowed:
                return False
        for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(?:%|per ?cent)", reply, re.I):
            if float(m.group(1)) not in allowed:
                return False
        if re.search(r"\b\d{1,3}(?:,\d{3})+\b", re.sub(r"\b(?:kes|kshs?|sh)\.?\s*\d[\d,]*", "", reply, flags=re.I)):
            return False
        priced = re.search(r"\b(?:kes|kshs?|sh)\.?\s*\d|\d\s*(?:%|per ?cent)", reply, re.I)
        return not priced or _has(reply, *MOTOR, *COMMERCIAL)  # the only set rates are motor ones

    @staticmethod
    def contacts_ok(reply: str) -> bool:
        """The model never writes a phone number or email: contact details only come from the config."""
        return not re.search(r"\+?\d[\d\s-]{8,14}\d|[\w.+-]+@[\w-]+\.[\w.]+", reply)

    def _model_text(self, conversation: str, text: str, history: list[dict]) -> str:
        """The model's reply, or the "Elizabeth will confirm" line if it fails or writes an unconfirmed figure."""
        from app.assistant import limit_words
        messages = [m for m in history if m["role"] in ("user", "assistant")]
        if not messages or messages[-1] != {"role": "user", "content": text}:
            messages.append({"role": "user", "content": text})
        while messages and messages[0]["role"] != "user":
            messages.pop(0)
        try:
            reply = limit_words(self.llm.generate(self.system_prompt(), messages), self.max_words)
        except LLMError as e:
            log.warning("LLM failed for %s: %s", conversation, e)
            return self.unsure_text()
        if not self.figures_ok(reply):
            log.warning("dropped a model reply with an unconfirmed figure for %s", conversation)
            return self.unsure_text()
        if not self.contacts_ok(reply):
            log.warning("dropped a model reply with a phone number or email for %s", conversation)
            return self.unsure_text()
        return reply

    def _model_answer(self, conversation: str, text: str, history: list[dict], known_phone: str | None) -> AgentReply:
        reply = self._model_text(conversation, text, history)
        if "confirm that for you" in reply.lower():
            lead = self._new(conversation, "general", {"question": text})
            return self._ask_contact(lead, prefix=reply)
        return AgentReply(reply)
