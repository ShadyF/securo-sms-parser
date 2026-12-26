"""ORM models for the pipeline tables. The migrations own the schema.

Status columns are free text: later tickets add statuses without migrations.
"""

import hashlib
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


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
    # The pipeline stage only (ADR 0001): accepted, duplicate, parsed,
    # suggestion, rejected, unparsed, skipped_declined. Whether the SMS is
    # written is per ledger and lives on its writes rows.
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
    # One account and one transfer destination per ledger (#34), all
    # optional: a rule with no account for a ledger cannot be written there.
    # Ledger account ids are never literals in code or docs.
    securo_account_id: Mapped[Optional[str]] = mapped_column(Text)
    securo_to_account_id: Mapped[Optional[str]] = mapped_column(Text)
    sure_account_id: Mapped[Optional[str]] = mapped_column(Text)
    sure_to_account_id: Mapped[Optional[str]] = mapped_column(Text)
    # Transfer rule (#21): the SMS moves money between two of the owner's
    # accounts, so each ledger also needs a destination for the second leg.
    is_transfer: Mapped[bool] = mapped_column(Boolean, default=False)
    # Informational metadata only (spec #11); not used by write logic.
    account_currency: Mapped[Optional[str]] = mapped_column(Text)

    def accounts_for(self, ledger: str) -> tuple[Optional[str], Optional[str]]:
        """This rule's (account, destination) in one ledger.

        A plain rule has no destination. A transfer rule without both
        accounts for a ledger has no account for it (GLOSSARY: Transfer
        rule), so both come back None.
        """
        # A plain rule needs only its account in this ledger.
        account = getattr(self, f"{ledger}_account_id") or None
        if not self.is_transfer:
            return account, None

        # A transfer needs both legs' accounts, or it has none here.
        destination = getattr(self, f"{ledger}_to_account_id") or None
        if account is None or destination is None:
            return None, None
        return account, destination


class ParsedTransaction(Base):
    """What a parse extracted from one SMS (ADR 0001), shared by every
    ledger write of that SMS. It holds no account or category: those
    differ per ledger and live on the writes rows."""

    __tablename__ = "parsed_transactions"

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"), unique=True)
    # A deleted rule nulls the pointer; the parsed transaction still stands.
    rule_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("rules.id", ondelete="SET NULL")
    )
    # outflow or inflow; each ledger maps it to its own direction at send time.
    type: Mapped[str] = mapped_column(Text)
    date: Mapped[str] = mapped_column(Text)  # YYYY-MM-DD
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    currency: Mapped[Optional[str]] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    payee: Mapped[Optional[str]] = mapped_column(Text)


class Write(Base):
    """One ledger write (ADR 0001): one SMS sent to one ledger."""

    __tablename__ = "writes"
    __table_args__ = (
        # An SMS has at most one ledger write per ledger.
        UniqueConstraint("message_id", "ledger", name="uq_writes_message_ledger"),
        # Adoption must never claim a ledger id another message already
        # recorded in the same ledger.
        Index("uq_writes_ledger_transaction_id", "ledger", "ledger_transaction_id", unique=True),
        Index("uq_writes_ledger_transfer_leg_id", "ledger", "ledger_transfer_leg_id", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"))
    # The ledger key, e.g. "securo" or "sure" (app.ledger).
    ledger: Mapped[str] = mapped_column(Text)
    # The ledger fields, fixed when the write is requested: a retry resends
    # them, so editing a rule later cannot change what a retry writes.
    account_id: Mapped[Optional[str]] = mapped_column(Text)
    # A transfer rule's destination account in this ledger (#21).
    to_account_id: Mapped[Optional[str]] = mapped_column(Text)
    # This SMS's category in this ledger (#21): from that ledger's payee
    # memory or the LLM. Null when nothing fits.
    category_id: Mapped[Optional[str]] = mapped_column(Text)
    # Where that category came from (#44): llm | memory | transfer | none
    # (app.pipeline.categorize). Null on rows written before it was stored.
    category_source: Mapped[Optional[str]] = mapped_column(Text)
    # The ledger's id for the transaction, and for a transfer's second leg.
    ledger_transaction_id: Mapped[Optional[str]] = mapped_column(Text)
    ledger_transfer_leg_id: Mapped[Optional[str]] = mapped_column(Text)
    # pending, succeeded, dead, discarded (owner discard, #19).
    status: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    # The failure class (#7): auth | timeout | no_transaction | no_account |
    # other. The queue and token screens query this column instead of
    # scanning text.
    error_kind: Mapped[Optional[str]] = mapped_column(Text)

    # The SMS's parsed transaction, shared with its other ledger writes;
    # None for legacy rows stored before the parse was kept.
    parsed: Mapped[Optional[ParsedTransaction]] = relationship(
        primaryjoin="Write.message_id == foreign(ParsedTransaction.message_id)",
        viewonly=True,
        uselist=False,
    )


class AppSetting(Base):
    """An owner setting flipped in the app; a missing row means the default."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class PayeeCategory(Base):
    """Payee memory (#21): the category a payee's SMS gets without asking.

    Kept per ledger (#34): one ledger's memory never answers for the other.
    """

    __tablename__ = "payee_categories"
    __table_args__ = (
        UniqueConstraint("ledger", "payee_key", name="uq_payee_categories_ledger_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # The ledger key whose category ids this row holds.
    ledger: Mapped[str] = mapped_column(Text)
    # The payee (or description) lowercased with spaces collapsed.
    payee_key: Mapped[str] = mapped_column(Text)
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
    # The ledger whose lists the parse read when it failed (#39): an auth
    # failure waits on that ledger's episode. Null means Securo.
    ledger: Mapped[Optional[str]] = mapped_column(Text)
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
