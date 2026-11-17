"""The answer pipeline shared by the WhatsApp webhook, the website chat and the CLI chat."""

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.business import Business
from app.config import TIMEZONE
from app.llm import LLMError, Responder
from app.retrieval import ProductRetriever
from app.texts import guess_language
from app.store import Store

log = logging.getLogger(__name__)

NO_PRODUCTS = "(No product matched this message. Do not mention any product.)"


def limit_words(text: str, max_words: int) -> str:
    """Safety net: cut a too-long reply back to whole sentences within max_words."""
    words = text.split()
    if len(words) <= max_words:
        return text
    clipped = " ".join(words[:max_words])
    sentence_ends = [m.end() for m in re.finditer(r"[.!?](\s|$)", clipped)]
    if sentence_ends:
        return clipped[: sentence_ends[-1]].strip()
    return clipped.rstrip(",;:") + "…"


# Channel-specific lines of prompts/system.md. The WhatsApp ones are the original wording, unchanged.
CHANNELS = {
    "whatsapp": {
        "channel_role": "WhatsApp assistant",
        "channel_where": "on WhatsApp",
        "ordering": (
            'Customers can order and pay with M-Pesa right here in this chat: they just say what they want and how '
            'many (e.g. "I want 2 Moringa Vitality Powder"), and the order steps start automatically. You never write '
            "order totals, confirm orders or payments, or ask for M-Pesa numbers yourself; that is handled separately. "
            "The website checkout also works."
        ),
    },
    "web": {
        "channel_role": "website chat assistant",
        "channel_where": "in the chat window on the shop's website",
        "ordering": (
            "Customers can start an order right here in this chat: they just say what they want and how many, and an "
            "order summary is made automatically. You never write order totals, confirm orders or payments, or ask "
            "for M-Pesa numbers yourself; that is handled separately."
        ),
    },
}

UNSURE_PHRASES = ("check with the team", "nicheki na team", "nichek na team", "cheki na team")


@dataclass
class Reply:
    text: str
    unsure: bool  # the assistant couldn't answer from the facts (or the model failed): a human should take over


class Assistant:
    def __init__(
        self,
        business: Business,
        retriever: ProductRetriever,
        store: Store,
        llm: Responder,
        prompt_template: str,
        top_k: int = 5,
        history_limit: int = 10,
        max_words: int = 80,
    ):
        self.business = business
        self.retriever = retriever
        self.store = store
        self.llm = llm
        self.prompt_template = prompt_template
        self.top_k = top_k
        self.history_limit = history_limit
        self.max_words = max_words

    @classmethod
    def from_files(cls, business: Business, retriever, store, llm, prompt_file: str | Path, **kw):
        return cls(business, retriever, store, llm, Path(prompt_file).read_text(encoding="utf-8"), **kw)

    def products_for(self, user_text: str, history: list[dict]) -> list:
        """Best matches for this message, plus products already named in recent replies,
        so follow-ups like "bei ya hiyo?" still have the facts."""
        products = self.retriever.search(user_text, k=self.top_k)
        recent_replies = " ".join(m["content"].lower() for m in history[-6:] if m["role"] == "assistant")
        for p in self.business.real_products:
            if p not in products and p.name.lower() in recent_replies:
                products.append(p)
        return products

    def build_system_prompt(self, user_text: str, history: list[dict] | None = None,
                            channel: str = "whatsapp") -> str:
        products = self.products_for(user_text, history or [])
        return self.prompt_template.format(
            **CHANNELS[channel],
            shop_name=self.business.name,
            now=datetime.now(TIMEZONE).strftime("%A %d %B %Y, %H:%M"),
            shop_facts=self.business.facts_text(),
            products="\n".join(p.as_fact(self.business.benefits_label, self.business.show_stock) for p in products) or NO_PRODUCTS,
        )

    def _history(self, phone: str) -> list[dict]:
        rows = self.store.recent_messages(phone, limit=self.history_limit)
        messages = [{"role": r.role, "content": r.content} for r in rows]
        while messages and messages[0]["role"] != "user":  # API needs a user turn first
            messages.pop(0)
        return messages

    def reply(self, phone: str, text: str) -> str:
        return self.answer(phone, text).text

    def answer(self, phone: str, text: str, save_question: bool = True, save_answer: bool = True,
               channel: str = "whatsapp") -> Reply:
        """Like reply(), but also says whether the assistant was unsure (used for human handoff).
        The WhatsApp flow and the web chat save messages themselves, so they turn the saving off.
        `phone` is the conversation key: a phone number, or "web:<shop>:<session>" for the website."""
        text = text.strip()
        if save_question:
            self.store.add_message(phone, "user", text)
        messages = self._history(phone)
        try:
            answer = self.llm.generate(self.build_system_prompt(text, messages, channel), messages)
            answer = limit_words(answer, self.max_words)
            unsure = any(p in answer.lower() for p in UNSURE_PHRASES)
        except LLMError as e:
            log.warning("LLM failed for %s: %s", phone, e)
            answer, unsure = self.business.messages.get("fallback", guess_language(text)), True
        if save_answer:
            self.store.add_message(phone, "assistant", answer)
        return Reply(answer, unsure)
