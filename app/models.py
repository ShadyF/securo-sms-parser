"""ORM models for the pipeline tables. Migrations 0002-0004 own the schema.

Status columns are free text: later tickets add statuses without migrations.
"""

import hashlib
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def hash_body(body: str) -> str:
    """Hex SHA-256 of the SMS text: the Duplicate key (migration 0009)."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _default_body_hash(context) -> str:
    # Fill the hash from the row's own body, so every insert path gets one.
    return hash_body(context.get_current_parameters()["body"])


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    sender: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    # Hex SHA-256 of the body; a matching hash makes a forward a Duplicate.
    body_hash: Mapped[str] = mapped_column(Text, index=True, default=_default_body_hash)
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
    # Transfer rule (#21): the owner's other Securo account that receives the
    # opposite leg. Null means a plain rule; set means the rule is a transfer.
    to_account_id: Mapped[Optional[str]] = mapped_column(Text)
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
    # The transaction the parse step stored (#8): a retry resends exactly
    # this data, so editing a rule later cannot change what a retry writes.
    # A deleted rule nulls the pointer; the stored transaction still stands.
    rule_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("rules.id", ondelete="SET NULL")
    )
    txn_account_id: Mapped[Optional[str]] = mapped_column(Text)
    # outflow or inflow; the write job maps it to debit/credit at send time.
    txn_type: Mapped[Optional[str]] = mapped_column(Text)
    txn_date: Mapped[Optional[str]] = mapped_column(Text)  # YYYY-MM-DD
    txn_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2))
    txn_currency: Mapped[Optional[str]] = mapped_column(Text)
    txn_description: Mapped[Optional[str]] = mapped_column(Text)
    txn_payee: Mapped[Optional[str]] = mapped_column(Text)
    # This SMS's category (#21): from the payee memory or the LLM. Null when
    # nothing fits; the owner then sets it in Securo.
    txn_category_id: Mapped[Optional[str]] = mapped_column(Text)
    # A transfer rule's destination account, snapshot with the rest (#21).
    txn_to_account_id: Mapped[Optional[str]] = mapped_column(Text)
    securo_transaction_id: Mapped[Optional[str]] = mapped_column(Text)
    # The transfer's second leg in Securo, on the destination account.
    securo_transfer_leg_id: Mapped[Optional[str]] = mapped_column(Text)
    # pending, succeeded, dead, discarded (owner discard, #19).
    status: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    # The failure class (#7): auth | timeout | no_transaction | other. The
    # queue and token screens query this column instead of scanning text.
    error_kind: Mapped[Optional[str]] = mapped_column(Text)


class AppSetting(Base):
    """An owner setting flipped in the app; a missing row means the default."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class PayeeCategory(Base):
    """Payee memory (#21): the category a payee's SMS gets without asking."""

    __tablename__ = "payee_categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    # The payee (or description) lowercased with spaces collapsed.
    payee_key: Mapped[str] = mapped_column(Text, unique=True)
    category_id: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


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
    # The failure class (#7): auth | timeout | no_provider | other.
    error_kind: Mapped[Optional[str]] = mapped_column(Text)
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
