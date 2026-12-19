"""RQ jobs: parse an accepted SMS into a transaction, then write it to Securo.

The parse step stores the transaction it produced on the write row (#8): the
write job resends exactly that data, so retries need no re-parse and a rule
edited between parse and write cannot change what a retry sends. Enqueueing
happens after commit so the worker never sees an uncommitted row.
"""

import re
from typing import Optional

import redis
from rq import Queue, Retry

import app.config as config
from app.pipeline import categorize, llm, notify, token_episode
from app.db import db_session
from app.web.inbox import keys
from app.models import LlmParse, Message, Rule, Suggestion, Write
from app.rules.engine import Transaction, evaluate, find_transaction, trial
from app.securo.mcp import McpAuthError, McpClient, McpError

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
# The adopt tag every create carries (#9): the retry's duplicate check matches
# on this tag only, so a hand-entered look-alike transaction is never claimed.
TAG_PREFIX = "securo-sms-parser:"


def _tag_in_notes(notes: Optional[str], tag: str) -> bool:
    """The tag matches as a whole token inside the notes (#5).

    The owner may append FX details around the tag, so exact equality is
    wrong; a token boundary keeps ":1" from matching ":12".
    """
    return re.search(rf"(?:^|\s){re.escape(tag)}(?:\s|$)", notes or "") is not None


def redis_connection():
    return redis.Redis.from_url(config.redis_url())


def queue():
    return Queue(config.queue_name(), connection=redis_connection())


def _error_kind(exc: Exception) -> str:
    """The failure class of an exception (#7): auth, timeout, or other."""
    if isinstance(exc, McpAuthError):
        return "auth"
    if "timed out" in str(exc):
        return "timeout"
    return "other"


def stored_transaction(write: Write) -> Optional[Transaction]:
    """The transaction stored on a write row, or None when there is none."""
    if write.txn_account_id is None or write.txn_amount is None:
        return None
    return Transaction(
        account_id=write.txn_account_id,
        type=write.txn_type,
        date=write.txn_date,
        amount=write.txn_amount,
        currency=write.txn_currency,
        description=write.txn_description,
        payee=write.txn_payee,
        category_id=write.txn_category_id,
        to_account_id=write.txn_to_account_id,
        rule_id=write.rule_id,
    )


def _store_transaction(write: Write, rule_id: Optional[int], txn: Transaction) -> None:
    """Snapshot the parsed transaction on the write row (#8)."""
    write.rule_id = rule_id
    write.txn_account_id = txn.account_id
    write.txn_type = txn.type
    write.txn_date = txn.date
    write.txn_amount = txn.amount
    write.txn_currency = txn.currency
    write.txn_description = txn.description
    write.txn_payee = txn.payee
    write.txn_category_id = txn.category_id
    write.txn_to_account_id = txn.to_account_id


def store_parsed_transaction(
    session, message_id: int, rule_id: Optional[int], txn: Transaction
) -> None:
    """Snapshot the transaction for a message's write row, creating it if needed.

    The approval re-run stores through here too: the write job resends the
    stored data (#8), so every enqueued write has its transaction at hand.
    """
    write = (
        session.query(Write)
        .filter(Write.message_id == message_id)
        .one_or_none()
    )
    if write is None:
        write = Write(message_id=message_id, status="pending", attempts=0)
        session.add(write)
    _store_transaction(write, rule_id, txn)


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
    # The failure kind goes with the retry: a stale auth marker must not pin
    # the token row (#7).
    write.error_kind = None
    return True


def parse_dead_letter(parse: Optional[LlmParse]) -> bool:
    """True when a parse row is a dead letter: the explicit status answers.

    The job sets status "dead" on every terminal outcome (#7); discarded and
    dismissed rows left the list by owner decision and are not dead letters.
    """
    return parse is not None and parse.status == "dead"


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
    parse.status = None
    parse.error_kind = None
    return True


def retry_all(session) -> list:
    """Reset every stopped job for one more attempt with the current token.

    Returns (kind, message_id) pairs for the caller to enqueue after the
    resets committed. A parse that is still retrying is not a dead letter,
    so its reset reports False and it drops out of the pairs. The waiters
    themselves live in the token episode module; the retry policy is here.
    """
    writes, parses = token_episode.waiters(session)
    enqueued = []
    for write in writes:
        if reset_write_for_retry(session, write.message_id):
            enqueued.append(("write", write.message_id))
    for parse in parses:
        if reset_parse_for_retry(session, parse.message_id):
            enqueued.append(("parse", parse.message_id))
    return enqueued


def discard_write(session, message_id: int) -> bool:
    """Discard marks a dead-lettered write: it leaves the Inbox list.

    The message status stays untouched (owner decision).
    """
    write = session.query(Write).filter(Write.message_id == message_id).one_or_none()
    if write is None or write.status != "dead":
        return False
    write.status = "discarded"
    return True


def discard_parse(session, message_id: int) -> bool:
    """Discard marks a dead-lettered parse: it leaves the Inbox list.

    The message status stays untouched (owner decision).
    """
    parse = session.query(LlmParse).filter(LlmParse.message_id == message_id).one_or_none()
    if not parse_dead_letter(parse):
        return False
    parse.status = "discarded"
    return True


def dismiss_parse(session, message_id: int) -> bool:
    """Dismiss removes an Unparsed SMS from the Inbox list.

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
        transaction = find_transaction(rules, message.body, received_at=message.received_at)
        if transaction is None:
            # No rule matched: the LLM fallback parses it (#15). The fallback
            # never writes to Securo; it stores a suggestion for approval.
            _llm_fallback(session, message, rules)
            return

        # The SMS gets its own category (#21): payee memory, then the LLM;
        # no fit leaves it empty for the owner to set in Securo.
        categorize.assign_category(session, message, transaction)

        message.status = "parsed"
        # Store the parsed transaction on the write row (#8): the write job
        # resends this data, so a later rule edit cannot change a retry.
        store_parsed_transaction(session, message.id, transaction.rule_id, transaction)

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
        # No provider configured: retrying cannot fix the environment; the
        # row dead-letters at once with the explicit status (#7).
        parse.last_error = NO_PROVIDER_ERROR
        parse.error_kind = "no_provider"
        parse.status = "dead"
        message.status = "unparsed"
        session.commit()
        notify.event_dead_letter(
            message.sender,
            keys.parse_key(parse.id),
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
        # The answer becomes suggestion fields through the shared normalizer.
        # It runs inside the try so a failure is a recorded failure below,
        # never an unhandled raise that leaves the row without a kind.
        fields = llm.normalize_answer(result, accounts, categories)
    except McpAuthError as exc:
        # An expired Securo JWT cannot be fixed by retrying: dead-letter at
        # once with the auth kind (#7). The token-expired event decision
        # lives in the token episode module (#19).
        parse.last_error = str(exc)
        parse.error_kind = "auth"
        parse.status = "dead"
        message.status = "unparsed"
        session.commit()
        token_episode.notify_start(exc)
        return
    except Exception as exc:
        parse.last_error = str(exc)
        parse.error_kind = _error_kind(exc)
        exhausted = attempts >= MAX_ATTEMPTS
        if exhausted:
            # Retries exhausted: the message dead-letters as unparsed, with
            # the explicit status the queue queries (#7).
            message.status = "unparsed"
            parse.status = "dead"
        session.commit()
        if exhausted:
            notify.event_dead_letter(
                message.sender,
                keys.parse_key(parse.id),
                "LLM parse",
                notify.reason_class(str(exc), parse.error_kind),
                exhausted=True,
            )
        raise

    kind = fields["kind"]
    verdict = fields["verdict"]
    # The stored parse JSON carries the enforced refund sign (#15): only a
    # flipped amount goes back into the answer before it is recorded.
    if kind == "refund" and fields["amount"] != result.get("amount"):
        result["amount"] = fields["amount"]

    # Record the successful answer: provider, output, and verdict.
    parse.provider = provider["name"]
    parse.parsed = result
    parse.verdict = verdict
    parse.last_error = None
    parse.error_kind = None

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
        # A regex that misses its own SMS gets one corrected ask before the
        # owner sees it, so the suggestion pane rarely opens on a dead end.
        proposed_regex = _self_checked_regex(
            provider, message, rules, categories, accounts, fields
        )

        # The pending suggestion waits for approval; nothing is written yet.
        suggestion = Suggestion(
            parse_id=parse.id,
            proposed_regex=proposed_regex,
            suggested_account_id=fields["account_id"],
            suggested_type=kind,
            suggested_category=fields["category"],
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


def _regex_failure(regex: str, kind: Optional[str], message) -> Optional[str]:
    """Why a proposed regex yields no transaction for its SMS; None when it works."""
    evaluation = trial(
        regex, llm.rule_type_for(kind), "", message.body, received_at=message.received_at
    )
    if evaluation.transaction is not None:
        return None
    if evaluation.reason == "no rule matched":
        return "it does not match this SMS, so no transaction comes out"
    return evaluation.reason


def _self_checked_regex(provider, message, rules, categories, accounts, fields) -> str:
    """The proposed regex, re-asked once with feedback when it misses its SMS.

    The retry is best effort: a failed call or a retry that still misses keeps
    the first proposal, and the owner can still ask again from the Inbox.
    """
    regex = fields["proposed_regex"]
    reason = _regex_failure(regex, fields["kind"], message)
    if reason is None:
        return regex

    # One extra call with the failed regex and the reason in the prompt.
    try:
        feedback = llm.regex_feedback(regex, reason)
        answer = llm.parse_answer(
            llm.chat(provider, llm.build_messages(message, rules, categories, accounts, feedback))
        )
    except llm.LlmError:
        return regex

    # Only a retry that actually works replaces the first proposal.
    retry = answer.get("proposed_regex")
    if isinstance(retry, str) and _regex_failure(retry, fields["kind"], message) is None:
        return retry
    return regex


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
        # The transaction the parse step stored (#8): the job resends exactly
        # this data, so a rule edited since the parse cannot change it.
        transaction = stored_transaction(write)
        if transaction is None:
            # Rows created before the stored-transaction migration carry no
            # txn columns: evaluate the current rules once and store what
            # they yield, so a legacy row retries like a fresh parse (#3).
            rules = session.query(Rule).filter(Rule.sender == message.sender).all()
            transaction = find_transaction(
                rules, message.body, received_at=message.received_at
            )
            if transaction is not None:
                _store_transaction(write, transaction.rule_id, transaction)
        # Securo ids other write rows already recorded: adoption must skip
        # them, or a retry could claim another message's transaction.
        claimed = {
            txn_id
            for (txn_id,) in session.query(Write.securo_transaction_id).filter(
                Write.securo_transaction_id.isnot(None)
            )
        } | {
            leg_id
            for (leg_id,) in session.query(Write.securo_transfer_leg_id).filter(
                Write.securo_transfer_leg_id.isnot(None)
            )
        }
        session.commit()

    if transaction is None:
        # No stored transaction is a terminal failure (#1), not a quiet
        # return: the row dead-letters with the fixed reason and notifies.
        _record_failure(
            message_id, "no transaction stored for this message", dead=True,
            kind="no_transaction",
        )
        notify.event_dead_letter(
            sender,
            keys.write_key(write_id),
            "Securo write",
            notify.reason_class(None, "no_transaction"),
            exhausted=False,
        )
        return

    try:
        client = McpClient(config.securo_mcp_url(), config.securo_mcp_token())
        txn_id = _deliver(
            client,
            transaction,
            _create_payload(transaction, message_id),
            check_existing,
            claimed,
        )
        # A transfer rule (#21) also writes the opposite leg on the
        # destination account and links the two as one transfer.
        leg_id = None
        if transaction.to_account_id:
            leg_id = _deliver_transfer_leg(
                client, transaction, message_id, txn_id, check_existing, claimed
            )
    except McpAuthError as exc:
        # An expired JWT cannot be fixed by retrying: dead-letter at once.
        # The token-expired event decision lives in the token episode module.
        _record_failure(message_id, str(exc), dead=True, kind="auth")
        token_episode.notify_start(exc)
        return
    except Exception as exc:
        # Any failure retries; once the attempts are exhausted the row goes
        # dead and the dead-letter event fires with the fixed reason class.
        dead = attempts >= MAX_ATTEMPTS
        _record_failure(
            message_id, str(exc), dead=dead, kind=_error_kind(exc)
        )
        if dead:
            notify.event_dead_letter(
                sender,
                keys.write_key(write_id),
                "Securo write",
                # The same class the row records, so the notice and the
                # queue agree on the reason (#7).
                notify.reason_class(str(exc), _error_kind(exc)),
                exhausted=True,
            )
        raise

    _record_success(message_id, txn_id, leg_id)


def _create_payload(transaction: Transaction, message_id: int) -> dict:
    # Securo's propose_create_transaction: amount is always positive, the
    # direction comes from type; the rule's outflow/inflow maps to Securo's
    # debit/credit. The currency rides along exactly as captured. Money
    # converts to the wire format here and nowhere else (#10). The notes tag
    # lets the adopt check find this message's own transaction (#9).
    payload = {
        "description": transaction.description,
        "amount": float(abs(transaction.amount)),
        "type": "debit" if transaction.type == "outflow" else "credit",
        "account_id": transaction.account_id,
        "date": transaction.date,
        "apply": True,
        # The tag is the notes value this create writes; an owner who appends
        # FX details later keeps them, and the token match still finds the
        # tag (#5).
        "notes": f"{TAG_PREFIX}{message_id}",
    }
    if transaction.currency:
        payload["currency"] = transaction.currency
    # This SMS's category (#21), from the category step.
    if transaction.category_id:
        payload["category_id"] = transaction.category_id
    return payload


def _deliver_transfer_leg(
    client: McpClient,
    transaction: Transaction,
    message_id: int,
    first_id: str,
    check_existing: bool,
    claimed: set,
) -> str:
    """Write the transfer's opposite leg, then link both legs in Securo.

    The leg carries its own notes tag, so a retry adopts it like the first
    leg instead of creating a second copy.
    """
    # The mirror of the first leg: same money and date, opposite direction,
    # on the destination account, with the first leg's category.
    leg = Transaction(
        account_id=transaction.to_account_id,
        type="inflow" if transaction.type == "outflow" else "outflow",
        date=transaction.date,
        amount=transaction.amount,
        currency=transaction.currency,
        description=transaction.description,
        payee=transaction.payee,
        category_id=transaction.category_id,
    )
    payload = _create_payload(leg, message_id)
    payload["notes"] = f"{TAG_PREFIX}{message_id}:to"
    leg_id = _deliver(client, leg, payload, check_existing, claimed)

    # A retry may follow a successful link: Securo reports an existing pair
    # through the candidates call, so the link runs only once.
    if check_existing:
        found = client.call_tool("list_transfer_candidates", {"transaction_id": first_id})
        if isinstance(found, dict) and found.get("linked"):
            return leg_id
    client.call_tool(
        "propose_link_transfer", {"transaction_ids": [first_id, leg_id], "apply": True}
    )
    return leg_id


def _deliver(
    client: McpClient,
    transaction: Transaction,
    payload: dict,
    check_existing: bool,
    claimed: set,
) -> str:
    if check_existing:
        # A prior attempt may have created the row (timeout, crash, or a later
        # step failing). Look for an existing transaction and adopt it instead
        # of duplicating (spec #11 idempotency). The adopt check matches on
        # the message tag only (#9), so a hand-entered look-alike row is
        # never claimed; ids other write rows recorded are skipped.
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
        tag = payload["notes"]
        matching = [
            txn
            for txn in found
            if _tag_in_notes(txn.get("notes"), tag)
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


def _record_failure(message_id: int, error: str, dead: bool, kind: str) -> None:
    with db_session() as session:
        write = session.query(Write).filter(Write.message_id == message_id).one()
        write.last_error = error
        write.error_kind = kind
        if dead:
            write.status = "dead"


def _record_success(message_id: int, txn_id: str, leg_id: Optional[str] = None) -> None:
    with db_session() as session:
        write = session.query(Write).filter(Write.message_id == message_id).one()
        write.status = "succeeded"
        write.securo_transaction_id = txn_id
        write.securo_transfer_leg_id = leg_id
        write.last_error = None
        write.error_kind = None
        message = session.get(Message, message_id)
        if message is not None:
            message.status = "written"