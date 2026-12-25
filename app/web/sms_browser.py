"""SMS browser: every stored message with its parse result and Securo status.

Read-only views over the pipeline tables (issue #16). The matched rule is
recomputed at read time through the rule engine; nothing here owns pipeline
state.
"""

from datetime import datetime
from pathlib import Path
import re
from typing import Iterable, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy import exists
from sqlalchemy.orm import Session

from app.db import db_session
from app.models import LlmParse, Message, ParsedTransaction, Rule, Write
from app.rules.engine import evaluate
from app import ledger

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))

# Display cap for the list pane; the header reports the true total.
LIST_LIMIT = 200

# Status vocabulary for the filter select: the pipeline stages, plus
# "written", which is read from the writes rows (ADR 0001).
STATUSES = [
    "accepted", "parsed", "written", "duplicate",
    "unparsed", "suggestion", "rejected", "skipped_declined"
]
# Status -> CSS tone class for dots, badges and status words. "dead" is a
# delivery outcome shown at message level: a written message whose Securo
# write died reads dead, never success.
TONES = {
    "accepted": "amb", "parsed": "blu", "written": "ok", "duplicate": "mut",
    "unparsed": "pur", "suggestion": "amb", "rejected": "bad",
    "skipped_declined": "mut", "dead": "bad",
}
WRITE_TONES = {"succeeded": "ok", "pending": "amb", "dead": "bad"}

# One palette slot per named group, cycled in pattern order: body mark and
# legend swatch share the slot, rg* solid for swatch and regex, m* pale tint
# for the body highlight.
# shortcut: flat named groups only; upgrade both parsers if rules ever nest
# groups or put parens inside character classes.
GROUP_SPAN = re.compile(r"\(\?P<(\w+)>([^()]*(?:\([^()]*\))*)\)")


def display_status(message_status: str, ledger_statuses: Iterable[str] = ()) -> str:
    """The status a row or badge shows, from the pipeline stage and the
    statuses of the SMS's ledger writes.

    A dead write reads dead, never success. Written is per ledger (ADR
    0001): a parsed SMS reads written once any ledger write succeeded.
    """
    # A failure anywhere outranks success, so a dead write is never hidden.
    statuses = set(ledger_statuses)
    if "dead" in statuses:
        return "dead"
    if message_status == "parsed" and "succeeded" in statuses:
        return "written"
    return message_status


def write_statuses(session: Session, message_ids: list[int]) -> dict[int, list[str]]:
    """Every listed message's ledger write statuses, in one query."""
    found: dict[int, list[str]] = {}
    if not message_ids:
        return found

    # Group the statuses per message; a message with no writes is absent.
    rows = session.query(Write.message_id, Write.status).filter(Write.message_id.in_(message_ids))
    for message_id, status in rows:
        found.setdefault(message_id, []).append(status)
    return found


def stored_rule_id(write: Optional[Write]) -> Optional[int]:
    """The rule the SMS's parsed transaction names; None for legacy rows."""
    if write is None or write.parsed is None:
        return None
    return write.parsed.rule_id


def filter_status(query, status: Optional[str]):
    """Narrow a Message query to one filter status.

    "written" and "parsed" split the parsed stage by the writes rows: a
    parsed SMS with a succeeded ledger write is written, the rest parsed.
    """
    if not status:
        return query

    # The two derived statuses split the parsed stage on a succeeded write.
    succeeded = exists().where(Write.message_id == Message.id, Write.status == "succeeded")
    if status == "written":
        return query.filter(Message.status == "parsed", succeeded)
    if status == "parsed":
        return query.filter(Message.status == "parsed", ~succeeded)

    # Every other status is the pipeline stage itself.
    return query.filter(Message.status == status)


def highlight_regex(regex: str) -> Markup:
    """The rule regex with each named group wrapped in its palette colour."""
    out = []
    last = 0
    for index, match in enumerate(GROUP_SPAN.finditer(regex)):
        out.append(escape(regex[last:match.start()]))
        out.append('<span class="rg%d">%s</span>' % ((index % 5) + 1, escape(match.group(0))))
        last = match.end()
    out.append(escape(regex[last:]))
    return Markup("".join(out))


def highlight_body(body: str, regex: str) -> Markup:
    """The body with each captured group span wrapped in its legend colour."""
    match = re.search(regex, body, re.IGNORECASE)
    if match is None:
        return escape(body)
    spans = sorted(
        (match.span(name), index % 5 + 1, value)
        for index, (name, value) in enumerate(match.groupdict().items())
        if value
    )
    out = []
    last = 0
    for (start, end), slot, value in spans:
        out.append(escape(body[last:start]))
        out.append('<mark class="m%d">%s</mark>' % (slot, escape(value)))
        last = end
    out.append(escape(body[last:]))
    return Markup("".join(out))


def regex_legend(regex: str, body: str) -> list:
    """Captured values of the rule's named groups, in pattern order."""
    match = re.search(regex, body, re.IGNORECASE)
    if match is None:
        return []
    return [
        (name, value, "rg%d" % (index % 5 + 1))
        for index, (name, value) in enumerate(match.groupdict().items())
        if value
    ]


templates.env.filters["highlight"] = highlight_regex


def list_messages(session: Session, sender: str | None, status: str | None) -> list:
    """List rows as plain dicts: the session closes before the template renders."""
    query = session.query(Message)
    if sender:
        query = query.filter(Message.sender == sender)
    query = filter_status(query, status)
    rows = (
        query.order_by(Message.received_at.desc(), Message.id.desc())
        .limit(LIST_LIMIT)
        .all()
    )
    # One lookup for every listed row, so a dead write can flip the row tone.
    writes = write_statuses(session, [r.id for r in rows])
    result = []
    for row in rows:
        display = display_status(row.status, writes.get(row.id, ()))
        result.append(
            {
                "id": row.id,
                "sender": row.sender,
                "received_at": row.received_at,
                "status": row.status,
                "display": display,
                # Unknown future statuses fall back to muted, never a 500.
                "tone": TONES.get(display, "mut"),
            }
        )
    return result


def matched_rule(
    session: Session, message: Message, stored_rule_id: Optional[int] = None
) -> Optional[Rule]:
    """The rule that parsed this message.

    The stored rule_id (set when the parse step stored the write, #8) is the
    answer as-is; only rows stored before that recompute from current rules.
    One engine pass names the winner (Transaction.rule_id); the row is a
    lookup by that id — the same first-match-wins order the write path uses.
    Rows never parsed (queued or Duplicate) have no rule.
    """
    if message.status in ("accepted", "duplicate"):
        return None
    if stored_rule_id is not None:
        return session.get(Rule, stored_rule_id)
    rules = session.query(Rule).filter(Rule.sender == message.sender).all()
    winner = evaluate(rules, message.body, message.received_at).transaction
    if winner is None:
        return None
    return next((rule for rule in rules if rule.id == winner.rule_id), None)


def llm_parse_info(session: Session, message_id: int) -> Optional[dict]:
    """The LLM parse row for one message, or None when there is no row."""
    row = (
        session.query(LlmParse)
        .filter(LlmParse.message_id == message_id)
        .one_or_none()
    )
    if row is None:
        return None
    return {
        "provider": row.provider,
        "verdict": row.verdict,
        "last_error": row.last_error,
        "status": row.status,
    }


def date_label(value: Optional[str]) -> str:
    """A stored YYYY-MM-DD date as "13 Dec 2026"; anything else as stored."""
    try:
        return datetime.strptime(value or "", "%Y-%m-%d").strftime("%d %b %Y")
    except ValueError:
        return value or ""


def message_detail(session: Session, message_id: int) -> Optional[dict]:
    """Everything the detail pane shows for one message, as plain dicts."""
    message = session.get(Message, message_id)
    if message is None:
        return None

    # The parsed transaction's rule_id wins when there is one (legacy rows
    # recompute). The delivery card shows the Securo write and the Sure card
    # the Sure write, until the page gets a column per ledger (#41).
    parsed = (
        session.query(ParsedTransaction)
        .filter(ParsedTransaction.message_id == message_id)
        .one_or_none()
    )
    write = (
        session.query(Write)
        .filter(Write.message_id == message_id, Write.ledger == ledger.SECURO)
        .one_or_none()
    )
    sure_write = (
        session.query(Write)
        .filter(Write.message_id == message_id, Write.ledger == ledger.SURE)
        .one_or_none()
    )
    rule = matched_rule(session, message, parsed.rule_id if parsed else None)

    return {
        "id": message.id,
        "sender": message.sender,
        "body": message.body,
        "body_html": highlight_body(message.body, rule.regex) if rule else message.body,
        "received_at": message.received_at,
        "status": message.status,
        "display": display_status(
            message.status, write_statuses(session, [message_id]).get(message_id, ())
        ),
        "rule": (
            {
                "position": rule.position,
                "regex": rule.regex,
                "type": rule.type,
                "account_id": rule.securo_account_id,
            }
            if rule
            else None
        ),
        "llm": llm_parse_info(session, message_id),
        "legend": regex_legend(rule.regex, message.body) if rule else [],
        # The receipt card shows the stored transaction snapshot, so it reads
        # what Securo got even after the rule changes.
        "txn": (
            {
                "amount": "{:,.2f}".format(parsed.amount),
                "currency": parsed.currency,
                "type": parsed.type,
                "date": date_label(parsed.date),
                "payee": parsed.payee or parsed.description,
                "account_id": write.account_id if write else None,
                "category_id": write.category_id if write else None,
                "to_account_id": write.to_account_id if write else None,
            }
            if parsed
            else None
        ),
        "write": (
            {
                "ledger_transaction_id": write.ledger_transaction_id,
                "status": write.status,
                "attempts": write.attempts,
                "last_error": write.last_error,
            }
            if write
            else None
        ),
        # The Sure card: a transfer rule's one write carries both legs, so
        # the card reads both references (spec §3). #41 folds this into the
        # per-ledger cards.
        "sure_write": (
            {
                "ledger_transaction_id": sure_write.ledger_transaction_id,
                "ledger_transfer_leg_id": sure_write.ledger_transfer_leg_id,
                "status": sure_write.status,
                "attempts": sure_write.attempts,
                "last_error": sure_write.last_error,
            }
            if sure_write
            else None
        ),
    }


def _render_page(request: Request, sender, status, selected_id: Optional[int]):
    with db_session() as session:
        messages = list_messages(session, sender, status)
        senders = sorted({s for (s,) in session.query(Message.sender).distinct()})
        # The header count follows the filters, so it never overstates the list.
        count_query = session.query(Message)
        if sender:
            count_query = count_query.filter(Message.sender == sender)
        count_query = filter_status(count_query, status)
        total = count_query.count()
        detail = message_detail(session, selected_id) if selected_id else None
        if selected_id and detail is None:
            raise HTTPException(status_code=404)

    # The receipt names the account and category; the lists are only fetched
    # when there is a receipt, and an id stands in when Securo is down.
    names = {}
    if detail and detail["txn"]:
        target = ledger.get(ledger.SECURO)
        accounts, _ = target.accounts()
        categories, _ = target.categories()
        names = {item["id"]: item["name"] for item in accounts + categories}

    return templates.TemplateResponse(
        request,
        "sms/index.html",
        {
            "messages": messages,
            "senders": senders,
            "sender": sender,
            "status": status,
            "total": total,
            "detail": detail,
            "selected": selected_id,
            "legend": detail["legend"] if detail else [],
            "statuses": STATUSES,
            "tones": TONES,
            "write_tones": WRITE_TONES,
            "names": names,
            "nav_active": "sms",
        },
    )


@router.get("/sms")
def sms_page(
    request: Request,
    sender: str | None = None,
    status: str | None = None,
    sms: str | None = None,
):
    # Selection: ?sms= wins; otherwise the newest listed message.
    if sms is not None:
        try:
            selected = int(sms)
        except ValueError:
            raise HTTPException(status_code=404)
    else:
        selected = None
    with db_session() as session:
        if selected is None:
            rows = list_messages(session, sender, status)
            selected = rows[0]["id"] if rows else None
    return _render_page(request, sender, status, selected)


@router.get("/sms/{message_id}")
def sms_detail_page(request: Request, message_id: int):
    return _render_page(request, None, None, message_id)