"""WhatsApp Cloud API: signature check, webhook parsing, and sending replies."""

import hashlib
import hmac
import logging
from dataclasses import dataclass

import httpx

from app.config import GRAPH_API_BASE

log = logging.getLogger(__name__)


def verify_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    """Check Meta's X-Hub-Signature-256 header ("sha256=<hex hmac of raw body>")."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


@dataclass
class IncomingMessage:
    id: str
    sender: str  # customer's phone number (wa_id)
    type: str  # "text", "interactive" (a button/list tap), "image", "audio", ...
    text: str | None = None  # for a tap: the title the customer saw
    reply_id: str | None = None  # for a tap: the id we gave that button/row


def parse_messages(payload: dict, phone_number_id: str | None = None) -> list[IncomingMessage]:
    """Customer messages from a webhook payload. Statuses and our own echoes are skipped."""
    found: list[IncomingMessage] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            if change.get("field") != "messages":  # e.g. smb_message_echoes
                continue
            value = change.get("value", {})
            metadata = value.get("metadata", {})
            if phone_number_id and metadata.get("phone_number_id") not in (None, phone_number_id):
                continue  # meant for a different number on the same app
            our_number = metadata.get("display_phone_number")
            for msg in value.get("messages", []):  # "statuses" are ignored entirely
                if not msg.get("id") or not msg.get("from"):
                    continue
                if our_number and msg["from"] == our_number:
                    continue  # our own echo
                text = msg.get("text", {}).get("body") if msg.get("type") == "text" else None
                reply_id = None
                if msg.get("type") == "interactive":
                    inter = msg.get("interactive", {})
                    reply = inter.get(inter.get("type", ""), {})  # button_reply / list_reply
                    text, reply_id = reply.get("title"), reply.get("id")
                found.append(IncomingMessage(msg["id"], msg["from"], msg.get("type", "unknown"), text, reply_id))
    return found


class WhatsAppClient:
    def __init__(self, token: str, phone_number_id: str, transport: httpx.AsyncBaseTransport | None = None):
        self.url = f"{GRAPH_API_BASE}/{phone_number_id}/messages"
        self.http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"}, timeout=15.0, transport=transport
        )

    async def _post(self, payload: dict) -> bool:
        try:
            r = await self.http.post(self.url, json=payload)
        except httpx.HTTPError as e:
            log.error("WhatsApp request failed: %s", e)
            return False
        if r.status_code >= 400:
            log.error("WhatsApp API %s: %s", r.status_code, r.text[:300])
            return False
        return True

    async def send_text(self, to: str, body: str) -> bool:
        return await self._post({
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": body},
        })

    async def send_buttons(self, to: str, body: str, buttons: list[tuple[str, str]], footer: str | None = None) -> bool:
        """Up to 3 tap buttons under a message. buttons: (id, title); titles max 20 chars."""
        if len(body) > 1024:  # WhatsApp's limit for an interactive body: send the text, then the buttons
            if not await self.send_text(to, body):
                return False
            body = "👇"
        interactive = {
            "type": "button",
            "body": {"text": body},
            "action": {"buttons": [{"type": "reply", "reply": {"id": i, "title": t[:20]}} for i, t in buttons[:3]]},
        }
        if footer:
            interactive["footer"] = {"text": footer[:60]}
        return await self._post({"messaging_product": "whatsapp", "recipient_type": "individual", "to": to,
                                 "type": "interactive", "interactive": interactive})

    async def send_list(self, to: str, body: str, button: str, rows: list[tuple[str, str, str]],
                        footer: str | None = None, section: str = "Options") -> bool:
        """A menu that opens from one button. rows: (id, title max 24, description max 72); up to 10."""
        interactive = {
            "type": "list",
            "body": {"text": body[:1024]},
            "action": {"button": button[:20], "sections": [{
                "title": section[:24],
                "rows": [{"id": i, "title": t[:24], "description": d[:72]} for i, t, d in rows[:10]],
            }]},
        }
        if footer:
            interactive["footer"] = {"text": footer[:60]}
        return await self._post({"messaging_product": "whatsapp", "recipient_type": "individual", "to": to,
                                 "type": "interactive", "interactive": interactive})

    async def mark_read(self, message_id: str) -> bool:
        return await self._post({"messaging_product": "whatsapp", "status": "read", "message_id": message_id})

    async def aclose(self) -> None:
        await self.http.aclose()
