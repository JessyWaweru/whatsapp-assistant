"""The WhatsApp conversation: questions, orders, M-Pesa payment and human handoff.

Order flow (state kept per phone in the DB, so a restart doesn't lose it):
  customer wants to buy -> pick delivery -> summary + "Reply YES to pay with M-Pesa"
  -> which M-Pesa number -> Paystack charge -> paid (webhook, or verify fallback).
CANCEL works at any point. Prices and totals come from the catalogue only; the model just
says which products and how many.
"""

import asyncio
import logging
import re
from collections import defaultdict
from datetime import datetime

from app.assistant import Assistant
from app.cards import CardData, CardLine, hex_to_rgb, render_card, when
from app.geo import valid_coordinates
from app.receipt_pdf import render_receipt_pdf
from app.config import Settings
from app.intent import Intent, IntentExtractor
from app.orders import (
    ASK_PHONE, AWAITING_PAYMENT, BOT, CANCELLED, CHOOSE_DELIVERY, CONFIRM, DRAFT, FAILED, HANDOFF, HUMAN,
    IDLE, OPEN_STATUSES, PAID, PAYMENT, ASK_LANDMARK, ASK_LOCATION, ASK_NAME, Order, OrderBook,
)
from app.paystack import PaystackClient
from app.phone import normalise_mpesa_phone
from app.texts import guess_language, t
from app.whatsapp import WhatsAppClient

log = logging.getLogger(__name__)

HUMAN_WORDS = {"agent", "human", "mtu"}
COMPLAINT_WORDS = {"refund", "refunds", "complaint", "complain", "complaining", "malalamiko", "nirudishie", "rudisha"}
YES_WORDS = {"yes", "y", "yeah", "yep", "ndio", "ndiyo", "sawa", "ok", "okay"}
PAID_WORDS = {"paid", "nimelipa", "nimeshalipa", "nimetuma"}
FAILED_VERIFY = {"failed", "abandoned", "reversed"}


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def kes(n: int) -> str:
    return f"KES {n:,}"


NAME_PREFIX = re.compile(r"^(?:my name is|my names are|i am|i'm|it's|its|naitwa|jina langu ni|majina yangu ni|"
                         r"mimi ni|ni)\s+", re.IGNORECASE)


def clean_name(text: str) -> str | None:
    """A full name (2-5 words of letters, ' - .) or None. "naitwa jane wanjiku" -> "Jane Wanjiku"."""
    name = NAME_PREFIX.sub("", " ".join(text.split())).strip(" .,!")
    parts = name.split()
    if not 2 <= len(parts) <= 5 or len(name) > 60:
        return None
    if not all(re.fullmatch(r"[^\W\d_][\w'.-]*", p) and not any(c.isdigit() for c in p) for p in parts):
        return None
    return name.title() if name.islower() or name.isupper() else name


class Flow:
    def __init__(self, assistant: Assistant, orders: OrderBook, extractor: IntentExtractor,
                 wa: WhatsAppClient, paystack: PaystackClient, settings: Settings):
        self.assistant = assistant
        self.business = assistant.business
        self.store = assistant.store
        self.orders = orders
        self.extractor = extractor
        self.wa = wa
        self.paystack = paystack
        self.settings = settings
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    # ------------------------------------------------------------------ helpers

    async def say(self, phone: str, text: str, buttons: list[tuple[str, str]] | None = None,
                  footer: str | None = None) -> None:
        """Send a message, with tap buttons if given. If WhatsApp refuses the buttons, the
        plain text (plus the typed-reply hint in the footer) goes out instead."""
        self.store.add_message(phone, "assistant", text)
        if buttons:
            if await self.wa.send_buttons(phone, text, buttons, footer=footer):
                return
            text = f"{text}\n\n{footer}" if footer else text
        await self.wa.send_text(phone, text)

    @property
    def owner(self) -> str:
        return re.sub(r"\D", "", self.settings.owner_whatsapp)

    async def alert_owner(self, text: str, resolve_phone: str | None = None) -> None:
        """Message the owner. Handoff alerts get a ✅ Resolved button that closes the case."""
        if not self.owner:
            log.warning("OWNER_WHATSAPP is not set; owner alert not sent")
            return
        if resolve_phone:
            sent = await self.wa.send_buttons(self.owner, text, [(f"resolve:{resolve_phone}", "✅ Resolved")],
                                              footer=f"Or type: resolved {resolve_phone}")
            if sent:
                return
            text = f"{text}\n\nWhen it's sorted, reply: resolved {resolve_phone}"
        await self.wa.send_text(self.owner, text)

    async def _owner_command(self, phone: str, text: str | None, reply_id: str | None) -> bool:
        """The owner closes a handoff case from WhatsApp: the ✅ Resolved button, or typing
        "resolved 2547...". Anything else from the owner's phone is a normal chat (handy for testing)."""
        if not self.owner or phone != self.owner:
            return False
        target = None
        if reply_id and reply_id.startswith("resolve:"):
            target = reply_id.split(":", 1)[1]
        elif text:
            m = re.fullmatch(r"\s*(?:resolved?|resume|done)\s+\+?([\d ]{9,20})\s*", text.lower())
            target = re.sub(r"\D", "", m.group(1)) if m else None
        if not target:
            return False
        was_open = self.resume(target)
        await self.wa.send_text(self.owner, f"✅ Case closed for +{target}." if was_open
                                else f"There was no open case for +{target}.")
        return True

    def order_lines(self, order: Order) -> str:
        """The receipt block, in WhatsApp formatting (*bold*)."""
        lines = [f"🌿 *{i.name}*\n      {i.qty} × {kes(i.unit_price_kes)} = {kes(i.qty * i.unit_price_kes)}"
                 for i in self.orders.items(order.id)]
        if order.delivery_name:
            lines.append(f"🚚 *{order.delivery_name}*\n      {kes(order.delivery_kes)}")
            if order.delivery_km is not None:
                lines.append(f"      📍 {self.place_label(order)}")
            if order.delivery_note:
                lines.append(f"      🏠 {order.delivery_note}")
        lines.append(f"━━━━━━━━━━━━\n💰 *Total: {kes(order.total_kes)}*")
        return "\n".join(lines)

    @staticmethod
    def km_text(km: float) -> str:
        return f"{km:.1f}" if km < 10 else f"{km:.0f}"

    def place_label(self, order: Order) -> str:
        km = f"~{self.km_text(order.delivery_km)} km" if order.delivery_km is not None else ""
        return " · ".join(p for p in (order.delivery_place, km) if p)

    def maps_link(self, order: Order) -> str | None:
        if order.delivery_lat is None or order.delivery_lng is None:
            return None
        return f"https://maps.google.com/?q={order.delivery_lat:.6f},{order.delivery_lng:.6f}"

    @property
    def rider_range(self) -> tuple[int, int]:
        prices = [b.price_kes for b in self.business.rider_fees.bands] if self.business.rider_fees else [0]
        return min(prices), max(prices)

    def uses_location(self, option) -> bool:
        b = self.business
        return option.needs_location and b.rider_fees is not None and b.pickup_location is not None

    def lang(self, phone: str) -> str:
        return self.orders.conversation(phone).language

    def receipt(self, order: Order) -> str:
        name = f"\n👤 {order.customer_name}" if order.customer_name else ""
        return f"🧾 *Order #{order.id}*{name}\n\n{self.order_lines(order)}"

    async def send_delivery_menu(self, phone: str, order: Order, intro: str | None = None,
                                 skip_location: bool = False) -> None:
        """skip_location: leave out rider delivery (their pin was outside the delivery area).
        Options keep their numbers either way, so typed numbers always mean the same option."""
        lg = self.lang(phone)
        lines, rows = [], []
        for n, d in enumerate(self.business.delivery, 1):
            if skip_location and self.uses_location(d):
                continue
            if self.uses_location(d):
                low, high = self.rider_range
                fee = f"KES {low}–{high}"
                lines.append(f"{n}. {d.name}: {fee} {t('by_distance', lg)}")
                rows.append((f"dlv:{order.id}:{n}", d.name, f"{fee} · {t('by_distance', lg)}"))
                continue
            fee = kes(int(round(d.price_kes)))
            lines.append(f"{n}. {d.name}: {fee}{t('far_note', lg) if d.price_is_from else ''}")
            rows.append((f"dlv:{order.id}:{n}", d.name, fee + (t("far_short", lg) if d.price_is_from else "")))
        body = (f"{intro}\n\n" if intro else "") + t("delivery_q", lg) + "\n\n" + "\n".join(lines)
        self.store.add_message(phone, "assistant", body)
        if not await self.wa.send_list(phone, body, t("list_button", lg), rows, footer=t("list_footer", lg),
                                       section="Delivery"):
            await self.wa.send_text(phone, f"{body}\n\n{t('list_fallback', lg)}")

    def reminder(self, step: str, order: Order | None, lg: str) -> str | None:
        if step == CHOOSE_DELIVERY:
            return t("rem_delivery", lg)
        if step == ASK_LOCATION:
            return t("rem_location", lg)
        if step == ASK_LANDMARK:
            return t("rem_landmark", lg)
        if step == ASK_NAME:
            return t("rem_name", lg)
        if step == CONFIRM:
            return t("rem_confirm", lg)
        if step == ASK_PHONE:
            return t("rem_phone", lg)
        if step == PAYMENT and order and order.status == FAILED:
            return t("rem_failed", lg)
        if step == PAYMENT and order and order.status == AWAITING_PAYMENT:
            return t("rem_waiting", lg)
        return None

    # ------------------------------------------------------------------ entry point

    async def on_message(self, phone: str, text: str | None, msg_type: str = "text",
                         reply_id: str | None = None, location: dict | None = None) -> None:
        if await self._owner_command(phone, text, reply_id):
            return
        async with self._locks[phone]:
            conv = self.orders.conversation(phone)
            if reply_id:
                await self._handle_tap(phone, reply_id, text or "", conv)
                return
            if msg_type == "location":
                await self._handle_location(phone, location or {}, conv)
                return
            if not text:
                await self.wa.send_text(phone, self.business.messages.get("non_text", conv.language))
                return
            await self._handle_text(phone, text.strip(), conv)

    async def _handle_tap(self, phone: str, reply_id: str, title: str, conv) -> None:
        """A button or list tap. Each id carries its order number and only works at its own step,
        so a double tap or an old button from an earlier order can't skip a step."""
        m = re.fullmatch(r"(pay|usenum|dlv|retry|paid|cancel|skip|name):(\d+)(?::(\d+))?", reply_id)
        if not m:
            await self._handle_text(phone, title, conv)
            return
        action, order_id, extra = m.group(1), int(m.group(2)), m.group(3)
        if order_id != conv.order_id:
            self.store.add_message(phone, "user", title)
            await self.say(phone, t("old_button", conv.language, id=order_id))
            return
        required = {"pay": CONFIRM, "usenum": ASK_PHONE, "dlv": CHOOSE_DELIVERY, "retry": PAYMENT, "paid": PAYMENT,
                    "skip": ASK_LANDMARK, "name": ASK_NAME}
        if action in required and conv.step != required[action]:
            log.info("ignoring stale %s tap from %s", action, phone)
            self.store.add_message(phone, "user", title)
            return
        if action in ("skip", "name"):
            self.store.add_message(phone, "user", title)
            order = self.orders.get(order_id)
            if action == "skip":
                await self.ask_name(phone, order)
            elif conv.customer_name:
                await self.set_name(phone, order, conv.customer_name)
            return
        command = {"pay": "YES", "usenum": "YES", "dlv": extra, "retry": "RETRY", "paid": "PAID",
                   "cancel": "CANCEL"}[action]
        await self._handle_text(phone, command, conv, shown=title)

    async def _handle_text(self, phone: str, text: str, conv, shown: str | None = None) -> None:
        w = words(text)
        order = self.orders.get(conv.order_id)
        self.store.add_message(phone, "user", shown or text)
        if shown is None:  # typed (not a tap): follow the customer's language
            guessed = guess_language(text)
            if guessed and guessed != conv.language:
                conv = self.orders.save_conversation(phone, language=guessed)

        if ("cancel" in w or "ghairi" in w) and len(w) <= 4:
            await self.cancel(phone, order)
            return

        # Exact replies for the current step come before anything else.
        step = conv.step
        if step in (CHOOSE_DELIVERY, ASK_LOCATION) and order and order.status == DRAFT:
            choice = self._parse_delivery(text)
            if choice is not None:
                await self.set_delivery(phone, order, choice)
                return
            if step == ASK_LOCATION and not (HUMAN_WORDS | COMPLAINT_WORDS) & set(w):
                await self.ask_location(phone, order, t("need_pin", conv.language))
                return
        elif step == ASK_LANDMARK and order and order.status == DRAFT:
            self.orders.update(order.id, delivery_note=text[:200])
            await self.ask_name(phone, order)
            return
        elif step == ASK_NAME and order and order.status == DRAFT:
            if conv.customer_name and w and w[0] in YES_WORDS and len(w) <= 3:
                await self.set_name(phone, order, conv.customer_name)
                return
            name = clean_name(text)
            if name:
                await self.set_name(phone, order, name)
                return
            if "?" not in text and len(w) <= 6:
                await self.say(phone, t("bad_name", conv.language))
                return
        elif step == CONFIRM and order and order.status == DRAFT and w and w[0] in YES_WORDS and len(w) <= 3:
            await self.ask_phone(phone, order)
            return
        elif step == ASK_PHONE and order and order.status == DRAFT:
            if w and w[0] in YES_WORDS and len(w) <= 3:
                default = normalise_mpesa_phone(phone)
                if default:
                    await self.charge(phone, order, default)
                    return
            elif sum(c.isdigit() for c in text) >= 6:
                mpesa = normalise_mpesa_phone(text)
                if mpesa:
                    await self.charge(phone, order, mpesa)
                else:
                    await self.say(phone, t("bad_number", conv.language))
                return
        elif step == PAYMENT and order:
            if order.status == FAILED and ("retry" in w or text.lower().startswith("jaribu tena")) and len(w) <= 4:
                await self.charge(phone, order, order.mpesa_phone)
                return
            if order.status in (AWAITING_PAYMENT, FAILED) and PAID_WORDS & set(w) and len(w) <= 6:
                await self.check_payment(order, by_customer=True)
                return

        if HUMAN_WORDS & set(w):
            await self.handoff(phone, "Customer asked for a person")
            return
        if COMPLAINT_WORDS & set(w):
            await self.handoff(phone, "Complaint or refund mentioned")
            return

        intent = await asyncio.to_thread(self.extractor.extract, text, self._history(phone))
        # The model only adds Swahili/Sheng the word list missed; a Swahili word anywhere keeps Swahili.
        if intent.language == "sw" and conv.language != "sw":
            conv = self.orders.save_conversation(phone, language="sw")
        if intent.intent == "human":
            await self.handoff(phone, "Customer asked for a person")
        elif intent.intent == "complaint":
            await self.handoff(phone, "Complaint or refund mentioned")
        elif intent.intent == "order":
            await self.start_order(phone, intent, conv.step, order)
        else:
            await self.answer(phone, text, conv.step, order)

    def _history(self, phone: str) -> list[dict]:
        return [{"role": m.role, "content": m.content} for m in self.store.recent_messages(phone, limit=6)]

    # ------------------------------------------------------------------ questions

    async def answer(self, phone: str, text: str, step: str, order: Order | None) -> None:
        reply = await asyncio.to_thread(self.assistant.answer, phone, text, False, False)
        if reply.unsure:
            await self.handoff(phone, "Assistant couldn't answer from the shop facts")
            return
        extra = self.reminder(step, order, self.lang(phone))
        await self.say(phone, f"{reply.text}\n\n{extra}" if extra else reply.text)

    # ------------------------------------------------------------------ ordering

    async def start_order(self, phone: str, intent: Intent, step: str, current: Order | None) -> None:
        lg = self.lang(phone)
        if current and current.status in (AWAITING_PAYMENT, FAILED) and step == PAYMENT:
            await self.say(phone, f"{t('order_waiting', lg, id=current.id)} {self.reminder(step, current, lg)}")
            return

        merged: dict[str, list] = {}
        problems = []
        for line in intent.items:
            product = self.business.product_named(line.product)
            if product is None:
                problems.append(t("not_found", lg, name=line.product))
            elif not product.in_stock:
                problems.append(t("out_of_stock", lg, name=product.name))
            elif not 1 <= line.quantity <= self.settings.max_qty_per_item:
                problems.append(t("qty", lg, name=product.name, max=self.settings.max_qty_per_item))
            else:
                entry = merged.setdefault(product.sku, [product.sku, product.name, int(round(product.price_kes)), 0])
                entry[3] += line.quantity
        if problems or not merged:
            await self.say(phone, "\n".join([*problems, t("ask_product", lg)]))
            return
        too_many = [e for e in merged.values() if e[3] > self.settings.max_qty_per_item]
        if too_many:
            await self.say(phone, t("qty", lg, name=too_many[0][1], max=self.settings.max_qty_per_item))
            return

        if current and current.status == DRAFT:
            self.orders.transition(current.id, (DRAFT,), CANCELLED)  # replaced by the new one
        order = self.orders.create_order(phone, [tuple(e) for e in merged.values()], None, 0)
        if self.business.delivery:
            self.orders.save_conversation(phone, step=CHOOSE_DELIVERY, order_id=order.id)
            await self.send_delivery_menu(phone, order)
        else:
            await self.ask_name(phone, order)

    def _parse_delivery(self, text: str) -> int | None:
        options = self.business.delivery
        t = text.strip().lower().rstrip(".")
        if t.isdigit() and 1 <= int(t) <= len(options):
            return int(t) - 1
        for i, d in enumerate(options):
            if t == d.name.lower():
                return i
        return None

    async def set_delivery(self, phone: str, order: Order, index: int) -> None:
        option = self.business.delivery[index]
        items_total = order.total_kes - order.delivery_kes
        if self.uses_location(option):  # fee comes from their pin
            order = self.orders.update(order.id, delivery_name=option.name, delivery_kes=0, total_kes=items_total,
                                       delivery_lat=None, delivery_lng=None, delivery_place=None,
                                       delivery_km=None, delivery_note=None)
            await self.ask_location(phone, order)
            return
        fee = int(round(option.price_kes))
        order = self.orders.update(order.id, delivery_name=option.name, delivery_kes=fee, total_kes=items_total + fee,
                                   delivery_lat=None, delivery_lng=None, delivery_place=None,
                                   delivery_km=None, delivery_note=None)
        await self.ask_name(phone, order)

    async def ask_location(self, phone: str, order: Order, intro: str | None = None) -> None:
        self.orders.save_conversation(phone, step=ASK_LOCATION, order_id=order.id)
        lg = self.lang(phone)
        low, high = self.rider_range
        body = (f"{intro}\n\n" if intro else "") + t("ask_location", lg, low=low, high=high)
        self.store.add_message(phone, "assistant", body)
        if not await self.wa.send_location_request(phone, body):
            await self.wa.send_text(phone, f"{body}\n\n{t('location_howto', lg)}")

    async def _handle_location(self, phone: str, loc: dict, conv) -> None:
        lat, lng, place = loc.get("lat"), loc.get("lng"), loc.get("place")
        self.store.add_message(phone, "user", f"[location pin{': ' + place if place else ''}]")
        order = self.orders.get(conv.order_id)
        lg = conv.language
        if conv.step != ASK_LOCATION or not order or order.status != DRAFT:
            await self.say(phone, t("pin_not_needed", lg))
            return
        if not valid_coordinates(lat, lng):
            await self.ask_location(phone, order, t("bad_pin", lg))
            return
        lat, lng = float(lat), float(lng)
        km, fee = self.business.rider_fees.fee_for(self.business.pickup_location, lat, lng)
        if fee is None:
            items_total = order.total_kes - order.delivery_kes
            self.orders.update(order.id, delivery_name=None, delivery_kes=0, total_kes=items_total)
            self.orders.save_conversation(phone, step=CHOOSE_DELIVERY)
            max_km = max(b.up_to_km for b in self.business.rider_fees.bands)
            await self.send_delivery_menu(phone, order, intro=t("too_far", lg, km=self.km_text(km), max=f"{max_km:g}"),
                                          skip_location=True)
            return
        items_total = order.total_kes - order.delivery_kes
        order = self.orders.update(order.id, delivery_kes=fee, total_kes=items_total + fee, delivery_lat=lat,
                                   delivery_lng=lng, delivery_place=(place or "")[:120] or None,
                                   delivery_km=round(km, 1))
        self.orders.save_conversation(phone, step=ASK_LANDMARK, order_id=order.id)
        where = f" ({place})" if place else ""
        await self.say(phone, f"{t('location_fee', lg, place=where, km=self.km_text(km), fee=kes(fee))}\n\n"
                              f"{t('ask_landmark', lg)}",
                       buttons=[(f"skip:{order.id}", t("btn_skip", lg))])

    async def ask_name(self, phone: str, order: Order) -> None:
        conv = self.orders.save_conversation(phone, step=ASK_NAME, order_id=order.id)
        lg = conv.language
        if conv.customer_name:
            await self.say(phone, t("ask_name_known", lg, name=conv.customer_name),
                           buttons=[(f"name:{order.id}", f"✅ {conv.customer_name}"[:20])])
        else:
            await self.say(phone, t("ask_name", lg))

    async def set_name(self, phone: str, order: Order, name: str) -> None:
        order = self.orders.update(order.id, customer_name=name)
        self.orders.save_conversation(phone, customer_name=name)
        await self.confirm(phone, order)

    async def confirm(self, phone: str, order: Order) -> None:
        self.orders.save_conversation(phone, step=CONFIRM, order_id=order.id)
        lg = self.lang(phone)
        buttons = [(f"pay:{order.id}", t("btn_pay", lg)), (f"cancel:{order.id}", t("btn_cancel", lg))]
        full = f"{self.receipt(order)}\n\n{t('confirm', lg)}"
        card = await self.upload_card(order, lg)
        if card:  # the card shows the items, so the text under it stays short
            short = t("confirm_short", lg, id=order.id, total=kes(order.total_kes))
            if await self.wa.send_buttons(phone, short, buttons, footer=t("confirm_footer", lg), header_image_id=card):
                self.store.add_message(phone, "assistant", full)
                return
        await self.say(phone, full, buttons=buttons, footer=t("confirm_footer", lg))

    # ------------------------------------------------------------------ order cards

    def card_for(self, order: Order, lg: str) -> CardData:
        items = self.orders.items(order.id)
        lines = [CardLine(f"{i.qty} × {i.name}", kes(i.qty * i.unit_price_kes)) for i in items]
        if len(lines) > 3:  # keep the card readable: 2 items, then the rest added up
            rest = items[2:]
            lines = lines[:2] + [CardLine(t("more_items", lg, n=len(rest)),
                                          kes(sum(i.qty * i.unit_price_kes for i in rest)))]
        if order.delivery_name:
            where = self.place_label(order) if order.delivery_km is not None else order.delivery_name
            lines.append(CardLine(f"{t('delivery', lg)} · {where}", kes(order.delivery_kes)))
        badge, style = {
            PAID: ("badge_paid", "paid"),
            CANCELLED: ("badge_cancelled", "failed"),
            FAILED: ("badge_failed", "failed"),
        }.get(order.status, ("badge_awaiting", "awaiting"))
        paid = order.status == PAID
        return CardData(
            shop=self.business.name,
            title=t("card_paid" if paid else "card_summary", lg),
            badge=t(badge, lg),
            status=style,
            subtitle=" · ".join(p for p in (order.customer_name, f"Order #{order.id}",
                                             when(order.updated_at if paid else order.created_at)) if p),
            lines=lines,
            total_label=t("total", lg),
            total=kes(order.total_kes),
            brand=hex_to_rgb(self.business.brand_color),
        )

    def card_png(self, order: Order, lg: str) -> bytes:
        return render_card(self.card_for(order, lg))

    async def upload_card(self, order: Order, lg: str) -> str | None:
        """Draw the order card and upload it to WhatsApp. None means: send the text version."""
        if not self.settings.order_cards:
            return None
        try:
            png = await asyncio.to_thread(self.card_png, order, lg)
        except Exception:
            log.exception("could not draw the card for order %s", order.id)
            return None
        return await self.wa.upload_media(png)

    def receipt_url(self, order: Order) -> str | None:
        base = self.settings.base_url
        return f"{base}/o/{order.receipt_token}" if base and order.receipt_token else None

    async def ask_phone(self, phone: str, order: Order) -> None:
        self.orders.save_conversation(phone, step=ASK_PHONE, order_id=order.id)
        lg = self.lang(phone)
        default = normalise_mpesa_phone(phone)
        cancel = (f"cancel:{order.id}", t("btn_cancel", lg))
        if default:
            await self.say(phone, f"{t('ask_phone_q', lg)}\n\n{t('ask_phone_default', lg, phone=default)}",
                           buttons=[(f"usenum:{order.id}", t("btn_usenum", lg)), cancel],
                           footer=t("usenum_footer", lg))
        else:
            await self.say(phone, f"{t('ask_phone_q', lg)}\n\n{t('ask_phone_none', lg)}", buttons=[cancel])

    async def cancel(self, phone: str, order: Order | None) -> None:
        lg = self.orders.save_conversation(phone, step=IDLE).language
        if order and self.orders.transition(order.id, OPEN_STATUSES, CANCELLED):
            note = t("cancel_note", lg) if order.status == AWAITING_PAYMENT else ""
            await self.say(phone, t("cancelled", lg, id=order.id, note=note))
        else:
            await self.say(phone, t("nothing_to_cancel", lg))

    # ------------------------------------------------------------------ payment

    async def charge(self, phone: str, order: Order, mpesa_phone: str) -> None:
        order = self.orders.start_charge(order.id, mpesa_phone)  # reference saved before calling Paystack
        self.orders.save_conversation(phone, step=PAYMENT, order_id=order.id)
        result = await self.paystack.charge_mpesa(
            amount_kes=order.total_kes, phone=mpesa_phone,
            email=f"{mpesa_phone}@{self.settings.customer_email_domain}",
            reference=order.paystack_reference,
        )
        lg = self.lang(phone)
        if result.ok:
            await self.say(phone, t("check_phone", lg, amount=kes(order.total_kes), phone=mpesa_phone),
                           buttons=[(f"paid:{order.id}", t("btn_paid", lg)), (f"cancel:{order.id}", t("btn_cancel", lg))],
                           footer=t("paid_footer", lg))
        elif self.orders.transition(order.id, (AWAITING_PAYMENT,), FAILED):
            await self.say(phone, t("charge_failed", lg), buttons=self._retry_buttons(order, lg),
                           footer=t("retry_footer", lg))

    def _retry_buttons(self, order: Order, lg: str) -> list[tuple[str, str]]:
        return [(f"retry:{order.id}", t("btn_retry", lg)), (f"cancel:{order.id}", t("btn_cancel", lg))]

    async def check_payment(self, order: Order, by_customer: bool = False) -> None:
        """Verify fallback: ask Paystack directly (no webhook in time, or the customer says they paid)."""
        phone = order.wa_phone
        lg = self.lang(phone)
        result = await self.paystack.verify(order.paystack_reference)
        if result.found and result.status == "success":
            await self.settle(order.paystack_reference, result.amount, result.currency)
            return
        definitely_failed = result.not_found or (result.found and result.status in FAILED_VERIFY)
        timed_out = not by_customer and result.found  # still pending after the wait: treat the prompt as expired
        if definitely_failed or timed_out:
            if self.orders.transition(order.id, (AWAITING_PAYMENT,), FAILED) or by_customer:
                await self.say(phone, t("pay_failed", lg), buttons=self._retry_buttons(order, lg),
                               footer=t("retry_footer", lg))
            return
        if by_customer:
            await self.say(phone, t("not_yet", lg))

    async def sweep(self, now: datetime | None = None) -> None:
        """Payments with no webhook after N minutes: verify them with Paystack."""
        for order in self.orders.overdue_payments(self.settings.payment_verify_after_minutes, now):
            async with self._locks[order.wa_phone]:
                order = self.orders.get(order.id)
                if order.status == AWAITING_PAYMENT:
                    await self.check_payment(order)

    async def settle(self, reference: str | None, amount, currency) -> None:
        """Apply a successful charge (from the webhook or verify). Safe to call many times."""
        order = self.orders.by_reference(reference) if reference else None
        if order is None:
            log.warning("charge.success for unknown reference %s", reference)
            await self.alert_owner(f"⚠️ Paystack reported a payment ({amount} {currency} subunits) for reference "
                                   f"{reference}, which matches no open order. Please check the Paystack dashboard.")
            return
        if order.status in (PAID, HANDOFF):
            return  # already handled: duplicate webhook, or webhook + verify both arrived
        expected = order.amount_subunits
        if order.status == AWAITING_PAYMENT and amount == expected and currency == "KES":
            if self.orders.transition(order.id, (AWAITING_PAYMENT,), PAID):
                await self.on_paid(self.orders.get(order.id))
            return
        if amount != expected or currency != "KES":
            problem = f"Paystack says {amount} {currency} subunits, order total is {expected} KES subunits"
        else:
            problem = f"payment arrived but the order was already {order.status}"
        if self.orders.transition(order.id, (DRAFT, AWAITING_PAYMENT, FAILED, CANCELLED), HANDOFF):
            await self.handoff(order.wa_phone, f"Payment problem on order #{order.id} ({reference}): {problem}",
                               from_customer=False)

    async def on_paid(self, order: Order) -> None:
        conv = self.orders.conversation(order.wa_phone)
        if conv.order_id == order.id:
            self.orders.save_conversation(order.wa_phone, step=IDLE)
        summary = self.order_lines(order)
        lg = conv.language
        order = self.orders.ensure_receipt_token(order)
        full = f"{t('paid', lg)}\n\n{self.receipt(order)}\nM-Pesa: +{order.mpesa_phone}\n\n{t('paid_after', lg)}"
        short = t("paid_short", lg, id=order.id, total=kes(order.total_kes))
        card, url = await self.upload_card(order, lg), self.receipt_url(order)
        if card and url:
            sent = await self.wa.send_link_button(order.wa_phone, short, t("view_order", lg), url, header_image_id=card)
        elif card:
            sent = await self.wa.send_image(order.wa_phone, card, caption=short)
        elif url:
            sent = await self.wa.send_link_button(order.wa_phone, full, t("view_order", lg), url)
        else:
            sent = False
        if sent:
            self.store.add_message(order.wa_phone, "assistant", full)
        else:
            await self.say(order.wa_phone, full)
        await self.send_pdf_receipt(order, lg)
        where = ""
        if self.maps_link(order):
            where = f"\n📍 {self.place_label(order)}\n{self.maps_link(order)}"
        if order.delivery_note:
            where += f"\n🏠 {order.delivery_note}"
        await self.alert_owner(f"💰 New paid order #{order.id}\n👤 {order.customer_name or '-'} · +{order.wa_phone}\n"
                               f"M-Pesa +{order.mpesa_phone}{where}\n\n{summary}\nPaystack ref: {order.paystack_reference}")

    def pdf_receipt(self, order: Order, lg: str) -> bytes:
        return render_receipt_pdf(
            shop=self.business.name, website=self.business.website, pickup_point=self.business.pickup_point,
            brand_color=self.business.brand_color, order=order, items=self.orders.items(order.id), lg=lg,
            place_label=self.place_label(order) if order.delivery_km is not None else None,
        )

    def pdf_filename(self, order: Order) -> str:
        return f"{re.sub(r'[^A-Za-z0-9]+', '-', self.business.name).strip('-')}-receipt-{order.id}.pdf"

    async def send_pdf_receipt(self, order: Order, lg: str) -> None:
        """The downloadable receipt, as a PDF document in the chat. Best effort: the card and
        text receipt already went out, so a failure here is only logged."""
        try:
            pdf = await asyncio.to_thread(self.pdf_receipt, order, lg)
        except Exception:
            log.exception("could not draw the PDF receipt for order %s", order.id)
            return
        media = await self.wa.upload_media(pdf, mime="application/pdf", filename=self.pdf_filename(order))
        if media:
            await self.wa.send_document(order.wa_phone, media, self.pdf_filename(order),
                                        caption=t("doc_caption", lg, id=order.id))

    # ------------------------------------------------------------------ handoff

    async def handoff(self, phone: str, reason: str, from_customer: bool = True) -> None:
        """Open a case for a person. The assistant keeps chatting about everything else; while the case
        is open, anything else that needs a person is forwarded to the owner instead of a new case."""
        conv = self.orders.conversation(phone)
        lg = conv.language
        if conv.mode == HUMAN:  # case already open
            last = self.store.recent_messages(phone, limit=1)
            said = f"\nCustomer: {last[0].content[:300]}" if from_customer and last else ""
            await self.alert_owner(f"➕ More for the open case with +{phone}\nReason: {reason}{said}\n\n"
                                   f"Chat with them: https://wa.me/{phone}", resolve_phone=phone)
            if from_customer:
                await self.say(phone, self._with_reminder(t("still_with_team", lg), conv))
            return
        self.orders.save_conversation(phone, mode=HUMAN, handoff_reason=reason)
        last = self.store.recent_messages(phone, limit=5)
        transcript = "\n".join(
            f"{'Customer' if m.role == 'user' else 'Assistant'}: {m.content[:200]}" for m in last
        ) or "(no messages)"
        await self.alert_owner(
            f"🙋 *Customer needs a person*\n+{phone}\nReason: {reason}\n\nLast messages:\n{transcript}\n\n"
            f"Chat with them: https://wa.me/{phone}\nThe assistant keeps helping them with other things. "
            "Tap Resolved when you've sorted it.",
            resolve_phone=phone,
        )
        await self.say(phone, self._with_reminder(self.business.messages.get("handoff", lg), conv))

    def _with_reminder(self, text: str, conv) -> str:
        """If they're mid-order, remind them it's still waiting."""
        extra = self.reminder(conv.step, self.orders.get(conv.order_id), conv.language)
        return f"{text}\n\n{extra}" if extra else text

    def resume(self, phone: str) -> bool:
        """Close the handoff case. Returns whether one was open."""
        conv = self.orders.conversation(phone)
        self.orders.save_conversation(phone, mode=BOT, handoff_reason=None)
        return conv.mode == HUMAN
