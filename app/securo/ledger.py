"""Securo as a ledger: the Securo side of the ledger seam (app.ledger).

Writes go through Securo's MCP tools: create the transaction, link its payee,
and for a transfer rule write the opposite leg and link the pair. The
duplicate check before a retried write (adopt) matches on the message tag
in the notes. The picker lists come from app.securo.lists.
"""

import re
from typing import Optional

from app.ledger import SECURO, WriteResult
from app.rules.engine import Transaction
from app.securo import lists
from app.securo.mcp import McpClient, McpError

# The adopt tag every create carries (#9): the retry's duplicate check matches
# on this tag only, so a hand-entered look-alike transaction is never claimed.
TAG_PREFIX = "securo-sms-parser:"


def tag_in_notes(notes: Optional[str], tag: str) -> bool:
    """The tag matches as a whole token inside the notes (#5).

    The owner may append FX details around the tag, so exact equality is
    wrong; a token boundary keeps ":1" from matching ":12".
    """
    return re.search(rf"(?:^|\s){re.escape(tag)}(?:\s|$)", notes or "") is not None


class SecuroLedger:
    """Securo behind the Ledger protocol; one instance per job or request."""

    name = SECURO
    label = "Securo"

    def accounts(self) -> tuple[list[dict], bool]:
        # Looked up on the module at call time, so a patched list answers.
        return lists.accounts()

    def categories(self) -> tuple[list[dict], bool]:
        return lists.categories()

    def reference_lists(self) -> tuple[list[dict], list[dict]]:
        # The LLM prompt reads both lists live, past the picker cache, so a
        # Securo failure reaches the parse job's retry policy.
        client = lists.client()
        categories = client.call_tool("list_categories", {}).get("items") or []
        accounts = client.call_tool("list_accounts", {}).get("items") or []
        return categories, accounts

    def transfer_category_id(self, categories: list[dict]) -> Optional[str]:
        # Both legs take the "Transfers" category when Securo has one, as
        # the imported transfers do.
        return next(
            (c["id"] for c in categories if str(c.get("name", "")).lower() == "transfers"),
            None,
        )

    def write(
        self,
        transaction: Transaction,
        message_id: int,
        check_existing: bool,
        claimed: set,
    ) -> WriteResult:
        # One client serves every call of this write.
        client = lists.client()

        # The rule's account gets this SMS's transaction, adopted when an
        # earlier attempt already created it.
        txn_id = _deliver(
            client,
            transaction,
            _create_payload(transaction, message_id),
            check_existing,
            claimed,
        )

        # A transfer rule (#21) also writes the opposite leg on the
        # destination account and links the two as one transfer.
        leg_id = None
        if transaction.to_account_id:
            leg_id = _deliver_transfer_leg(
                client, transaction, message_id, txn_id, check_existing, claimed
            )
        return WriteResult(txn_id, leg_id)


def _create_payload(transaction: Transaction, message_id: int) -> dict:
    # Securo's propose_create_transaction: amount is always positive, the
    # direction comes from type; the rule's outflow/inflow maps to Securo's
    # debit/credit. The currency rides along exactly as captured. Money
    # converts to the wire format here and nowhere else (#10). The notes tag
    # lets the adopt check find this message's own transaction (#9).
    payload = {
        "description": transaction.description,
        "amount": float(abs(transaction.amount)),
        "type": "debit" if transaction.type == "outflow" else "credit",
        "account_id": transaction.account_id,
        "date": transaction.date,
        "apply": True,
        # The tag is the notes value this create writes; an owner who appends
        # FX details later keeps them, and the token match still finds the
        # tag (#5).
        "notes": f"{TAG_PREFIX}{message_id}",
    }
    if transaction.currency:
        payload["currency"] = transaction.currency
    # This SMS's category (#21), from the category step.
    if transaction.category_id:
        payload["category_id"] = transaction.category_id
    return payload


def _deliver_transfer_leg(
    client: McpClient,
    transaction: Transaction,
    message_id: int,
    first_id: str,
    check_existing: bool,
    claimed: set,
) -> str:
    """Write the transfer's opposite leg, then link both legs in Securo.

    The leg carries its own notes tag, so a retry adopts it like the first
    leg instead of creating a second copy.
    """
    # The mirror of the first leg: same money and date, opposite direction,
    # on the destination account, with the first leg's category.
    leg = Transaction(
        account_id=transaction.to_account_id,
        type="inflow" if transaction.type == "outflow" else "outflow",
        date=transaction.date,
        amount=transaction.amount,
        currency=transaction.currency,
        description=transaction.description,
        payee=transaction.payee,
        category_id=transaction.category_id,
    )
    payload = _create_payload(leg, message_id)
    payload["notes"] = f"{TAG_PREFIX}{message_id}:to"
    leg_id = _deliver(client, leg, payload, check_existing, claimed)

    # A retry may follow a successful link: Securo reports an existing pair
    # through the candidates call, so the link runs only once.
    if check_existing:
        found = client.call_tool("list_transfer_candidates", {"transaction_id": first_id})
        if isinstance(found, dict) and found.get("linked"):
            return leg_id
    client.call_tool(
        "propose_link_transfer", {"transaction_ids": [first_id, leg_id], "apply": True}
    )
    return leg_id


def _deliver(
    client: McpClient,
    transaction: Transaction,
    payload: dict,
    check_existing: bool,
    claimed: set,
) -> str:
    if check_existing:
        # A prior attempt may have created the row (timeout, crash, or a later
        # step failing). Look for an existing transaction and adopt it instead
        # of duplicating (spec #11 idempotency). The adopt check matches on
        # the message tag only (#9), so a hand-entered look-alike row is
        # never claimed; ids other write rows recorded are skipped.
        args = {
            "account_ids": [payload["account_id"]],
            "from_date": payload["date"],
            "to_date": payload["date"],
            "tx_type": payload["type"],
            "limit": 50,
        }
        if payload.get("currency"):
            args["currency"] = payload["currency"]
        found = client.call_tool("list_transactions", args).get("items") or []
        tag = payload["notes"]
        matching = [
            txn
            for txn in found
            if tag_in_notes(txn.get("notes"), tag)
            and str(txn["id"]) not in claimed
        ]
        if matching:
            txn_id = str(matching[0]["id"])
            _link_payee(client, txn_id, transaction.payee)
            return txn_id

    txn_id = str(client.call_tool("propose_create_transaction", payload)["id"])
    _link_payee(client, txn_id, transaction.payee)
    return txn_id


def _find_payee_id(client: McpClient, payee: str) -> Optional[str]:
    # list_payees answers {items: [{id, name}, ...]}.
    items = client.call_tool("list_payees", {}).get("items") or []
    return next(
        (
            str(p["id"])
            for p in items
            if str(p.get("name", "")).lower() == payee.lower()
        ),
        None,
    )


def _link_payee(client: McpClient, txn_id: str, payee: Optional[str]) -> None:
    # Payee: check list_payees, create when missing, link via
    # propose_update_transaction (payee_id) after creation.
    if not payee:
        return
    payee_id = _find_payee_id(client, payee)
    if payee_id is None:
        try:
            created = client.call_tool(
                "propose_create_payee", {"name": payee, "apply": True}
            )
            payee_id = str(created["payee"]["id"])
        except McpError as exc:
            if exc.payload.get("error") != "duplicate_payee_name":
                raise
            # Another caller created it in the meantime: re-list.
            payee_id = _find_payee_id(client, payee)
    client.call_tool(
        "propose_update_transaction",
        {"transaction_id": txn_id, "payee_id": payee_id, "apply": True},
    )
