"""Sure as a ledger: the Sure side of the ledger seam (app.ledger).

The picker lists come from app.sure.lists (every page, cached in-process);
the LLM reference lists read Sure live. Sure transfers never take a
category, so there is no transfer category.

Writes go to POST /api/v1/transactions (spec §1, Sure API fit #23):

- Sign: Sure stores money out as a positive amount and money in as a
  negative one. Every write sends the direction as ``nature`` (the field
  the REST create permits; ``income``/``expense``) and also signs the
  amount Sure's way, so a missing or ignored direction still lands right.
- Dedupe: ``external_id = sms-<message id>`` plus a fixed ``source``. Sure
  answers a repeat with the transaction it already stored, so a retry after
  a timeout adopts the first copy and never needs a list-and-match check.
"""

from decimal import Decimal
from typing import Optional

from app.ledger import SURE, WriteResult
from app.rules.engine import Transaction
from app.sure import lists

# The fixed source every write carries; Sure dedupes on (account,
# external_id, source), so it must never change between releases.
SOURCE = "securo-sms-parser"


def external_id(message_id: int) -> str:
    """The dedupe key of one SMS's transaction in Sure."""
    return f"sms-{message_id}"


def signed_amount(transaction: Transaction) -> Decimal:
    """The amount in Sure's sign: positive = expense, negative = income.

    The parsed type decides the sign; the parsed amount's own sign never
    does, so a refund parsed as a negative inflow still goes in negative.
    """
    magnitude = abs(transaction.amount)
    return magnitude if transaction.type == "outflow" else -magnitude


def nature(transaction: Transaction) -> str:
    """The explicit direction Sure's create reads before the amount's sign."""
    return "expense" if transaction.type == "outflow" else "income"


def create_fields(transaction: Transaction, message_id: int) -> dict:
    """The ``transaction`` object of one Sure create for this SMS.

    The transfer legs (#38) build on this payload with their own account,
    direction and external id.
    """
    # The required fields: account, date, the signed amount with its
    # explicit direction, and the payee text as Sure's name. Money becomes
    # the wire format here and nowhere else (#10).
    fields = {
        "account_id": transaction.account_id,
        "date": transaction.date,
        "amount": float(signed_amount(transaction)),
        "nature": nature(transaction),
        "name": transaction.payee or transaction.description,
        "external_id": external_id(message_id),
        "source": SOURCE,
    }

    # The SMS's own description goes to the notes when it adds anything
    # beyond the payee name.
    if transaction.description and transaction.description != fields["name"]:
        fields["notes"] = transaction.description

    # The currency rides along exactly as captured; without one Sure takes
    # the family currency.
    if transaction.currency:
        fields["currency"] = transaction.currency

    # This SMS's category in Sure, from the category step.
    if transaction.category_id:
        fields["category_id"] = transaction.category_id
    return fields


class SureLedger:
    """Sure behind the Ledger protocol; one instance per job or request."""

    name = SURE
    label = "Sure"

    def accounts(self) -> tuple[list[dict], bool]:
        # Looked up on the module at call time, so a patched list answers.
        return lists.accounts()

    def categories(self) -> tuple[list[dict], bool]:
        return lists.categories()

    def reference_lists(self) -> tuple[list[dict], list[dict]]:
        # The LLM prompt reads both lists live, past the picker cache, so a
        # Sure failure reaches the parse job's retry policy.
        client = lists.client()
        return client.categories(), client.accounts()

    def transfer_category_id(self, categories: list[dict]) -> Optional[str]:
        # Sure transfer legs never take a category (spec §3).
        return None

    def write(
        self,
        transaction: Transaction,
        message_id: int,
        check_existing: bool,
        claimed: set,
    ) -> WriteResult:
        # Sure's external_id dedupe replaces the adopt check: every attempt
        # sends the same key and gets the one stored copy back, so
        # check_existing and claimed are not needed here.
        # shortcut: transfer rules write two mirrored legs with #38; until
        # then a Sure transfer write dead-letters at once, sending nothing.
        if transaction.to_account_id:
            raise NotImplementedError("Sure transfer legs arrive with #38")

        # One create; a repeat answers the transaction an earlier attempt made.
        created = lists.client().create_transaction(create_fields(transaction, message_id))
        return WriteResult(str(created["id"]))
