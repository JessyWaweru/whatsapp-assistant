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
    location: dict | None = None  # for a shared pin: {"lat", "lng", "place"}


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
                location = None
                if msg.get("type") == "location":
                    loc = msg.get("location", {})
                    place = ", ".join(p for p in (loc.get("name"), loc.get("address")) if p) or None
                    location = {"lat": loc.get("latitude"), "lng": loc.get("longitude"), "place": place}
                found.append(IncomingMessage(msg["id"], msg["from"], msg.get("type", "unknown"), text, reply_id,
                                             location))
    return found


class WhatsAppClient:
    def __init__(self, token: str, phone_number_id: str, transport: httpx.AsyncBaseTransport | None = None):
        self.url = f"{GRAPH_API_BASE}/{phone_number_id}/messages"
        self.media_url = f"{GRAPH_API_BASE}/{phone_number_id}/media"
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

    async def upload_media(self, data: bytes, mime: str = "image/png", filename: str = "card.png") -> str | None:
        """Upload a file to WhatsApp; returns its media id (usable in messages for 30 days)."""
        try:
            r = await self.http.post(self.media_url, data={"messaging_product": "whatsapp", "type": mime},
                                     files={"file": (filename, data, mime)})
        except httpx.HTTPError as e:
            log.error("WhatsApp media upload failed: %s", e)
            return None
        if r.status_code >= 400:
            log.error("WhatsApp media upload %s: %s", r.status_code, r.text[:300])
            return None
        return r.json().get("id")

    async def send_location_request(self, to: str, body: str) -> bool:
        """A message with a 'Send location' button; the customer's pin comes back as a location message."""
        return await self._post({"messaging_product": "whatsapp", "recipient_type": "individual", "to": to,
                                 "type": "interactive", "interactive": {
                                     "type": "location_request_message", "body": {"text": body[:1024]},
                                     "action": {"name": "send_location"}}})

    async def send_document(self, to: str, media_id: str, filename: str, caption: str | None = None) -> bool:
        document = {"id": media_id, "filename": filename}
        if caption:
            document["caption"] = caption[:1024]
        return await self._post({"messaging_product": "whatsapp", "recipient_type": "individual", "to": to,
                                 "type": "document", "document": document})

    async def send_image(self, to: str, media_id: str, caption: str | None = None) -> bool:
        image = {"id": media_id}
        if caption:
            image["caption"] = caption[:1024]
        return await self._post({"messaging_product": "whatsapp", "recipient_type": "individual", "to": to,
                                 "type": "image", "image": image})

    async def send_link_button(self, to: str, body: str, label: str, url: str,
                               header_image_id: str | None = None, footer: str | None = None) -> bool:
        """One button that opens a web page (WhatsApp 'cta_url'), optionally under an image."""
        interactive = {
            "type": "cta_url",
            "body": {"text": body[:1024]},
            "action": {"name": "cta_url", "parameters": {"display_text": label[:20], "url": url}},
        }
        if header_image_id:
            interactive["header"] = {"type": "image", "image": {"id": header_image_id}}
        if footer:
            interactive["footer"] = {"text": footer[:60]}
        return await self._post({"messaging_product": "whatsapp", "recipient_type": "individual", "to": to,
                                 "type": "interactive", "interactive": interactive})

    async def send_buttons(self, to: str, body: str, buttons: list[tuple[str, str]], footer: str | None = None,
                           header_image_id: str | None = None) -> bool:
        """Up to 3 tap buttons under a message, optionally with an image on top. Titles max 20 chars."""
        if len(body) > 1024:  # WhatsApp's limit for an interactive body: send the text, then the buttons
            if not await self.send_text(to, body):
                return False
            body = "👇"
        interactive = {
            "type": "button",
            "body": {"text": body},
            "action": {"buttons": [{"type": "reply", "reply": {"id": i, "title": t[:20]}} for i, t in buttons[:3]]},
        }
        if header_image_id:
            interactive["header"] = {"type": "image", "image": {"id": header_image_id}}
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
