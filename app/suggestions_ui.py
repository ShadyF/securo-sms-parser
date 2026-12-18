"""Suggestion inbox and Needs-you queue (#18, extended by #19): every
exception kind waiting on the owner, the decision UI, and the row actions.

Server-rendered HTMX over the approval service (app.approval) and the job
helpers (app.jobs). One row per waiting item, newest first; the detail pane
reviews one item per kind. Deep links: ?item=s|w|p|u{id} or ?item=token.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from app import jobs
from app import notify
from app import token_state
from app.approval import approve_suggestion, reject_suggestion
from app.browser import TONES, display_status, highlight_body, matched_rule, regex_legend
from app.db import db_session
from app.models import LlmParse, Message, Rule, Suggestion, Write
from app.regex_validation import MAX_CAPTURE_GROUPS, MAX_PATTERN_LENGTH, validate_regex_with_hint
from app.rules_admin import RuleError
from app.rules_engine import find_transaction
from app.rules_ui import _accounts, _categories, _client, group_lines

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# Queue kinds (#19): one label and tone per exception kind, shared by the row
# and its badges. The token row is a condition pinned above the items.
KINDS = {
    "dead": ("DEAD LETTER", "bad"),
    "retrying": ("RETRYING", "amb"),
    "unparsed": ("UNPARSED SMS", "mut"),
    "suggestion": ("SUGGESTION", "amb"),
}
# The stored 401 text: rows and badges that read it share this marker.
AUTH_MARK = "MCP auth failed (401)"

# The verdict badges and their one-line explanations (design: amber / blue).
VERDICTS = {
    "format_variation": ("Format variation", "amb"),
    "new": ("New", "blu"),
}
VERDICT_FALLBACK = ("Suggested", "amb")

# A refund suggestion becomes an inflow rule (#18 decision: money in).
TYPE_FOR_KIND = {"refund": "inflow"}

# The test run window: the sender's messages from the last 30 days.
TEST_WINDOW_DAYS = 30


def _age(received_at: datetime) -> str:
    """The queue row's age: minutes, hours, or days since receipt."""
    seconds = max((datetime.now(timezone.utc) - received_at).total_seconds(), 0)
    if seconds < 3600:
        return f"{max(int(seconds // 60), 1)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def _money(txn, refund: bool = False) -> str:
    """The captured amount as it shows: two decimals plus the currency.

    A refund reads as money in: the display drops a minus the SMS may carry
    (owner decision #19). The write itself keeps the captured value.
    """
    shown = abs(txn.amount) if refund else txn.amount
    amount = f"{shown:.2f}"
    return f"{amount} {txn.currency}" if txn.currency else amount


def _rule_type_for(kind: Optional[str]) -> str:
    return TYPE_FOR_KIND.get(kind or "", kind or "outflow")


def _preview_rule(regex: str, suggestion) -> Rule:
    """A transient rule in the proposed shape: the engine is pure."""
    return Rule(
        regex=regex,
        position=1,
        type=_rule_type_for(suggestion.suggested_type),
        account_id=suggestion.suggested_account_id or "",
    )


def _queue(session) -> list[dict]:
    """Every item waiting on the owner, newest message first (#19).

    Dead letters and jobs still retrying come from the writes and llm_parses
    tables; unparsed SMS from messages whose parse produced nothing; pending
    suggestions from the inbox. Each row carries its deep-link key, partial
    route, kind label and tone, age, and one-line summary.
    """
    writes = [
        w
        for w in session.query(Write).filter(Write.status.in_(("dead", "pending"))).all()
        if w.status == "dead" or (w.attempts >= 1 and w.last_error)
    ]
    parses = session.query(LlmParse).filter(LlmParse.status.is_(None)).all()
    parse_by_message = {p.message_id: p for p in parses}
    suggestion_rows = (
        session.query(Suggestion, Message)
        .join(LlmParse, Suggestion.parse_id == LlmParse.id)
        .join(Message, LlmParse.message_id == Message.id)
        .filter(Suggestion.status == "pending")
        .all()
    )
    unparsed = session.query(Message).filter(Message.status == "unparsed").all()

    msg_ids = {w.message_id for w in writes} | {p.message_id for p in parses}
    msg_ids |= {m.id for m in unparsed}
    msg_ids |= {m.id for _, m in suggestion_rows}
    messages = (
        {m.id: m for m in session.query(Message).filter(Message.id.in_(msg_ids)).all()}
        if msg_ids
        else {}
    )

    items = []
    for write in writes:
        message = messages.get(write.message_id)
        if message is None:
            continue
        if write.status == "dead":
            if AUTH_MARK in (write.last_error or ""):
                summary = Markup("Write · MCP 401 · stopped at once")
            else:
                reason = escape(notify.reason_class(write.last_error))
                summary = Markup(
                    f"Write · {jobs.MAX_ATTEMPTS} of {jobs.MAX_ATTEMPTS} attempts · {reason}"
                )
            kind_key = "dead"
        else:
            summary = Markup(f"Write · attempt {write.attempts} of {jobs.MAX_ATTEMPTS}")
            kind_key = "retrying"
        items.append(
            {
                "key": f"w{write.id}",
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
            if AUTH_MARK in parse.last_error:
                summary = Markup("LLM parse · MCP 401 · stopped at once")
            elif parse.last_error == jobs.NO_PROVIDER_ERROR:
                summary = Markup("LLM parse · not configured")
            else:
                reason = escape(notify.reason_class(parse.last_error))
                summary = Markup(
                    f"LLM parse · {jobs.MAX_ATTEMPTS} of {jobs.MAX_ATTEMPTS} attempts · {reason}"
                )
            kind = "dead"
        elif parse.last_error:
            # Attempts left: RQ still retries the job (owner decision: show it).
            summary = Markup(f"LLM parse · attempt {parse.attempts} of {jobs.MAX_ATTEMPTS}")
            kind = "retrying"
        else:
            # No error: the message row (unparsed) or the suggestion row covers it.
            continue
        items.append(
            {
                "key": f"p{parse.id}",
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
                "key": f"u{message.id}",
                "kind_key": "unparsed",
                "kind": KINDS["unparsed"][0],
                "tone": KINDS["unparsed"][1],
                "sender": message.sender,
                "age": _age(message.received_at),
                "summary": Markup("No rule matched · the LLM could not parse it"),
                "route": f"/unparsed/{message.id}",
                "sort": (message.received_at, message.id),
            }
        )
    for suggestion, message in suggestion_rows:
        label, _ = VERDICTS.get(suggestion.verdict, VERDICT_FALLBACK)
        regex = suggestion.proposed_regex or ""
        refund = suggestion.suggested_type == "refund"
        if validate_regex_with_hint(regex)[0] is not None:
            summary = Markup(f"{label} · regex fails validation")
        else:
            txn = find_transaction([_preview_rule(regex, suggestion)], message.body)
            if txn is None:
                summary = Markup(f"{label} · no match")
            else:
                # The write is a positive credit; the engine never writes negative.
                prefix = "refund " if refund else ""
                summary = Markup(
                    f'{label} · {prefix}<span class="amt">{escape(_money(txn, refund))}</span>'
                )
        items.append(
            {
                "key": f"s{suggestion.id}",
                "kind_key": "suggestion",
                "kind": KINDS["suggestion"][0],
                "tone": KINDS["suggestion"][1],
                "sender": message.sender,
                "age": _age(message.received_at),
                "summary": summary,
                "route": f"/suggestions/{suggestion.id}",
                "sort": (message.received_at, message.id),
            }
        )
    items.sort(key=lambda item: item["sort"], reverse=True)
    return items


def _token_condition(session) -> Optional[dict]:
    """The pinned token row while the episode stands, with its waiter count."""
    first = token_state.is_expired()
    if first is None:
        return None
    waiters = 0
    for write in session.query(Write).filter(Write.status == "dead").all():
        if AUTH_MARK in (write.last_error or ""):
            waiters += 1
    for parse in session.query(LlmParse).filter(LlmParse.status.is_(None)).all():
        if parse.last_error and AUTH_MARK in parse.last_error:
            waiters += 1
    plural = waiters != 1
    return {
        "age": _age(first),
        "summary": f"{waiters} dead letter{'s' if plural else ''} wait{'' if plural else 's'} on it",
        "waiters": waiters,
    }


def _tallies(queue: list, token: Optional[dict]) -> list:
    """The header tally line: one entry per kind with items, token first."""
    counts = {"dead": 0, "retrying": 0, "unparsed": 0, "suggestion": 0}
    for item in queue:
        counts[item["kind_key"]] += 1
    out = []
    if token:
        out.append(("token", 1))
    for kind, label, countable in (
        ("dead", "dead letter", True),
        ("retrying", "retrying", False),
        ("unparsed", "unparsed", False),
        ("suggestion", "suggestion", True),
    ):
        if counts[kind]:
            plural = countable and counts[kind] != 1
            out.append((label + ("s" if plural else ""), counts[kind]))
    return out


def _outcome(
    session,
    *,
    tone: str = "",
    icon: str = "",
    headline: str,
    story: str,
    rows: Optional[list] = None,
    message_id: Optional[int] = None,
    removed_key: Optional[str] = None,
) -> dict:
    """The outcome panel data: what just happened, and the next item in line."""
    rest = [q for q in _queue(session) if q["key"] != removed_key]
    return {
        "tone": tone,
        "icon": icon,
        "headline": headline,
        "story": story,
        "rows": rows or [],
        "sms_url": f"/sms?sms={message_id}" if message_id else None,
        "next": rest[0] if rest else None,
    }


def _gone_outcome(session, removed_key: Optional[str] = None, message_id: Optional[int] = None) -> dict:
    """The stale deep link: the item left the list in another tab or run."""
    return _outcome(
        session,
        headline="This item is no longer waiting",
        story="It was decided, retried, or discarded elsewhere, or the link is stale.",
        message_id=message_id,
        removed_key=removed_key,
    )


def _review_context(session, suggestion_id: int, form: Optional[dict] = None) -> dict:
    """Everything the detail pane renders for one suggestion, as plain values.

    ``form`` carries the submitted picks when a decision failed validation, so
    the re-render keeps the owner's edits and shows the refusal.
    """
    suggestion = session.get(Suggestion, suggestion_id)
    if suggestion is None:
        raise HTTPException(status_code=404)
    parse = session.get(LlmParse, suggestion.parse_id)
    message = session.get(Message, parse.message_id) if parse else None
    if message is None:
        raise HTTPException(status_code=404)

    form = form or {}
    regex = form.get("regex", suggestion.proposed_regex or "")
    rule_type = form.get("rule_type") or _rule_type_for(suggestion.suggested_type)
    # A submitted pick wins, even when empty; otherwise the suggestion leads.
    account_value = form.get("account_id")
    if account_value is None:
        account_value = suggestion.suggested_account_id or ""
    category_value = form.get("category_id")
    create_category = bool(form.get("create_category"))

    accounts, acc_ok = _accounts()
    categories, cat_ok = _categories()
    if acc_ok and account_value and account_value not in {a["id"] for a in accounts}:
        account_value = ""
    # The suggested category name preselects the matching live pick.
    suggested_name = suggestion.suggested_category or ""
    suggested_category_id = next(
        (c["id"] for c in categories if c["name"] == suggested_name), ""
    )
    if category_value is None:
        category_value = suggested_category_id

    validation_error, validation_hint = validate_regex_with_hint(regex)
    valid = validation_error is None

    parsed = parse.parsed if isinstance(parse.parsed, dict) else {}
    new_name = parsed.get("proposed_category") or ""

    # The write preview runs the shared engine on the effective regex.
    preview = Rule(
        regex=regex,
        position=1,
        type=rule_type,
        account_id=account_value,
        category_id=category_value or None,
    )
    txn = find_transaction([preview], message.body) if valid else None

    # The test run: every message from the sender in the last 30 days.
    since = datetime.now(timezone.utc) - timedelta(days=TEST_WINDOW_DAYS)
    rows = (
        session.query(Message)
        .filter(Message.sender == message.sender, Message.received_at >= since)
        .order_by(Message.received_at.desc(), Message.id.desc())
        .all()
    )
    writes = (
        {
            w.message_id: w
            for w in session.query(Write).filter(Write.message_id.in_([r.id for r in rows]))
        }
        if rows
        else {}
    )
    test_rows = []
    refund_display = suggestion.suggested_type == "refund"
    matched = written_matched = 0
    for row in rows:
        row_txn = find_transaction([preview], row.body) if valid else None
        if row_txn is not None:
            matched += 1
            res = Markup(
                '<span class="res ok"><svg class="i" aria-hidden="true">'
                f'<use href="#i-check"/></svg>{escape(_money(row_txn, refund_display))}</span>'
            )
        else:
            res = Markup('<span class="res no">no match</span>')
        display = display_status(row.status, writes[row.id].status if row.id in writes else None)
        rule = matched_rule(session, row)
        if row_txn is not None and row.status == "written":
            written_matched += 1
        test_rows.append(
            {
                "this": row.id == message.id,
                "date": row.received_at.strftime("%d %b"),
                "excerpt": highlight_body(row.body, regex) if valid else escape(row.body),
                "res": res,
                "now": display + (f" · rule {rule.position}" if rule else ""),
            }
        )

    # The bar says why Approve is on or off (design: the text carries it).
    if not valid:
        bar = Markup(
            "This regex cannot go live. <b>Reject</b> records the decision; the SMS stays stored."
        )
    elif not acc_ok:
        bar = Markup("<b>Securo accounts could not be loaded.</b> Retry, then approve.")
    elif account_value:
        bar = Markup("Approving makes the rule live and writes <b>this SMS</b> to Securo.")
    else:
        bar = Markup("<b>Pick a Securo account</b> to approve. The LLM suggested none.")

    label, tone = VERDICTS.get(suggestion.verdict, VERDICT_FALLBACK)
    why = {
        "format_variation": (
            f"Same transaction shape as an existing rule for {message.sender}, new wording"
        ),
        "new": f"A shape no existing rule for {message.sender} covers",
    }.get(suggestion.verdict, "Proposed by the LLM for this sender")

    # Category cell: a live pick's name, the proposed new name, or none.
    if category_value:
        cat_name = next(
            (c["name"] for c in categories if c["id"] == category_value), category_value
        )
        cat_sub = (
            "Suggested from Securo's list"
            if category_value == suggested_category_id
            else "From the pick"
        )
        cat_html = Markup(f'{escape(cat_name)}<span class="sub">{cat_sub}</span>')
    elif new_name:
        cat_html = Markup(
            '<span class="newcat"><svg class="i" aria-hidden="true">'
            f'<use href="#i-plus"/></svg>{escape(new_name)}</span>'
            '<span class="sub">No Securo category fits · proposed new name</span>'
        )
    else:
        cat_html = Markup('None<span class="sub">Optional</span>')

    # Account cell: the live name of the effective pick, or the not-picked line.
    if account_value:
        acc_name = next(
            (a["name"] for a in accounts if a["id"] == account_value), account_value
        )
        acc_html = Markup(f'{escape(acc_name)}<span class="sub">From the pick below</span>')
    else:
        acc_html = Markup('Not picked yet<span class="sub">The LLM suggested none</span>')

    # The write preview leads with the amount, per the design's .tpl grid.
    if txn is not None:
        if rule_type == "outflow":
            amount_sub = "Outflow · written as a debit"
        elif suggestion.suggested_type == "refund":
            amount_sub = "Refund · written as money in"
        else:
            amount_sub = "Inflow · written as a credit"
        refund_display = suggestion.suggested_type == "refund"
        write_html = Markup(
            f'<div class="big"><dt>Amount</dt><dd>{escape(_money(txn, refund_display))}'
            f'<span class="sub">{amount_sub}</span></dd></div>'
            f"<div><dt>Date</dt><dd>{escape(txn.date)}</dd></div>"
            f"<div><dt>Category</dt><dd>{cat_html}</dd></div>"
            f"<div><dt>Description</dt><dd>{escape(txn.description)}</dd></div>"
            f"<div><dt>Payee</dt><dd>{escape(txn.payee or '—')}</dd></div>"
            f"<div><dt>Account</dt><dd>{acc_html}</dd></div>"
        )
    else:
        write_html = None

    return {
        "id": suggestion.id,
        "sender": message.sender,
        "message_id": message.id,
        "received": message.received_at.strftime("%d %b %Y %H:%M"),
        "provider": parse.provider or "unknown",
        "verdict_label": label,
        "verdict_tone": tone,
        "why": why,
        "body": message.body,
        "body_html": highlight_body(message.body, regex) if valid else escape(message.body),
        "legend": regex_legend(regex, message.body) if valid else [],
        "regex": regex,
        "valid": valid,
        "error": validation_error if not valid else None,
        "hint": validation_hint if not valid else None,
        "groups": group_lines(regex),
        "write_html": write_html,
        "test_rows": test_rows,
        "matched": matched,
        "written_matched": written_matched,
        "total": len(rows),
        "test_window": TEST_WINDOW_DAYS,
        "accounts": accounts,
        "acc_ok": acc_ok,
        "categories": categories,
        "cat_ok": cat_ok,
        "account_value": account_value,
        "suggested_account_id": suggestion.suggested_account_id or "",
        "category_value": category_value or "",
        "new_name": new_name,
        "type_value": rule_type,
        "bar": bar,
        "approve_disabled": (not valid) or (not acc_ok) or (not account_value),
        # Locked stays off whatever the owner picks; a missing pick is fixable.
        "approve_locked": (not valid) or (not acc_ok),
        "max_len": MAX_PATTERN_LENGTH,
        "max_groups": MAX_CAPTURE_GROUPS,
    }


def _done_context(session, suggestion_id: int, result: Optional[dict]) -> dict:
    """The outcome panel data: the decision as it now stands in the database."""
    suggestion = session.get(Suggestion, suggestion_id)
    parse = session.get(LlmParse, suggestion.parse_id)
    message = session.get(Message, parse.message_id) if parse else None
    accounts, _ = _accounts()
    account_id = (result or {}).get("account_id", "")
    account_name = next((a["name"] for a in accounts if a["id"] == account_id), account_id)

    # Next in the queue: whatever is still pending after this decision.
    rest = [q for q in _queue(session) if q["key"] != f"s{suggestion_id}"]
    write = (
        session.query(Write).filter(Write.message_id == message.id).one_or_none()
        if message
        else None
    )

    # The headline carries the decision; a lost race to another tab keeps the
    # recorded state without inventing a rule position.
    if suggestion.status == "approved" and result:
        headline = f"Approved · rule {result['rule_position']} for {message.sender if message else ''} is live"
        story = (
            f"The SMS from {message.received_at.strftime('%d %b') if message else ''} "
            f"re-ran through the rule engine as rule {result['rule_position']} and went to Securo."
        )
    elif suggestion.status == "approved":
        headline = "Approved in another tab"
        story = "This suggestion was decided while your tab was open. The recorded decision stands."
    elif suggestion.status == "rejected":
        headline = "Rejected · no rule created"
        story = "The decision is recorded. The SMS stays stored; nothing went to Securo."
    else:
        headline = f"Decided elsewhere · {suggestion.status}"
        story = "This suggestion was decided while your tab was open. The recorded decision stands."

    delivery = write.status if write else "pending"
    delivery_tone = {"succeeded": "ok", "dead": "bad"}.get(delivery, "amb")
    return {
        "status": suggestion.status,
        "headline": headline,
        "story": story,
        "sender": message.sender if message else "",
        "message_id": message.id if message else 0,
        "date": message.received_at.strftime("%d %b") if message else "",
        "decided": suggestion.decided_at.strftime("%d %b %H:%M") if suggestion.decided_at else "",
        "account_name": account_name,
        "rerun_extra": len(result["rerun"]) - 1 if result else 0,
        "message_status": display_status(message.status, write.status if write else None)
        if message
        else "",
        "delivery": delivery,
        "delivery_tone": delivery_tone,
        "next": rest[0] if rest else None,
    }


def _redirect_home(session, removed_key: Optional[str]) -> RedirectResponse:
    """The no-JS landing: the queue after the action, or the inbox top."""
    rest = [q for q in _queue(session) if q["key"] != removed_key]
    return RedirectResponse(f"/?item={rest[0]['key']}" if rest else "/", status_code=303)


def _is_htmx(request: Request) -> bool:
    return bool(request.headers.get("hx-request"))


def _item_key(item: str) -> str:
    """A deep-link key: s|w|p|u plus an id, or the token condition. Bad keys 404."""
    if item == "token":
        return "token"
    if len(item) > 1 and item[0] in "swpu" and item[1:].isdigit():
        return item
    raise HTTPException(status_code=404)


def _detail_for(session, key: str):
    """The detail pane for one queue key: (kind, context)."""
    if key == "token":
        ctx = _token_detail_context(session)
        if ctx is None:
            # The episode lifted while the pane was open.
            return "gone", {"outcome": _gone_outcome(session)}
        return "token", ctx
    prefix, item_id = key[0], int(key[1:])
    if prefix == "s":
        return "suggestion", _review_context(session, item_id)
    if prefix == "w":
        return "write", _dead_letter_write_context(session, item_id)
    if prefix == "p":
        return "parse", _dead_letter_parse_context(session, item_id)
    return "unparsed", _unparsed_context(session, item_id)


def _stale_message_id(session, key: str) -> Optional[int]:
    """The message behind a gone row, for the Open SMS link; None when unknown."""
    try:
        item_id = int(key[1:])
    except (ValueError, IndexError):
        return None
    if key[0] == "w":
        row = session.get(Write, item_id)
        return row.message_id if row else None
    if key[0] == "p":
        row = session.get(LlmParse, item_id)
        return row.message_id if row else None
    if key[0] == "u":
        return item_id
    return None


def _auth_why() -> Markup:
    """The 401 line, with the link to the token row while the episode stands."""
    why = Markup("Securo refused the token. Not retried.")
    if token_state.is_expired() is not None:
        why = Markup(f'{why} <a href="/?item=token">Securo token expired</a>.')
    return why


def _dead_letter_write_context(session, write_id: int) -> dict:
    """The dead-letter (or retrying) write job pane: error, SMS, failed write."""
    write = session.get(Write, write_id)
    if write is None:
        raise HTTPException(status_code=404)
    message = session.get(Message, write.message_id)
    if message is None:
        raise HTTPException(status_code=404)
    auth = AUTH_MARK in (write.last_error or "")
    dead = write.status == "dead"
    rule = matched_rule(session, message)
    txn = find_transaction([rule], message.body) if rule else None
    accounts, _ = _accounts()
    account_id = rule.account_id if rule else ""
    account_name = next((a["name"] for a in accounts if a["id"] == account_id), account_id or "—")
    category_name = ""
    if rule and rule.category_id:
        categories, _ = _categories()
        category_name = next((c["name"] for c in categories if c["id"] == rule.category_id), rule.category_id)

    if auth:
        why = _auth_why()
    elif dead:
        why = f"Securo did not answer. {jobs.MAX_ATTEMPTS} of {jobs.MAX_ATTEMPTS} attempts failed."
    else:
        why = f"The worker is retrying. {write.attempts} of {jobs.MAX_ATTEMPTS} attempts failed."

    # The write that failed, recomputed from the rule that matched the SMS.
    write_html = None
    if txn is not None:
        refund = rule.type == "inflow"
        amount_sub = (
            "Outflow · written as a debit"
            if rule.type == "outflow"
            else "Inflow · written as a credit"
        )
        write_html = Markup(
            f'<div class="big"><dt>Amount</dt><dd>{escape(_money(txn, refund))}'
            f'<span class="sub">{amount_sub}</span></dd></div>'
            f"<div><dt>Date</dt><dd>{escape(txn.date)}</dd></div>"
            f"<div><dt>Account</dt><dd>{escape(account_name)}</dd></div>"
            f"<div><dt>Description</dt><dd>{escape(txn.description)}</dd></div>"
            f"<div><dt>Payee</dt><dd>{escape(txn.payee or '—')}</dd></div>"
            f"<div><dt>Category</dt><dd>{escape(category_name or 'None')}</dd></div>"
        )

    return {
        "job_label": "Write job",
        "retry_label": "Retry write",
        "sender": message.sender,
        "received": message.received_at.strftime("%d %b %Y %H:%M"),
        "dead": dead,
        "auth": auth,
        "why": why,
        "error_sub": "Only the last attempt's error is kept",
        "last_error": write.last_error or "—",
        "body_html": highlight_body(message.body, rule.regex) if rule else escape(message.body),
        "legend": regex_legend(rule.regex, message.body) if rule else [],
        "write_html": write_html,
        "bar": Markup(
            "<b>Retry</b> runs the write job again. <b>Discard</b> takes it off "
            "this list; nothing goes to Securo."
        ),
        "retry_url": f"/dead-letters/writes/{write_id}/retry",
        "discard_url": f"/dead-letters/writes/{write_id}/discard",
    }


def _dead_letter_parse_context(session, parse_id: int) -> dict:
    """The dead-letter (or retrying) LLM parse job pane."""
    parse = session.get(LlmParse, parse_id)
    if parse is None:
        raise HTTPException(status_code=404)
    message = session.get(Message, parse.message_id)
    if message is None:
        raise HTTPException(status_code=404)
    dead = jobs.parse_dead_letter(parse)
    auth = AUTH_MARK in (parse.last_error or "")

    if auth:
        why = _auth_why()
    elif parse.last_error == jobs.NO_PROVIDER_ERROR:
        why = "No LLM provider is configured. The SMS waits, unparsed."
    elif dead:
        why = (
            f"No rule matched and the LLM provider failed {jobs.MAX_ATTEMPTS} of "
            f"{jobs.MAX_ATTEMPTS} times. The SMS waits, unparsed."
        )
    else:
        why = f"The worker is retrying. {parse.attempts} of {jobs.MAX_ATTEMPTS} attempts failed."

    return {
        "job_label": "LLM parse job",
        "retry_label": "Retry parse",
        "sender": message.sender,
        "received": message.received_at.strftime("%d %b %Y %H:%M"),
        "dead": dead,
        "auth": auth,
        "why": why,
        "error_sub": parse.provider or "provider unknown",
        "last_error": parse.last_error or "—",
        # A rule did not match, so there is nothing to highlight.
        "body_html": escape(message.body),
        "legend": [],
        "write_html": None,
        "bar": Markup(
            "<b>Retry</b> runs the parse job again: the SMS rules first, then the "
            "LLM. <b>Discard</b> takes it off this list; nothing goes to Securo."
        ),
        "retry_url": f"/dead-letters/parses/{parse_id}/retry",
        "discard_url": f"/dead-letters/parses/{parse_id}/discard",
    }


def _unparsed_context(session, message_id: int) -> dict:
    """The Unparsed SMS pane: the SMS, the rules tried, the stored LLM output."""
    message = session.get(Message, message_id)
    if message is None or message.status != "unparsed":
        raise HTTPException(status_code=404)
    parse = session.query(LlmParse).filter(LlmParse.message_id == message_id).one_or_none()
    rules = session.query(Rule).filter(Rule.sender == message.sender).order_by(Rule.position).all()
    tried = [
        {
            "position": rule.position,
            "excerpt": rule.regex if len(rule.regex) <= 60 else rule.regex[:60] + "…",
        }
        for rule in rules
    ]
    return {
        "sender": message.sender,
        "received": message.received_at.strftime("%d %b %Y %H:%M"),
        "message_id": message.id,
        "provider": (parse.provider if parse else None) or "unknown",
        "body": message.body,
        "rules_note": (
            f"{len(rules)} rules for {message.sender}, in order"
            if rules
            else "No rules for this sender yet"
        ),
        "tried": tried,
        "parsed_json": json.dumps(parse.parsed) if parse and parse.parsed else "—",
        "parsed_at": parse.created_at.strftime("%d %b %H:%M") if parse and parse.created_at else "",
        "dismiss_url": f"/unparsed/{message_id}/dismiss",
    }


def _token_detail_context(session) -> Optional[dict]:
    """The token condition pane: the jobs it stopped and the rotation steps."""
    first = token_state.is_expired()
    if first is None:
        return None
    jobs_list = []
    for write in session.query(Write).filter(Write.status == "dead").all():
        if AUTH_MARK not in (write.last_error or ""):
            continue
        message = session.get(Message, write.message_id)
        if message is None:
            continue
        rule = matched_rule(session, message)
        txn = find_transaction([rule], message.body) if rule else None
        label = (
            f"{message.sender} · {_money(txn, rule.type == 'inflow')}"
            if txn
            else f"{message.sender} · write"
        )
        jobs_list.append(
            {
                "time": message.received_at.strftime("%H:%M"),
                "kind": "Write job",
                "label": label,
                "key": f"w{write.id}",
                "now": "dead · stopped at once" if AUTH_MARK in (write.last_error or "") else f"dead · {write.attempts} of {jobs.MAX_ATTEMPTS}",
                "sort": (message.received_at, write.id),
            }
        )
    for parse in session.query(LlmParse).filter(LlmParse.status.is_(None)).all():
        if not parse.last_error or AUTH_MARK not in parse.last_error:
            continue
        message = session.get(Message, parse.message_id)
        if message is None:
            continue
        jobs_list.append(
            {
                "time": message.received_at.strftime("%H:%M"),
                "kind": "LLM parse job",
                "label": f"{message.sender} · LLM parse",
                "key": f"p{parse.id}",
                "now": "dead · stopped at once" if AUTH_MARK in (parse.last_error or "") else f"dead · {parse.attempts} of {jobs.MAX_ATTEMPTS}",
                "sort": (message.received_at, parse.id),
            }
        )
    jobs_list.sort(key=lambda job: job["sort"], reverse=True)
    for job in jobs_list:
        del job["sort"]
    return {
        "first_rejected": first.strftime("%d %b %Y %H:%M"),
        "jobs": jobs_list,
    }


@router.get("/")
def home(request: Request, item: str | None = None):
    # Selection: ?item=<key> wins; otherwise the newest waiting item, then the
    # pinned token row. A key that left the list opens the gone panel.
    selected = _item_key(item) if item is not None else None
    with db_session() as session:
        queue = _queue(session)
        token = _token_condition(session)
        if selected is None:
            selected = queue[0]["key"] if queue else ("token" if token else None)
        waiting = (selected == "token" and token) or any(
            q["key"] == selected for q in queue
        )
        if selected is not None and not waiting:
            detail_kind = "gone"
            d = {
                "outcome": _gone_outcome(
                    session, message_id=_stale_message_id(session, selected)
                )
            }
            selected = None
        elif selected is None:
            detail_kind = "suggestion"
            d = None
        else:
            detail_kind, d = _detail_for(session, selected)
        ctx = {
            "request": request,
            "nav_active": "home",
            "queue": queue,
            "queue_count": len(queue) + (1 if token else 0),
            "tallies": _tallies(queue, token),
            "token": token,
            "selected": selected,
            "detail_kind": detail_kind,
            "d": d,
        }
    return templates.TemplateResponse(request, "needs_you.html", ctx)


def _partial_context(request, session, key: str):
    """The detail-pane partial data for one row route: pane, queue, selection."""
    detail_kind, d = _detail_for(session, key)
    queue = _queue(session)
    token = _token_condition(session)
    return {
        "request": request,
        "d": d,
        "detail_kind": detail_kind,
        "queue": queue,
        "token": token,
        "queue_count": len(queue) + (1 if token else 0),
        "tallies": _tallies(queue, token),
        "selected": key if detail_kind != "gone" else None,
        "queue_oob": True,
    }


# One partial template per detail kind; the gone panel shares the outcome one.
_PARTIALS = {
    "suggestion": "_suggestion_detail.html",
    "write": "_detail_dead_letter.html",
    "parse": "_detail_dead_letter.html",
    "unparsed": "_detail_unparsed.html",
    "token": "_detail_token.html",
    "gone": "_outcome.html",
}


def _render_partial(request, session, key: str):
    ctx = _partial_context(request, session, key)
    return templates.TemplateResponse(request, _PARTIALS[ctx["detail_kind"]], ctx)


@router.get("/suggestions/{suggestion_id}")
def suggestion_detail(request: Request, suggestion_id: int):
    # The HTMX row swap: the detail pane alone, with the queue re-swapped out
    # of band so the selection highlight moves with it (design: .sel follows).
    with db_session() as session:
        return _render_partial(request, session, f"s{suggestion_id}")


@router.get("/dead-letters/writes/{write_id}")
def dead_letter_write_detail(request: Request, write_id: int):
    with db_session() as session:
        return _render_partial(request, session, f"w{write_id}")


@router.get("/dead-letters/parses/{parse_id}")
def dead_letter_parse_detail(request: Request, parse_id: int):
    with db_session() as session:
        return _render_partial(request, session, f"p{parse_id}")


@router.get("/unparsed/{message_id}")
def unparsed_detail(request: Request, message_id: int):
    with db_session() as session:
        return _render_partial(request, session, f"u{message_id}")


@router.get("/token")
def token_detail(request: Request):
    with db_session() as session:
        return _render_partial(request, session, "token")


@router.post("/suggestions/{suggestion_id}/approve")
def approve_route(
    request: Request,
    suggestion_id: int,
    regex: str = Form(...),
    rule_type: str = Form(...),
    account_id: str = Form(default=""),
    category_id: str = Form(default=""),
    create_category: str = Form(default=""),
):
    form = {
        "regex": regex,
        "rule_type": rule_type,
        "account_id": account_id,
        "category_id": category_id,
        "create_category": create_category == "1",
    }
    result = None
    with db_session() as session:
        suggestion = session.get(Suggestion, suggestion_id)
        if suggestion is None:
            raise HTTPException(status_code=404)
        d = _review_context(session, suggestion_id, form=form)
        try:
            # Stale picks must not save, like the rules page checks.
            if d["acc_ok"] and account_id and account_id not in {a["id"] for a in d["accounts"]}:
                raise RuleError("Securo account is required.")
            if (
                d["cat_ok"]
                and category_id
                and category_id not in {c["id"] for c in d["categories"]}
            ):
                raise RuleError("Category no longer exists in Securo's list.")
            result = approve_suggestion(
                session,
                suggestion_id,
                account_id=account_id,
                regex=regex,
                rule_type=rule_type,
                category_id=category_id,
                create_category=form["create_category"],
                client=_client(),
            )
        except RuleError as exc:
            d.update(error=str(exc), hint=exc.hint)
            return templates.TemplateResponse(
                request, "_suggestion_detail.html", {"request": request, "d": d}, status_code=422
            )
        # Already decided by another tab: the panel shows the recorded state.
        done = _done_context(session, suggestion_id, result)
        queue = _queue(session)
        rerun = list((result or {}).get("rerun", []))
        redirect = None if _is_htmx(request) else _redirect_home(session, f"s{suggestion_id}")
    # Commit done: each re-run message re-parses with the new rule and writes.
    # Both paths enqueue: the plain form post must not lose the writes.
    for message_id in rerun:
        jobs.enqueue_write(message_id)
    if redirect is not None:
        return redirect
    return templates.TemplateResponse(
        request,
        "_suggestion_detail.html",
        {"request": request, "done": done, "queue": queue, "queue_oob": True},
    )


@router.post("/suggestions/{suggestion_id}/reject")
def reject_route(request: Request, suggestion_id: int):
    with db_session() as session:
        suggestion = session.get(Suggestion, suggestion_id)
        if suggestion is None:
            raise HTTPException(status_code=404)
        reject_suggestion(session, suggestion_id)
        done = _done_context(session, suggestion_id, None)
        queue = _queue(session)
        if not _is_htmx(request):
            return _redirect_home(session, f"s{suggestion_id}")
    return templates.TemplateResponse(
        request,
        "_suggestion_detail.html",
        {"request": request, "done": done, "queue": queue, "queue_oob": True},
    )

def _settle(request, session, outcome: dict, removed_key: Optional[str]):
    """One action's response: the outcome pane plus the re-swapped queue for
    HTMX, or the no-JS redirect to the next waiting item."""
    queue = _queue(session)
    token = _token_condition(session)
    redirect = None if _is_htmx(request) else _redirect_home(session, removed_key)
    if redirect is not None:
        return redirect
    return templates.TemplateResponse(
        request,
        "_outcome.html",
        {
            "request": request,
            "d": {"outcome": outcome},
            "queue": queue,
            "token": token,
            "queue_count": len(queue) + (1 if token else 0),
            "tallies": _tallies(queue, token),
            "queue_oob": True,
        },
    )


@router.post("/dead-letters/writes/{write_id}/retry")
def retry_write_route(request: Request, write_id: int):
    enqueued: Optional[tuple] = None
    with db_session() as session:
        write = session.get(Write, write_id)
        if write is None:
            raise HTTPException(status_code=404)
        message_id = write.message_id
        message = session.get(Message, message_id)
        if jobs.reset_write_for_retry(session, message_id):
            # The outcome panel shows the message, the delivery, and the account.
            rule = matched_rule(session, message) if message else None
            accounts, _ = _accounts()
            account_name = next(
                (a["name"] for a in accounts if rule and a["id"] == rule.account_id),
                (rule.account_id if rule else "") or "—",
            )
            display = display_status(message.status, "pending") if message else ""
            outcome = _outcome(
                session,
                tone="ok",
                icon="#i-retry",
                headline=f"Retry queued · write job for {message.sender if message else ''}",
                story=(
                    "The worker runs the job again. This row has left the list; "
                    "if the job fails again, it comes back as a new dead letter."
                ),
                rows=[
                    ("Message", display, TONES.get(display, "mut")),
                    ("Securo delivery", "pending", "amb"),
                    ("Account", account_name, ""),
                ],
                message_id=message_id,
                removed_key=f"w{write_id}",
            )
            enqueued = ("write", message_id)
        else:
            # Stale tab: the write is no longer dead-lettered.
            outcome = _gone_outcome(session, message_id=message_id)
        response = _settle(request, session, outcome, f"w{write_id}")
    if enqueued is not None:
        # The job goes on the queue only after the reset committed.
        jobs.enqueue_write(enqueued[1])
    return response


@router.post("/dead-letters/writes/{write_id}/discard")
def discard_write_route(request: Request, write_id: int):
    with db_session() as session:
        write = session.get(Write, write_id)
        if write is None:
            raise HTTPException(status_code=404)
        message_id = write.message_id
        if jobs.discard_write(session, message_id):
            outcome = _outcome(
                session,
                tone="bad",
                icon="#i-trash",
                headline="Discarded · nothing went to Securo",
                story=(
                    "The dead letter has left this list. The SMS stays stored "
                    "and still shows in the SMS browser."
                ),
                message_id=message_id,
                removed_key=f"w{write_id}",
            )
        else:
            outcome = _gone_outcome(session, message_id=message_id)
        return _settle(request, session, outcome, f"w{write_id}")


@router.post("/dead-letters/parses/{parse_id}/retry")
def retry_parse_route(request: Request, parse_id: int):
    enqueued: Optional[int] = None
    with db_session() as session:
        parse = session.get(LlmParse, parse_id)
        if parse is None:
            raise HTTPException(status_code=404)
        message_id = parse.message_id
        message = session.get(Message, message_id)
        if jobs.reset_parse_for_retry(session, message_id):
            display = display_status(message.status, None) if message else ""
            outcome = _outcome(
                session,
                tone="ok",
                icon="#i-retry",
                headline=f"Retry queued · LLM parse job for {message.sender if message else ''}",
                story=(
                    "The worker runs the job again: the SMS rules first, then the "
                    "LLM. This row has left the list; if the job fails again, it "
                    "comes back as a new dead letter."
                ),
                rows=[
                    ("Message", display, TONES.get(display, "mut")),
                    ("LLM provider", parse.provider or "—", ""),
                ],
                message_id=message_id,
                removed_key=f"p{parse_id}",
            )
            enqueued = message_id
        else:
            outcome = _gone_outcome(session, message_id=message_id)
        response = _settle(request, session, outcome, f"p{parse_id}")
    if enqueued is not None:
        jobs.enqueue_parse(enqueued)
    return response


@router.post("/dead-letters/parses/{parse_id}/discard")
def discard_parse_route(request: Request, parse_id: int):
    with db_session() as session:
        parse = session.get(LlmParse, parse_id)
        if parse is None:
            raise HTTPException(status_code=404)
        message_id = parse.message_id
        if jobs.discard_parse(session, message_id):
            outcome = _outcome(
                session,
                tone="bad",
                icon="#i-trash",
                headline="Discarded · nothing went to Securo",
                story=(
                    "The dead letter has left this list. The SMS stays stored "
                    "and still shows in the SMS browser."
                ),
                message_id=message_id,
                removed_key=f"p{parse_id}",
            )
        else:
            outcome = _gone_outcome(session, message_id=message_id)
        return _settle(request, session, outcome, f"p{parse_id}")


@router.post("/unparsed/{message_id}/dismiss")
def dismiss_unparsed_route(request: Request, message_id: int):
    with db_session() as session:
        message = session.get(Message, message_id)
        if message is None:
            raise HTTPException(status_code=404)
        if jobs.dismiss_parse(session, message_id):
            outcome = _outcome(
                session,
                tone="ok",
                icon="#i-check",
                headline="Dismissed · the SMS stays stored",
                story=(
                    "The SMS leaves the Needs-you list and still shows in the SMS "
                    "browser as unparsed."
                ),
                message_id=message_id,
                removed_key=f"u{message_id}",
            )
        else:
            outcome = _gone_outcome(session, message_id=message_id)
        return _settle(request, session, outcome, f"u{message_id}")


@router.post("/token/retry-all")
def retry_all_route(request: Request):
    enqueued: list = []
    with db_session() as session:
        if token_state.is_expired() is None:
            # The episode lifted while the pane was open.
            outcome = _gone_outcome(session)
        else:
            # Every job the token stopped: the 401 dead letters, writes and parses.
            for write in session.query(Write).filter(Write.status == "dead").all():
                if AUTH_MARK in (write.last_error or ""):
                    if jobs.reset_write_for_retry(session, write.message_id):
                        enqueued.append(("write", write.message_id))
            for parse in session.query(LlmParse).filter(LlmParse.status.is_(None)).all():
                if parse.last_error and AUTH_MARK in parse.last_error:
                    if jobs.reset_parse_for_retry(session, parse.message_id):
                        enqueued.append(("parse", parse.message_id))
            outcome = _outcome(
                session,
                tone="ok",
                icon="#i-retry",
                headline=f"Retry queued · {len(enqueued)} jobs stopped by the token",
                story=(
                    "Each job runs again with the current token. A job that still "
                    "sees 401 dead-letters again at once."
                ),
            )
        response = _settle(request, session, outcome, None)
    if enqueued:
        # The jobs go on the queue only after the resets committed.
        for kind, message_id in enqueued:
            if kind == "write":
                jobs.enqueue_write(message_id)
            else:
                jobs.enqueue_parse(message_id)
    return response
