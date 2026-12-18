"""ORM models for the pipeline tables. Migrations 0002-0003 own the schema.

Status columns are free text: later tickets add statuses without migrations.
"""

from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Index, Integer, Numeric, Text, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    sender: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # accepted, duplicate, parsed, suggestion, rejected, unparsed,
    # skipped_declined, written (spec #11 data model).
    status: Mapped[str] = mapped_column(Text)
    # Set while the parse job is queued; NULL means no job, so a resend may
    # reprocess the row (dedupe counts marked rows only).
    enqueued_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class Rule(Base):
    __tablename__ = "rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    sender: Mapped[str] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer)
    regex: Mapped[str] = mapped_column(Text)
    # outflow or inflow; old-proxy vocabulary kept for the config migration.
    type: Mapped[str] = mapped_column(Text)
    # Securo account id; never a literal in code or docs.
    account_id: Mapped[str] = mapped_column(Text)
    to_account_id: Mapped[Optional[str]] = mapped_column(Text)
    fx_fee_percent: Mapped[Optional[float]] = mapped_column(Numeric)
    # Informational metadata only (spec #11); not used by write logic.
    account_currency: Mapped[Optional[str]] = mapped_column(Text)


class Write(Base):
    __tablename__ = "writes"
    # Adoption must never claim a Securo id another message already recorded.
    __table_args__ = (
        Index("uq_writes_securo_transaction_id", "securo_transaction_id", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # One write row per message: the Securo delivery record for that SMS.
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"), unique=True)
    securo_transaction_id: Mapped[Optional[str]] = mapped_column(Text)
    # pending, succeeded, dead.
    status: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text)