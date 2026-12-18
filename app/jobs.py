"""RQ jobs: parse an accepted SMS into a transaction, then write it to Securo.

Jobs are self-contained: the write job re-parses the message so retries need no
stored payload. Enqueueing happens after commit so the worker never sees an
uncommitted row.
"""

from typing import Optional

import redis
from rq import Queue, Retry

import app.config as config
from app import llm, notify
from app.db import db_session
from app.models import LlmParse, Message, Rule, Suggestion, Write
from app.rules_engine import find_transaction
from app.securo_mcp import McpAuthError, McpClient, McpError

# Spec #11: jobs retry three times with backoff, then dead-letter. RQ Retry(3)
# gives one initial attempt plus three retries; the fourth failure marks the
# row dead. The same counts apply to parse jobs and their llm_parses row.
# The retry budget lives in config so the notification body quotes the same
# numbers as the queue labels.
RETRY_COUNT = config.RETRY_COUNT
MAX_ATTEMPTS = config.MAX_ATTEMPTS
# Seconds between retries; tests lower this to 0 so burst runs stay fast.
JOB_RETRY_BACKOFF = 10
# No LLM provider configured: one attempt, terminal; the fixed reason class
# the notification carries (#19).
NO_PROVIDER_ERROR = "no LLM provider configured"


def redis_connection():
    return redis.Redis.from_url(config.redis_url())


def queue():
    return Queue(config.queue_name(), connection=redis_connection())


def _find_transaction(session, message):
    # The engine considers rules in position order regardless of query order.
    rules = session.query(Rule).filter(Rule.sender == message.sender).all()
    return find_transaction(rules, message.body)


def enqueue_parse(message_id: int) -> None:
    queue().enqueue_call(parse_message, [message_id], retry=Retry(RETRY_COUNT, JOB_RETRY_BACKOFF))


def enqueue_write(message_id: int) -> None:
    queue().enqueue_call(
        write_message, [message_id], retry=Retry(MAX_ATTEMPTS - 1, JOB_RETRY_BACKOFF)
    )


def reset_write_for_retry(session, message_id: int) -> bool:
    """Give a dead-lettered write a fresh attempt budget (owner decision).

    The prior error stays as the marker that keeps the adopt check on: the
    failed attempts may have reached Securo. False when there is no dead
    write to reset (stale tab, or already retried).
    """
    write = session.query(Write).filter(Write.message_id == message_id).one_or_none()
    if write is None or write.status != "dead":
        return False
    write.status = "pending"
    write.attempts = 0
    return True


def parse_dead_letter(parse: Optional[LlmParse]) -> bool:
    """True when a parse row failed terminally (a dead letter), not retrying.

    A stored error with attempts left and no terminal cause means RQ still
    retries the job; discarded and dismissed rows left the list by owner
    decision. The terminal causes: attempts exhausted, the 401 that stops
    the parse at once, and the missing provider.
    """
    if parse is None or not parse.last_error or parse.status is not None:
        return False
    if parse.attempts >= MAX_ATTEMPTS:
        return True
    return "MCP auth failed (401)" in parse.last_error or parse.last_error == NO_PROVIDER_ERROR


def reset_parse_for_retry(session, message_id: int) -> bool:
    """Give a dead-lettered parse a fresh attempt budget (owner decision).

    The message goes back through the LLM queue; rules run first again. False
    when the parse is not a dead letter (stale tab, retrying, or discarded).
    """
    parse = session.query(LlmParse).filter(LlmParse.message_id == message_id).one_or_none()
    if not parse_dead_letter(parse):
        return False
    parse.attempts = 0
    parse.last_error = None
    return True


def discard_write(session, message_id: int) -> bool:
    """Discard marks a dead-lettered write: it leaves the Needs-you list.

    The message status stays untouched (owner decision).
    """
    write = session.query(Write).filter(Write.message_id == message_id).one_or_none()
    if write is None or write.status != "dead":
        return False
    write.status = "discarded"
    return True


def discard_parse(session, message_id: int) -> bool:
    """Discard marks a dead-lettered parse: it leaves the Needs-you list.

    The message status stays untouched (owner decision).
    """
    parse = session.query(LlmParse).filter(LlmParse.message_id == message_id).one_or_none()
    if not parse_dead_letter(parse):
        return False
    parse.status = "discarded"
    return True


def dismiss_parse(session, message_id: int) -> bool:
    """Dismiss removes an Unparsed SMS from the Needs-you list.

    The message status stays untouched (owner decision).
    """
    parse = session.query(LlmParse).filter(LlmParse.message_id == message_id).one_or_none()
    if parse is None or parse.status is not None or parse_dead_letter(parse):
        return False
    parse.status = "dismissed"
    return True


def parse_message(message_id: int) -> None:
    with db_session() as session:
        message = session.get(Message, message_id)
        if message is None or message.status == "duplicate":
            # Duplicates are stored but never reprocessed.
            return

        # The rules feed both the engine and the LLM prompt.
        rules = session.query(Rule).filter(Rule.sender == message.sender).all()
        transaction = find_transaction(rules, message.body)
        if transaction is None:
            # No rule matched: the LLM fallback parses it (#15). The fallback
            # never writes to Securo; it stores a suggestion for approval.
            _llm_fallback(session, message, rules)
            return

        message.status = "parsed"

    enqueue_write(message_id)


def _llm_fallback(session, message, rules) -> None:
    """Rule miss: parse through the LLM chain and store a pending suggestion.

    Inputs per spec #11: the SMS body, the sender's existing rules, and
    Securo's category list (fetched via MCP). The first configured provider
    wins; unconfigured ones are skipped by config.llm_providers(). Failures
    retry three times, then dead-letter like a write job (#13 pattern); the
    dead-letter and token-expired notifications fire here (#19).
    """
    providers = config.llm_providers()

    # One parse row per message, reused across retries. The attempt counts
    # before the call so a crash mid-call stays visible (writes pattern).
    parse = (
        session.query(LlmParse)
        .filter(LlmParse.message_id == message.id)
        .one_or_none()
    )
    if parse is not None and parse.status in ("discarded", "dismissed"):
        # The owner dismissed this parse: a late job must not resurrect it.
        return
    if parse is None:
        parse = LlmParse(message_id=message.id, attempts=0)
        session.add(parse)
    parse.attempts += 1
    attempts = parse.attempts
    session.commit()

    if not providers:
        # No provider configured: retrying cannot fix the environment.
        parse.last_error = NO_PROVIDER_ERROR
        message.status = "unparsed"
        session.commit()
        notify.event_dead_letter(
            message.sender,
            f"p{parse.id}",
            "LLM parse",
            "not configured",
            exhausted=False,
        )
        return

    try:
        provider = providers[0]
        # Securo reference lists classify the parse against (spec #11).
        client = McpClient(config.securo_mcp_url(), config.securo_mcp_token())
        # Securo's category and account lists feed the LLM prompt (#11 spec).
        categories = client.call_tool("list_categories", {}).get("items") or []
        accounts = client.call_tool("list_accounts", {}).get("items") or []
        messages = llm.build_messages(message, rules, categories, accounts)
        result = llm.parse_answer(llm.chat(provider, messages))
    except McpAuthError as exc:
        # An expired Securo JWT cannot be fixed by retrying: dead-letter at
        # once, mirroring the write path. The token-expired event fires on
        # the 401 that starts the episode (#19).
        parse.last_error = str(exc)
        message.status = "unparsed"
        session.commit()
        if exc.episode:
            notify.event_token_expired()
        return
    except Exception as exc:
        parse.last_error = str(exc)
        exhausted = attempts >= MAX_ATTEMPTS
        if exhausted:
            # Retries exhausted: the message dead-letters as unparsed.
            message.status = "unparsed"
        session.commit()
        if exhausted:
            notify.event_dead_letter(
                message.sender,
                f"p{parse.id}",
                "LLM parse",
                notify.reason_class(str(exc)),
                exhausted=True,
            )
        raise

    # An answer without a valid transaction kind cannot become a suggestion.
    kind = result.get("kind")
    if kind not in ("outflow", "inflow", "refund", "declined"):
        kind = None

    # Refunds are written as negative amounts: the sign is enforced here so a
    # positive amount in the answer cannot produce a positive write (#15).
    if kind == "refund":
        try:
            amount = float(result.get("amount"))
        except (TypeError, ValueError):
            amount = None
        if amount is not None and amount > 0:
            result["amount"] = -amount

    # Only the two transaction verdicts are verdicts; other outcomes record
    # the LLM output but leave the verdict column empty.
    verdict = result.get("verdict")
    if verdict not in ("format_variation", "new"):
        verdict = None

    # Record the successful answer: provider, output, and verdict.
    parse.provider = provider["name"]
    parse.parsed = result
    parse.verdict = verdict
    parse.last_error = None

    if kind == "declined":
        # Declined-transaction notice: labeled, no write, no rule, no
        # notification (#15). The parse row keeps the LLM output for tracing.
        message.status = "skipped_declined"
    elif verdict is None or kind is None:
        # The LLM could not parse the message (verdict unparseable, or no
        # transaction kind): stored and never written (spec #11 flow step 5).
        message.status = "unparsed"
        session.commit()
        notify.event_unparsed(message.sender, message.id)
    else:
        # Category must name an existing Securo category; the proposed new
        # name (when nothing fits) rides in the parse JSON.
        category = result.get("category")
        category_names = {item.get("name") for item in categories}
        account_ids = {
            item.get("name"): item.get("id") for item in accounts if item.get("name")
        }
        # The pending suggestion waits for approval; nothing is written yet.
        suggestion = Suggestion(
            parse_id=parse.id,
            proposed_regex=result.get("proposed_regex") or "",
            suggested_account_id=account_ids.get(result.get("account")),
            suggested_type=kind,
            suggested_category=category if category in category_names else "",
            verdict=verdict,
            status="pending",
        )
        session.add(suggestion)
        session.commit()
        message.status = "suggestion"
        # One notification per item (#19): the verdict decides which event
        # fires — a variation sends only itself.
        if verdict == "new":
            notify.event_suggestion_waiting(message.sender, suggestion.id)
        else:
            notify.event_format_variation(message.sender, suggestion.id)


def write_message(message_id: int) -> None:
    with db_session() as session:
        message = session.get(Message, message_id)
        if message is None:
            return
        write = session.query(Write).filter(Write.message_id == message_id).one_or_none()
        if write is None:
            write = Write(message_id=message_id, status="pending", attempts=0)
            session.add(write)
        if write.status in ("succeeded", "dead", "discarded"):
            return

        # Count the attempt before the MCP call so a crash mid-call is visible.
        prior_error = bool(write.last_error)
        write.attempts += 1
        attempts = write.attempts
        # Any prior attempt leaves its outcome unknown: the next attempt looks
        # for an existing transaction first, so retries never duplicate. A
        # manual retry keeps the prior error as its marker, so the check stays
        # on there too (owner decision).
        check_existing = attempts > 1 or prior_error
        write_id = write.id
        sender = message.sender
        session.commit()

        transaction = _find_transaction(session, message)
        # Securo ids other write rows already recorded: adoption must skip
        # them, or a retry could claim another message's transaction.
        claimed = {
            txn_id
            for (txn_id,) in session.query(Write.securo_transaction_id).filter(
                Write.securo_transaction_id.isnot(None)
            )
        }

    if transaction is None:
        # Parse enqueued this message with a matching rule; nothing to write.
        return

    try:
        client = McpClient(config.securo_mcp_url(), config.securo_mcp_token())
        txn_id = _deliver(
            client, transaction, _create_payload(transaction), check_existing, claimed
        )
    except McpAuthError as exc:
        # An expired JWT cannot be fixed by retrying: dead-letter at once.
        # The token-expired event fires on the 401 that starts the episode.
        _record_failure(message_id, str(exc), dead=True)
        if exc.episode:
            notify.event_token_expired()
        return
    except Exception as exc:
        # Any failure retries; once the attempts are exhausted the row goes
        # dead and the dead-letter event fires with the fixed reason class.
        dead = attempts >= MAX_ATTEMPTS
        _record_failure(message_id, str(exc), dead=dead)
        if dead:
            notify.event_dead_letter(
                sender,
                f"w{write_id}",
                "Securo write",
                notify.reason_class(str(exc)),
                exhausted=True,
            )
        raise

    _record_success(message_id, txn_id)


def _create_payload(transaction) -> dict:
    # Securo's propose_create_transaction: amount is always positive, the
    # direction comes from type; the rule's outflow/inflow maps to Securo's
    # debit/credit. The currency rides along exactly as captured.
    payload = {
        "description": transaction.description,
        "amount": abs(transaction.amount),
        "type": "debit" if transaction.type == "outflow" else "credit",
        "account_id": transaction.account_id,
        "date": transaction.date,
        "apply": True,
    }
    if transaction.currency:
        payload["currency"] = transaction.currency
    # The rule's optional category rides on every create (#18 decision).
    if transaction.category_id:
        payload["category_id"] = transaction.category_id
    return payload


def _deliver(
    client: McpClient,
    transaction,
    payload: dict,
    check_existing: bool,
    claimed: set,
) -> str:
    if check_existing:
        # A prior attempt may have created the row (timeout, crash, or a later
        # step failing). Look for an existing transaction and adopt it instead
        # of duplicating (spec #11 idempotency).
        args = {
            "account_ids": [payload["account_id"]],
            "from_date": payload["date"],
            "to_date": payload["date"],
            "tx_type": payload["type"],
            "limit": 50,
        }
        if payload.get("currency"):
            args["currency"] = payload["currency"]
        found = client.call_tool("list_transactions", args).get("items") or []
        # The real list_transactions has no exact-amount filter: match the
        # captured amount client-side. Ids another write row recorded belong
        # to a different message and are never adopted.
        matching = [
            txn
            for txn in found
            if abs(float(txn.get("amount") or 0) - payload["amount"]) < 0.005
            and str(txn["id"]) not in claimed
        ]
        if matching:
            txn_id = str(matching[0]["id"])
            _link_payee(client, txn_id, transaction.payee)
            return txn_id

    txn_id = str(client.call_tool("propose_create_transaction", payload)["id"])
    _link_payee(client, txn_id, transaction.payee)
    return txn_id


def _find_payee_id(client: McpClient, payee: str) -> Optional[str]:
    # list_payees answers {items: [{id, name}, ...]}.
    items = client.call_tool("list_payees", {}).get("items") or []
    return next(
        (
            str(p["id"])
            for p in items
            if str(p.get("name", "")).lower() == payee.lower()
        ),
        None,
    )


def _link_payee(client: McpClient, txn_id: str, payee: Optional[str]) -> None:
    # Payee: check list_payees, create when missing, link via
    # propose_update_transaction (payee_id) after creation.
    if not payee:
        return
    payee_id = _find_payee_id(client, payee)
    if payee_id is None:
        try:
            created = client.call_tool(
                "propose_create_payee", {"name": payee, "apply": True}
            )
            payee_id = str(created["payee"]["id"])
        except McpError as exc:
            if exc.payload.get("error") != "duplicate_payee_name":
                raise
            # Another caller created it in the meantime: re-list.
            payee_id = _find_payee_id(client, payee)
    client.call_tool(
        "propose_update_transaction",
        {"transaction_id": txn_id, "payee_id": payee_id, "apply": True},
    )


def _record_failure(message_id: int, error: str, dead: bool) -> None:
    with db_session() as session:
        write = session.query(Write).filter(Write.message_id == message_id).one()
        write.last_error = error
        if dead:
            write.status = "dead"


def _record_success(message_id: int, txn_id: str) -> None:
    with db_session() as session:
        write = session.query(Write).filter(Write.message_id == message_id).one()
        write.status = "succeeded"
        write.securo_transaction_id = txn_id
        write.last_error = None
        message = session.get(Message, message_id)
        if message is not None:
            message.status = "written"