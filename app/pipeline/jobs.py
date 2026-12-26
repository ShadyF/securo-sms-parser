"""RQ jobs: parse an accepted SMS into a transaction, then write it to a ledger.

Every ledger call goes through the ledger seam (app.ledger); new SMS are
written automatically to the active ledger chosen on the Settings page.

The parse step stores what it extracted once per SMS (parsed_transactions)
and the ledger fields on that ledger's write row (ADR 0001): the write job
resends exactly that data, so retries need no re-parse and a rule edited
between parse and write cannot change what a retry sends. Enqueueing
happens after commit so the worker never sees an uncommitted row.
"""

from typing import Optional

import redis
from rq import Queue, Retry, get_current_job
from sqlalchemy.exc import IntegrityError

import app.config as config
from app import ledger
from app.pipeline import auth_episode, categorize, llm, no_account, notify
from app.db import db_session
from app.web.inbox import keys
from app.models import LlmParse, Message, ParsedTransaction, Rule, Suggestion, Write
from app.rules.engine import Transaction, evaluate, find_transaction, trial
from app.ledger import LedgerAuthError, LedgerRejectedError
# The adopt check moved to the Securo ledger; existing tests still reach the
# tag match through this name.
from app.securo.ledger import tag_in_notes as _tag_in_notes  # noqa: F401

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
# The failure kinds whose retry takes the ledger fields again instead of
# resending the snapshot (#39): the same data would fail the same way.
RETAKE_FIELDS_KINDS = ("no_account", "rejected")
# A manual or bulk write over a failed row also takes the fields again when
# nothing reached the ledger: no kind (a discard before any failure), or no
# stored transaction (#42).
RETAKE_ON_REQUEST_KINDS = RETAKE_FIELDS_KINDS + (None, "no_transaction")


def redis_connection():
    return redis.Redis.from_url(config.redis_url())


def queue():
    return Queue(config.queue_name(), connection=redis_connection())


def _error_kind(exc: Exception) -> str:
    """The failure class of an exception (#7, #39): auth, rejected, timeout,
    or other."""
    if isinstance(exc, LedgerAuthError):
        return "auth"
    if isinstance(exc, LedgerRejectedError):
        return "rejected"
    if "timed out" in str(exc):
        return "timeout"
    return "other"


def stored_transaction(write: Write) -> Optional[Transaction]:
    """The transaction a write row sends: the SMS's parsed transaction plus
    this ledger's fields. None when the SMS has no parsed transaction."""
    parsed = write.parsed
    if parsed is None:
        return None
    return Transaction(
        account_id=write.account_id,
        type=parsed.type,
        date=parsed.date,
        amount=parsed.amount,
        currency=parsed.currency,
        description=parsed.description,
        payee=parsed.payee,
        category_id=write.category_id,
        to_account_id=write.to_account_id,
        rule_id=parsed.rule_id,
    )


def _ledger_write(
    session, message_id: int, ledger_name: str, lock: bool = False
) -> Optional[Write]:
    """The message's write row for one ledger, if it has one.

    ``lock`` takes the row lock for an owner action that changes the
    status (#42): a concurrent Retry or manual write waits, then reads the
    status the other one committed, never a copy the session loaded before.
    """
    query = session.query(Write).filter(
        Write.message_id == message_id, Write.ledger == ledger_name
    )
    if lock:
        query = query.with_for_update().populate_existing()
    return query.one_or_none()


def _store_parsed(
    session, message_id: int, rule_id: Optional[int], txn: Transaction
) -> None:
    """Keep what the parse extracted, once per SMS (ADR 0001)."""
    # A re-run (legacy recompute, approval) updates the one row in place.
    parsed = (
        session.query(ParsedTransaction)
        .filter(ParsedTransaction.message_id == message_id)
        .one_or_none()
    )
    if parsed is None:
        parsed = ParsedTransaction(message_id=message_id)
        session.add(parsed)

    # Only ledger-neutral fields: accounts and category belong to writes.
    parsed.rule_id = rule_id
    parsed.type = txn.type
    parsed.date = txn.date
    parsed.amount = txn.amount
    parsed.currency = txn.currency
    parsed.description = txn.description
    parsed.payee = txn.payee


def _store_ledger_fields(write: Write, txn: Transaction) -> None:
    """Fix the ledger fields on the write row when the write is requested."""
    write.account_id = txn.account_id
    write.to_account_id = txn.to_account_id
    write.category_id = txn.category_id

    # The category's source (#44): the category step's answer, or what a
    # transaction it never saw implies (no account, a legacy recompute).
    write.category_source = txn.category_source or categorize.unpicked_source(txn)


def store_parsed_transaction(
    session,
    message_id: int,
    rule_id: Optional[int],
    txn: Transaction,
    ledger_name: str = ledger.SECURO,
) -> None:
    """Store the parse and one ledger's write row, creating them if needed.

    The write job resends the stored data (#8), so every enqueued write has
    its transaction at hand.
    """
    # The parse is shared by every ledger write of this SMS.
    _store_parsed(session, message_id, rule_id, txn)

    # The ledger fields belong to this ledger's write row only.
    write = _ledger_write(session, message_id, ledger_name)
    if write is None:
        write = Write(message_id=message_id, ledger=ledger_name, status="pending", attempts=0)
        session.add(write)
    _store_ledger_fields(write, txn)
    session.flush()


def enqueue_parse(message_id: int) -> None:
    queue().enqueue_call(parse_message, [message_id], retry=Retry(RETRY_COUNT, JOB_RETRY_BACKOFF))


def enqueue_write(
    message_id: int,
    ledger_name: str = ledger.SECURO,
    automatic: bool = False,
    pick_category: bool = False,
) -> None:
    """Queue one ledger write. ``automatic`` marks the write the pipeline
    starts for a new SMS; only such a write may push a notification, since
    owner-started writes send none except an auth episode start (#27).
    ``pick_category`` lets a manual or bulk write ask the LLM for a
    category its payee memory did not know, once, before its first attempt."""
    queue().enqueue_call(
        write_message,
        [message_id, ledger_name, automatic, pick_category],
        retry=Retry(MAX_ATTEMPTS - 1, JOB_RETRY_BACKOFF),
    )


def request_owner_write(session, message_id: int, ledger_name: str) -> bool:
    """Make one SMS's write row ready for a manual or bulk write (#42).

    A new row is created; a dead or discarded row is reset like an Inbox
    Retry. Either way the ledger fields are taken again at the click (ADR
    0001): the accounts from the rule as it is now and the category from
    that ledger's payee memory. The caller enqueues the write after the
    commit. False when the row is written or already queued, so the caller
    skips it; also when a concurrent request created the row first.
    """
    # The row under lock, so an Inbox Retry at the same moment cannot
    # reset it a second time.
    write = _ledger_write(session, message_id, ledger_name, lock=True)

    # No row yet: create one. A row the pipeline or another click created
    # in between fails the unique key, and only the savepoint rolls back.
    if write is None:
        try:
            with session.begin_nested():
                write = Write(
                    message_id=message_id, ledger=ledger_name, status="pending", attempts=0
                )
                session.add(write)
        except IntegrityError:
            return False
    elif write.status in ("dead", "discarded"):
        # A write whose attempts may have reached the ledger (timeout, 5xx,
        # auth) keeps its snapshot, as an Inbox Retry does: new accounts
        # would hide the earlier copy from the adopt check and write a
        # second one. Any other failure takes the ledger fields again.
        keep = write.attempts > 0 and write.error_kind not in RETAKE_ON_REQUEST_KINDS

        # A fresh attempt budget; the prior error stays as the adopt-check
        # marker, as on an Inbox Retry.
        write.status = "pending"
        write.attempts = 0
        write.error_kind = None
        if keep:
            return True
    else:
        return False

    # The ledger fields as they are now, the same step an Inbox Retry of a
    # no-account refusal runs.
    _retake_ledger_fields(session, write)
    return True


def reset_write_for_retry(session, message_id: int, ledger_name: str = ledger.SECURO) -> bool:
    """Give a dead-lettered write a fresh attempt budget (owner decision).

    The prior error stays as the marker that keeps the adopt check on: the
    failed attempts may have reached the ledger. A no-account refusal also
    reads it: a pending write that still carries the refusal text keeps its
    rule's Inbox row standing (no_account.refuse). False when there is no dead
    write to reset (stale tab, or already retried).
    """
    write = _ledger_write(session, message_id, ledger_name, lock=True)
    if write is None or write.status != "dead":
        return False

    # A no-account refusal or a rejected write resent as-is would fail
    # again: the retry takes the ledger fields again (GLOSSARY: Ledger
    # write). Every other failure resends the fixed snapshot.
    if write.error_kind in RETAKE_FIELDS_KINDS:
        _retake_ledger_fields(session, write)

    write.status = "pending"
    write.attempts = 0
    # The failure kind goes with the retry: a stale auth marker must not pin
    # the token row (#7).
    write.error_kind = None
    return True


def _retake_ledger_fields(session, write: Write) -> None:
    """Refill a write's ledger fields as they are now (#39).

    The account and destination come from the rule as it is now; a deleted
    rule or a rule still without an account leaves them empty, so the next
    attempt refuses again with the same reason. The category comes from
    that ledger's payee memory, never from a new LLM call: the retry runs
    from an owner click, and an edit in the ledger is what fixes it.
    """
    # The accounts first: the category step reads the destination.
    rule_id = write.parsed.rule_id if write.parsed else None
    rule = session.get(Rule, rule_id) if rule_id is not None else None
    stored_account = write.account_id
    write.account_id, write.to_account_id = (
        rule.accounts_for(write.ledger) if rule else (None, None)
    )

    # A transfer whose account leg is already stored keeps that account:
    # Sure dedupes the leg per account, so a new source account would store
    # a second copy beside the first. Only the destination is taken again.
    if write.last_error and LEG_NOTE_MARK in write.last_error and stored_account:
        write.account_id = stored_account

    # Then the category and its source (#44), for a write that has an
    # account to go to; without one it goes out with no category.
    transaction = stored_transaction(write)
    write.category_id, write.category_source = (
        categorize.remembered_category(session, transaction, write.ledger)
        if transaction is not None and transaction.account_id is not None
        else (None, categorize.SOURCE_NONE)
    )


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


def retry_all(session, ledger_name: str = ledger.SECURO) -> list:
    """Reset every job one ledger's auth episode stopped, for one more
    attempt with the current credentials.

    Returns (kind, message_id) pairs for the caller to enqueue after the
    resets committed; every write in them goes to ``ledger_name``. A parse
    that is still retrying is not a dead letter, so its reset reports False
    and it drops out of the pairs. The waiters themselves live in the auth
    episode module; the retry policy is here.
    """
    writes, parses = auth_episode.waiters(session, ledger_name)
    enqueued = []
    for write in writes:
        if reset_write_for_retry(session, write.message_id, write.ledger):
            enqueued.append(("write", write.message_id))
    for parse in parses:
        if reset_parse_for_retry(session, parse.message_id):
            enqueued.append(("parse", parse.message_id))
    return enqueued


def retry_no_account(session, ledger_name: str, rule_id: int) -> list[int]:
    """Reset every SMS one rule's no-account row holds, for one more write (#40).

    Each reset takes the ledger fields again from the rule as it is now, so
    a rule saved with an account writes them; a rule still without one
    refuses them again at once. Returns the message ids for the caller to
    enqueue on ``ledger_name`` after the resets committed.
    """
    return [
        write.message_id
        for write in no_account.waiting(session, ledger_name, rule_id)
        if reset_write_for_retry(session, write.message_id, ledger_name)
    ]


def discard_no_account(session, ledger_name: str, rule_id: int) -> int:
    """Discard every SMS one rule's no-account row holds; returns the count."""
    return sum(
        discard_write(session, write.message_id, ledger_name)
        for write in no_account.waiting(session, ledger_name, rule_id)
    )


def discard_write(session, message_id: int, ledger_name: str = ledger.SECURO) -> bool:
    """Discard marks a dead-lettered write: it leaves the Inbox list.

    The message status stays untouched (owner decision).
    """
    write = _ledger_write(session, message_id, ledger_name, lock=True)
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

        # New SMS go to the active ledger (Settings): the rule's accounts,
        # the category and the write row are all that ledger's. It is read
        # once here, so a switch mid-parse cannot split one SMS's fields.
        target = ledger.active_ledger(session)

        # The rules feed both the engine and the LLM prompt.
        rules = session.query(Rule).filter(Rule.sender == message.sender).all()
        transaction = find_transaction(
            rules, message.body, received_at=message.received_at, ledger=target
        )
        if transaction is None:
            # No rule matched: the LLM fallback parses it (#15). The fallback
            # never writes to a ledger; it stores a suggestion for approval.
            _llm_fallback(session, message, rules, target)
            return

        # The SMS gets its own category (#21): that ledger's payee memory,
        # then one LLM pick from its list; no fit leaves it empty for the
        # owner to set in the ledger. A rule with no account for the ledger
        # is refused at write, so it asks nothing.
        if transaction.account_id is not None:
            categorize.assign_category(session, message, transaction, target)

        message.status = "parsed"
        # Store the parse and the active ledger's write row (#8): the write
        # job resends this data, so a later rule edit cannot change a retry.
        store_parsed_transaction(session, message.id, transaction.rule_id, transaction, target)

    enqueue_write(message_id, target, automatic=True)


def _llm_fallback(session, message, rules, target: str = ledger.SECURO) -> None:
    """Rule miss: parse through the LLM chain and store a pending suggestion.

    Inputs per spec #11: the SMS body, the sender's existing rules, and the
    active ledger's (``target``) category and account lists, read live. Only
    that ledger's lists reach the prompt, so a suggested account is always
    one of its accounts (spec §7, #29). The first configured provider
    wins; unconfigured ones are skipped by config.llm_providers(). Failures
    retry three times, then dead-letter like a write job (#13 pattern); the
    dead-letter notification and the active ledger's auth episode event
    fire here (#19, #43).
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
        # The active ledger's category and account lists feed the LLM prompt
        # (spec §7); the other ledger's lists are never fetched.
        source = ledger.get(target)
        categories, accounts = source.reference_lists()
        messages = llm.build_messages(
            message, rules, categories, accounts, ledger_label=source.label
        )
        result = llm.parse_answer(llm.chat(provider, messages))
        # The answer becomes suggestion fields through the shared normalizer.
        # It runs inside the try so a failure is a recorded failure below,
        # never an unhandled raise that leaves the row without a kind.
        fields = llm.normalize_answer(result, accounts, categories)
    except LedgerAuthError as exc:
        # The active ledger refused its credentials while serving the lists:
        # retrying cannot fix that, so the parse dead-letters at once with
        # the auth kind (#7). Recording the ledger makes the parse wait on
        # that ledger's auth episode; the episode module decides whether
        # this refusal sends the one notification (#43).
        parse.last_error = str(exc)
        parse.error_kind = "auth"
        parse.status = "dead"
        parse.ledger = target
        message.status = "unparsed"
        session.commit()
        auth_episode.notify_start(exc, target)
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
            provider, message, rules, categories, accounts, fields, source.label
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


def _self_checked_regex(
    provider, message, rules, categories, accounts, fields, ledger_label: str = "Securo"
) -> str:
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
            llm.chat(
                provider,
                llm.build_messages(
                    message, rules, categories, accounts, feedback, ledger_label
                ),
            )
        )
    except llm.LlmError:
        return regex

    # Only a retry that actually works replaces the first proposal.
    retry = answer.get("proposed_regex")
    if isinstance(retry, str) and _regex_failure(retry, fields["kind"], message) is None:
        return retry
    return regex


def write_message(
    message_id: int,
    ledger_name: str = ledger.SECURO,
    automatic: bool = False,
    pick_category: bool = False,
) -> None:
    # Jobs queued before #34 carry no ledger and are Securo writes; jobs
    # queued before #40 carry no automatic flag and stay silent. Only an
    # automatic write pushes a notification; an owner-started one lands in
    # the Inbox quietly, except for an auth episode start (#27).
    target = ledger.get(ledger_name)

    with db_session() as session:
        message = session.get(Message, message_id)
        if message is None:
            return
        write = _ledger_write(session, message_id, ledger_name)
        if write is None:
            write = Write(message_id=message_id, ledger=ledger_name, status="pending", attempts=0)
            session.add(write)
        if write.status in ("succeeded", "dead", "discarded"):
            return

        # A manual or bulk write whose payee memory knew no category gets
        # one LLM pick from that ledger's list before its first attempt
        # (ADR 0001). It runs here, not at the click, so a bulk confirm
        # never waits on many LLM calls; retries resend what it picked.
        if pick_category and write.attempts == 0:
            _pick_missing_category(session, message, write)

        # Count the attempt before the ledger call so a crash mid-call is visible.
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
            # Rows created before the stored-transaction migration have no
            # parsed transaction: evaluate the current rules once and store
            # what they yield, so a legacy row retries like a fresh parse (#3).
            rules = session.query(Rule).filter(Rule.sender == message.sender).all()
            transaction = find_transaction(
                rules, message.body, received_at=message.received_at, ledger=ledger_name
            )
            if transaction is not None:
                _store_parsed(session, message_id, transaction.rule_id, transaction)
                _store_ledger_fields(write, transaction)
        # This ledger's ids other write rows already recorded: adoption must
        # skip them, or a retry could claim another message's transaction.
        same_ledger = session.query(Write).filter(Write.ledger == ledger_name)
        claimed = {
            txn_id
            for (txn_id,) in same_ledger.filter(Write.ledger_transaction_id.isnot(None))
            .with_entities(Write.ledger_transaction_id)
        } | {
            leg_id
            for (leg_id,) in same_ledger.filter(Write.ledger_transfer_leg_id.isnot(None))
            .with_entities(Write.ledger_transfer_leg_id)
        }
        session.commit()

    if transaction is None:
        # No stored transaction is a terminal failure (#1), not a quiet
        # return: the row dead-letters with the fixed reason, and an
        # automatic write notifies.
        _record_failure(
            message_id, ledger_name, "no transaction stored for this message", dead=True,
            kind="no_transaction",
        )
        if automatic:
            notify.event_dead_letter(
                sender,
                keys.write_key(write_id),
                f"{target.label} write",
                notify.reason_class(None, "no_transaction"),
                exhausted=False,
            )
        return

    if transaction.account_id is None:
        # The rule has no account for this ledger (or a transfer lacks its
        # destination): a no-account refusal dead-letters at once, since a
        # retry of the same data cannot fix it (ADR 0001). It joins its
        # rule's pinned Inbox row (#40). The refusal and the check whether
        # it opened that row share one transaction under the rule's lock.
        with db_session() as session:
            opened = no_account.refuse(session, message_id, ledger_name, target.label)

        # Only the first attempt of an automatic write may notify, and only
        # when it opened the row: owner-started writes send no pushes (#27).
        # The push goes out after the commit, with no session held.
        if opened is not None and automatic and attempts == 1:
            notify.event_no_account(
                sender, opened, target.label, keys.no_account_key(ledger_name, opened)
            )
        return

    try:
        # The ledger writes the SMS (both legs for a transfer rule) and
        # adopts a copy an earlier attempt made instead of duplicating it.
        result = target.write(transaction, message_id, check_existing, claimed)
    except LedgerAuthError as exc:
        # Refused credentials cannot be fixed by retrying: dead-letter at
        # once and wait on this ledger's auth episode. The episode module
        # decides whether this refusal sends the one notification.
        _record_failure(
            message_id, ledger_name, _failure_text(exc, target.label), dead=True, kind="auth"
        )
        auth_episode.notify_start(exc, ledger_name)
        return
    except LedgerRejectedError as exc:
        # The ledger refused the data itself (Rejected write): the same data
        # would fail again, so it dead-letters at once. The Inbox retry
        # takes the ledger fields again. Only an automatic write notifies.
        _record_failure(
            message_id, ledger_name, _failure_text(exc, target.label), dead=True, kind="rejected"
        )
        if automatic:
            notify.event_dead_letter(
                sender,
                keys.write_key(write_id),
                f"{target.label} write",
                notify.reason_class(str(exc), "rejected"),
                exhausted=False,
                stopped=True,
                note=_leg_note(exc, target.label),
            )
        return
    except Exception as exc:
        # Any failure retries; once the attempts are exhausted the row goes
        # dead and the dead-letter event fires with the fixed reason class.
        dead = attempts >= MAX_ATTEMPTS
        _record_failure(
            message_id, ledger_name, _failure_text(exc, target.label), dead=dead,
            kind=_error_kind(exc),
        )

        # A ledger that asked for a wait (429 Retry-After) gets it before
        # the next attempt instead of the normal backoff.
        if not dead and getattr(exc, "retry_after", None) is not None:
            _delay_next_retry(exc.retry_after)
        # Only an automatic write notifies its dead letter (#27).
        if dead and automatic:
            notify.event_dead_letter(
                sender,
                keys.write_key(write_id),
                f"{target.label} write",
                # The same class the row records, so the notice and the
                # queue agree on the reason (#7).
                notify.reason_class(str(exc), _error_kind(exc)),
                exhausted=True,
                note=_leg_note(exc, target.label),
            )
        raise

    _record_success(message_id, ledger_name, result.transaction_id, result.transfer_leg_id)


def _pick_missing_category(session, message: Message, write: Write) -> None:
    """Fill an empty category on a manual or bulk write with one LLM pick.

    Only a plain write with an account asks: a transfer took its ledger's
    transfer category at the click, and a write without an account is
    refused anyway. The pick is remembered for the payee, as at parse time.
    """
    # Only a plain write with an account and no category asks.
    transaction = stored_transaction(write)
    if (
        transaction is None
        or write.account_id is None
        or write.to_account_id
        or write.category_id is not None
    ):
        return

    # Any failure here means no fit: the write goes out with no category
    # rather than failing a job whose ledger call has not run yet. The
    # savepoint covers the payee memory insert, which a parallel pick for
    # the same payee may have made first.
    try:
        with session.begin_nested():
            categorize.assign_category(session, message, transaction, write.ledger)
    except Exception:
        return

    # Keep the pick with its source (#44): the LLM's pick, or no category.
    write.category_id = transaction.category_id
    write.category_source = transaction.category_source


# The fixed words of the leg warning; a rejected retry looks for them.
LEG_NOTE_MARK = "may already exist in"


def _leg_note(exc: Exception, label: str) -> str:
    """The warning a failed transfer write carries when its first leg was
    already stored (#38, #39): a discard would leave that leg behind, and a
    retry adopts it through the ledger's dedupe. Empty for any other failure."""
    leg = getattr(exc, "written_leg", None)
    return f"Leg {leg} {LEG_NOTE_MARK} {label}." if leg else ""


def _failure_text(exc: Exception, label: str) -> str:
    """The error a write row keeps: the ledger's error, plus the leg warning."""
    note = _leg_note(exc, label)
    return f"{exc} · {note}" if note else str(exc)


def _delay_next_retry(seconds: int) -> None:
    """Make the running job's next retry wait ``seconds`` (Retry-After).

    RQ picks the interval of the next retry from the job's interval list
    when the job fails, so the list is rewritten just before the raise:
    this retry waits as asked, any later one keeps the normal backoff.
    Outside a worker (tests calling the job directly) nothing happens.
    """
    job = get_current_job()
    if job is None or not job.retries_left:
        return

    # RQ reads index len(intervals) - retries_left, so with one entry per
    # retry left the first entry is this retry's wait. Zero would mean
    # "retry now", so the wait is at least one second.
    job.retry_intervals = [max(seconds, 1)] + [JOB_RETRY_BACKOFF] * (job.retries_left - 1)


def _record_failure(
    message_id: int, ledger_name: str, error: str, dead: bool, kind: str
) -> None:
    with db_session() as session:
        write = _ledger_write(session, message_id, ledger_name)
        write.last_error = error
        write.error_kind = kind
        if dead:
            write.status = "dead"


def _record_success(
    message_id: int, ledger_name: str, txn_id: str, leg_id: Optional[str] = None
) -> None:
    # Written is per ledger (ADR 0001): the message status stays the
    # pipeline stage, and the SMS list reads Written from this row.
    with db_session() as session:
        write = _ledger_write(session, message_id, ledger_name)
        write.status = "succeeded"
        write.ledger_transaction_id = txn_id
        write.ledger_transfer_leg_id = leg_id
        write.last_error = None
        write.error_kind = None