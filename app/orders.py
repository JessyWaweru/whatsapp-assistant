"""Orders and per-phone conversation state, in the same SQLite database as the chat history.

Everything a half-finished order needs lives here, so a restart doesn't lose it.
"""

import secrets
from datetime import datetime, timedelta

from sqlalchemy import inspect, text, update
from sqlmodel import Field, Session, SQLModel, select

from app.config import TIMEZONE

# Order.status
DRAFT, AWAITING_PAYMENT, PAID, FAILED, CANCELLED, HANDOFF = (
    "draft", "awaiting_payment", "paid", "failed", "cancelled", "handoff",
)
OPEN_STATUSES = (DRAFT, AWAITING_PAYMENT, FAILED)

# Conversation.step: where the customer is in the order flow
IDLE, CHOOSE_DELIVERY, CONFIRM, ASK_PHONE, PAYMENT = "idle", "choose_delivery", "confirm", "ask_phone", "payment"
ASK_LOCATION, ASK_LANDMARK, ASK_NAME = "ask_location", "ask_landmark", "ask_name"
# Conversation.mode
BOT, HUMAN = "bot", "handoff"


def _now() -> datetime:
    return datetime.now(TIMEZONE)


class Order(SQLModel, table=True):
    __tablename__ = "orders"
    id: int | None = Field(default=None, primary_key=True)
    wa_phone: str = Field(index=True)
    status: str = Field(default=DRAFT, index=True)
    total_kes: int = 0  # items + delivery, computed from the catalogue only
    delivery_kes: int = 0
    delivery_name: str | None = None
    mpesa_phone: str | None = None
    paystack_reference: str | None = Field(default=None, unique=True, index=True)
    charged_at: datetime | None = None  # when the latest M-Pesa prompt was requested
    receipt_token: str | None = Field(default=None, index=True)  # unguessable id for the receipt page
    customer_name: str | None = None
    delivery_lat: float | None = None  # the customer's pin (rider delivery)
    delivery_lng: float | None = None
    delivery_place: str | None = None  # name/address WhatsApp sent with the pin, if any
    delivery_km: float | None = None  # estimated road km from the pick-up point
    delivery_note: str | None = None  # house / building / landmark for the rider
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)

    @property
    def amount_subunits(self) -> int:
        """What Paystack must report for this order (KES cents)."""
        return self.total_kes * 100


class OrderItem(SQLModel, table=True):
    __tablename__ = "order_items"
    id: int | None = Field(default=None, primary_key=True)
    order_id: int = Field(foreign_key="orders.id", index=True)
    sku: str
    name: str
    unit_price_kes: int
    qty: int


class Conversation(SQLModel, table=True):
    phone: str = Field(primary_key=True)
    mode: str = BOT  # "handoff" = an open case for a person; the bot still chats about other things
    step: str = IDLE
    order_id: int | None = None
    handoff_reason: str | None = None
    language: str = "en"  # "en" or "sw": the language fixed messages go out in
    customer_name: str | None = None  # remembered from the last order, offered as a one-tap answer
    updated_at: datetime = Field(default_factory=_now)


class OrderBook:
    def __init__(self, engine):
        self.engine = engine
        SQLModel.metadata.create_all(engine)
        self._add_missing_columns()

    LATER_COLUMNS = [  # (table, column, SQL type) added after the first day-2 release
        ("conversation", "language", "VARCHAR NOT NULL DEFAULT 'en'"),
        ("orders", "receipt_token", "VARCHAR"),
        ("orders", "customer_name", "VARCHAR"),
        ("orders", "delivery_lat", "FLOAT"),
        ("orders", "delivery_lng", "FLOAT"),
        ("orders", "delivery_place", "VARCHAR"),
        ("orders", "delivery_km", "FLOAT"),
        ("orders", "delivery_note", "VARCHAR"),
        ("conversation", "customer_name", "VARCHAR"),
    ]

    def _add_missing_columns(self) -> None:
        """create_all doesn't add columns to existing tables; add the ones introduced later."""
        with self.engine.begin() as conn:
            for table, column, sql_type in self.LATER_COLUMNS:
                if column not in {c["name"] for c in inspect(conn).get_columns(table)}:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))

    # --- conversations ---

    def conversation(self, phone: str) -> Conversation:
        with Session(self.engine) as s:
            conv = s.get(Conversation, phone)
            if conv is None:
                conv = Conversation(phone=phone)
                s.add(conv)
                s.commit()
                s.refresh(conv)
            return conv

    def save_conversation(self, phone: str, **changes) -> Conversation:
        with Session(self.engine) as s:
            conv = s.get(Conversation, phone) or Conversation(phone=phone)
            for k, v in changes.items():
                setattr(conv, k, v)
            conv.updated_at = _now()
            s.add(conv)
            s.commit()
            s.refresh(conv)
            return conv

    # --- orders ---

    def create_order(self, phone: str, lines: list[tuple], delivery_name: str | None, delivery_kes: int) -> Order:
        """lines: (sku, name, unit_price_kes, qty) tuples, already validated against the catalogue."""
        items_total = sum(price * qty for _, _, price, qty in lines)
        with Session(self.engine) as s:
            order = Order(wa_phone=phone, delivery_name=delivery_name, delivery_kes=delivery_kes,
                          total_kes=items_total + delivery_kes, receipt_token=secrets.token_urlsafe(16))
            s.add(order)
            s.flush()
            for sku, name, price, qty in lines:
                s.add(OrderItem(order_id=order.id, sku=sku, name=name, unit_price_kes=price, qty=qty))
            s.commit()
            s.refresh(order)
            return order

    def get(self, order_id: int | None) -> Order | None:
        if order_id is None:
            return None
        with Session(self.engine) as s:
            return s.get(Order, order_id)

    def by_receipt_token(self, token: str) -> Order | None:
        if not token:
            return None
        with Session(self.engine) as s:
            return s.exec(select(Order).where(Order.receipt_token == token)).first()

    def ensure_receipt_token(self, order: Order) -> Order:
        return order if order.receipt_token else self.update(order.id, receipt_token=secrets.token_urlsafe(16))

    def by_reference(self, reference: str) -> Order | None:
        with Session(self.engine) as s:
            return s.exec(select(Order).where(Order.paystack_reference == reference)).first()

    def items(self, order_id: int) -> list[OrderItem]:
        with Session(self.engine) as s:
            return list(s.exec(select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.id)).all())

    def update(self, order_id: int, **changes) -> Order:
        with Session(self.engine) as s:
            order = s.get(Order, order_id)
            for k, v in changes.items():
                setattr(order, k, v)
            order.updated_at = _now()
            s.add(order)
            s.commit()
            s.refresh(order)
            return order

    def transition(self, order_id: int, from_statuses: tuple[str, ...], to_status: str) -> bool:
        """Atomic compare-and-set on the status. Returns False if someone else got there first,
        which is what makes repeated webhooks (and webhook + verify racing) harmless."""
        with Session(self.engine) as s:
            result = s.exec(
                update(Order)
                .where(Order.id == order_id, Order.status.in_(from_statuses))
                .values(status=to_status, updated_at=_now())
            )
            s.commit()
            return result.rowcount == 1

    def start_charge(self, order_id: int, mpesa_phone: str) -> Order:
        """New unique reference per attempt (Paystack rejects a reused one), saved BEFORE calling Paystack."""
        reference = f"JBN-{order_id}-{secrets.token_hex(6)}"
        return self.update(order_id, paystack_reference=reference, mpesa_phone=mpesa_phone,
                           status=AWAITING_PAYMENT, charged_at=_now())

    def overdue_payments(self, older_than_minutes: float, now: datetime | None = None) -> list[Order]:
        cutoff = (now or _now()) - timedelta(minutes=older_than_minutes)
        with Session(self.engine) as s:
            return list(s.exec(
                select(Order).where(Order.status == AWAITING_PAYMENT, Order.charged_at < cutoff)
            ).all())
