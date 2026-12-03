"""Shops for the website chat widget and demo pages: one YAML file per shop in SHOPS_DIR.

The file name is the shop id (data/shops/demo/goherbal.yaml -> "goherbal"). A shop file is a normal
business YAML (see data/goherbal.yaml) plus a few web fields. `extends:` reuses another business file
and overrides only the keys given, so a demo copy never duplicates the catalogue:

    extends: ../../goherbal.yaml        # path relative to this file (optional)
    demo: true                          # demo page at /demo/<id>; orders never take payment
    web: true                           # false = the website chat is off for this shop (404)
    whatsapp_number: "+254 7XX XXX XXX" # handoff / "Continue on WhatsApp" target; defaults to handoff_phone
    domains: [https://shop.example]     # the shop's own site, allowed by CORS (live shops only)
    suggested_questions: [...]          # optional: the demo page's 3 buttons (default: from the catalogue)
    greeting: "..."                     # optional: the widget's first message (default: products/prices/delivery)
    assistant_label: shop assistant     # optional: demo page heading, e.g. "insurance assistant"
    demo_intro: "..."                   # optional: demo page paragraph under the heading
    demo_note: "..."                    # optional: the widget's demo notice (default: chats aren't saved)
    logo: /static/<folder>/<file>.png   # optional: logo in the chat header and on the demo page (white background)
    logo_alt: "..."                     # alt text for the logo (default: the shop name)
    tagline: "..."                      # optional: small line under the logo
    accent_color: "#rrggbb"             # optional: second brand colour (tagline, header rule)
    insurance: {...}                    # optional: an insurance agent with lead capture instead of orders
                                        # (see app/insurance.py and data/shops/demo/elizabeth-insurance.yaml)
"""

import logging
import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from app.assistant import Assistant
from app.business import Business
from app.insurance import STATIC_PATH, InsuranceAgent, InsuranceConfig, LeadBook
from app.intent import AnthropicIntentExtractor, IntentExtractor
from app.llm import Responder
from app.retrieval import BM25Retriever
from app.store import Store

log = logging.getLogger(__name__)

SHOP_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,39}")
DEFAULT_COLOR = "#1f7a4d"  # same green as the order cards


class WebSettings(BaseModel):
    demo: bool = False
    web: bool = True
    whatsapp_number: str | None = None
    domains: list[str] = Field(default_factory=list)
    suggested_questions: list[str] = Field(default_factory=list)
    greeting: str | None = None
    assistant_label: str = "shop assistant"
    demo_intro: str | None = None
    demo_note: str | None = None
    logo: str | None = Field(default=None, pattern=rf"^{STATIC_PATH}$")
    logo_alt: str | None = None
    tagline: str | None = Field(default=None, max_length=80)
    accent_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    insurance: InsuranceConfig | None = None


@dataclass
class Shop:
    id: str
    business: Business
    web_settings: WebSettings
    assistant: Assistant
    extractor: IntentExtractor
    agent: InsuranceAgent | None = None  # insurance shops: lead capture instead of orders

    @property
    def demo(self) -> bool:
        return self.web_settings.demo

    @property
    def color(self) -> str:
        c = self.business.brand_color or ""
        return c if re.fullmatch(r"#[0-9a-fA-F]{6}", c) else DEFAULT_COLOR

    @property
    def whatsapp_digits(self) -> str:
        return re.sub(r"\D", "", self.web_settings.whatsapp_number or self.business.handoff_phone or "")

    @property
    def domains(self) -> list[str]:
        return [d.strip().rstrip("/") for d in self.web_settings.domains if d.strip()]

    def suggestions(self) -> list[str]:
        """Three demo-page questions, from the shop file or else from the first in-stock products."""
        if self.web_settings.suggested_questions:
            return self.web_settings.suggested_questions[:3]
        products = [p for p in self.business.real_products if p.in_stock]
        templates = ["What is {} good for?", "How much is {}?", "How do I use {}?"]
        questions = [tpl.format(p.name) for tpl, p in zip(templates, products)]
        if len(questions) < 3 and self.business.delivery:
            questions.append("How does delivery work?")
        return questions[:3]


def read_shop_yaml(path: Path, _depth: int = 0) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    base = data.pop("extends", None)
    if base:
        if _depth > 3:
            raise ValueError(f"{path}: too many nested 'extends'")
        merged = read_shop_yaml((path.parent / base).resolve(), _depth + 1)
        merged.update(data)
        return merged
    return data


INSURANCE_PROMPT = Path(__file__).resolve().parent.parent / "prompts" / "insurance.md"


def load_shops(shops_dir: str, demo_mode: bool, store: Store, llm: Responder, prompt_file: str,
               top_k: int = 5, history_limit: int = 10, max_words: int = 80) -> dict[str, Shop]:
    """Every *.yaml in shops_dir. A bad file is logged and skipped so one typo can't take the others down."""
    shops: dict[str, Shop] = {}
    if not shops_dir:
        return shops
    folder = Path(shops_dir)
    if not folder.is_dir():
        log.error("SHOPS_DIR %s is not a folder; no website chat shops loaded", shops_dir)
        return shops
    prompt = Path(prompt_file).read_text(encoding="utf-8")
    for path in sorted(folder.glob("*.yaml")):
        shop_id = path.stem
        if not SHOP_ID.fullmatch(shop_id):
            log.error("skipping %s: shop ids are 2-40 lowercase letters, digits or dashes", path)
            continue
        try:
            data = read_shop_yaml(path)
            business = Business.model_validate(data)
            web = WebSettings.model_validate(data)
        except Exception as e:  # noqa: BLE001 - report and keep loading the rest
            log.error("skipping shop file %s: %s", path, e)
            continue
        if web.demo and not demo_mode:
            log.error("skipping %s: demo shops only load when DEMO_MODE is on", path)
            continue
        assistant = Assistant(business, BM25Retriever(business.real_products), store, llm, prompt,
                              top_k=top_k, history_limit=history_limit, max_words=max_words)
        agent = None
        if web.insurance:
            agent = InsuranceAgent(shop_id, business.name, web.insurance, LeadBook(store.engine), llm,
                                   INSURANCE_PROMPT.read_text(encoding="utf-8"), demo=web.demo, max_words=max_words)
        shops[shop_id] = Shop(shop_id, business, web, assistant, AnthropicIntentExtractor(llm, business), agent)
        log.info("shop %s loaded (%s, %s)", shop_id, business.name,
                 "web off" if not web.web else ("demo" if web.demo else "live"))
    return shops
