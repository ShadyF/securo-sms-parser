"""Seed synthetic SMS demo data for a local browser preview.

Never real bodies, accounts or balances: every row here is invented.
Run: DATABASE_URL=... REDIS_URL=... uv run python -m scripts.seed_demo_sms
"""

from datetime import datetime, timedelta, timezone

from app.db import db_session
from app.models import Message, Rule, Write

REGEX = (
    r"pay (?P<amount>[\d.]+) to (?P<description>.+?) "
    r"on (?P<day>\d{2})/(?P<month>\d{2})/(?P<year>\d{2})"
)

# (sender, body, status, hours before now, write tuple or None)
ROWS = [
    ("ALERTS-BANK", "pay 120.00 to CAFETERIA on 17/12/26", "written", 0,
     ("SX-4471", "succeeded", 1, None)),
    ("ALERTS-BANK", "pay 45.90 to GROCERY on 16/12/26", "written", 3,
     ("SX-4472", "pending", 1, None)),
    ("ALERTS-BANK", "pay 88.00 to FUEL on 15/12/26", "written", 6,
     ("SX-4473", "dead", 3, "Securo 502: bad gateway")),
    ("RETAIL-BANK", "pay 12.50 to COFFEE on 18/12/26", "accepted", 1, None),
    ("RETAIL-BANK", "hello there", "unparsed", 2, None),
    ("ALERTS-BANK", "pay 120.00 to CAFETERIA on 17/12/26", "duplicate", 12, None),
]


def main() -> None:
    now = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)
    with db_session() as session:
        # Demo seed owns these tables; re-running replaces the last run.
        session.query(Write).delete()
        session.query(Message).delete()
        session.query(Rule).delete()
    with db_session() as session:
        if session.query(Rule).count() == 0:
            session.add(
                Rule(
                    sender="ALERTS-BANK",
                    position=1,
                    account_id="1",
                    type="outflow",
                    regex=REGEX,
                )
            )
        for sender, body, status, hours, write in ROWS:
            message = Message(
                received_at=now - timedelta(hours=hours),
                sender=sender,
                body=body,
                status=status,
            )
            session.add(message)
            session.flush()
            if write is not None:
                transaction, write_status, attempts, last_error = write
                session.add(
                    Write(
                        message_id=message.id,
                        securo_transaction_id=transaction,
                        status=write_status,
                        attempts=attempts,
                        last_error=last_error,
                    )
                )
        session.flush()
        picked = session.query(Message).filter(Message.status == "written").order_by(Message.id).first()
        print(f"seeded {len(ROWS)} synthetic messages; preview id={picked.id}")


if __name__ == "__main__":
    main()