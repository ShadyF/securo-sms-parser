"""Sure as a ledger: the Sure side of the ledger seam (app.ledger).

The picker lists come from app.sure.lists (every page, cached in-process);
the LLM reference lists read Sure live. Sure transfers never take a
category, so there is no transfer category. Writes to Sure (POST
/api/v1/transactions) arrive with the Sure auto-write ticket (#37).
"""

from typing import Optional

from app.ledger import SURE, WriteResult
from app.rules.engine import Transaction
from app.sure import lists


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
        # Nothing routes a write to Sure yet: the active ledger and the
        # per-ledger write rows arrive with #34 and #37.
        raise NotImplementedError("Sure writes arrive with #37")
