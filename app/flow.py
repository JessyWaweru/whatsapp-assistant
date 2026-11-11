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
from app.config import Settings
from app.intent import Intent, IntentExtractor
from app.orders import (
    ASK_PHONE, AWAITING_PAYMENT, BOT, CANCELLED, CHOOSE_DELIVERY, CONFIRM, DRAFT, FAILED, HANDOFF, HUMAN,
    IDLE, OPEN_STATUSES, PAID, PAYMENT, Order, OrderBook,
)
from app.paystack import PaystackClient
from app.phone import normalise_mpesa_phone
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

    async def alert_owner(self, text: str) -> None:
        owner = re.sub(r"\D", "", self.settings.owner_whatsapp)
        if not owner:
            log.warning("OWNER_WHATSAPP is not set; owner alert not sent")
            return
        await self.wa.send_text(owner, text)

    def order_lines(self, order: Order) -> str:
        """The receipt block, in WhatsApp formatting (*bold*)."""
        lines = [f"🌿 *{i.name}*\n      {i.qty} × {kes(i.unit_price_kes)} = {kes(i.qty * i.unit_price_kes)}"
                 for i in self.orders.items(order.id)]
        if order.delivery_name:
            lines.append(f"🚚 *{order.delivery_name}*\n      {kes(order.delivery_kes)}")
        lines.append(f"━━━━━━━━━━━━\n💰 *Total: {kes(order.total_kes)}*")
        return "\n".join(lines)

    def receipt(self, order: Order) -> str:
        return f"🧾 *Order #{order.id}*\n\n{self.order_lines(order)}"

    async def send_delivery_menu(self, phone: str, order: Order) -> None:
        options = self.business.delivery
        lines, rows = [], []
        for n, d in enumerate(options, 1):
            fee = kes(int(round(d.price_kes)))
            note = " (far areas may need a top-up; the team will confirm)" if d.price_is_from else ""
            lines.append(f"{n}. {d.name}: {fee}{note}")
            rows.append((f"dlv:{order.id}:{n}", d.name, fee + (" · far areas may need a top-up" if d.price_is_from else "")))
        body = "🚚 *How would you like to get it?* / Utapataje order?\n\n" + "\n".join(lines)
        footer = "Or type the number, e.g. 1"
        self.store.add_message(phone, "assistant", body)
        if not await self.wa.send_list(phone, body, "Choose delivery", rows, footer=footer, section="Delivery"):
            await self.wa.send_text(phone, f"{body}\n\nReply with the number.")

    def reminder(self, step: str, order: Order | None) -> str | None:
        if step == CHOOSE_DELIVERY:
            return "Your order is waiting: reply with the delivery number, or CANCEL."
        if step == CONFIRM:
            return "Your order is waiting: reply YES to pay with M-Pesa, or CANCEL."
        if step == ASK_PHONE:
            return "Your order is waiting: send the M-Pesa number to charge (07XX or 01XX), or CANCEL."
        if step == PAYMENT and order and order.status == FAILED:
            return "Reply RETRY to resend the M-Pesa prompt, or CANCEL."
        if step == PAYMENT and order and order.status == AWAITING_PAYMENT:
            return "Once you've approved the M-Pesa prompt, reply PAID and I'll confirm."
        return None

    # ------------------------------------------------------------------ entry point

    async def on_message(self, phone: str, text: str | None, msg_type: str = "text",
                         reply_id: str | None = None) -> None:
        async with self._locks[phone]:
            conv = self.orders.conversation(phone)
            if conv.mode == HUMAN:  # a person has this chat: record it, stay quiet
                self.store.add_message(phone, "user", text or f"[{msg_type}]")
                return
            if reply_id:
                await self._handle_tap(phone, reply_id, text or "", conv)
                return
            if not text:
                await self.wa.send_text(phone, self.business.messages.non_text)
                return
            await self._handle_text(phone, text.strip(), conv)

    async def _handle_tap(self, phone: str, reply_id: str, title: str, conv) -> None:
        """A button or list tap. Each id carries its order number and only works at its own step,
        so a double tap or an old button from an earlier order can't skip a step."""
        m = re.fullmatch(r"(pay|usenum|dlv|retry|paid|cancel):(\d+)(?::(\d+))?", reply_id)
        if not m:
            await self._handle_text(phone, title, conv)
            return
        action, order_id, extra = m.group(1), int(m.group(2)), m.group(3)
        if order_id != conv.order_id:
            self.store.add_message(phone, "user", title)
            await self.say(phone, f"That button is from an older order (#{order_id}). "
                                  "Tell me what you'd like to order and we'll start fresh.")
            return
        required = {"pay": CONFIRM, "usenum": ASK_PHONE, "dlv": CHOOSE_DELIVERY, "retry": PAYMENT, "paid": PAYMENT}
        if action in required and conv.step != required[action]:
            log.info("ignoring stale %s tap from %s", action, phone)
            self.store.add_message(phone, "user", title)
            return
        command = {"pay": "YES", "usenum": "YES", "dlv": extra, "retry": "RETRY", "paid": "PAID",
                   "cancel": "CANCEL"}[action]
        await self._handle_text(phone, command, conv, shown=title)

    async def _handle_text(self, phone: str, text: str, conv, shown: str | None = None) -> None:
        w = words(text)
        order = self.orders.get(conv.order_id)
        self.store.add_message(phone, "user", shown or text)

        if "cancel" in w and len(w) <= 4:
            await self.cancel(phone, order)
            return

        # Exact replies for the current step come before anything else.
        step = conv.step
        if step == CHOOSE_DELIVERY and order and order.status == DRAFT:
            choice = self._parse_delivery(text)
            if choice is not None:
                await self.set_delivery(phone, order, choice)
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
                    await self.say(phone, "That doesn't look like a Kenyan M-Pesa number. Please send it like "
                                          "0712 345 678 or 0112 345 678, or reply CANCEL.")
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
            await self.handoff(phone, "Bot couldn't answer from the shop facts")
            return
        extra = self.reminder(step, order)
        await self.say(phone, f"{reply.text}\n\n{extra}" if extra else reply.text)

    # ------------------------------------------------------------------ ordering

    async def start_order(self, phone: str, intent: Intent, step: str, current: Order | None) -> None:
        if current and current.status in (AWAITING_PAYMENT, FAILED) and step == PAYMENT:
            await self.say(phone, f"You already have order #{current.id} waiting for payment. "
                                  f"{self.reminder(step, current)}")
            return

        merged: dict[str, list] = {}
        problems = []
        for line in intent.items:
            product = self.business.product_named(line.product)
            if product is None:
                problems.append(f"I couldn't find \"{line.product}\" in our list.")
            elif not product.in_stock:
                problems.append(f"{product.name} is out of stock right now.")
            elif not 1 <= line.quantity <= self.settings.max_qty_per_item:
                problems.append(f"For {product.name} I can take 1 to {self.settings.max_qty_per_item} here.")
            else:
                entry = merged.setdefault(product.sku, [product.sku, product.name, int(round(product.price_kes)), 0])
                entry[3] += line.quantity
        if problems or not merged:
            ask = "Which product would you like, and how many? / Ungependa product gani, ngapi?"
            await self.say(phone, "\n".join([*problems, ask]))
            return
        too_many = [e for e in merged.values() if e[3] > self.settings.max_qty_per_item]
        if too_many:
            await self.say(phone, f"For {too_many[0][1]} I can take 1 to {self.settings.max_qty_per_item} here.")
            return

        if current and current.status == DRAFT:
            self.orders.transition(current.id, (DRAFT,), CANCELLED)  # replaced by the new one
        order = self.orders.create_order(phone, [tuple(e) for e in merged.values()], None, 0)
        if self.business.delivery:
            self.orders.save_conversation(phone, step=CHOOSE_DELIVERY, order_id=order.id)
            await self.send_delivery_menu(phone, order)
        else:
            await self.confirm(phone, order)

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
        fee = int(round(option.price_kes))
        items_total = order.total_kes - order.delivery_kes
        order = self.orders.update(order.id, delivery_name=option.name, delivery_kes=fee, total_kes=items_total + fee)
        await self.confirm(phone, order)

    async def confirm(self, phone: str, order: Order) -> None:
        self.orders.save_conversation(phone, step=CONFIRM, order_id=order.id)
        await self.say(phone, f"{self.receipt(order)}\n\nReady? Pay with M-Pesa below. / Lipa na M-Pesa.",
                       buttons=[(f"pay:{order.id}", "💳 Pay with M-Pesa"), (f"cancel:{order.id}", "❌ Cancel")],
                       footer="Or type YES to pay, CANCEL to stop")

    async def ask_phone(self, phone: str, order: Order) -> None:
        self.orders.save_conversation(phone, step=ASK_PHONE, order_id=order.id)
        default = normalise_mpesa_phone(phone)
        cancel = (f"cancel:{order.id}", "❌ Cancel")
        if default:
            await self.say(phone, f"📱 *Which M-Pesa number should I charge?*\n\nTap below to use *+{default}*, "
                                  "or type another number (07XX or 01XX).",
                           buttons=[(f"usenum:{order.id}", "✅ Use this number"), cancel],
                           footer="Or type YES to use this number")
        else:
            await self.say(phone, "📱 *Which M-Pesa number should I charge?*\n\n"
                                  "Send a Kenyan number like 0712 345 678.", buttons=[cancel])

    async def cancel(self, phone: str, order: Order | None) -> None:
        self.orders.save_conversation(phone, step=IDLE)
        if order and self.orders.transition(order.id, OPEN_STATUSES, CANCELLED):
            note = " If an M-Pesa prompt still pops up, just ignore it." if order.status == AWAITING_PAYMENT else ""
            await self.say(phone, f"Order #{order.id} is cancelled.{note} / Order imecancel.")
        else:
            await self.say(phone, "There's no open order to cancel. How else can I help?")

    # ------------------------------------------------------------------ payment

    async def charge(self, phone: str, order: Order, mpesa_phone: str) -> None:
        order = self.orders.start_charge(order.id, mpesa_phone)  # reference saved before calling Paystack
        self.orders.save_conversation(phone, step=PAYMENT, order_id=order.id)
        result = await self.paystack.charge_mpesa(
            amount_kes=order.total_kes, phone=mpesa_phone,
            email=f"{mpesa_phone}@{self.settings.customer_email_domain}",
            reference=order.paystack_reference,
        )
        if result.ok:
            await self.say(phone, f"📲 *Check your phone*\n\nAn M-Pesa prompt for *{kes(order.total_kes)}* is on its "
                                  f"way to +{mpesa_phone}. Enter your PIN to pay. Weka PIN yako.",
                           buttons=[(f"paid:{order.id}", "✅ I've paid"), (f"cancel:{order.id}", "❌ Cancel")],
                           footer="Or type PAID once done")
        elif self.orders.transition(order.id, (AWAITING_PAYMENT,), FAILED):
            await self.say(phone, "⚠️ Sorry, I couldn't send the M-Pesa prompt.", buttons=self._retry_buttons(order),
                           footer="Or type RETRY or CANCEL")

    def _retry_buttons(self, order: Order) -> list[tuple[str, str]]:
        return [(f"retry:{order.id}", "🔁 Retry"), (f"cancel:{order.id}", "❌ Cancel")]

    async def check_payment(self, order: Order, by_customer: bool = False) -> None:
        """Verify fallback: ask Paystack directly (no webhook in time, or the customer says they paid)."""
        phone = order.wa_phone
        result = await self.paystack.verify(order.paystack_reference)
        if result.found and result.status == "success":
            await self.settle(order.paystack_reference, result.amount, result.currency)
            return
        definitely_failed = result.not_found or (result.found and result.status in FAILED_VERIFY)
        timed_out = not by_customer and result.found  # still pending after the wait: treat the prompt as expired
        if definitely_failed or timed_out:
            if self.orders.transition(order.id, (AWAITING_PAYMENT,), FAILED) or by_customer:
                await self.say(phone, "⚠️ The M-Pesa payment didn't go through. Tap Retry to resend the prompt.",
                               buttons=self._retry_buttons(order), footer="Or type RETRY or CANCEL")
            return
        if by_customer:
            await self.say(phone, "I haven't received the payment yet. I'll confirm here as soon as it comes in.")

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
            await self.handoff(order.wa_phone, f"Payment problem on order #{order.id} ({reference}): {problem}")

    async def on_paid(self, order: Order) -> None:
        conv = self.orders.conversation(order.wa_phone)
        if conv.order_id == order.id:
            self.orders.save_conversation(order.wa_phone, step=IDLE)
        summary = self.order_lines(order)
        await self.say(order.wa_phone, f"✅ *Payment received, asante!*\n\n{self.receipt(order)}\n"
                                       f"M-Pesa: +{order.mpesa_phone}\n\n"
                                       "The team will contact you to arrange delivery. 🙏")
        await self.alert_owner(f"💰 New paid order #{order.id} from +{order.wa_phone} "
                               f"(M-Pesa +{order.mpesa_phone})\n{summary}\nPaystack ref: {order.paystack_reference}")

    # ------------------------------------------------------------------ handoff

    async def handoff(self, phone: str, reason: str) -> None:
        conv = self.orders.conversation(phone)
        already = conv.mode == HUMAN
        order = self.orders.get(conv.order_id)
        if order and order.status == DRAFT:
            self.orders.transition(order.id, (DRAFT,), HANDOFF)
        self.orders.save_conversation(phone, mode=HUMAN, step=IDLE, handoff_reason=reason)
        last = self.store.recent_messages(phone, limit=5)
        transcript = "\n".join(
            f"{'Customer' if m.role == 'user' else 'Bot'}: {m.content[:200]}" for m in last
        ) or "(no messages)"
        await self.alert_owner(
            f"🙋 Handoff: +{phone} (https://wa.me/{phone})\nReason: {reason}\n\nLast messages:\n{transcript}\n\n"
            f"The bot is now quiet for this number. Reply to them yourself, then resume the bot with "
            f"POST /admin/resume/{phone}"
        )
        if not already:
            await self.say(phone, self.business.messages.handoff)

    def resume(self, phone: str) -> bool:
        conv = self.orders.conversation(phone)
        self.orders.save_conversation(phone, mode=BOT, step=IDLE, handoff_reason=None)
        return conv.mode == HUMAN
