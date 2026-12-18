"""Suggestion inbox (#18): the queue of pending suggestions and the decision UI.

Server-rendered HTMX over the approval service (app.approval). One row per
pending suggestion, newest first; the detail pane reviews one proposed rule,
runs the 30-day test, and carries the two decisions. Rows are ready for #19's
other kinds (dead letters, failures, token expiry) in the same queue.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from app import jobs
from app.approval import approve_suggestion, reject_suggestion
from app.browser import display_status, highlight_body, matched_rule, regex_legend
from app.db import db_session
from app.models import LlmParse, Message, Rule, Suggestion, Write
from app.regex_validation import MAX_CAPTURE_GROUPS, MAX_PATTERN_LENGTH, validate_regex_with_hint
from app.rules_admin import RuleError
from app.rules_engine import find_transaction
from app.rules_ui import _accounts, _categories, _client, group_lines

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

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


def _money(txn) -> str:
    """The captured amount as it shows: two decimals plus the currency."""
    amount = f"{txn.amount:.2f}"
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
    """Pending suggestions, newest first, each with its one-line summary."""
    rows = (
        session.query(Suggestion, Message)
        .join(LlmParse, Suggestion.parse_id == LlmParse.id)
        .join(Message, LlmParse.message_id == Message.id)
        .filter(Suggestion.status == "pending")
        .order_by(Message.received_at.desc(), Message.id.desc())
        .all()
    )
    items = []
    for suggestion, message in rows:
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
                    f'{label} · {prefix}<span class="amt">{escape(_money(txn))}</span>'
                )
        items.append(
            {
                "id": suggestion.id,
                "sender": message.sender,
                "age": _age(message.received_at),
                "summary": summary,
            }
        )
    return items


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
    matched = written_matched = 0
    for row in rows:
        row_txn = find_transaction([preview], row.body) if valid else None
        if row_txn is not None:
            matched += 1
            res = Markup(
                '<span class="res ok"><svg class="i" aria-hidden="true">'
                f'<use href="#i-check"/></svg>{escape(_money(row_txn))}</span>'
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
        write_html = Markup(
            f'<div class="big"><dt>Amount</dt><dd>{escape(_money(txn))}'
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
    rest = [q for q in _queue(session) if q["id"] != suggestion_id]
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


def _redirect_home(session, suggestion_id: int) -> RedirectResponse:
    """The no-JS landing: the queue after the decision, or the inbox top."""
    rest = [q for q in _queue(session) if q["id"] != suggestion_id]
    return RedirectResponse(f"/?item=s{rest[0]['id']}" if rest else "/", status_code=303)


def _is_htmx(request: Request) -> bool:
    return bool(request.headers.get("hx-request"))


@router.get("/")
def home(request: Request, item: str | None = None):
    # Selection: ?item=s{id} wins; otherwise the newest pending suggestion.
    selected = None
    if item is not None:
        if not item.startswith("s") or not item[1:].isdigit():
            raise HTTPException(status_code=404)
        selected = int(item[1:])
    with db_session() as session:
        queue = _queue(session)
        if not any(q["id"] == selected for q in queue):
            # Unknown, decided, or absent: fall back to the newest pending.
            selected = queue[0]["id"] if queue else None
        ctx = {
            "request": request,
            "nav_active": "home",
            "queue": queue,
            "queue_count": len(queue),
            "selected": selected,
            "d": _review_context(session, selected) if selected else None,
        }
    return templates.TemplateResponse(request, "needs_you.html", ctx)


@router.get("/suggestions/{suggestion_id}")
def suggestion_detail(request: Request, suggestion_id: int):
    # The HTMX row swap: the detail pane alone, with the queue re-swapped out
    # of band so the selection highlight moves with it (design: .sel follows).
    with db_session() as session:
        d = _review_context(session, suggestion_id)
        queue = _queue(session)
    return templates.TemplateResponse(
        request,
        "_suggestion_detail.html",
        {"request": request, "d": d, "queue": queue, "selected": suggestion_id, "queue_oob": True},
    )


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
        redirect = None if _is_htmx(request) else _redirect_home(session, suggestion_id)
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
            return _redirect_home(session, suggestion_id)
    return templates.TemplateResponse(
        request,
        "_suggestion_detail.html",
        {"request": request, "done": done, "queue": queue, "queue_oob": True},
    )