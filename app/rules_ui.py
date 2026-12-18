"""SMS rule manager UI: list, edit, reorder, and the validation-error state.

Server-rendered HTMX fragments over the rule-manager service (app.rules_admin).
The account picker is live from Securo via app.accounts; when it is unavailable
the form shows a disabled select instead of failing the page.
"""

from pathlib import Path
import re

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

import app.config as config
from app.accounts import get_accounts
from app.browser import highlight_regex
from app.categories import get_categories
from app.db import db_session
from app.models import Rule
from app.rules_admin import RuleError, create_rule, edit_rule, move_rule
from app.securo_mcp import McpClient, McpError
from app.regex_validation import MAX_CAPTURE_GROUPS, MAX_PATTERN_LENGTH

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["highlight"] = highlight_regex


def _client() -> McpClient:
    return McpClient(config.securo_mcp_url(), config.securo_mcp_token())


def _accounts() -> tuple[list[dict], bool]:
    """The account list for the picker; (accounts, available)."""
    try:
        return get_accounts(_client()), True
    except McpError:
        return [], False


def _categories() -> tuple[list[dict], bool]:
    """The category list for the picker; (categories, available)."""
    try:
        return get_categories(_client()), True
    except McpError:
        return [], False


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
    accounts, available = _accounts()
    categories, cat_ok = _categories()
    names = _account_names(accounts)
    senders = _senders(session)
    original = sender
    if not sender and senders:
        sender = senders[0]["sender"]
    return {
        "request": request,
        "nav_active": "rules",
        "senders": senders,
        "sender": sender,
        "rules": _rules_for(session, sender, names),
        "accounts": accounts,
        "acc_ok": available,
        "categories": categories,
        "cat_ok": cat_ok,
        "total": sum(s["count"] for s in senders),
        "open_id": None,
        "is_new": False,
        "error": None,
        "regex_value": "",
        "sender_value": original or "",
        "account_value": "",
        "cat_value": "",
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
    # HTMX (sender select, cancel) swaps just the detail pane; a direct load is
    # the whole page.
    if request.headers.get("hx-request"):
        return templates.TemplateResponse(request, "_rules_pane.html", ctx)
    return templates.TemplateResponse(request, "rules.html", ctx)


@router.get("/rules/new")
def new_rule_form(request: Request, sender: str | None = None):
    with db_session() as session:
        ctx = _base_context(request, session, sender)
        ctx.update(is_new=True, join_position=len(ctx["rules"]) + 1)
    return templates.TemplateResponse(request, "_rules_form_response.html", ctx)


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
            cat_value=rule.category_id or "",
            type_value=rule.type,
            groups=group_lines(rule.regex),
        )
    return templates.TemplateResponse(request, "_rules_form_response.html", ctx)


@router.post("/rules")
def save_new_rule(
    request: Request,
    sender: str = Form(...),
    regex: str = Form(...),
    account_id: str = Form(default=""),
    rule_type: str = Form(...),
    category_id: str = Form(default=""),
):
    with db_session() as session:
        ctx = _base_context(request, session, sender)
        # Validate and save; a RuleError re-renders the open form with the message.
        try:
            # A stale or deleted account id must not save; the picker list is live.
            if ctx["acc_ok"] and account_id not in {a["id"] for a in ctx["accounts"]}:
                raise RuleError("Securo account is required.")
            # The category is optional, but a stale id must not save either.
            if (
                ctx["cat_ok"]
                and category_id
                and category_id not in {c["id"] for c in ctx["categories"]}
            ):
                raise RuleError("Category no longer exists in Securo's list.")
            create_rule(
                session,
                sender=sender,
                regex=regex,
                account_id=account_id,
                rule_type=rule_type,
                category_id=category_id,
            )
        except RuleError as exc:
            ctx.update(
                is_new=True,
                regex_value=regex,
                sender_value=sender,
                account_value=account_id,
                cat_value=category_id,
                type_value=rule_type,
                groups=group_lines(regex),
                error=str(exc),
                hint=exc.hint,
                join_position=len(ctx["rules"]) + 1,
            )
            return templates.TemplateResponse(
                request, "_rules_list_response.html", ctx, status_code=422
            )
        # Rebuild the list and sender counts so the saved rule and any new
        # sender row appear in the list pane.
        ctx["rules"] = _rules_for(session, sender, _account_names(ctx["accounts"]))
        ctx["senders"] = _senders(session)
        ctx["total"] = sum(s["count"] for s in ctx["senders"])
        ctx["sender"] = sender
        ctx["new_sender"] = sender
        ctx["senders_oob"] = True
    return templates.TemplateResponse(request, "_rules_list_response.html", ctx)


@router.post("/rules/{rule_id}")
def save_edit_rule(
    request: Request,
    rule_id: int,
    sender: str = Form(...),
    regex: str = Form(...),
    account_id: str = Form(default=""),
    rule_type: str = Form(...),
    category_id: str = Form(default=""),
):
    with db_session() as session:
        rule = session.get(Rule, rule_id)
        if rule is None:
            raise HTTPException(status_code=404)
        # The list keeps the rule's own sender so the open editor matches a row.
        ctx = _base_context(request, session, rule.sender)
        # Validate and save; a RuleError re-renders the open form with the message.
        try:
            # A stale or deleted account id must not save; the picker list is live.
            if ctx["acc_ok"] and account_id not in {a["id"] for a in ctx["accounts"]}:
                raise RuleError("Securo account is required.")
            # The category is optional, but a stale id must not save either.
            if (
                ctx["cat_ok"]
                and category_id
                and category_id not in {c["id"] for c in ctx["categories"]}
            ):
                raise RuleError("Category no longer exists in Securo's list.")
            edit_rule(
                session,
                rule_id,
                sender=sender,
                regex=regex,
                account_id=account_id,
                rule_type=rule_type,
                category_id=category_id,
            )
        except RuleError as exc:
            ctx.update(
                open_id=rule_id,
                rule_pos=rule.position,
                regex_value=regex,
                sender_value=sender,
                account_value=account_id,
                cat_value=category_id,
                type_value=rule_type,
                groups=group_lines(regex),
                error=str(exc),
                hint=exc.hint,
            )
            return templates.TemplateResponse(
                request, "_rules_list_response.html", ctx, status_code=422
            )
        # Rebuild the list for the (possibly moved) sender.
        ctx["rules"] = _rules_for(session, rule.sender, _account_names(ctx["accounts"]))
    return templates.TemplateResponse(request, "_rules_list_response.html", ctx)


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
    return templates.TemplateResponse(request, "_rules_list_response.html", ctx)