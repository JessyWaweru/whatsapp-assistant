"""The channel-agnostic core: what a customer's message is asking for, and the checked order lines.

Used by both the WhatsApp flow (app/flow.py) and the website chat (app/web.py), so the two channels
decide handoffs and orders the same way. Answers to questions come from Assistant.answer (app/assistant.py).
Prices always come from the catalogue: the model only says which products and how many.
"""

import re
from dataclasses import dataclass, field

from app.business import Business
from app.intent import IntentExtractor, OrderLine
from app.texts import t

HUMAN_WORDS = {"agent", "human", "mtu"}
COMPLAINT_WORDS = {"refund", "refunds", "complaint", "complain", "complaining", "malalamiko", "nirudishie", "rudisha"}

ASKED_PERSON = "Customer asked for a person"
COMPLAINT = "Complaint or refund mentioned"
UNSURE = "Assistant couldn't answer from the shop facts"


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


@dataclass
class OrderCheck:
    """Order lines checked against the catalogue. `error` is the full message to send instead, if any."""
    lines: list[tuple[str, str, int, int]] = field(default_factory=list)  # (sku, name, unit price KES, qty)
    error: str | None = None
    unclear: bool = False  # wants to buy but named nothing from the catalogue ("I want an assistant for my biz")


@dataclass
class Decision:
    kind: str  # "handoff", "order" or "answer"
    reason: str = ""  # why, for handoffs
    order: OrderCheck | None = None
    language: str | None = None  # "sw" if the model heard Swahili/Sheng the word list missed


def check_items(items: list[OrderLine], business: Business, max_qty: int, lang: str) -> OrderCheck:
    """Look each wanted product up in the catalogue, merge repeats and enforce the quantity cap."""
    merged: dict[str, list] = {}
    problems = []
    for line in items:
        product = business.product_named(line.product)
        if product is None:
            problems.append(t("not_found", lang, name=line.product))
        elif not product.in_stock:
            problems.append(t("out_of_stock", lang, name=product.name))
        elif not 1 <= line.quantity <= max_qty:
            problems.append(t("qty", lang, name=product.name, max=max_qty))
        else:
            entry = merged.setdefault(product.sku, [product.sku, product.name, int(round(product.price_kes)), 0])
            entry[3] += line.quantity
    if problems or not merged:
        return OrderCheck(error="\n".join([*problems, t("ask_product", lang)]), unclear=not merged and not problems)
    too_many = [e for e in merged.values() if e[3] > max_qty]
    if too_many:
        return OrderCheck(error=t("qty", lang, name=too_many[0][1], max=max_qty))
    return OrderCheck(lines=[tuple(e) for e in merged.values()])


def decide(text: str, history: list[dict], extractor: IntentExtractor, business: Business,
           max_qty: int, lang: str) -> Decision:
    """Route one customer message: hand off to a person, start an order, or answer it.
    Blocking (may call the model), so async callers run it in a thread."""
    w = set(words(text))
    if HUMAN_WORDS & w:
        return Decision("handoff", ASKED_PERSON)
    if COMPLAINT_WORDS & w:
        return Decision("handoff", COMPLAINT)
    intent = extractor.extract(text, history)
    language = "sw" if intent.language == "sw" else None
    if intent.intent == "human":
        return Decision("handoff", ASKED_PERSON, language=language)
    if intent.intent == "complaint":
        return Decision("handoff", COMPLAINT, language=language)
    if intent.intent == "order":
        check = check_items(intent.items, business, max_qty, language or lang)
        return Decision("order", order=check, language=language)
    return Decision("answer", language=language)
