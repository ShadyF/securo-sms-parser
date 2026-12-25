"""The category step (#21): one category per parsed SMS, not per rule.

After a rule matches, the SMS gets its category in this order:

1. A transfer never asks: both legs take Securo's "Transfers" category.
2. With the categorization switch on (Settings page): the payee memory,
   a payee categorized before; then one LLM call that picks a name from
   Securo's live category list. With the switch off, no category is set.

When none of them knows, the SMS is written with no category and the owner
sets it in Securo (owner decision). Every LLM pick is remembered for the
payee, so the same payee never needs a second call.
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


def remembered(session: Session, txn: Transaction) -> Optional[str]:
    """The category the payee memory holds for this transaction, if any."""
    key = payee_key(txn)
    if not key:
        return None
    row = session.query(PayeeCategory).filter(PayeeCategory.payee_key == key).one_or_none()
    return row.category_id if row else None


def remember(session: Session, txn: Transaction, category_id: str) -> None:
    """Store or replace the payee's category; the newest pick wins."""
    key = payee_key(txn)
    if not key or not category_id:
        return
    row = session.query(PayeeCategory).filter(PayeeCategory.payee_key == key).one_or_none()
    if row is None:
        session.add(PayeeCategory(payee_key=key, category_id=category_id))
    else:
        row.category_id = category_id


def _ask_llm(message, txn: Transaction, categories: list) -> Optional[str]:
    """The LLM's pick as a live category id; None when it cannot decide."""
    providers = config.llm_providers()
    if not providers:
        return None
    try:
        answer = llm.parse_answer(
            llm.chat(providers[0], llm.build_category_messages(message, txn, categories))
        )
    except llm.LlmError:
        # A failed call is the same as no fit: the write goes out without one.
        return None
    name = answer.get("category")
    return next((c["id"] for c in categories if c.get("name") == name), None)


def assign_category(session: Session, message, txn: Transaction) -> None:
    """Fill txn.category_id for one parsed SMS; it stays None when nothing fits."""
    # Securo is the only ledger today; its category list comes through the seam.
    target = ledger.get(ledger.SECURO)
    categories, available = target.categories()

    # A transfer moves money between the owner's accounts: both legs take
    # the ledger's transfer category (Securo's "Transfers"), if it has one.
    if txn.to_account_id:
        txn.category_id = target.transfer_category_id(categories)
        return

    # The switch off sets no categories at all: no payee memory, no LLM.
    if not categorization_enabled(session):
        return

    # Without the live list no pick can be checked: write with no category.
    if not available:
        return
    live = {c["id"] for c in categories}

    # The payee memory answers first; a category deleted in Securo is ignored.
    category_id = remembered(session, txn)
    if category_id not in live:
        category_id = _ask_llm(message, txn, categories)
        if category_id is None:
            return
        remember(session, txn, category_id)

    txn.category_id = category_id
