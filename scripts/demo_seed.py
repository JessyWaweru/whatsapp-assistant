"""Reset the database for a clean demo and check the day-2 settings (values are never printed).

    python scripts/demo_seed.py            # wipe chats, orders and handoffs, then check config
    python scripts/demo_seed.py --check    # only check config, change nothing

Stop uvicorn first (SQLite), run this, then start uvicorn again.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlmodel import Session, delete  # noqa: E402

from app.business import load_business  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.orders import Conversation, Order, OrderBook, OrderItem  # noqa: E402
from app.store import ChatMessage, ProcessedMessage, Store  # noqa: E402


def check_config(settings) -> bool:
    ok = True

    def row(name: str, good: bool, note: str = "") -> None:
        nonlocal ok
        ok &= good
        print(f"  [{'ok' if good else '!!'}] {name}{'  ' + note if note else ''}")

    key = settings.paystack_secret_key
    print("Config (values hidden):")
    row("ANTHROPIC_API_KEY", bool(settings.anthropic_api_key))
    row("WHATSAPP_TOKEN / PHONE_NUMBER_ID / APP_SECRET",
        all([settings.whatsapp_token, settings.whatsapp_phone_number_id, settings.whatsapp_app_secret]))
    row("PAYSTACK_SECRET_KEY", key.startswith("sk_test_"),
        "" if key.startswith("sk_test_") else "must be a JBN Media sk_test_ key (live keys are refused)")
    row("OWNER_WHATSAPP", bool(settings.owner_whatsapp), "owner alerts are skipped without it")
    row("ADMIN_TOKEN", len(settings.admin_token) >= 16, "needed for POST /admin/resume (16+ chars)")
    business = load_business(settings.business_file)
    print(f"  business: {business.name}, {len(business.real_products)} products, "
          f"{len(business.delivery)} delivery options")
    print(f"  verify fallback after {settings.payment_verify_after_minutes:g} min")
    return ok


def reset(settings) -> None:
    store = Store(settings.database_url)
    OrderBook(store.engine)  # make sure the day-2 tables exist
    with Session(store.engine) as s:
        counts = {}
        for model in (OrderItem, Order, Conversation, ChatMessage, ProcessedMessage):
            counts[model.__name__] = s.exec(delete(model)).rowcount
        s.commit()
    print(f"Reset {settings.database_url}: " + ", ".join(f"{n} {k}" for k, n in counts.items()))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="only check the config")
    args = parser.parse_args()
    settings = get_settings()
    if not args.check:
        reset(settings)
    ok = check_config(settings)
    print("\nReady for the demo (see README > 30-second demo)." if ok else "\nFix the [!!] lines in .env first.")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
