"""SQLite storage: recent conversation per phone number, and webhook message ids already handled."""

from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlmodel import Field, Session, SQLModel, create_engine, select

from app.config import TIMEZONE


def _now() -> datetime:
    return datetime.now(TIMEZONE)


class ChatMessage(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    phone: str = Field(index=True)
    role: str  # "user" or "assistant"
    content: str
    created_at: datetime = Field(default_factory=_now)


class ProcessedMessage(SQLModel, table=True):
    message_id: str = Field(primary_key=True)
    received_at: datetime = Field(default_factory=_now)


class Store:
    def __init__(self, database_url: str):
        connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
        self.engine = create_engine(database_url, connect_args=connect_args)
        SQLModel.metadata.create_all(self.engine)

    def add_message(self, phone: str, role: str, content: str) -> None:
        with Session(self.engine) as s:
            s.add(ChatMessage(phone=phone, role=role, content=content))
            s.commit()

    def recent_messages(self, phone: str, limit: int = 10) -> list[ChatMessage]:
        with Session(self.engine) as s:
            rows = s.exec(
                select(ChatMessage)
                .where(ChatMessage.phone == phone)
                .order_by(ChatMessage.id.desc())
                .limit(limit)
            ).all()
        return list(reversed(rows))

    def clear_history(self, phone: str) -> None:
        with Session(self.engine) as s:
            for row in s.exec(select(ChatMessage).where(ChatMessage.phone == phone)).all():
                s.delete(row)
            s.commit()

    def claim_message(self, message_id: str) -> bool:
        """Record a webhook message id. Returns False if it was already seen (a retry)."""
        with Session(self.engine) as s:
            s.add(ProcessedMessage(message_id=message_id))
            try:
                s.commit()
            except IntegrityError:
                return False
        return True
