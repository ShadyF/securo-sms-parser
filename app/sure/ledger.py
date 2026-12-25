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
- Transfers: a transfer rule writes two mirrored, unlinked legs
  (``transfer_legs``, spec §3); the owner confirms the pair in Sure.
"""

from decimal import Decimal
from typing import Optional

from app.ledger import SURE, LedgerError, WriteResult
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

    The transfer legs (``transfer_legs``) build on this payload with their
    own account, direction and external id.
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


def transfer_legs(transaction: Transaction, message_id: int) -> tuple[dict, dict]:
    """The two mirrored creates of a transfer rule: (account leg, destination leg).

    The account leg sits on the rule's Sure account under ``sms-<id>``; the
    destination leg sits on its destination under ``sms-<id>:to``. Both
    carry the same amount, currency, date and name with opposite direction:
    an outflow rule's account leg is the outgoing one (expense, positive),
    and an inflow rule swaps them. Sure auto-matches exactly this opposite
    pair, and the owner confirms the transfer in Sure (Transfer rules on
    Sure, #28). Neither leg takes a category, and the app makes no link call.
    """
    # The account leg is the plain create for this SMS, minus any category.
    account_leg = create_fields(transaction, message_id)
    account_leg.pop("category_id", None)

    # The destination leg mirrors it on the other account, in the opposite
    # direction, under its own dedupe key.
    destination_leg = dict(
        account_leg,
        account_id=transaction.to_account_id,
        amount=-account_leg["amount"],
        nature="income" if account_leg["nature"] == "expense" else "expense",
        external_id=f"{external_id(message_id)}:to",
    )
    return account_leg, destination_leg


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
        client = lists.client()

        # A transfer rule writes both legs as one ledger write (spec §3). The
        # legs go one after the other; a failure on either raises, so the
        # row stays unwritten and the retry resends both. Each leg's own
        # external_id answers the copy an earlier attempt stored, so nothing
        # doubles.
        if transaction.to_account_id:
            account_leg, destination_leg = transfer_legs(transaction, message_id)
            first = client.create_transaction(account_leg)

            # The account leg is stored now: a failed destination leg names
            # it, so the dead letter can warn that it exists in Sure (#39).
            try:
                second = client.create_transaction(destination_leg)
            except LedgerError as exc:
                exc.written_leg = account_leg["external_id"]
                raise
            return WriteResult(str(first["id"]), str(second["id"]))

        # One create; a repeat answers the transaction an earlier attempt made.
        created = client.create_transaction(create_fields(transaction, message_id))
        return WriteResult(str(created["id"]))
