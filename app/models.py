"""ORM models for the pipeline tables. Migrations 0002-0004 own the schema.

Status columns are free text: later tickets add statuses without migrations.
"""

from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Index, Integer, JSON, Text, func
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
    # outflow or inflow; the write job maps them to Securo's debit/credit.
    type: Mapped[str] = mapped_column(Text)
    # Securo account id; never a literal in code or docs.
    account_id: Mapped[str] = mapped_column(Text)
    to_account_id: Mapped[Optional[str]] = mapped_column(Text)
    # Informational metadata only (spec #11); not used by write logic.
    account_currency: Mapped[Optional[str]] = mapped_column(Text)
    # Optional Securo category id (#18 decision): stored on the rule and sent
    # on every write; null when the rule carries no category.
    category_id: Mapped[Optional[str]] = mapped_column(Text)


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
    # pending, succeeded, dead, discarded (owner discard, #19).
    status: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text)


class LlmParse(Base):
    __tablename__ = "llm_parses"

    id: Mapped[int] = mapped_column(primary_key=True)
    # One parse row per message: the LLM output for that SMS.
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"), unique=True)
    provider: Mapped[Optional[str]] = mapped_column(Text)
    # The LLM answer as JSON; shape per the contract in app/llm.py.
    parsed: Mapped[Optional[dict]] = mapped_column(JSON)
    # format_variation, new; null for outcomes without a transaction verdict.
    verdict: Mapped[Optional[str]] = mapped_column(Text)
    # Parse attempts mirror the writes table: retry three times, then dead.
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    # Owner marks (#19): "discarded" (dead-lettered parse) or "dismissed"
    # (Unparsed SMS); null while the row is active. Free text, no enum.
    status: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Suggestion(Base):
    __tablename__ = "suggestions"

    id: Mapped[int] = mapped_column(primary_key=True)
    parse_id: Mapped[int] = mapped_column(ForeignKey("llm_parses.id"))
    proposed_regex: Mapped[str] = mapped_column(Text)
    # Securo account id; null when the LLM proposed nothing that fits, the
    # owner picks at approval (spec #11). Never a literal in code or docs.
    suggested_account_id: Mapped[Optional[str]] = mapped_column(Text)
    # outflow, inflow, refund: what kind of write the suggestion proposes.
    suggested_type: Mapped[str] = mapped_column(Text)
    # Existing category name; empty when nothing fits (the proposed new name
    # rides in the parse's JSON).
    suggested_category: Mapped[Optional[str]] = mapped_column(Text)
    verdict: Mapped[Optional[str]] = mapped_column(Text)
    # pending, approved, rejected (approval is a later ticket).
    status: Mapped[str] = mapped_column(Text)
    decided_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
