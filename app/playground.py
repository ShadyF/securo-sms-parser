"""Regex playground (#17): paste an SMS, get a proposed regex, test it live,
save it as an SMS rule.

The playground is part of the SMS rules page and reuses its pieces: the
account/category pickers and the named-group line from app.rules_ui, the
highlighting from app.browser, the LLM chain from app.llm, and the save path
through app.rules_admin.create_rule. Nothing is stored before save: no
message row, no parse row, no suggestion row (user decision on #17).
"""

from datetime import datetime, timezone
from pathlib import Path
import re
from types import SimpleNamespace
from urllib.parse import quote

from fastapi import APIRouter, Form, Request, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

import app.config as config
from app import llm
from app.browser import highlight_body, regex_legend
from app.db import db_session
from app.models import Rule
from app.regex_validation import (
    MAX_CAPTURE_GROUPS,
    MAX_PATTERN_LENGTH,
    validate_regex_with_hint,
)
from app.rules_admin import RuleError, create_rule
from app.rules_ui import _accounts, _categories, _senders, group_lines

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _provider() -> str | None:
    """The first configured provider's name, or None when none is set."""
    providers = config.llm_providers()
    return providers[0]["name"] if providers else None


def _rule_count(session, sender: str) -> int:
    if not sender:
        return 0
    return (
        session.execute(
            select(func.count(Rule.id)).where(Rule.sender == sender.strip())
        ).scalar_one()
    )


def _sender_rules(session, sender: str) -> list:
    """The sender's rules in order; the LLM prompt and the shadow check read it."""
    if not sender:
        return []
    return (
        session.execute(
            select(Rule).where(Rule.sender == sender.strip()).order_by(Rule.position)
        )
        .scalars()
        .all()
    )


def _shadow_position(session, sender: str, body: str):
    """Position of the earliest existing rule that matches the SMS, else None.

    New rules join at the end, so an earlier rule that matches this SMS makes
    the new one dead weight; the UI warns and names it (user decision on #17).
    """
    if not sender or not body.strip():
        return None
    for rule in _sender_rules(session, sender):
        try:
            if re.search(rule.regex, body, re.IGNORECASE):
                return rule.position
        except re.error:
            # A stored rule that no longer compiles cannot shadow anything.
            continue
    return None


def _run_test(session, sender: str, body: str, regex: str) -> dict:
    """The live-test state for section 3: cap first, then the match.

    The complexity cap runs before every live test (user decision on #17): a
    regex that fails it is never run against the SMS, because Python re has
    no timeout and a pathological pattern must not execute.
    """
    test: dict = {"state": "empty", "shadow": _shadow_position(session, sender, body)}
    if not regex.strip():
        return test
    message, _hint = validate_regex_with_hint(regex)
    if message:
        test["state"] = "notrun"
        return test
    if not body.strip():
        return test
    if re.search(regex, body, re.IGNORECASE) is None:
        test["state"] = "nomatch"
        return test
    test["state"] = "match"
    test["html"] = highlight_body(body, regex)
    test["legend"] = regex_legend(regex, body)
    test["count"] = len(test["legend"])
    return test


def _save_ok(body: str, regex: str, llm_kind: str, account_id: str) -> bool:
    """Save is enabled only when the regex matches the pasted SMS and an
    account is picked.

    User decision on #17: save is blocked until the regex matches, a declined
    answer can never become a rule, and no account is ever preselected (a
    silent default could send real transactions to the wrong account). The
    complexity cap runs first: Python re has no timeout, so a pathological
    pattern must not execute.
    """
    if (
        not body.strip()
        or llm_kind == "declined"
        or not regex.strip()
        or not account_id.strip()
    ):
        return False
    message, _hint = validate_regex_with_hint(regex)
    if message:
        return False
    try:
        return re.search(regex, body, re.IGNORECASE) is not None
    except re.error:
        return False


def _context(request: Request, session, **overrides) -> dict:
    """The shared template contract for every playground render."""
    provider = _provider()
    senders = _senders(session)
    ctx = {
        "request": request,
        "nav_active": "rules",
        "senders": senders,
        "total": sum(s["count"] for s in senders),
        "provider": provider,
        "playground_active": True,
        "max_len": MAX_PATTERN_LENGTH,
        "max_groups": MAX_CAPTURE_GROUPS,
    }
    # The account/category lists feed the save section and the LLM prompt.
    accounts, acc_ok = _accounts()
    categories, cat_ok = _categories()
    ctx.update(
        accounts=accounts,
        acc_ok=acc_ok,
        categories=categories,
        cat_ok=cat_ok,
    )
    ctx.update(
        sender_value="",
        body_value="",
        regex_value="",
        proposal_value="",
        llm_kind_value="",
        account_value="",
        cat_value="",
        type_value="outflow",
        acct_suggested=False,
        cat_suggested=False,
        error=None,
        hint=None,
        act_note=None,
        groups=[],
        save_ok=False,
    )
    ctx.update(overrides)
    sender = ctx["sender_value"]
    body = ctx["body_value"]
    regex = ctx["regex_value"]
    ctx["rule_count"] = _rule_count(session, sender)
    ctx["join_position"] = ctx["rule_count"] + 1
    ctx["groups"] = group_lines(regex)
    ctx["test"] = _run_test(session, sender, body, regex)
    ctx["save_ok"] = _save_ok(body, regex, ctx["llm_kind_value"], ctx["account_value"])
    return ctx


def _lower(request: Request, session, **overrides):
    """Render sections 2-4; the propose and save-error responses swap this."""
    ctx = _context(request, session, **overrides)
    return templates.TemplateResponse(request, "_playground_lower.html", ctx)


@router.get("/rules/playground")
def playground_page(request: Request, sender: str | None = None, body: str | None = None):
    """The full page. sender/body query params prefill the form (the SMS
    browser's "Open in playground" button passes them)."""
    with db_session() as session:
        ctx = _context(
            request, session, sender_value=sender or "", body_value=body or ""
        )
    return templates.TemplateResponse(request, "playground.html", ctx)


@router.post("/rules/playground/propose")
def propose(
    request: Request,
    sender: str = Form(default=""),
    body: str = Form(default=""),
    regex: str = Form(default=""),
    proposal: str = Form(default=""),
    account_id: str = Form(default=""),
    rule_type: str = Form(default="outflow"),
    category_id: str = Form(default=""),
):
    """Ask the first configured provider for a regex. Runs in the request
    because the user waits for it (design note); nothing is stored."""
    providers = config.llm_providers()
    if not providers:
        return _propose_error(request, sender, body, regex, proposal,
                              "Unavailable: no LLM provider is configured.",
                              account_id, rule_type, category_id)
    if not body.strip():
        return _propose_error(request, sender, body, regex, proposal,
                              "Paste an SMS to ask the LLM for a regex.",
                              account_id, rule_type, category_id)

    with db_session() as session:
        sender = sender.strip()
        rules = _sender_rules(session, sender)
        # The prompt classifies against Securo's live lists; unavailable
        # lists simply read "(none)" in the prompt.
        account_list, _acc_ok = _accounts()
        category_list, _cat_ok = _categories()
        # A transient message: the playground stores nothing (user decision).
        transient = SimpleNamespace(
            sender=sender, body=body, received_at=datetime.now(timezone.utc)
        )
        try:
            content = llm.chat(
                providers[0], llm.build_messages(transient, rules, category_list, account_list)
            )
            result = llm.parse_answer(content)
        except llm.LlmError as exc:
            return _propose_error(request, sender, body, regex, proposal,
                                  f"{exc} Try again, or write the regex by hand.",
                                  account_id, rule_type, category_id)

    proposed = result.get("proposed_regex")
    if not isinstance(proposed, str) or not proposed.strip():
        return _propose_error(request, sender, body, regex, proposal,
                              "The answer has no proposed_regex. "
                              "Try again, or write the regex by hand.",
                              account_id, rule_type, category_id)

    # The LLM's account and category names map to live ids for preselection;
    # the suggested hint is honest only when a name actually matched.
    matched_account = next(
        (a["id"] for a in account_list if a.get("name") == result.get("account")), ""
    )
    matched_cat = next(
        (c["id"] for c in category_list if c.get("name") == result.get("category")), ""
    )
    # A refund is a credit: the rule type is inflow (user decision on #17).
    kind = result.get("kind")
    if kind not in ("outflow", "inflow", "refund", "declined"):
        kind = ""
    type_value = "inflow" if kind in ("refund", "inflow") else "outflow"

    with db_session() as session:
        ctx = _context(
            request, session,
            sender_value=sender, body_value=body,
            regex_value=proposed, proposal_value=proposed,
            llm_kind_value=kind,
            account_value=matched_account or account_id,
            cat_value=matched_cat or category_id,
            type_value=type_value,
            acct_suggested=bool(matched_account),
            cat_suggested=bool(matched_cat),
            rule_count=len(rules),
        )
        return templates.TemplateResponse(
            request, "_playground_propose_ok.html", ctx,
            headers={"HX-Trigger": "pg-test"},
        )


def _propose_error(request, sender, body, regex, proposal, note,
                   account_id, rule_type, category_id):
    """A failed propose keeps the form as it was and reports under section 1
    (design note); the regex field keeps what it had."""
    with db_session() as session:
        ctx = _context(
            request, session,
            sender_value=sender.strip(), body_value=body,
            regex_value=regex, proposal_value=proposal,
            account_value=account_id, type_value=rule_type,
            cat_value=category_id, act_note=note,
        )
        return templates.TemplateResponse(
            request, "_playground_propose_err.html", ctx, status_code=422
        )


@router.post("/rules/playground/test")
def live_test(
    request: Request,
    sender: str = Form(default=""),
    body: str = Form(default=""),
    regex: str = Form(default=""),
    proposal: str = Form(default=""),
    account_id: str = Form(default=""),
):
    """Re-run the regex against the pasted SMS and swap section 3; the groups
    line, the regex header, and the bar follow out of band. The hidden
    proposal input rides along so the header can tell edited from proposal,
    and the picked account so the bar's save gate keeps its state."""
    with db_session() as session:
        ctx = _context(
            request, session,
            sender_value=sender.strip(), body_value=body, regex_value=regex,
            proposal_value=proposal, account_value=account_id,
        )
    return templates.TemplateResponse(request, "_playground_test_response.html", ctx)


@router.post("/rules/playground/save")
def save(
    request: Request,
    # Empty strings must reach the route so the RuleError block, not FastAPI's
    # raw 422, reports them (design state 5/6).
    sender: str = Form(default=""),
    body: str = Form(default=""),
    regex: str = Form(default=""),
    account_id: str = Form(default=""),
    rule_type: str = Form(default=""),
    category_id: str = Form(default=""),
    llm_kind: str = Form(default=""),
    proposal: str = Form(default=""),
):
    """Save through the rule manager: the same validation, account mapping,
    and append-at-end placement as #14 (user decisions on #17)."""
    with db_session() as session:
        accounts, acc_ok = _accounts()
        categories, cat_ok = _categories()
        try:
            # A declined answer can never become a rule (user decision).
            if llm_kind == "declined":
                raise RuleError(
                    "A declined-transaction notice does not become an SMS rule."
                )
            if not body.strip():
                raise RuleError("Paste an SMS to start.")
            if not regex.strip():
                raise RuleError("Write or propose a regex before saving.")
            # The cap runs on save, before anything executes (user decision).
            message, hint = validate_regex_with_hint(regex)
            if message:
                raise RuleError(message, hint)
            # Save stays blocked until the regex matches the pasted SMS.
            if re.search(regex, body, re.IGNORECASE) is None:
                raise RuleError(
                    "The regex does not match the pasted SMS. "
                    "Adjust the regex or paste different SMS text."
                )
            # The picker lists are live; stale ids must not save (as #14).
            # No account is preselected, so an empty pick is a user error.
            if not account_id.strip():
                raise RuleError("Securo account is required.")
            if acc_ok and account_id not in {a["id"] for a in accounts}:
                raise RuleError("Securo account is required.")
            if cat_ok and category_id and category_id not in {c["id"] for c in categories}:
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
            ctx = _context(
                request, session,
                sender_value=sender.strip(), body_value=body, regex_value=regex,
                proposal_value=proposal,
                llm_kind_value=llm_kind,
                account_value=account_id, type_value=rule_type,
                cat_value=category_id, error=str(exc), hint=exc.hint,
            )
            return templates.TemplateResponse(
                request, "_playground_save_err.html", ctx, status_code=422
            )
        redirect = f"/rules?sender={quote(sender.strip())}"
    return Response(status_code=200, headers={"HX-Redirect": redirect})