"""Queue building (#18, extended by #19): every item waiting on the owner.

Dead letters and jobs still retrying come from the writes and llm_parses
tables; unparsed SMS from messages whose parse produced nothing; pending
suggestions from the inbox. One row per waiting item, newest first; the token
row is a condition pinned above the items. Deep links: s|w|p|u plus the id.
"""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import or_

from app import ledger
from app.pipeline import auth_episode
from app.pipeline import jobs
from app.pipeline import no_account
from app.pipeline import notify
from app.web.inbox import keys
from app.pipeline.llm import rule_type_for
from app.models import LlmParse, Message, Suggestion, Write
from app.rules.validation import validate_regex_with_hint
from app.rules.engine import trial

# Queue kinds (#19): one label and tone per exception kind, shared by the row
# and its badges. The token row is a condition pinned above the items.
KINDS = {
    "dead": ("DEAD LETTER", "bad"),
    "retrying": ("RETRYING", "amb"),
    "unparsed": ("UNPARSED SMS", "mut"),
    "suggestion": ("SUGGESTION", "amb"),
}

# The failure kinds that dead-letter on the first attempt: their row says
# "stopped at once" instead of an attempt count (#39).
STOPPED_AT_ONCE = ("auth", "rejected", "no_account", "no_transaction")


def ledger_label(name: str) -> str:
    """The owner-facing name of a ledger key, e.g. "Sure"."""
    return ledger.get(name).label


# The verdict badges and their one-line explanations (design: amber / blue).
VERDICTS = {
    "format_variation": ("Format variation", "amb"),
    "new": ("New", "blu"),
}
VERDICT_FALLBACK = ("Suggested", "amb")


def _age(received_at: datetime) -> str:
    """The queue row's age: minutes, hours, or days since receipt."""
    seconds = max((datetime.now(timezone.utc) - received_at).total_seconds(), 0)
    if seconds < 3600:
        return f"{max(int(seconds // 60), 1)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def money(txn, refund: bool = False) -> str:
    """The captured amount as it shows: two decimals plus the currency.

    A refund reads as money in: the display drops a minus the SMS may carry
    (owner decision #19). The write itself keeps the captured value.
    """
    shown = abs(txn.amount) if refund else txn.amount
    amount = f"{shown:.2f}"
    return f"{amount} {txn.currency}" if txn.currency else amount


def items(session) -> list[dict]:
    """Every item waiting on the owner, newest message first (#19).

    Each row carries its deep-link key, partial route, kind label and tone,
    age, and one-line summary; a matching suggestion also carries the amount
    for the row's money span.
    """
    writes = [
        w
        for w in session.query(Write).filter(Write.status.in_(("dead", "pending"))).all()
        if w.status == "dead" or (w.attempts >= 1 and w.last_error)
    ]
    # Dead letters carry the explicit status; retrying rows carry none.
    parses = session.query(LlmParse).filter(
        or_(LlmParse.status.is_(None), LlmParse.status == "dead")
    ).all()
    parse_by_message = {p.message_id: p for p in parses}
    suggestion_rows = (
        session.query(Suggestion, Message)
        .join(LlmParse, Suggestion.parse_id == LlmParse.id)
        .join(Message, LlmParse.message_id == Message.id)
        .filter(Suggestion.status == "pending")
        .all()
    )
    unparsed = session.query(Message).filter(Message.status == "unparsed").all()

    # The messages behind the waiting rows, fetched once for the ages.
    msg_ids = {w.message_id for w in writes} | {p.message_id for p in parses}
    msg_ids |= {m.id for m in unparsed}
    msg_ids |= {m.id for _, m in suggestion_rows}
    messages = (
        {m.id: m for m in session.query(Message).filter(Message.id.in_(msg_ids)).all()}
        if msg_ids
        else {}
    )

    # A no-account refusal of a living rule waits in its rule's pinned row
    # (#40), not as a row of its own.
    grouped = no_account.grouped_write_ids(session)

    items = []
    for write in writes:
        message = messages.get(write.message_id)
        if message is None or write.id in grouped:
            continue
        # Every write row names its ledger (#39), e.g. "Sure write · …".
        job = f"{ledger_label(write.ledger)} write"
        if write.status == "dead":
            reason = notify.reason_class(write.last_error, write.error_kind)
            if write.error_kind in STOPPED_AT_ONCE:
                summary = f"{job} · {reason} · stopped at once"
            else:
                summary = (
                    f"{job} · {jobs.MAX_ATTEMPTS} of {jobs.MAX_ATTEMPTS} attempts · {reason}"
                )
            kind_key = "dead"
        else:
            summary = f"{job} · attempt {write.attempts} of {jobs.MAX_ATTEMPTS}"
            kind_key = "retrying"
        items.append(
            {
                "key": keys.write_key(write.id),
                "kind_key": kind_key,
                "kind": KINDS[kind_key][0],
                "tone": KINDS[kind_key][1],
                "sender": message.sender,
                "age": _age(message.received_at),
                "summary": summary,
                "route": f"/dead-letters/writes/{write.id}",
                "sort": (message.received_at, message.id),
            }
        )
    for parse in parses:
        message = messages.get(parse.message_id)
        if message is None:
            continue
        if jobs.parse_dead_letter(parse):
            if parse.error_kind == "auth":
                # The refusal came from the ledger whose lists the parse read.
                reason = notify.reason_class(parse.last_error, parse.error_kind)
                summary = (
                    f"LLM parse · {ledger_label(parse.ledger or ledger.SECURO)} {reason}"
                    " · stopped at once"
                )
            elif parse.error_kind == "no_provider":
                summary = "LLM parse · not configured"
            else:
                reason = notify.reason_class(parse.last_error, parse.error_kind)
                summary = (
                    f"LLM parse · {jobs.MAX_ATTEMPTS} of {jobs.MAX_ATTEMPTS} attempts · {reason}"
                )
            kind = "dead"
        elif parse.last_error:
            # Attempts left: RQ still retries the job (owner decision: show it).
            summary = f"LLM parse · attempt {parse.attempts} of {jobs.MAX_ATTEMPTS}"
            kind = "retrying"
        else:
            # No error: the message row (unparsed) or the suggestion row covers it.
            continue
        items.append(
            {
                "key": keys.parse_key(parse.id),
                "kind_key": kind,
                "kind": KINDS[kind][0],
                "tone": KINDS[kind][1],
                "sender": message.sender,
                "age": _age(message.received_at),
                "summary": summary,
                "route": f"/dead-letters/parses/{parse.id}",
                "sort": (message.received_at, message.id),
            }
        )
    for message in unparsed:
        parse = parse_by_message.get(message.id)
        if parse is None or jobs.parse_dead_letter(parse) or parse.last_error:
            continue
        items.append(
            {
                "key": keys.unparsed_key(message.id),
                "kind_key": "unparsed",
                "kind": KINDS["unparsed"][0],
                "tone": KINDS["unparsed"][1],
                "sender": message.sender,
                "age": _age(message.received_at),
                "summary": "No rule matched · the LLM could not parse it",
                "body": message.body,
                "dismiss_url": f"/unparsed/{message.id}/dismiss",
                "route": f"/unparsed/{message.id}",
                "sort": (message.received_at, message.id),
            }
        )
    for suggestion, message in suggestion_rows:
        label, _ = VERDICTS.get(suggestion.verdict, VERDICT_FALLBACK)
        regex = suggestion.proposed_regex or ""
        refund = suggestion.suggested_type == "refund"
        amount = None
        if validate_regex_with_hint(regex)[0] is not None:
            summary = f"{label} · regex fails validation"
        else:
            txn = trial(
                regex, rule_type_for(suggestion.suggested_type),
                suggestion.suggested_account_id or "", message.body,
                received_at=message.received_at,
            ).transaction
            if txn is None:
                summary = f"{label} · no match"
            else:
                # The write is a positive credit; the engine never writes
                # negative. The row shows the amount on its own line.
                summary = f"{label} · refund" if refund else label
                amount = money(txn, refund)
        items.append(
            {
                "key": keys.suggestion_key(suggestion.id),
                "kind_key": "suggestion",
                "kind": KINDS["suggestion"][0],
                "tone": KINDS["suggestion"][1],
                "sender": message.sender,
                "age": _age(message.received_at),
                "summary": summary,
                "amount": amount,
                "route": f"/suggestions/{suggestion.id}",
                "sort": (message.received_at, message.id),
            }
        )
    items.sort(key=lambda item: item["sort"], reverse=True)
    return items


# The pinned row's name, kind label and reason per ledger (#39): Securo's
# keeps the token row's words from #19.
CONDITION_TEXT = {
    ledger.SECURO: ("Securo token", "TOKEN EXPIRED", "MCP 401"),
    ledger.SURE: ("Sure API key", "KEY REFUSED", "Sure key refused"),
}


def auth_conditions(session) -> list[dict]:
    """One pinned row per ledger whose auth episode stands, in ledger order,
    each with its key and waiter count."""
    rows = []
    for name in ledger.LEDGERS:
        # A ledger without an episode pins nothing.
        first = auth_episode.started(name)
        if first is None:
            continue

        # The row counts the jobs that wait on this ledger's episode.
        writes, parses = auth_episode.waiters(session, name)
        waiters = len(writes) + len(parses)
        plural = waiters != 1
        title, kind, reason = CONDITION_TEXT[name]
        rows.append(
            {
                "key": keys.auth_key(name),
                "ledger": name,
                "route": keys.auth_route(name),
                "title": title,
                "kind": kind,
                "reason": reason,
                "age": _age(first),
                "summary": (
                    f"{waiters} dead letter{'s' if plural else ''} wait{'' if plural else 's'} on it"
                ),
                "waiters": waiters,
                "icon": "#i-key",
            }
        )
    return rows


def no_account_conditions(session) -> list[dict]:
    """One pinned row per rule whose SMS a ledger refused for lack of an
    account (#40), e.g. "Rule #12 · BANKX has no Sure account · 7 SMS
    waiting". The row stays while any of its SMS waits."""
    rows = []
    for group in no_account.groups(session):
        rule, name, writes = group["rule"], group["ledger"], group["writes"]

        # The row's age is the wait of its oldest SMS, as the pane shows it.
        received = [
            m.received_at
            for m in (session.get(Message, w.message_id) for w in writes)
            if m is not None
        ]
        count = len(writes)
        rows.append(
            {
                "key": keys.no_account_key(name, rule.id),
                "ledger": name,
                "rule_id": rule.id,
                "route": keys.no_account_route(name, rule.id),
                "title": f"Rule #{rule.id} · {rule.sender}",
                "kind": "NO ACCOUNT",
                "reason": f"has no {ledger_label(name)} account",
                "age": _age(min(received)) if received else "",
                "summary": f"{count} SMS waiting",
                "waiters": count,
                "icon": "#i-ban",
            }
        )
    return rows


def pinned(session) -> list[dict]:
    """Every pinned row: the auth episodes first, then the no-account rows."""
    return auth_conditions(session) + no_account_conditions(session)


def token_condition(session) -> Optional[dict]:
    """Securo's pinned token row while its episode stands (#19 name)."""
    return next((c for c in auth_conditions(session) if c["ledger"] == ledger.SECURO), None)
