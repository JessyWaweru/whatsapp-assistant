"""The language model call. Kept behind a tiny interface so tests and other providers can swap in."""

import logging
from typing import Protocol

import anthropic
import httpx2

log = logging.getLogger(__name__)


class LLMError(Exception):
    """The model could not produce a usable reply."""


class Responder(Protocol):
    def generate(self, system: str, messages: list[dict]) -> str: ...


class AnthropicResponder:
    def __init__(self, api_key: str, model: str, http_client: httpx2.Client | None = None):
        self.model = model
        self.client = anthropic.Anthropic(
            api_key=api_key or None, http_client=http_client, timeout=30.0, max_retries=2
        )

    def generate(self, system: str, messages: list[dict]) -> str:
        try:
            response = self.client.messages.create(
                model=self.model,
                max_tokens=2048,  # room for thinking; the visible reply is kept short by the prompt
                output_config={"effort": "low"},
                system=system,
                messages=messages,
            )
        except anthropic.RateLimitError as e:
            raise LLMError("rate limited") from e
        except anthropic.APIStatusError as e:
            raise LLMError(f"API error {e.status_code}") from e
        except anthropic.APIConnectionError as e:
            raise LLMError("could not reach the API") from e

        if response.stop_reason == "refusal":
            raise LLMError("model declined")
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        if not text:
            raise LLMError(f"empty reply (stop_reason={response.stop_reason})")
        return text
