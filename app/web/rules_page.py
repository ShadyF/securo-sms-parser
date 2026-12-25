"""SMS rule manager UI: list, edit, reorder, and the validation-error state.

Server-rendered HTMX fragments over the rule-manager service (app.rules.admin).
The editor is a ledger grid (#24, variant B): one row per ledger, active ledger
first, with an account, a transfer destination and what happens for that ledger.
The picker lists are live from each ledger via the ledger seam (app.ledger); when
a list is unavailable the row shows a disabled select instead of failing the page.
"""

from pathlib import Path
import re
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from app import ledger
from app.web.sms_browser import highlight_regex
from app.db import db_session
from app.models import Rule
from app.pipeline import jobs, no_account
from app.rules.admin import RuleError, create_rule, edit_rule, move_rule
from app.rules.validation import MAX_CAPTURE_GROUPS, MAX_PATTERN_LENGTH

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))
templates.env.filters["highlight"] = highlight_regex


# The env vars a ledger with no key needs, named in its muted grid row.
ENV_VARS = {
    ledger.SECURO: "SECURO_MCP_URL and SECURO_MCP_TOKEN",
    ledger.SURE: "SURE_API_URL and SURE_API_KEY",
}

# Owner-facing ledger names for the grid, the closed rows and the refusals.
LABELS = {ledger.SECURO: "Securo", ledger.SURE: "Sure"}


def _ledgers(session) -> list[dict]:
    """One entry per ledger, the active ledger first, with its live account list.

    An unset ledger is listed too, so the grid can show its muted row; its
    list is never fetched.
    """
    active = ledger.active_ledger(session)
    order = [active] + [name for name in ledger.LEDGERS if name != active]
    rows = []
    for name in order:
        configured = ledger.configured(name)

        # Only a ledger with its keys set is asked for its accounts.
        accounts, available = ledger.get(name).accounts() if configured else ([], False)
        rows.append(
            {
                "key": name,
                "label": LABELS[name],
                "active": name == active,
                "configured": configured,
                "env": ENV_VARS[name],
                "accounts": accounts,
                "acc_ok": available,
                "names": {a["id"]: a["name"] for a in accounts},
            }
        )
    return rows


def _senders(session) -> list[dict]:
    rows = session.execute(
        select(Rule.sender, func.count(Rule.id))
        .group_by(Rule.sender)
        .order_by(Rule.sender)
    ).all()
    return [{"sender": s, "count": c} for s, c in rows]


def _account_lines(rule: Rule, ledgers: list[dict]) -> list[dict]:
    """The closed row's one line per ledger: account, and destination for a
    transfer. Ledgers with no key are left out unless no ledger has one."""
    shown = [row for row in ledgers if row["configured"]] or ledgers
    lines = []
    for row in shown:
        # A transfer half filled in has no account for the ledger (GLOSSARY).
        account, destination = rule.accounts_for(row["key"])
        names = row["names"]
        lines.append(
            {
                "label": row["label"],
                # An account id with no live name still shows, as the raw id.
                "account": names.get(account, account) if account else "",
                "destination": names.get(destination, destination) if destination else "",
            }
        )
    return lines


def _rules_for(session, sender: str | None, ledgers: list[dict]) -> list[dict]:
    if not sender:
        return []
    rules = (
        session.execute(
            select(Rule).where(Rule.sender == sender).order_by(Rule.position)
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": r.id,
            "position": r.position,
            "regex": r.regex,
            "type": r.type,
            "is_transfer": r.is_transfer,
            "lines": _account_lines(r, ledgers),
        }
        for r in rules
    ]


def _empty_picks() -> dict:
    """The form's per-ledger (account, destination) values with nothing picked."""
    return {name: ("", "") for name in ledger.LEDGERS}


def _form_picks(
    securo_account_id: str,
    securo_to_account_id: str,
    sure_account_id: str,
    sure_to_account_id: str,
) -> dict:
    """The submitted (account, destination) per ledger the grid could edit.

    A ledger with no key has no pickers, so it is left out and keeps what
    it has. A destination arrives only while Transfer is ticked.
    """
    submitted = {
        ledger.SECURO: (securo_account_id, securo_to_account_id),
        ledger.SURE: (sure_account_id, sure_to_account_id),
    }
    return {name: picks for name, picks in submitted.items() if ledger.configured(name)}


def _check_picks(picks: dict, is_transfer: bool) -> None:
    """Refuse a pick that left its ledger's live list (a stale pick).

    A saved account that Sure now omits, such as a disabled account, counts
    as stale too, so the owner picks again instead of saving a dead id.
    """
    for name, (account, destination) in picks.items():
        # The account always, the destination only when it will be stored.
        label = LABELS[name]
        if ledger.refuses_pick(name, "accounts", account):
            raise RuleError(
                f"The {label} account is no longer in {label}'s list. Pick another.",
                field="accounts",
            )
        if is_transfer and ledger.refuses_pick(name, "accounts", destination):
            raise RuleError(
                f"The {label} destination is no longer in {label}'s list. Pick another.",
                field="accounts",
            )


def _no_ledger_error() -> RuleError:
    """The refusal when no ledger has a key, so no account can be picked."""
    return RuleError(
        "No ledger has a key set, so no account can be picked.",
        "Set " + " or ".join(ENV_VARS[name] for name in ledger.LEDGERS) + ".",
        field="accounts",
    )


# Named-group -> Securo field, per the decision comment on #11. payee also fills
# description when the regex has no description group; day/month/year fill date.
def group_lines(regex: str) -> list:
    """The named-group line under the regex field: [(names, target), ...]."""
    try:
        names = re.compile(regex).groupindex
    except re.error:
        return []
    lines = []
    if "currency" in names:
        lines.append((["currency"], "currency"))
    if "amount" in names:
        lines.append((["amount"], "amount"))
    if "payee" in names:
        target = (
            "payee"
            if "description" in names
            else "payee, and description (no description group)"
        )
        lines.append((["payee"], target))
    if "description" in names:
        lines.append((["description"], "description"))
    if {"day", "month", "year"} <= set(names):
        lines.append((["day", "month", "year"], "date"))
    else:
        for n in ("day", "month", "year"):
            if n in names:
                lines.append(([n], "date"))
    # Groups outside the known set fill no Securo field; the engine ignores them.
    return lines


def _base_context(request: Request, session, sender: str | None) -> dict:
    """The shared template contract: senders, the selected sender's rules, the
    ledger grid, and the empty form-state keys every response re-fills."""
    ledgers = _ledgers(session)
    senders = _senders(session)
    original = sender
    if not sender and senders:
        sender = senders[0]["sender"]
    return {
        "request": request,
        "nav_active": "rules",
        "senders": senders,
        "sender": sender,
        "ledgers": ledgers,
        "rules": _rules_for(session, sender, ledgers),
        "total": sum(s["count"] for s in senders),
        "open_id": None,
        "is_new": False,
        "error": None,
        "error_field": None,
        "regex_value": "",
        "sender_value": original or "",
        "picks": _empty_picks(),
        "transfer_value": False,
        "type_value": "outflow",
        "groups": [],
        "join_position": 1,
        "rule_pos": None,
        "hint": None,
        "max_len": MAX_PATTERN_LENGTH,
        "max_groups": MAX_CAPTURE_GROUPS,
    }


def _open_rule(ctx: dict, rule: Rule) -> None:
    """Fill the editor context with one stored rule, so its row opens."""
    # Fill the grid with every ledger's stored picks, keyed like the form.
    ctx.update(
        open_id=rule.id,
        rule_pos=rule.position,
        regex_value=rule.regex,
        sender_value=rule.sender,
        picks={
            name: (
                getattr(rule, f"{name}_account_id") or "",
                getattr(rule, f"{name}_to_account_id") or "",
            )
            for name in ledger.LEDGERS
        },
        transfer_value=rule.is_transfer,
        type_value=rule.type,
        groups=group_lines(rule.regex),
    )


@router.get("/rules")
def rules_page(request: Request, sender: str | None = None, rule: str | None = None):
    # A per-rule URL (?rule=ID, spec §6) opens that rule's sender list with
    # its editor open. A rule that is gone leaves the plain list; an id that
    # is not a number is a 404, like the SMS page's ?sms=.
    if rule not in (None, "") and not rule.isdigit():
        raise HTTPException(status_code=404)
    rule_id = int(rule) if rule else None
    with db_session() as session:
        found = session.get(Rule, rule_id) if rule_id is not None else None
        ctx = _base_context(request, session, found.sender if found else sender)
        if found is not None:
            _open_rule(ctx, found)
    # HTMX (sender select, cancel) swaps the detail pane and refreshes the sender
    # list out of band so the highlight follows; a direct load is the whole page.
    if request.headers.get("hx-request"):
        return templates.TemplateResponse(request, "rules/_select_response.html", ctx)
    return templates.TemplateResponse(request, "rules/index.html", ctx)


@router.get("/rules/new")
def new_rule_form(request: Request, sender: str | None = None):
    with db_session() as session:
        ctx = _base_context(request, session, sender)
        ctx.update(is_new=True, join_position=len(ctx["rules"]) + 1)
    return templates.TemplateResponse(request, "rules/_form_response.html", ctx)


@router.get("/rules/{rule_id}/edit")
def edit_rule_form(request: Request, rule_id: int):
    with db_session() as session:
        rule = session.get(Rule, rule_id)
        if rule is None:
            raise HTTPException(status_code=404)
        ctx = _base_context(request, session, rule.sender)
        _open_rule(ctx, rule)
    return templates.TemplateResponse(request, "rules/_form_response.html", ctx)


@router.post("/rules")
def save_new_rule(
    request: Request,
    sender: str = Form(...),
    regex: str = Form(...),
    rule_type: str = Form(...),
    is_transfer: str = Form(default=""),
    securo_account_id: str = Form(default=""),
    securo_to_account_id: str = Form(default=""),
    sure_account_id: str = Form(default=""),
    sure_to_account_id: str = Form(default=""),
):
    # The grid's picks for ledgers with a key, and the Transfer checkbox.
    picks = _form_picks(
        securo_account_id, securo_to_account_id, sure_account_id, sure_to_account_id
    )
    transfer = bool(is_transfer)
    with db_session() as session:
        ctx = _base_context(request, session, sender)

        # Validate and save; a RuleError re-renders the open form with the message.
        try:
            if not picks:
                raise _no_ledger_error()
            _check_picks(picks, transfer)
            create_rule(
                session,
                sender=sender,
                regex=regex,
                rule_type=rule_type,
                accounts=picks,
                is_transfer=transfer,
            )
        except RuleError as exc:
            ctx.update(
                is_new=True,
                regex_value=regex,
                sender_value=sender,
                picks={**ctx["picks"], **picks},
                transfer_value=transfer,
                type_value=rule_type,
                groups=group_lines(regex),
                error=str(exc),
                error_field=exc.field,
                hint=exc.hint,
                join_position=len(ctx["rules"]) + 1,
            )
            return templates.TemplateResponse(
                request, "rules/_list_response.html", ctx, status_code=422
            )

        # Rebuild the list and sender counts so the saved rule and any new
        # sender row appear in the list pane.
        ctx["rules"] = _rules_for(session, sender, ctx["ledgers"])
        ctx["senders"] = _senders(session)
        ctx["total"] = sum(s["count"] for s in ctx["senders"])
        ctx["sender"] = sender
        ctx["new_sender"] = sender
        ctx["senders_oob"] = True
    return templates.TemplateResponse(request, "rules/_list_response.html", ctx)


@router.post("/rules/{rule_id}")
def save_edit_rule(
    request: Request,
    rule_id: int,
    sender: str = Form(...),
    regex: str = Form(...),
    rule_type: str = Form(...),
    is_transfer: str = Form(default=""),
    securo_account_id: str = Form(default=""),
    securo_to_account_id: str = Form(default=""),
    sure_account_id: str = Form(default=""),
    sure_to_account_id: str = Form(default=""),
):
    # The grid's picks for ledgers with a key, and the Transfer checkbox.
    picks = _form_picks(
        securo_account_id, securo_to_account_id, sure_account_id, sure_to_account_id
    )
    transfer = bool(is_transfer)
    with db_session() as session:
        rule = session.get(Rule, rule_id)
        if rule is None:
            raise HTTPException(status_code=404)
        # The list keeps the rule's own sender so the open editor matches a row.
        ctx = _base_context(request, session, rule.sender)

        # Validate and save; a RuleError re-renders the open form with the message.
        try:
            if not picks:
                raise _no_ledger_error()
            _check_picks(picks, transfer)
            edit_rule(
                session,
                rule_id,
                sender=sender,
                regex=regex,
                rule_type=rule_type,
                accounts=picks,
                is_transfer=transfer,
            )
        except RuleError as exc:
            ctx.update(
                open_id=rule_id,
                rule_pos=rule.position,
                regex_value=regex,
                sender_value=sender,
                picks={**ctx["picks"], **picks},
                transfer_value=transfer,
                type_value=rule_type,
                groups=group_lines(regex),
                error=str(exc),
                error_field=exc.field,
                hint=exc.hint,
            )
            return templates.TemplateResponse(
                request, "rules/_list_response.html", ctx, status_code=422
            )

        # Rebuild the list for the (possibly moved) sender.
        ctx["rules"] = _rules_for(session, rule.sender, ctx["ledgers"])

        # A rule that now has an account for a ledger whose refusals wait
        # on it offers to write them (#40); declining leaves the Inbox row.
        ctx["offers"] = _write_offers(session, rule)
    return templates.TemplateResponse(request, "rules/_list_response.html", ctx)


def _write_offers(session, rule: Rule) -> list[dict]:
    """One offer per ledger with refused SMS that the saved rule can now write."""
    offers = []
    for name in ledger.LEDGERS:
        # Only a ledger the rule has an account for can take the SMS now.
        if rule.accounts_for(name)[0] is None:
            continue
        count = len(no_account.waiting(session, name, rule.id))
        if count:
            offers.append(
                {
                    "ledger": name,
                    "label": LABELS[name],
                    "count": count,
                    "url": f"/rules/{rule.id}/write-waiting/{name}",
                }
            )
    return offers


@router.post("/rules/{rule_id}/write-waiting/{ledger_name}")
def write_waiting_route(request: Request, rule_id: int, ledger_name: str):
    """Accept the save offer: write the rule's refused SMS to one ledger (#40)."""
    # An unknown ledger or rule is a bad link.
    if ledger_name not in ledger.LEDGERS:
        raise HTTPException(status_code=404)
    with db_session() as session:
        rule = session.get(Rule, rule_id)
        if rule is None:
            raise HTTPException(status_code=404)
        sender = rule.sender

        # A stale offer whose rule lost its account writes nothing: each SMS
        # would only be refused again. Otherwise the same reset as the Inbox
        # row's Retry all: each SMS takes the rule's account as it is now
        # and the category from payee memory.
        has_account = rule.accounts_for(ledger_name)[0] is not None
        queued = jobs.retry_no_account(session, ledger_name, rule_id) if has_account else []

    # The writes go on the queue only after the resets committed.
    for message_id in queued:
        jobs.enqueue_write(message_id, ledger_name)

    # HTMX swaps the offer for its result; a plain post returns to the rule.
    if not request.headers.get("hx-request"):
        return RedirectResponse(
            f"/rules?sender={quote(sender)}&rule={rule_id}", status_code=303
        )
    return templates.TemplateResponse(
        request,
        "rules/_offer_result.html",
        {
            "request": request,
            "label": LABELS[ledger_name],
            "count": len(queued),
            "has_account": has_account,
        },
    )


@router.post("/rules/{rule_id}/move")
def move_rule_route(request: Request, rule_id: int, direction: str):
    with db_session() as session:
        rule = session.get(Rule, rule_id)
        if rule is None:
            raise HTTPException(status_code=404)
        try:
            move_rule(session, rule_id, direction)
        except RuleError:
            pass  # A bad direction leaves the order unchanged; re-render it.
        ctx = _base_context(request, session, rule.sender)
    return templates.TemplateResponse(request, "rules/_list_response.html", ctx)