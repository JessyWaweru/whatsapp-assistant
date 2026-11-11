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

    @field_validator(
        "whatsapp_token", "whatsapp_phone_number_id", "whatsapp_verify_token",
        "whatsapp_app_secret", "anthropic_api_key", mode="before",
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
