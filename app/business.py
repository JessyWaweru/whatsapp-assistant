"""Business data: loaded from a YAML file so each client is just a different file."""

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

DEFAULT_FALLBACK = "Thanks for your message! Let me check with the team and get back to you shortly."
DEFAULT_NON_TEXT = "Thanks! I can only read text for now. Please type your question."
DEFAULT_HANDOFF = ("Sure! I've passed this to the team, and a person will message you shortly. "
                   "Meanwhile you can keep chatting with me about products and orders.")
UNKNOWN = "Not provided (say: let me check with the team)"


class Product(BaseModel):
    name: str
    price_kes: float
    price_text: str | None = None  # shown instead of price_kes when a price isn't one number ("KES 30,000 setup + ...")
    size: str | None = None
    benefits: str = ""
    how_to_use: str = ""
    in_stock: bool = True
    keywords: list[str] = Field(default_factory=list)
    placeholder: bool = False

    @property
    def sku(self) -> str:
        """Stable id for order lines (the YAML has no SKUs, so it's the slugged name)."""
        return re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-")

    def search_text(self) -> str:
        return " ".join([self.name, self.benefits, self.how_to_use, *self.keywords])

    def as_fact(self, benefits_label: str = "Traditionally used for", show_stock: bool = True) -> str:
        stock = ("in stock" if self.in_stock else "OUT OF STOCK") if show_stock else "available"
        size = f", size {self.size}" if self.size else ""
        price = self.price_text or f"KES {self.price_kes:,.0f}"
        return (
            f"- {self.name}: {price}{size}, {stock}.\n"
            f"  {benefits_label}: {self.benefits or UNKNOWN}\n"
            f"  How to use: {self.how_to_use or UNKNOWN}"
        )


class DeliveryOption(BaseModel):
    name: str
    price_kes: float
    price_is_from: bool = False
    notes: str | None = None
    needs_location: bool = False  # rider: fee comes from the customer's pin (see RiderFees)

    def as_fact(self) -> str:
        price = f"from KES {self.price_kes:,.0f}" if self.price_is_from else f"KES {self.price_kes:,.0f}"
        notes = f" ({self.notes})" if self.notes else ""
        return f"- {self.name}: {price}{notes}"


class LatLng(BaseModel):
    lat: float
    lng: float


class FeeBand(BaseModel):
    up_to_km: float
    price_kes: int


class RiderFees(BaseModel):
    """Distance-based rider fee: estimated road km from the pick-up point -> price."""
    road_factor: float = 1.3  # straight-line km x this ~ road km
    bands: list[FeeBand]

    def fee_for(self, origin: LatLng, lat: float, lng: float) -> tuple[float, int | None]:
        from app.geo import fee_for, straight_km
        road = straight_km(origin.lat, origin.lng, lat, lng) * self.road_factor
        return road, fee_for(road, [(b.up_to_km, b.price_kes) for b in self.bands])


class FixedMessages(BaseModel):
    """English by default; optional *_sw versions are used for customers writing Swahili/Sheng."""
    fallback: str = DEFAULT_FALLBACK
    non_text: str = DEFAULT_NON_TEXT
    handoff: str = DEFAULT_HANDOFF
    fallback_sw: str | None = None
    non_text_sw: str | None = None
    handoff_sw: str | None = None

    def get(self, name: str, lang: str | None = "en") -> str:
        if lang == "sw" and getattr(self, f"{name}_sw", None):
            return getattr(self, f"{name}_sw")
        return getattr(self, name)


class Business(BaseModel):
    name: str
    description: str = ""
    website: str | None = None
    location: str | None = None
    pickup_point: str | None = None
    timezone: str = "Africa/Nairobi"
    hours: str | None = None
    handoff_phone: str | None = None
    benefits_label: str = "Traditionally used for"  # product facts label; e.g. "What it is" for services
    show_stock: bool = True  # false for services, so the assistant never says "in stock"
    brand_color: str | None = None  # hex like "#1f7a4d", used on order cards and receipt pages
    pickup_location: LatLng | None = None  # where riders start from; needed for distance-based fees
    rider_fees: RiderFees | None = None
    delivery: list[DeliveryOption] = Field(default_factory=list)
    payment_methods: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)  # other confirmed facts / FAQ answers, one per line
    messages: FixedMessages = Field(default_factory=FixedMessages)
    products: list[Product] = Field(default_factory=list)

    @property
    def real_products(self) -> list[Product]:
        """Products the assistant may talk about (placeholders are hidden)."""
        return [p for p in self.products if not p.placeholder]

    def facts_text(self) -> str:
        """Shop-level facts for the system prompt (products are added separately)."""
        lines = [
            f"Shop name: {self.name}",
            f"About: {self.description or UNKNOWN}",
            f"Website: {self.website or UNKNOWN}",
            f"Location: {self.location or UNKNOWN}",
            f"Exact pick-up point: {self.pickup_point or UNKNOWN}",
            f"Opening hours: {self.hours or UNKNOWN}",
            f"Phone to talk to a person: {self.handoff_phone or UNKNOWN}",
            "Delivery options:",
            *([d.as_fact() for d in self.delivery] or [f"- {UNKNOWN}"]),
            *self._rider_fee_facts(),
            "Payment methods:",
            *([f"- {m}" for m in self.payment_methods] or [f"- {UNKNOWN}"]),
            *(["Other facts:", *[f"- {n}" for n in self.notes]] if self.notes else []),
        ]
        if not self.real_products:
            lines.append(
                "Product list: NOT AVAILABLE YET. Do not name, describe or price any product; "
                "say you will check with the team."
            )
        return "\n".join(lines)


    def _rider_fee_facts(self) -> list[str]:
        if not self.rider_fees:
            return []
        bands, low = [], 0.0
        for b in sorted(self.rider_fees.bands, key=lambda b: b.up_to_km):
            bands.append(f"{low:g}-{b.up_to_km:g} km: KES {b.price_kes}")
            low = b.up_to_km
        return [f"- Rider fee by road distance from the pick-up point: {', '.join(bands)}. "
                f"Beyond {low:g} km there is no rider delivery. The exact fee is worked out when the "
                "customer shares their location pin while ordering."]

    def product_named(self, name: str) -> Product | None:
        """Exact (case-insensitive) catalogue lookup. Prices always come from here."""
        wanted = name.strip().lower()
        return next((p for p in self.real_products if p.name.lower() == wanted), None)


def load_business(path: str | Path) -> Business:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return Business.model_validate(data)
