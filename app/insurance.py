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


class InsuranceConfig(BaseModel):
    agent_name: str
    covers: list[str]
    insurers: list[str]
    motor: MotorRates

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
    if _has(text, "travel", "trip", "abroad", "holiday", "schengen", "visa"):
        return "travel"
    if _has(text, "investment", "investments", "invest", "investing", "savings", "saving", "education policy",
            "retirement", "pension"):
        return "investments"
    if _has(text, "domestic", "household", "contents", "home insurance", "home cover", "house insurance",
            "house cover", "my house", "my home", "building insurance"):
        return "domestic"
    return None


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
    "domestic": [
        ("what", "What would you like to cover: the building, the contents, or both?", "Cover for"),
        ("where", "Where is the home? Town and area is enough.", "Location"),
        ("worth", "Roughly what are the contents (and building, if included) worth?", "Approx. value"),
    ],
}

COVER_LABELS = {
    "motor": "Motor",
    "motor_comprehensive": "Motor comprehensive (private)",
    "motor_third_party": "Motor third party (private)",
    "motor_commercial": "Motor (commercial)",
    "medical": "Medical",
    "travel": "Travel",
    "investments": "Investments",
    "domestic": "Domestic package",
    "claim": "Claim help",
    "policy_check": "Policy question",
    "general": "General enquiry",
}

LEAD_STEPS = ("name", "phone", "best_time")


@dataclass
class AgentReply:
    text: str
    lead_started: bool = False  # this reply hands the enquiry to the agent (now collecting contact details)
    lead: Lead | None = None  # set once a lead is captured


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

    def greeting(self) -> str:
        covers = ", ".join(self.cfg.covers[:-1]) + f" and {self.cfg.covers[-1]}"
        return (f"Hi, welcome to {self.shop_name} 👋 I'm {self.agent}'s assistant. We arrange {covers} cover. "
                "What are you looking for today?")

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
            side = self._side_question(text)
            if side:  # answer it, then repeat the question we're waiting on
                return AgentReply(f"{side}\n\nBack to your enquiry: {self._question(lead, known_phone)}")
            return self._answer_step(lead, text, known_phone)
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

    def _side_question(self, text: str) -> str | None:
        """FAQ answers allowed in the middle of an enquiry."""
        if asks_guarantee(text):
            return f"{self.NO_PROMISE} {self.agent} will go through it with you when she calls."
        if asks_insurers(text):
            return self.insurers_fact()
        if asks_difference(text):
            return self.difference_fact()
        return None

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
            "travel": f"Happy to help with travel cover. {self.agent} will prepare a quote; a few quick questions first.",
            "investments": f"{self.agent} will take you through the investment options. A few quick questions first.",
            "domestic": f"A domestic package covers your home. {self.agent} will prepare a quote; a few quick questions first.",
            "motor_comprehensive": "Sure, let's get you a comprehensive estimate.",
        }[lead.cover]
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
        return self.greeting()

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

    def _answer_step(self, lead: Lead, text: str, known_phone: str | None) -> AgentReply:
        data, step, answer = lead.data, lead.step, text.strip()
        if step == "motor_type":
            w = _words(answer)
            cover = ("motor_comprehensive" if w & {"1", "comprehensive", "comp"} else
                     "motor_third_party" if w & {"2", "third", "3rd", "tp"} else
                     "motor_commercial" if w & {"3", "commercial", *COMMERCIAL} else None)
            if not cover:
                return AgentReply("Sorry, I didn't get that. " + self._question(lead, known_phone))
            lead.cover = cover
            return self._begin(lead, answer, known_phone)
        if step == "value":
            value = parse_amount(answer)
            if not value:
                return AgentReply("Please send the car's current value in KES, e.g. 1,200,000.")
            data["value"] = value
        elif step == "year":
            year = parse_year(answer)
            if not year:
                return AgentReply("Please send the year it was made, e.g. 2016.")
            data["year"] = year
            if _VALUE_CUES.search(answer) and (value := parse_amount(answer)):
                data["value"] = value
        elif step == "name":
            name = re.sub(r"^(my name is|my name's|i am|i'm|im|it's|its|this is|name:?)\s+", "", answer, flags=re.I)
            name = name.strip(" .!,")
            if not 2 <= len(name) <= 60:
                return AgentReply("What's your name? Just your first name is fine.")
            lead.name = name
            lead.step = "phone"
            self.leads.save(lead)
            return AgentReply(f"Thanks, {name.split()[0]}. {self._question(lead, known_phone)}")
        elif step == "phone":
            digits = normalise_mpesa_phone(answer) or (
                known_phone if known_phone and _words(answer) & YES else None)
            if not digits:
                found = re.search(r"\+?\d[\d\s-]{8,14}\d", answer)
                digits = normalise_mpesa_phone(found.group(0)) if found else None
            if not digits:
                return AgentReply("Please send a Kenyan mobile number, e.g. 0712 345 678.")
            lead.phone = pretty_phone(digits)
            lead.step = "best_time"
            self.leads.save(lead)
            return AgentReply(self._question(lead, known_phone))
        elif step == "best_time":
            lead.best_time = answer[:100]
            return self._capture(lead)
        else:
            data[step] = answer[:200]
        lead.details = json.dumps(self._extras(lead.cover, answer, data))
        return self._next(lead, known_phone)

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
            f"- Covers offered: {', '.join(self.cfg.covers)}.",
            f"- Insurers {self.agent} works with: {', '.join(self.cfg.insurers)}.",
            f"- Private car comprehensive: {m.comprehensive_private_min_pct:g}% to {m.comprehensive_private_max_pct:g}% "
            f"of the car's value depending on its value, minimum premium {kes(m.comprehensive_private_minimum_kes)}.",
            f"- Private car third party: {kes(m.third_party_private_kes)}.",
            f"- Commercial vehicle comprehensive: from {kes(m.comprehensive_commercial_minimum_kes)}, depends on tonnage.",
            "- Medical, investments, domestic package and travel: tailor-made, no fixed figures.",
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
        return not re.search(r"\b\d{1,3}(?:,\d{3})+\b", re.sub(r"\b(?:kes|kshs?|sh)\.?\s*\d[\d,]*", "", reply, flags=re.I))

    def _model_answer(self, conversation: str, text: str, history: list[dict], known_phone: str | None) -> AgentReply:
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
            reply = self.unsure_text()
        if not self.figures_ok(reply):
            log.warning("dropped a model reply with an unconfirmed figure for %s", conversation)
            reply = self.unsure_text()
        if "confirm that for you" in reply.lower():
            lead = self._new(conversation, "general", {"question": text})
            return self._ask_contact(lead, prefix=reply)
        return AgentReply(reply)
