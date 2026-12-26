"""The category step (#21): one category per parsed SMS, not per rule.

After a rule matches, the SMS gets its category in this order:

1. A transfer never asks: on Securo both legs take the "Transfers"
   category; on Sure transfer legs take no category.
2. With the categorization switch on (Settings page): the ledger's payee
   memory, a payee categorized before; then one LLM call that picks a name
   from that ledger's live category list. With the switch off, no category
   is set.

Every step reads the ledger the write goes to (the active ledger for an
automatic write). When none of them knows, the SMS is written with no
category and the owner sets it in the ledger (owner decision). Every LLM pick is remembered for the
payee, so the same payee never needs a second call. The payee memory is kept
per ledger (#34): one ledger's memory never answers for the other.
"""

import re
from typing import Optional

from sqlalchemy.orm import Session

from app import ledger
import app.config as config
from app.models import AppSetting, PayeeCategory
from app.pipeline import llm
from app.rules.engine import Transaction
# Not called here; existing tests patch the picker lists through this name.
from app.securo import lists as securo_lists  # noqa: F401


# The app_settings key of the categorization switch; on by default.
LLM_SWITCH = "llm_categorize"

# Where a write's category came from (#44), stored on the write row: one
# LLM pick, the payee memory, the ledger's transfer rule, or no category.
SOURCE_LLM = "llm"
SOURCE_MEMORY = "memory"
SOURCE_TRANSFER = "transfer"
SOURCE_NONE = "none"


def unpicked_source(txn: Transaction) -> Optional[str]:
    """The source of a transaction the category step never saw: a transfer,
    or no category. None when it carries a category from elsewhere."""
    # A destination makes it a transfer; otherwise only an empty category
    # has a known source.
    if txn.to_account_id:
        return SOURCE_TRANSFER
    if txn.category_id is None:
        return SOURCE_NONE
    return None


def categorization_enabled(session: Session) -> bool:
    """True unless the owner turned categorization off."""
    row = session.get(AppSetting, LLM_SWITCH)
    return row is None or row.value != "off"


def set_categorization_enabled(session: Session, enabled: bool) -> None:
    """Store the owner's switch; the next parsed SMS follows it."""
    value = "on" if enabled else "off"
    row = session.get(AppSetting, LLM_SWITCH)
    if row is None:
        session.add(AppSetting(key=LLM_SWITCH, value=value))
    else:
        row.value = value


def payee_key(txn: Transaction) -> str:
    """The memory key: the payee, or the description when there is none."""
    return re.sub(r"\s+", " ", (txn.payee or txn.description or "")).strip().lower()


def _memory_row(session: Session, ledger_name: str, key: str) -> Optional[PayeeCategory]:
    """One ledger's payee memory row for a key, if it has one."""
    return (
        session.query(PayeeCategory)
        .filter(PayeeCategory.ledger == ledger_name, PayeeCategory.payee_key == key)
        .one_or_none()
    )


def remembered(
    session: Session, txn: Transaction, ledger_name: str = ledger.SECURO
) -> Optional[str]:
    """The category one ledger's payee memory holds for this transaction."""
    key = payee_key(txn)
    if not key:
        return None
    row = _memory_row(session, ledger_name, key)
    return row.category_id if row else None


def remember(
    session: Session, txn: Transaction, category_id: str, ledger_name: str = ledger.SECURO
) -> None:
    """Store or replace the payee's category in one ledger; the newest pick wins."""
    key = payee_key(txn)
    if not key or not category_id:
        return
    row = _memory_row(session, ledger_name, key)
    if row is None:
        session.add(PayeeCategory(ledger=ledger_name, payee_key=key, category_id=category_id))
    else:
        row.category_id = category_id


def _ask_llm(message, txn: Transaction, categories: list, ledger_label: str) -> Optional[str]:
    """The LLM's pick as a live category id; None when it cannot decide."""
    providers = config.llm_providers()
    if not providers:
        return None
    try:
        answer = llm.parse_answer(
            llm.chat(
                providers[0],
                llm.build_category_messages(message, txn, categories, ledger_label),
            )
        )
    except llm.LlmError:
        # A failed call is the same as no fit: the write goes out without one.
        return None
    name = answer.get("category")
    return next((c["id"] for c in categories if c.get("name") == name), None)


def remembered_category(
    session: Session, txn: Transaction, ledger_name: str
) -> tuple[Optional[str], str]:
    """The category a write takes again on an Inbox retry (#39), or None,
    with its source (#44).

    The same order as assign_category, without the LLM pick: the retry runs
    from an owner click, not the worker. A remembered category that left
    the ledger's live list is dropped, since a deleted category is a common
    reason the ledger rejected the write.
    """
    # A transfer takes the ledger's transfer category, as at parse time.
    target = ledger.get(ledger_name)
    if txn.to_account_id:
        return target.transfer_category_id(target.categories()[0]), SOURCE_TRANSFER

    # The switch off sets no categories at all.
    if not categorization_enabled(session):
        return None, SOURCE_NONE
    categories, available = target.categories()

    # The payee memory answers, checked against the live list when it reads.
    category_id = remembered(session, txn, target.name)
    if available and category_id not in {c["id"] for c in categories}:
        return None, SOURCE_NONE
    return category_id, SOURCE_MEMORY if category_id else SOURCE_NONE


def assign_category(
    session: Session, message, txn: Transaction, ledger_name: str = ledger.SECURO
) -> None:
    """Fill txn.category_id for one parsed SMS in one ledger; it stays None
    when nothing fits. txn.category_source records which step answered."""
    # Until a step answers, there is no category and no source.
    txn.category_id = None
    txn.category_source = SOURCE_NONE

    # The ledger the write goes to answers with its own category list.
    target = ledger.get(ledger_name)
    categories, available = target.categories()

    # A transfer moves money between the owner's accounts: both legs take
    # the ledger's transfer category (Securo's "Transfers"; Sure has none).
    if txn.to_account_id:
        txn.category_id = target.transfer_category_id(categories)
        txn.category_source = SOURCE_TRANSFER
        return

    # The switch off sets no categories at all: no payee memory, no LLM.
    if not categorization_enabled(session):
        return

    # Without the live list no pick can be checked: write with no category.
    if not available:
        return
    live = {c["id"] for c in categories}

    # That ledger's payee memory answers first; a category deleted in the
    # ledger is ignored. Then one LLM pick from that ledger's list.
    category_id = remembered(session, txn, target.name)
    source = SOURCE_MEMORY
    if category_id not in live:
        category_id = _ask_llm(message, txn, categories, target.label)
        if category_id is None:
            return
        remember(session, txn, category_id, target.name)
        source = SOURCE_LLM

    txn.category_id = category_id
    txn.category_source = source
