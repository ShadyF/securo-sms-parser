"""The ledger seam: one interface for every ledger the pipeline writes to.

A ledger is a finance app that receives transactions (see GLOSSARY.md).
Every ledger write, every account and category list fetch, and the
duplicate check before a retried write go through a ``Ledger``; the
pipeline and the web pages never talk to a ledger's client directly.
Securo (``app.securo.ledger``) and Sure (``app.sure.ledger``) implement
the protocol and register a factory here. Either ledger may be
unconfigured; an unconfigured ledger answers its lists as unavailable and
is never called.

Tests stand a stub in for a ledger by replacing its factory in ``_registry``.
"""

from dataclasses import dataclass
from typing import Callable, Literal, Optional, Protocol

import app.config as config
from app.models import AppSetting, Rule
from app.rules.engine import Transaction

# The ledger keys each ledger is stored and looked up under, also in
# writes.ledger and payee_categories.ledger.
SECURO = "securo"
SURE = "sure"

# Every ledger in display order: the Settings table and per-ledger loops
# walk this tuple.
LEDGERS = (SECURO, SURE)

# The app_settings key that names the active ledger (ADR 0001).
ACTIVE_LEDGER_KEY = "active_ledger"


def resolve_active_ledger(stored: Optional[str], securo_set: bool, sure_set: bool) -> str:
    """The active ledger from the stored setting and which keys are set.

    With one key set, that ledger wins whatever is stored. With both (or
    neither) set, a stored ledger key wins; a missing or unknown value means
    Securo if its key is set, else Sure (data model decision, #26).
    """
    # One key set: that ledger is the only one that can take writes.
    if securo_set != sure_set:
        return SECURO if securo_set else SURE

    # Both or neither set: the owner's stored choice, then the default.
    if stored in LEDGERS:
        return stored
    return SECURO if securo_set else SURE


def active_ledger(session) -> str:
    """The active ledger: the stored setting resolved against the keys set."""
    row = session.get(AppSetting, ACTIVE_LEDGER_KEY)
    return resolve_active_ledger(
        row.value if row else None, config.securo_configured(), config.sure_configured()
    )


def can_switch(name: str) -> bool:
    """True when the owner may make ``name`` the active ledger: both keys
    are set, so it is not locked out (one key only) or unset."""
    return name in LEDGERS and configured(name) and all(configured(n) for n in LEDGERS)


def set_active_ledger(session, name: str) -> None:
    """Store the owner's active ledger; the next parsed SMS follows it.

    Raises ValueError for a ledger the owner cannot switch to, so a stale
    or forged form never stores a value the page would not offer.
    """
    # Only a ledger the Settings page offers may be stored.
    if not can_switch(name):
        raise ValueError(f"cannot make {name!r} the active ledger")

    # One row holds the choice: update it, or add it on the first switch.
    row = session.get(AppSetting, ACTIVE_LEDGER_KEY)
    if row is None:
        session.add(AppSetting(key=ACTIVE_LEDGER_KEY, value=name))
    else:
        row.value = name


def rules_without_account(session, name: str) -> list[Rule]:
    """Every rule with no account for ledger ``name``, in sender order.

    Their SMS are refused when ``name`` is the active ledger (No-account
    refusal), which is what the Settings switch warns about.
    """
    rules = session.query(Rule).order_by(Rule.sender, Rule.position, Rule.id).all()
    return [rule for rule in rules if rule.accounts_for(name)[0] is None]


class LedgerError(Exception):
    """A ledger call failed; the calling job's retry policy decides."""

    # Seconds the ledger asked the caller to wait before the next attempt
    # (Sure's 429 Retry-After); None means the normal backoff.
    retry_after: Optional[int] = None
    # The external id of a transfer leg this write already stored before
    # the failure; the dead letter warns that it may exist in the ledger.
    written_leg: Optional[str] = None

    def __init__(self, message: str, payload: Optional[dict] = None):
        super().__init__(message)
        # Ledger answers can carry their own error detail; callers that need
        # it read .payload.
        self.payload = payload or {}


class LedgerRejectedError(LedgerError):
    """The ledger refused the write as invalid (Rejected write): resending
    the same data cannot fix it, so the write dead-letters at once."""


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


def refuses_pick(name: str, kind: Literal["accounts", "categories"], pick_id: str) -> bool:
    """True when a save must refuse this pick for ledger ``name``.

    ``kind`` is "accounts" or "categories". An empty pick is the "no
    account" / "no category" choice and is never refused. Any other id must
    be in that ledger's live list (the cached list, as the picker showed
    it). A ledger with no keys set refuses every id, since nothing could
    have offered it; a configured ledger whose list cannot be read refuses
    nothing, as for Securo.
    """
    # A typo in kind would silently check the wrong list: fail loudly.
    if kind not in ("accounts", "categories"):
        raise ValueError(f"kind must be 'accounts' or 'categories', got {kind!r}")

    # The "no account" choice, then an unset ledger, need no list.
    if not pick_id:
        return False
    if not configured(name):
        return True

    # Everything else is checked against the ledger's live list.
    target = get(name)
    picks, available = target.accounts() if kind == "accounts" else target.categories()
    return stale_pick(picks, available, pick_id)


def configured(name: str) -> bool:
    """True when ledger ``name`` has its keys set in the environment."""
    return config.securo_configured() if name == SECURO else config.sure_configured()


def _securo() -> Ledger:
    # Imported here: the Securo client imports this module for its errors.
    from app.securo.ledger import SecuroLedger

    return SecuroLedger()


def _sure() -> Ledger:
    # Imported here for the same reason: the Sure client raises this
    # module's errors.
    from app.sure.ledger import SureLedger

    return SureLedger()


# One factory per ledger key; tests replace an entry to stub a ledger.
_registry: dict[str, Callable[[], Ledger]] = {SECURO: _securo, SURE: _sure}


def get(name: str) -> Ledger:
    """The ledger stored under ``name``."""
    return _registry[name]()
