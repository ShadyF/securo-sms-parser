"""The detail panes (#18, extended by #19): one view model per queue kind.

Each function builds the plain values one pane template renders; the markup
lives in the templates and inbox/_macros.html. The suggestion review carries
the owner's submitted picks back when a decision failed validation.
"""

import json
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException
from markupsafe import escape

from app.pipeline import jobs
from app import ledger
from app.pipeline import auth_episode, no_account, notify
from app.web.sms_browser import (
    date_label,
    display_status,
    highlight_body,
    matched_rule,
    regex_legend,
    stored_rule_id,
    write_statuses,
)
from app.web.inbox import keys
from app.web.inbox.queue import VERDICTS, VERDICT_FALLBACK, items, money
from app.pipeline.llm import rule_type_for
from app.models import LlmParse, Message, ParsedTransaction, Rule, Suggestion, Write
from app.rules.validation import (
    MAX_CAPTURE_GROUPS,
    MAX_PATTERN_LENGTH,
    validate_regex_with_hint,
)
from app.rules.engine import find_transaction, trial
from app.web.rules_page import group_lines

# The test run window: the sender's messages from the last 30 days.
TEST_WINDOW_DAYS = 30


def review_context(session, suggestion_id: int, form: Optional[dict] = None) -> dict:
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
    rule_type = form.get("rule_type") or rule_type_for(suggestion.suggested_type)
    # A submitted pick wins, even when empty; otherwise the suggestion leads.
    account_value = form.get("account_id")
    if account_value is None:
        account_value = suggestion.suggested_account_id or ""
    # The Transfer pick: empty means a normal rule (#21).
    to_value = form.get("to_account_id") or ""

    # Approval fills the active ledger's account only (spec §7), so the
    # pickers list that ledger. A suggestion made before a ledger switch
    # names the other ledger's account; the stale check below blanks it.
    target = ledger.active_ledger(session)
    source = ledger.get(target)
    accounts, acc_ok = source.accounts()
    if acc_ok and account_value and account_value not in {a["id"] for a in accounts}:
        account_value = ""

    validation_error, validation_hint = validate_regex_with_hint(regex)
    valid = validation_error is None

    # The write preview runs the engine's trial on the effective regex; a
    # regex without date groups falls back to the SMS receive date.
    txn = (
        trial(
            regex, rule_type, account_value, message.body,
            received_at=message.received_at, to_account_id=to_value,
        ).transaction
        if valid
        else None
    )

    # The test run: every message from the sender in the last 30 days.
    since = datetime.now(timezone.utc) - timedelta(days=TEST_WINDOW_DAYS)
    rows = (
        session.query(Message)
        .filter(Message.sender == message.sender, Message.received_at >= since)
        .order_by(Message.received_at.desc(), Message.id.desc())
        .all()
    )
    # Each row's ledger write statuses and parsed rule, in one query each.
    statuses = write_statuses(session, [r.id for r in rows])
    rule_ids = (
        dict(
            session.query(ParsedTransaction.message_id, ParsedTransaction.rule_id).filter(
                ParsedTransaction.message_id.in_([r.id for r in rows])
            )
        )
        if rows
        else {}
    )
    refund_display = suggestion.suggested_type == "refund"
    matched = written_matched = 0
    test_rows = []
    for row in rows:
        row_txn = (
            trial(
                regex, rule_type, account_value, row.body,
                received_at=row.received_at, to_account_id=to_value,
            ).transaction
            if valid
            else None
        )
        if row_txn is not None:
            matched += 1
        display = display_status(row.status, statuses.get(row.id, ()))
        if row_txn is not None and display == "written":
            written_matched += 1
        # The stored rule_id wins; only legacy rows recompute (#8).
        rule = matched_rule(session, row, rule_ids.get(row.id))
        test_rows.append(
            {
                "this": row.id == message.id,
                "date": row.received_at.strftime("%d %b"),
                "excerpt": highlight_body(row.body, regex) if valid else escape(row.body),
                "matched": row_txn is not None,
                "amount": money(row_txn, refund_display) if row_txn is not None else None,
                "now": display + (f" · rule {rule.position}" if rule else ""),
            }
        )

    label, tone = VERDICTS.get(suggestion.verdict, VERDICT_FALLBACK)
    why = {
        "format_variation": (
            f"Same transaction shape as an existing rule for {message.sender}, new wording"
        ),
        "new": f"A shape no existing rule for {message.sender} covers",
    }.get(suggestion.verdict, "Proposed by the LLM for this sender")

    # The account cell: the live name of the effective pick.
    acc_name = ""
    if account_value:
        acc_name = next(
            (a["name"] for a in accounts if a["id"] == account_value), account_value
        )

    # The destination cell of a transfer rule: the live name of the pick.
    to_name = next((a["name"] for a in accounts if a["id"] == to_value), to_value)

    # The write preview leads with the amount, per the design's .tpl grid.
    write_preview = None
    if txn is not None:
        if rule_type == "outflow":
            amount_sub = "Outflow · written as a debit"
        elif suggestion.suggested_type == "refund":
            amount_sub = "Refund · written as money in"
        else:
            amount_sub = "Inflow · written as a credit"
        write_preview = {
            "amount": money(txn, refund_display),
            "amount_sub": amount_sub,
            "date": date_label(txn.date),
            "description": txn.description,
            "payee": txn.payee or "—",
            "to_name": to_name,
            "account": {"value": account_value, "name": acc_name},
        }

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
        "write_preview": write_preview,
        "test_rows": test_rows,
        "matched": matched,
        "written_matched": written_matched,
        "total": len(rows),
        "test_window": TEST_WINDOW_DAYS,
        "ledger": target,
        "ledger_label": source.label,
        "accounts": accounts,
        "acc_ok": acc_ok,
        "account_value": account_value,
        "suggested_account_id": suggestion.suggested_account_id or "",
        "to_value": to_value,
        "type_value": rule_type,
        "approve_disabled": (not valid) or (not acc_ok) or (not account_value) or (txn is None),
        # Locked stays off whatever the owner picks; a missing pick is fixable.
        "approve_locked": (not valid) or (not acc_ok),
        "max_len": MAX_PATTERN_LENGTH,
        "max_groups": MAX_CAPTURE_GROUPS,
    }


def done_context(session, suggestion_id: int, result: Optional[dict]) -> dict:
    """The outcome panel data: the decision as it now stands in the database."""
    suggestion = session.get(Suggestion, suggestion_id)
    parse = session.get(LlmParse, suggestion.parse_id)
    message = session.get(Message, parse.message_id) if parse else None
    # The approved rule's ledger names the account and the delivery; a
    # decision without a result (reject, lost race) shows the active one.
    target = (result or {}).get("ledger") or ledger.active_ledger(session)
    source = ledger.get(target)
    accounts, _ = source.accounts()
    account_id = (result or {}).get("account_id", "")
    account_name = next((a["name"] for a in accounts if a["id"] == account_id), account_id)

    # Next in the queue: whatever is still pending after this decision.
    rest = [
        q for q in items(session) if q["key"] != keys.suggestion_key(suggestion_id)
    ]
    # The approved SMS is written to that ledger, so its write is the delivery.
    write = (
        session.query(Write)
        .filter(Write.message_id == message.id, Write.ledger == target)
        .one_or_none()
        if message
        else None
    )

    # The headline carries the decision; a lost race to another tab keeps the
    # recorded state without inventing a rule position.
    if suggestion.status == "approved" and result:
        headline = f"Approved · rule {result['rule_position']} for {message.sender if message else ''} is live"
        story = (
            f"The SMS from {message.received_at.strftime('%d %b') if message else ''} "
            f"re-ran through the rule engine as rule {result['rule_position']}. "
            "It is queued to parse; its category is picked per SMS."
        )
    elif suggestion.status == "approved":
        headline = "Approved in another tab"
        story = "This suggestion was decided while your tab was open. The recorded decision stands."
    elif suggestion.status == "rejected":
        headline = "Rejected · no rule created"
        story = f"The decision is recorded. The SMS stays stored; nothing went to {source.label}."
    else:
        headline = f"Decided elsewhere · {suggestion.status}"
        story = "This suggestion was decided while your tab was open. The recorded decision stands."

    # The parse job creates the write row, so right after approval none exists.
    delivery = write.status if write else "queued"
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
        "ledger_label": source.label,
        "rerun_extra": len(result["rerun"]) - 1 if result else 0,
        "message_status": display_status(message.status, [write.status] if write else ())
        if message
        else "",
        "delivery": delivery,
        "delivery_tone": delivery_tone,
        "next": rest[0] if rest else None,
    }


def dead_letter_write_context(session, write_id: int) -> dict:
    """The dead-letter (or retrying) write job pane: error, SMS, failed write."""
    write = session.get(Write, write_id)
    if write is None:
        raise HTTPException(status_code=404)
    message = session.get(Message, write.message_id)
    if message is None:
        raise HTTPException(status_code=404)
    auth = write.error_kind == "auth"
    dead = write.status == "dead"
    # The stored rule_id wins; only legacy rows recompute (#8).
    rule = matched_rule(session, message, stored_rule_id(write))
    # The write that failed: the transaction stored at parse time (#8); a row
    # stored before that recomputes from the rule that matches the SMS.
    txn = jobs.stored_transaction(write)
    if txn is None and rule is not None:
        txn = find_transaction(
            [rule], message.body, received_at=message.received_at, ledger=write.ledger
        )

    # Names come from the lists of the ledger this write went to.
    target = ledger.get(write.ledger)
    accounts, _ = target.accounts()
    account_id = txn.account_id if txn else (rule.accounts_for(write.ledger)[0] if rule else "")
    account_name = next((a["name"] for a in accounts if a["id"] == account_id), account_id or "—")
    category_name = ""
    category_id = txn.category_id if txn else None
    if category_id:
        categories, _ = target.categories()
        category_name = next((c["name"] for c in categories if c["id"] == category_id), category_id)

    # The auth line belongs to the template: it links the episode row.
    if auth:
        why = ""
    elif write.error_kind == "no_transaction":
        # Nothing could be built from this SMS; attempts never started (#1).
        why = "No transaction could be built from this SMS with the current rules."
    elif write.error_kind == "rejected":
        # The ledger refused the data itself; the retry takes the fields again.
        why = (
            f"{target.label} rejected the write as invalid. Not retried. Retry takes the "
            "account from the rule and the category from payee memory again."
        )
    elif write.error_kind == "no_account":
        why = f"The rule has no {target.label} account. Not retried."
    elif dead:
        why = f"{target.label} did not answer. {jobs.MAX_ATTEMPTS} of {jobs.MAX_ATTEMPTS} attempts failed."
    else:
        why = f"The worker is retrying. {write.attempts} of {jobs.MAX_ATTEMPTS} attempts failed."

    # The write that failed, from the stored transaction.
    write_preview = None
    if txn is not None:
        txn_type = txn.type or (rule.type if rule else "outflow")
        refund = txn_type == "inflow"
        amount_sub = (
            "Outflow · written as a debit"
            if txn_type == "outflow"
            else "Inflow · written as a credit"
        )
        write_preview = {
            "amount": money(txn, refund),
            "amount_sub": amount_sub,
            "date": date_label(txn.date),
            "account": account_name,
            "description": txn.description,
            "payee": txn.payee or "—",
            "category": category_name or "None",
        }
        # A transfer rule's write names the destination instead of a pick.
        if txn.to_account_id:
            to_name = next(
                (a["name"] for a in accounts if a["id"] == txn.to_account_id),
                txn.to_account_id,
            )
            write_preview["category"] = f"Transfer → {to_name}"

    return {
        # The job names its ledger (#39), e.g. "Sure write job".
        "job_label": f"{target.label} write job",
        "retry_label": "Retry write",
        "bar_kind": "write",
        "ledger": write.ledger,
        "ledger_label": target.label,
        "sender": message.sender,
        "received": message.received_at.strftime("%d %b %Y %H:%M"),
        "dead": dead,
        "auth": auth,
        **(_auth_line(write.ledger, write.last_error) if auth else {}),
        "why": why,
        "error_sub": "Only the last attempt's error is kept",
        "last_error": write.last_error or "—",
        "body_html": highlight_body(message.body, rule.regex) if rule else escape(message.body),
        "legend": regex_legend(rule.regex, message.body) if rule else [],
        "write_preview": write_preview,
        "retry_url": f"/dead-letters/writes/{write_id}/retry",
        "discard_url": f"/dead-letters/writes/{write_id}/discard",
    }


def dead_letter_parse_context(session, parse_id: int) -> dict:
    """The dead-letter (or retrying) LLM parse job pane."""
    parse = session.get(LlmParse, parse_id)
    if parse is None:
        raise HTTPException(status_code=404)
    message = session.get(Message, parse.message_id)
    if message is None:
        raise HTTPException(status_code=404)
    dead = jobs.parse_dead_letter(parse)
    auth = parse.error_kind == "auth"

    # The auth line belongs to the template: it links the episode row.
    if auth:
        why = ""
    elif parse.error_kind == "no_provider":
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
        "bar_kind": "parse",
        "sender": message.sender,
        "received": message.received_at.strftime("%d %b %Y %H:%M"),
        "dead": dead,
        "auth": auth,
        # A parse row without a ledger read Securo's lists (before #43).
        **(_auth_line(parse.ledger or ledger.SECURO, parse.last_error) if auth else {}),
        "why": why,
        "error_sub": parse.provider or "provider unknown",
        "last_error": parse.last_error or "—",
        # A rule did not match, so there is nothing to highlight.
        "body_html": escape(message.body),
        "legend": [],
        "write_preview": None,
        "retry_url": f"/dead-letters/parses/{parse_id}/retry",
        "discard_url": f"/dead-letters/parses/{parse_id}/discard",
    }


def unparsed_context(session, message_id: int) -> dict:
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
        # The LLM's own one-line reason leads the pane; the raw output folds
        # below, indented and with non-Latin text left readable.
        "llm_note": (parse.parsed or {}).get("notes") if parse else None,
        "verdict": (parse.parsed or {}).get("verdict") if parse else None,
        "parsed_json": (
            json.dumps(parse.parsed, ensure_ascii=False, indent=2)
            if parse and parse.parsed
            else "—"
        ),
        "parsed_at": parse.created_at.strftime("%d %b %H:%M") if parse and parse.created_at else "",
        "dismiss_url": f"/unparsed/{message_id}/dismiss",
    }


def _auth_line(ledger_name: str, last_error: Optional[str]) -> dict:
    """The auth badge and line of a job a ledger's credentials stopped: the
    ledger, the refusal's reason class, and the episode row's link while
    the episode stands."""
    return {
        "auth_ledger": ledger_name,
        "auth_reason": notify.reason_class(last_error, "auth"),
        "auth_title": AUTH_TITLES[ledger_name],
        "auth_key": keys.auth_key(ledger_name),
        "episode_active": auth_episode.started(ledger_name) is not None,
    }


# The episode pane's title per ledger (#39); the rest of its words live in
# inbox/_detail_auth.html. Securo keeps the token pane's title from #19.
AUTH_TITLES = {
    ledger.SECURO: "Securo token expired",
    ledger.SURE: "Sure API key refused",
}


def auth_detail_context(session, ledger_name: str) -> Optional[dict]:
    """One ledger's auth episode pane: the jobs it stopped and the fix
    steps; None while that ledger has no episode."""
    first = auth_episode.started(ledger_name)
    if first is None:
        return None

    # Every job that waits on this ledger's episode, newest first.
    writes, parses = auth_episode.waiters(session, ledger_name)
    jobs_list = []
    for write in writes:
        message = session.get(Message, write.message_id)
        if message is None:
            continue
        rule = matched_rule(session, message, stored_rule_id(write))
        txn = jobs.stored_transaction(write)
        if txn is None and rule is not None:
            txn = find_transaction(
                [rule], message.body, received_at=message.received_at, ledger=write.ledger
            )
        label = (
            f"{message.sender} · {money(txn, (txn.type if txn else (rule.type if rule else '')) == 'inflow')}"
            if txn
            else f"{message.sender} · write"
        )
        jobs_list.append(
            {
                "time": message.received_at.strftime("%H:%M"),
                "kind": "Write job",
                "label": label,
                "key": keys.write_key(write.id),
                "now": "stopped at once",
                "sort": (message.received_at, write.id),
            }
        )
    for parse in parses:
        message = session.get(Message, parse.message_id)
        if message is None:
            continue
        jobs_list.append(
            {
                "time": message.received_at.strftime("%H:%M"),
                "kind": "LLM parse job",
                "label": f"{message.sender} · LLM parse",
                "key": keys.parse_key(parse.id),
                "now": "stopped at once",
                "sort": (message.received_at, parse.id),
            }
        )
    jobs_list.sort(key=lambda job: job["sort"], reverse=True)
    for job in jobs_list:
        del job["sort"]
    # The pane's title and its Retry all route belong to the ledger.
    return {
        "ledger": ledger_name,
        "title": AUTH_TITLES[ledger_name],
        "first_rejected": first.strftime("%d %b %Y %H:%M"),
        "jobs": jobs_list,
        "retry_all_url": (
            "/token/retry-all" if ledger_name == ledger.SECURO else f"/auth/{ledger_name}/retry-all"
        ),
    }


def no_account_detail_context(session, ledger_name: str, rule_id: int) -> Optional[dict]:
    """One rule's no-account refusal pane (#40): the SMS that wait on the
    rule, whether the rule has an account for the ledger now, and the
    Retry all and Discard all routes. None once no SMS waits on it."""
    # A deleted rule or an emptied row has no pane.
    rule = session.get(Rule, rule_id)
    writes = no_account.waiting(session, ledger_name, rule_id) if rule else []
    if not writes:
        return None

    # One line per waiting SMS, newest first, each linked to the SMS list.
    sms = []
    for write in writes:
        message = session.get(Message, write.message_id)
        if message is None:
            continue
        txn = jobs.stored_transaction(write)
        sms.append(
            {
                "time": message.received_at.strftime("%d %b %H:%M"),
                "label": (
                    f"{message.sender} · {money(txn, txn.type == 'inflow')}"
                    if txn
                    else message.sender
                ),
                "url": f"/sms?sms={message.id}",
                "sort": (message.received_at, write.id),
            }
        )
    sms.sort(key=lambda line: line["sort"], reverse=True)
    oldest = sms[-1]["time"] if sms else ""
    for line in sms:
        del line["sort"]

    # The routes and words of the pane belong to the rule and the ledger.
    route = keys.no_account_route(ledger_name, rule_id)
    return {
        "ledger": ledger_name,
        "label": ledger.get(ledger_name).label,
        "rule_id": rule_id,
        "sender": rule.sender,
        "has_account": rule.accounts_for(ledger_name)[0] is not None,
        "oldest": oldest,
        "sms": sms,
        "count": len(writes),
        "retry_all_url": f"{route}/retry-all",
        "discard_all_url": f"{route}/discard-all",
    }
