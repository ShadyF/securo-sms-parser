"""Regex playground (#17): paste an SMS, get a proposed regex, test it live,
save it as an SMS rule.

The playground is part of the SMS rules page and reuses its pieces: the
account picker and the named-group line from app.web.rules_page, the
highlighting from app.web.sms_browser, the LLM chain from app.pipeline.llm, and the save path
through app.rules.admin.create_rule. Nothing is stored before save: no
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
from app.pipeline import llm
from app import ledger
from app.web.sms_browser import highlight_body, regex_legend
from app.db import db_session
from app.models import Rule
from app.rules.validation import (
    MAX_CAPTURE_GROUPS,
    MAX_PATTERN_LENGTH,
    validate_regex_with_hint,
)
from app.rules.admin import RuleError, create_rule
from app.rules.engine import evaluate, trial
from app.web.rules_page import _senders, group_lines

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))


def _parse_received(value: str):
    """The datetime-local field as the owner's local datetime; empty is now.

    The engine reads only the date part, so the receive time stands in for
    "now" when the field is empty (user decision on #3); the value is read
    in LOCAL_TZ (#6).
    """
    if not value or not value.strip():
        return datetime.now(config.local_tz())
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%dT%H:%M").replace(
            tzinfo=config.local_tz()
        )
    except ValueError:
        return None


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


def _shadow_position(session, sender: str, body: str, received_at):
    """Position of the earliest existing rule that yields a transaction, else None.

    New rules join at the end, so an earlier rule that writes this SMS makes
    the new one dead weight; the UI warns and names it (user decision on
    #17). The engine decides "yields": a rule that matches but captures no
    transaction does not shadow.
    """
    if not sender or not body.strip():
        return None
    for rule in _sender_rules(session, sender):
        try:
            if evaluate([rule], body, received_at).transaction is not None:
                return rule.position
        except re.error:
            # A stored rule that no longer compiles cannot shadow anything.
            continue
    return None


def _run_test(session, sender: str, body: str, regex: str, received_at) -> dict:
    """The live-test state for section 3: cap first, then the engine's verdict.

    The complexity cap runs before every live test (user decision on #17): a
    regex that fails it is never run against the SMS, because Python re has
    no timeout and a pathological pattern must not execute. "Match" means
    the engine builds a transaction, the same verdict save and approve use.
    """
    test: dict = {
        "state": "empty",
        "shadow": _shadow_position(session, sender, body, received_at),
    }
    if not regex.strip():
        return test
    message, _hint = validate_regex_with_hint(regex)
    if message:
        test["state"] = "notrun"
        return test
    if not body.strip():
        return test
    # The trial runs the cap before the regex touches the body.
    if trial(regex, "outflow", "", body, received_at=received_at).transaction is None:
        test["state"] = "nomatch"
        return test
    test["state"] = "match"
    test["html"] = highlight_body(body, regex)
    test["legend"] = regex_legend(regex, body)
    test["count"] = len(test["legend"])
    return test


def _save_ok(body: str, regex: str, llm_kind: str, account_id: str, received_at) -> bool:
    """Save is enabled only when the engine yields a transaction for the
    pasted SMS and an account is picked.

    User decision on #17: save is blocked until the regex writes, a declined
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
    # The trial runs the cap before the regex touches the body, so a
    # pathological pattern never executes.
    return (
        trial(regex, "outflow", account_id, body, received_at=received_at).transaction
        is not None
    )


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
    # The active ledger's account list feeds the save section: a saved rule
    # gets that ledger's account only, like an approved suggestion (spec §7).
    source = ledger.get(ledger.active_ledger(session))
    accounts, acc_ok = source.accounts()
    ctx.update(accounts=accounts, acc_ok=acc_ok, ledger=source.name, ledger_label=source.label)
    ctx.update(
        sender_value="",
        body_value="",
        regex_value="",
        proposal_value="",
        llm_kind_value="",
        account_value="",
        to_value="",
        type_value="outflow",
        acct_suggested=False,
        received_value="",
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
    received_at = _parse_received(ctx["received_value"])
    # An unreadable date stands in for now (as an empty field does); a
    # silent nomatch would hide the typo.
    if received_at is None:
        received_at = datetime.now(config.local_tz())
    ctx["rule_count"] = _rule_count(session, sender)
    ctx["join_position"] = ctx["rule_count"] + 1
    ctx["groups"] = group_lines(regex)
    ctx["test"] = _run_test(session, sender, body, regex, received_at)
    ctx["save_ok"] = _save_ok(
        body, regex, ctx["llm_kind_value"], ctx["account_value"], received_at
    )
    return ctx


def _lower(request: Request, session, **overrides):
    """Render sections 2-4; the propose and save-error responses swap this."""
    ctx = _context(request, session, **overrides)
    return templates.TemplateResponse(request, "playground/_lower.html", ctx)


@router.get("/rules/playground")
def playground_page(request: Request, sender: str | None = None, body: str | None = None):
    """The full page. sender/body query params prefill the form (the SMS
    browser's "Open in playground" button passes them)."""
    with db_session() as session:
        ctx = _context(
            request, session, sender_value=sender or "", body_value=body or ""
        )
    return templates.TemplateResponse(request, "playground/index.html", ctx)


@router.post("/rules/playground/propose")
def propose(
    request: Request,
    sender: str = Form(default=""),
    body: str = Form(default=""),
    regex: str = Form(default=""),
    proposal: str = Form(default=""),
    account_id: str = Form(default=""),
    rule_type: str = Form(default="outflow"),
    to_account_id: str = Form(default=""),
    received: str = Form(default=""),
):
    """Ask the first configured provider for a regex. Runs in the request
    because the user waits for it (design note); nothing is stored."""
    providers = config.llm_providers()
    if not providers:
        return _propose_error(request, sender, body, regex, proposal, received,
                              "Unavailable: no LLM provider is configured.",
                              account_id, rule_type, to_account_id)
    if not body.strip():
        return _propose_error(request, sender, body, regex, proposal, received,
                              "Paste an SMS to ask the LLM for a regex.",
                              account_id, rule_type, to_account_id)

    with db_session() as session:
        sender = sender.strip()
        rules = _sender_rules(session, sender)
        # The prompt classifies against the active ledger's lists only
        # (spec §7); unavailable lists simply read "(none)" in the prompt.
        target = ledger.get(ledger.active_ledger(session))
        account_list, _acc_ok = target.accounts()
        category_list, _cat_ok = target.categories()
        # A transient message: the playground stores nothing (user decision).
        transient = SimpleNamespace(
            sender=sender, body=body, received_at=datetime.now(timezone.utc)
        )
        try:
            content = llm.chat(
                providers[0],
                llm.build_messages(
                    transient, rules, category_list, account_list,
                    ledger_label=target.label,
                ),
            )
            result = llm.parse_answer(content)
        except llm.LlmError as exc:
            return _propose_error(request, sender, body, regex, proposal, received,
                                  f"{exc} Try again, or write the regex by hand.",
                                  account_id, rule_type, to_account_id)

    proposed = result.get("proposed_regex")
    if not isinstance(proposed, str) or not proposed.strip():
        return _propose_error(request, sender, body, regex, proposal, received,
                              "The answer has no proposed_regex. "
                              "Try again, or write the regex by hand.",
                              account_id, rule_type, to_account_id)

    # The answer becomes preselection fields through the shared normalizer;
    # the suggested hint is honest only when a name actually matched.
    fields = llm.normalize_answer(result, account_list, category_list)
    matched_account = fields["account_id"]
    kind = fields["kind"] or ""
    # A refund is a credit: the rule type is inflow (user decision on #17).
    type_value = llm.rule_type_for(kind)

    with db_session() as session:
        ctx = _context(
            request, session,
            sender_value=sender, body_value=body,
            regex_value=proposed, proposal_value=proposed,
            llm_kind_value=kind,
            account_value=matched_account or account_id,
            to_value=to_account_id,
            type_value=type_value,
            acct_suggested=bool(matched_account),
            rule_count=len(rules),
            received_value=received,
        )
        return templates.TemplateResponse(
            request, "playground/_propose_ok.html", ctx,
            headers={"HX-Trigger": "pg-test"},
        )


def _propose_error(request, sender, body, regex, proposal, received, note,
                   account_id, rule_type, to_account_id):
    """A failed propose keeps the form as it was and reports under section 1
    (design note); the regex field keeps what it had."""
    with db_session() as session:
        ctx = _context(
            request, session,
            sender_value=sender.strip(), body_value=body,
            regex_value=regex, proposal_value=proposal,
            account_value=account_id, type_value=rule_type,
            to_value=to_account_id, act_note=note, received_value=received,
        )
        return templates.TemplateResponse(
            request, "playground/_propose_err.html", ctx, status_code=422
        )


@router.post("/rules/playground/test")
def live_test(
    request: Request,
    sender: str = Form(default=""),
    body: str = Form(default=""),
    regex: str = Form(default=""),
    proposal: str = Form(default=""),
    account_id: str = Form(default=""),
    received: str = Form(default=""),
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
            received_value=received,
        )
    return templates.TemplateResponse(request, "playground/_test_response.html", ctx)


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
    to_account_id: str = Form(default=""),
    llm_kind: str = Form(default=""),
    proposal: str = Form(default=""),
    received: str = Form(default=""),
    shown_ledger: str = Form(default="", alias="ledger"),
):
    """Save through the rule manager: the same validation, account mapping,
    and append-at-end placement as #14 (user decisions on #17)."""
    with db_session() as session:
        # The picks are the active ledger's, as the save section showed.
        target_name = ledger.active_ledger(session)
        target = ledger.get(target_name)
        label = target.label
        accounts, acc_ok = target.accounts()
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
            # Save stays blocked until the engine yields a transaction for
            # the pasted SMS (the live test's own verdict). An unreadable
            # date stands in for now, as in the live test.
            received_at = _parse_received(received) or datetime.now(config.local_tz())
            if trial(regex, "outflow", "", body, received_at=received_at).transaction is None:
                raise RuleError(
                    "The regex does not produce a transaction for the pasted SMS. "
                    "Adjust the regex or paste different SMS text."
                )
            # The picker lists are live; stale ids must not save (as #14).
            # No account is preselected, so an empty pick is a user error.
            # A switch since the page loaded would save an account id under
            # the wrong ledger: refuse it and show the new ledger's list.
            if shown_ledger and shown_ledger != target_name:
                raise RuleError(f"The active ledger changed to {label}. Pick a {label} account.")

            # An unreadable list cannot check the pick, so nothing saves.
            if not acc_ok:
                raise RuleError(f"{label} accounts could not be loaded. Retry, then save.")
            if not account_id.strip():
                raise RuleError(f"{label} account is required.")
            if ledger.stale_pick(accounts, acc_ok, account_id):
                raise RuleError(f"{label} account is required.")
            if to_account_id and ledger.stale_pick(
                accounts, acc_ok, to_account_id
            ):
                raise RuleError(f"Destination account no longer exists in {label}'s list.")

            # Only the active ledger gets picks; the other stays "no account".
            create_rule(
                session,
                sender=sender,
                regex=regex,
                rule_type=rule_type,
                accounts={target_name: (account_id, to_account_id)},
                is_transfer=bool(to_account_id),
            )
        except RuleError as exc:
            ctx = _context(
                request, session,
                sender_value=sender.strip(), body_value=body, regex_value=regex,
                proposal_value=proposal,
                llm_kind_value=llm_kind,
                account_value=account_id, type_value=rule_type,
                to_value=to_account_id, error=str(exc), hint=exc.hint,
                received_value=received,
            )
            return templates.TemplateResponse(
                request, "playground/_save_err.html", ctx, status_code=422
            )
        redirect = f"/rules?sender={quote(sender.strip())}"
    return Response(status_code=200, headers={"HX-Redirect": redirect})