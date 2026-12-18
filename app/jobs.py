"""RQ jobs: parse an accepted SMS into a transaction, then write it to Securo.

Jobs are self-contained: the write job re-parses the message so retries need no
stored payload. Enqueueing happens after commit so the worker never sees an
uncommitted row.
"""

from typing import Optional

import redis
from rq import Queue, Retry

import app.config as config
from app.db import db_session
from app.models import Message, Rule, Write
from app.rules_engine import find_transaction
from app.securo_mcp import McpAuthError, McpClient

# Spec #11: jobs retry three times with backoff, then dead-letter. RQ Retry(3)
# gives one initial attempt plus three retries; the fourth failure marks the
# write row dead.
RETRY_COUNT = 3
MAX_WRITE_ATTEMPTS = RETRY_COUNT + 1
# Seconds between retries; tests lower this to 0 so burst runs stay fast.
JOB_RETRY_BACKOFF = 10


def redis_connection():
    return redis.Redis.from_url(config.redis_url())


def queue():
    return Queue(config.queue_name(), connection=redis_connection())


def _find_transaction(session, message):
    # The engine considers rules in position order regardless of query order.
    rules = session.query(Rule).filter(Rule.sender == message.sender).all()
    return find_transaction(rules, message.body, message.received_at)


def enqueue_parse(message_id: int) -> None:
    queue().enqueue_call(parse_message, [message_id], retry=Retry(RETRY_COUNT, JOB_RETRY_BACKOFF))


def enqueue_write(message_id: int) -> None:
    queue().enqueue_call(
        write_message, [message_id], retry=Retry(MAX_WRITE_ATTEMPTS - 1, JOB_RETRY_BACKOFF)
    )


def parse_message(message_id: int) -> None:
    with db_session() as session:
        message = session.get(Message, message_id)
        if message is None or message.status == "duplicate":
            # Duplicates are stored but never reprocessed.
            return

        transaction = _find_transaction(session, message)
        if transaction is None:
            # No rule matched. The LLM fallback is a later ticket; the message
            # stays accepted for now.
            return

        message.status = "parsed"

    enqueue_write(message_id)


def write_message(message_id: int) -> None:
    with db_session() as session:
        message = session.get(Message, message_id)
        if message is None:
            return
        write = session.query(Write).filter(Write.message_id == message_id).one_or_none()
        if write is None:
            write = Write(message_id=message_id, status="pending", attempts=0)
            session.add(write)
        if write.status in ("succeeded", "dead"):
            return

        # Count the attempt before the MCP call so a crash mid-call is visible.
        write.attempts += 1
        attempts = write.attempts
        # Any prior attempt leaves its outcome unknown: the next attempt looks
        # for an existing transaction first, so retries never duplicate.
        check_existing = attempts > 1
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
        # The token-expired notification lands in a later ticket.
        _record_failure(message_id, str(exc), dead=True)
        return
    except Exception as exc:
        # Any failure retries; once the attempts are exhausted the row goes
        # dead. The dead-letter notification lands in a later ticket.
        _record_failure(message_id, str(exc), dead=attempts >= MAX_WRITE_ATTEMPTS)
        raise

    _record_success(message_id, txn_id)


def _create_payload(transaction) -> dict:
    # Spec #11 create shape. Notes ride along when present: Securo's FX
    # convention puts the original currency and amount in the notes.
    payload = {
        "description": transaction.payee or transaction.notes or "",
        "amount": transaction.amount,
        "type": transaction.type,
        "account_id": transaction.account_id,
        "date": transaction.date,
        "apply": True,
    }
    if transaction.currency:
        payload["currency"] = transaction.currency
    if transaction.notes:
        payload["notes"] = transaction.notes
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
        # step failing). Look for an existing transaction with the same
        # account, date and amount and adopt it instead of duplicating
        # (spec #11 idempotency). Ids another write row recorded belong to a
        # different message and are never adopted.
        found = (
            client.call_tool(
                "list_transactions",
                {
                    "account_id": payload["account_id"],
                    "date": payload["date"],
                    "amount": payload["amount"],
                },
            ).get("transactions")
            or []
        )
        unclaimed = [txn for txn in found if str(txn["id"]) not in claimed]
        if unclaimed:
            txn_id = str(unclaimed[0]["id"])
            _link_payee(client, txn_id, transaction.payee)
            return txn_id

    txn_id = str(client.call_tool("propose_create_transaction", payload)["id"])
    _link_payee(client, txn_id, transaction.payee)
    return txn_id


def _link_payee(client: McpClient, txn_id: str, payee: Optional[str]) -> None:
    # Payee: check list_payees, create when missing, link after creation.
    if not payee:
        return
    payees = client.call_tool("list_payees", {}).get("payees") or []
    payee_id = next(
        (
            existing["id"]
            for existing in payees
            if str(existing.get("name", "")).lower() == payee.lower()
        ),
        None,
    )
    if payee_id is None:
        payee_id = str(client.call_tool("propose_create_payee", {"name": payee})["id"])
    client.call_tool(
        "propose_update_transaction", {"transaction_id": txn_id, "payee": payee_id}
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