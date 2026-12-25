"""The ledger seam: one interface for every ledger the pipeline writes to.

A ledger is a finance app that receives transactions (see GLOSSARY.md).
Every ledger write, every account and category list fetch, and the
duplicate check before a retried write go through a ``Ledger``; the
pipeline and the web pages never talk to a ledger's client directly.
Securo is the only ledger today (``app.securo.ledger``); a second ledger
implements the same protocol and registers a factory here.

Tests stand a stub in for Securo by replacing its factory in ``_registry``.
"""

from dataclasses import dataclass
from typing import Callable, Optional, Protocol

from app.rules.engine import Transaction

# The ledger key Securo is stored and looked up under.
SECURO = "securo"


class LedgerError(Exception):
    """A ledger call failed; the calling job's retry policy decides."""

    def __init__(self, message: str, payload: Optional[dict] = None):
        super().__init__(message)
        # Ledger answers can carry their own error detail; callers that need
        # it read .payload.
        self.payload = payload or {}


class LedgerAuthError(LedgerError):
    """The ledger refused the credentials. Retries cannot fix it."""

    # True only on the refusal that starts an auth episode: callers fire
    # the episode event on that one, so an episode notifies once.
    episode = False


@dataclass(frozen=True)
class WriteResult:
    """The ledger's ids for one ledger write: the transaction, and the
    transfer leg on the destination account for a transfer rule."""

    transaction_id: str
    transfer_leg_id: Optional[str] = None


class Ledger(Protocol):
    """What the pipeline needs from a ledger."""

    # The key the ledger is stored under, e.g. "securo".
    name: str
    # The owner-facing name, e.g. "Securo"; notifications quote it.
    label: str

    def accounts(self) -> tuple[list[dict], bool]:
        """The cached account list for the pickers; (accounts, available)."""
        ...

    def categories(self) -> tuple[list[dict], bool]:
        """The cached category list for the pickers; (categories, available)."""
        ...

    def reference_lists(self) -> tuple[list[dict], list[dict]]:
        """Live (categories, accounts) for an LLM prompt, uncached.

        Raises LedgerError, so the caller's retry policy sees the failure.
        """
        ...

    def transfer_category_id(self, categories: list[dict]) -> Optional[str]:
        """The category both legs of a transfer take, or None."""
        ...

    def write(
        self,
        transaction: Transaction,
        message_id: int,
        check_existing: bool,
        claimed: set,
    ) -> WriteResult:
        """Write one parsed SMS, adopting a copy an earlier attempt made.

        With ``check_existing`` the ledger first looks for this message's
        own transaction and adopts it instead of writing a duplicate; ids
        in ``claimed`` belong to other messages and are never adopted.
        Raises LedgerAuthError on refused credentials and LedgerError on
        any other failure.
        """
        ...


def stale_pick(picks: list[dict], available: bool, pick_id: str) -> bool:
    """True when a submitted pick is stale: the list is live and the id is
    not in it (an empty pick counts as stale). A route that treats an empty
    pick as valid checks for emptiness before calling."""
    return available and pick_id not in {p["id"] for p in picks}


def _securo() -> Ledger:
    # Imported here: the Securo client imports this module for its errors.
    from app.securo.ledger import SecuroLedger

    return SecuroLedger()


# One factory per ledger key; tests replace an entry to stub a ledger.
_registry: dict[str, Callable[[], Ledger]] = {SECURO: _securo}


def get(name: str) -> Ledger:
    """The ledger stored under ``name``."""
    return _registry[name]()
