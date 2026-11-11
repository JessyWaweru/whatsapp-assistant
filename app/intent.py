"""Order-intent extraction. The model only says WHAT the customer wants and HOW MANY.

It never sees or returns prices: server code looks every product up in the catalogue and
computes the total (see app/flow.py).
"""

import json
import logging
from dataclasses import dataclass, field
from typing import Protocol

import anthropic

from app.business import Business
from app.llm import AnthropicResponder

log = logging.getLogger(__name__)

INTENTS = ("order", "question", "human", "complaint", "other")


@dataclass
class OrderLine:
    product: str
    quantity: int


@dataclass
class Intent:
    intent: str = "question"
    items: list[OrderLine] = field(default_factory=list)
    language: str | None = None  # "en" or "sw" (Swahili/Sheng); None if unknown


class IntentExtractor(Protocol):
    def extract(self, text: str, history: list[dict]) -> Intent: ...


EXTRACT_PROMPT = """You read WhatsApp messages sent to {shop_name}, a shop in Kenya. Customers write English, Swahili or Sheng.
Classify the customer's LATEST message:
- "order": they want to buy / order / get something now ("nataka 2 moringa", "I'll take the lavender", "niletee hiyo").
- "human": they ask for a person, agent, human or "mtu".
- "complaint": a complaint, a refund, a wrong or damaged item, or a payment problem.
- "question": a question about products, prices, delivery, etc. (asking a price is NOT an order).
- "other": greetings, thanks, anything else.
For "order", list each product they want, using the EXACT name from the catalogue, and the quantity
(default 1 if they don't say; "mbili" = 2, "tatu" = 3). Earlier messages show what "hiyo"/"that one" means.
If they want to order but name nothing from the catalogue, return "order" with no items.
language: "sw" if the latest message is in Swahili or Sheng (even mixed with English), otherwise "en".

CATALOGUE:
{names}"""


def _schema(names: list[str]) -> dict:
    product = {"type": "string", "enum": names} if names else {"type": "string"}
    return {
        "type": "object",
        "properties": {
            "intent": {"type": "string", "enum": list(INTENTS)},
            "language": {"type": "string", "enum": ["en", "sw"]},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"product": product, "quantity": {"type": "integer"}},
                    "required": ["product", "quantity"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["intent", "items", "language"],
        "additionalProperties": False,
    }


def parse_intent(raw: dict) -> Intent:
    """Defensive parse: anything odd becomes a plain question (the safe default)."""
    intent = raw.get("intent") if raw.get("intent") in INTENTS else "question"
    items = []
    for it in raw.get("items") or []:
        try:
            items.append(OrderLine(str(it["product"]), int(it["quantity"])))
        except (KeyError, TypeError, ValueError):
            continue
    language = raw.get("language") if raw.get("language") in ("en", "sw") else None
    return Intent(intent, items, language)


class AnthropicIntentExtractor:
    """Structured output (JSON schema) on the same Anthropic client as the replies."""

    def __init__(self, responder: AnthropicResponder, business: Business):
        self.client = responder.client
        self.model = responder.model
        names = [p.name for p in business.real_products]
        self.system = EXTRACT_PROMPT.format(shop_name=business.name, names="\n".join(f"- {n}" for n in names))
        self.schema = _schema(names)

    def extract(self, text: str, history: list[dict]) -> Intent:
        context = "\n".join(f"{m['role']}: {m['content']}" for m in history[-6:])
        prompt = f"EARLIER MESSAGES:\n{context or '(none)'}\n\nLATEST CUSTOMER MESSAGE:\n{text}"
        try:
            response = self.client.messages.create(
                model=self.model,
                max_tokens=1024,
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": self.schema}},
                system=self.system,
                messages=[{"role": "user", "content": prompt}],
            )
            if response.stop_reason in ("refusal", "max_tokens"):
                return Intent()
            raw = "".join(b.text for b in response.content if b.type == "text")
            return parse_intent(json.loads(raw))
        except (anthropic.APIError, ValueError) as e:
            log.warning("intent extraction failed: %s", e)
            return Intent()
