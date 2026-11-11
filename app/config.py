"""Settings, read from environment variables and the .env file."""

from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

TIMEZONE = ZoneInfo("Africa/Nairobi")
GRAPH_API_BASE = "https://graph.facebook.com/v21.0"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # WhatsApp Cloud API (Meta). Empty is fine for the local CLI chat.
    whatsapp_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_verify_token: str = ""
    whatsapp_app_secret: str = ""

    # Anthropic
    anthropic_api_key: str = ""
    llm_model: str = "claude-haiku-5-5"

    # Which business this deployment answers for.
    business_file: str = "data/goherbal.yaml"
    system_prompt_file: str = "prompts/system.md"

    # Conversation memory
    database_url: str = "sqlite:///assistant.db"
    history_limit: int = 10

    # Retrieval and reply shape
    top_k_products: int = 5
    max_reply_words: int = 80

    # Day 2: orders, M-Pesa via Paystack (TEST keys only), human handoff
    paystack_secret_key: str = ""  # JBN Media sk_test_... key; never log or print it
    paystack_base_url: str = "https://api.paystack.co"
    customer_email_domain: str = "customers.jbnmedia.org"  # Paystack needs an email; we derive one from the phone
    owner_whatsapp: str = ""  # gets paid-order and handoff alerts, e.g. 2547XXXXXXXX
    admin_token: str = ""  # protects POST /admin/resume/{phone}
    payment_verify_after_minutes: float = 3.0  # no webhook by then -> ask Paystack directly
    payment_sweep_seconds: float = 30.0  # how often to look for such payments (0 = off)
    max_qty_per_item: int = 20  # safety cap so a typo can't create a huge M-Pesa charge

    # Public address of this server, for the "View order" receipt link. Render sets
    # RENDER_EXTERNAL_URL itself; PUBLIC_BASE_URL overrides it (e.g. a tunnel URL).
    public_base_url: str = ""
    render_external_url: str = ""
    order_cards: bool = True  # receipt card pictures on order messages

    @property
    def base_url(self) -> str:
        return (self.public_base_url or self.render_external_url).rstrip("/")

    @field_validator(
        "whatsapp_token", "whatsapp_phone_number_id", "whatsapp_verify_token",
        "whatsapp_app_secret", "anthropic_api_key", "paystack_secret_key", "admin_token",
        "owner_whatsapp", mode="before",
    )
    @classmethod
    def _clean_secret(cls, v):
        """Forgive copy-paste slips in dashboards: spaces, newlines, quotes, a 'Bearer ' prefix."""
        if not isinstance(v, str):
            return v
        v = v.strip().strip("'\"").strip()
        return v[7:].strip() if v.lower().startswith("bearer ") else v


@lru_cache
def get_settings() -> Settings:
    return Settings()
