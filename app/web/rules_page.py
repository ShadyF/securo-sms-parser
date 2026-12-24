"""SMS rule manager UI: list, edit, reorder, and the validation-error state.

Server-rendered HTMX fragments over the rule-manager service (app.rules.admin).
The picker lists are live from Securo via app.securo.lists; when a list is
unavailable the form shows a disabled select instead of failing the page.
"""

from pathlib import Path
import re

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from app.securo import lists as securo_lists
from app.web import ledger_proto
from app.web.sms_browser import highlight_regex
from app.db import db_session
from app.models import Rule
from app.rules.admin import RuleError, create_rule, edit_rule, move_rule
from app.rules.validation import MAX_CAPTURE_GROUPS, MAX_PATTERN_LENGTH

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))
templates.env.filters["highlight"] = highlight_regex


def _account_names(accounts: list[dict]) -> dict:
    return {a["id"]: a["name"] for a in accounts}


def _senders(session) -> list[dict]:
    rows = session.execute(
        select(Rule.sender, func.count(Rule.id))
        .group_by(Rule.sender)
        .order_by(Rule.sender)
    ).all()
    return [{"sender": s, "count": c} for s, c in rows]


def _rules_for(session, sender: str | None, names: dict) -> list[dict]:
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
            "account_id": r.account_id,
            # An account id with no live name still shows, as the raw id.
            "account_name": names.get(r.account_id, r.account_id),
            "to_account_id": r.to_account_id or "",
            # A transfer rule names its destination; a normal rule shows none.
            "to_account_name": names.get(r.to_account_id, r.to_account_id) if r.to_account_id else "",
        }
        for r in rules
    ]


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
    account list, and the empty form-state keys every response re-fills."""
    # PROTOTYPE (#24): stub Securo list so the editor renders without Securo.
    if ledger_proto.enabled():
        accounts, available = ledger_proto.SECURO_ACCOUNTS, True
    else:
        accounts, available = securo_lists.accounts()
    names = _account_names(accounts)
    senders = _senders(session)
    original = sender
    if not sender and senders:
        sender = senders[0]["sender"]
    rules = _rules_for(session, sender, names)
    if ledger_proto.enabled():
        ledger_proto.decorate_rules(rules)
    return {
        **(ledger_proto.editor_context(request, None) if ledger_proto.enabled() else {}),
        "request": request,
        "nav_active": "rules",
        "senders": senders,
        "sender": sender,
        "rules": rules,
        "accounts": accounts,
        "acc_ok": available,
        "total": sum(s["count"] for s in senders),
        "open_id": None,
        "is_new": False,
        "error": None,
        "regex_value": "",
        "sender_value": original or "",
        "account_value": "",
        "to_value": "",
        "type_value": "outflow",
        "groups": [],
        "join_position": 1,
        "rule_pos": None,
        "hint": None,
        "max_len": MAX_PATTERN_LENGTH,
        "max_groups": MAX_CAPTURE_GROUPS,
    }


@router.get("/rules")
def rules_page(request: Request, sender: str | None = None):
    with db_session() as session:
        ctx = _base_context(request, session, sender)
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
        ctx.update(
            open_id=rule.id,
            rule_pos=rule.position,
            regex_value=rule.regex,
            sender_value=rule.sender,
            account_value=rule.account_id,
            to_value=rule.to_account_id or "",
            type_value=rule.type,
            groups=group_lines(rule.regex),
        )
        if ledger_proto.enabled():
            ctx.update(ledger_proto.editor_context(request, rule.id))
    return templates.TemplateResponse(request, "rules/_form_response.html", ctx)


@router.post("/rules")
def save_new_rule(
    request: Request,
    sender: str = Form(...),
    regex: str = Form(...),
    account_id: str = Form(default=""),
    rule_type: str = Form(...),
    to_account_id: str = Form(default=""),
    sure_account_id: str = Form(default=""),
    sure_to_account_id: str = Form(default=""),
):
    # PROTOTYPE (#24): with only a Sure key the Securo pick is absent; fake one.
    if ledger_proto.enabled() and not account_id:
        account_id = ledger_proto.SECURO_ACCOUNTS[0]["id"]
    with db_session() as session:
        ctx = _base_context(request, session, sender)
        # Validate and save; a RuleError re-renders the open form with the message.
        try:
            # A stale or deleted account id must not save; the picker list is live.
            if securo_lists.stale_pick(ctx["accounts"], ctx["acc_ok"], account_id):
                raise RuleError("Securo account is required.")
            # A transfer's destination must be live too; empty means a normal rule.
            if to_account_id and securo_lists.stale_pick(
                ctx["accounts"], ctx["acc_ok"], to_account_id
            ):
                raise RuleError("Destination account no longer exists in Securo's list.")
            created = create_rule(
                session,
                sender=sender,
                regex=regex,
                account_id=account_id,
                rule_type=rule_type,
                to_account_id=to_account_id,
            )
        except RuleError as exc:
            ctx.update(
                is_new=True,
                regex_value=regex,
                sender_value=sender,
                account_value=account_id,
                to_value=to_account_id,
                type_value=rule_type,
                groups=group_lines(regex),
                error=str(exc),
                hint=exc.hint,
                sure_value=sure_account_id,
                sure_to_value=sure_to_account_id,
                join_position=len(ctx["rules"]) + 1,
            )
            return templates.TemplateResponse(
                request, "rules/_list_response.html", ctx, status_code=422
            )
        # PROTOTYPE (#24): keep the Sure picks in memory only.
        if ledger_proto.enabled():
            session.flush()
            ledger_proto.SURE_PICKS[created.id] = (sure_account_id, sure_to_account_id)
        # Rebuild the list and sender counts so the saved rule and any new
        # sender row appear in the list pane.
        ctx["rules"] = _rules_for(session, sender, _account_names(ctx["accounts"]))
        if ledger_proto.enabled():
            ledger_proto.decorate_rules(ctx["rules"])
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
    account_id: str = Form(default=""),
    rule_type: str = Form(...),
    to_account_id: str = Form(default=""),
    sure_account_id: str = Form(default=""),
    sure_to_account_id: str = Form(default=""),
):
    # PROTOTYPE (#24): with only a Sure key the Securo pick is absent; fake one.
    if ledger_proto.enabled() and not account_id:
        account_id = ledger_proto.SECURO_ACCOUNTS[0]["id"]
    with db_session() as session:
        rule = session.get(Rule, rule_id)
        if rule is None:
            raise HTTPException(status_code=404)
        # The list keeps the rule's own sender so the open editor matches a row.
        ctx = _base_context(request, session, rule.sender)
        # Validate and save; a RuleError re-renders the open form with the message.
        try:
            # A stale or deleted account id must not save; the picker list is live.
            if securo_lists.stale_pick(ctx["accounts"], ctx["acc_ok"], account_id):
                raise RuleError("Securo account is required.")
            # A transfer's destination must be live too; empty means a normal rule.
            if to_account_id and securo_lists.stale_pick(
                ctx["accounts"], ctx["acc_ok"], to_account_id
            ):
                raise RuleError("Destination account no longer exists in Securo's list.")
            edit_rule(
                session,
                rule_id,
                sender=sender,
                regex=regex,
                account_id=account_id,
                rule_type=rule_type,
                to_account_id=to_account_id,
            )
        except RuleError as exc:
            ctx.update(
                open_id=rule_id,
                rule_pos=rule.position,
                regex_value=regex,
                sender_value=sender,
                account_value=account_id,
                to_value=to_account_id,
                type_value=rule_type,
                groups=group_lines(regex),
                error=str(exc),
                hint=exc.hint,
                sure_value=sure_account_id,
                sure_to_value=sure_to_account_id,
            )
            return templates.TemplateResponse(
                request, "rules/_list_response.html", ctx, status_code=422
            )
        # PROTOTYPE (#24): keep the Sure picks in memory only.
        if ledger_proto.enabled():
            ledger_proto.SURE_PICKS[rule_id] = (sure_account_id, sure_to_account_id)
        # Rebuild the list for the (possibly moved) sender.
        ctx["rules"] = _rules_for(session, rule.sender, _account_names(ctx["accounts"]))
        if ledger_proto.enabled():
            ledger_proto.decorate_rules(ctx["rules"])
    return templates.TemplateResponse(request, "rules/_list_response.html", ctx)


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