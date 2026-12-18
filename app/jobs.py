"""RQ jobs: parse an accepted SMS into a transaction, then write it to Securo.

Jobs are self-contained: the write job re-parses the message so retries need no
stored payload. Enqueueing happens after commit so the worker never sees an
uncommitted row.
"""

import redis
from rq import Queue, Retry

import app.config as config
from app.db import db_session
from app.models import Message, Rule, Write
from app.rules_engine import find_transaction
from app.securo_mcp import McpAuthError, McpClient, McpError, McpTimeoutError

# Spec #11: jobs retry three times with backoff, then dead-letter. RQ Retry(3)
# gives one initial attempt plus three retries; the fourth failure marks the
# write row dead.
RETRY_COUNT = 3
MAX_WRITE_ATTEMPTS = RETRY_COUNT + 1
# Seconds between retries; tests lower this to 0 so burst runs stay fast.
JOB_RETRY_BACKOFF = 10
# Prefix marking a write row whose last attempt timed out: the outcome is
# unknown, so the next attempt adopts an existing transaction first.
TIMEOUT_ERROR_PREFIX = "timeout: "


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
        # A timed-out previous attempt means the write outcome is unknown.
        outcome_unknown = (write.last_error or "").startswith(TIMEOUT_ERROR_PREFIX)
        session.commit()

        transaction = _find_transaction(session, message)

    if transaction is None:
        # Parse enqueued this message with a matching rule; nothing to write.
        return

    payload = _create_payload(transaction)
    client = McpClient(config.securo_mcp_url(), config.securo_mcp_token())

    try:
        txn_id = _deliver(client, transaction, payload, outcome_unknown)
    except McpAuthError as exc:
        # An expired JWT cannot be fixed by retrying: dead-letter at once.
        # The token-expired notification lands in a later ticket.
        _record_failure(message_id, str(exc), dead=True)
        return
    except McpError as exc:
        # A timeout leaves the outcome unknown; prefix it so the next attempt
        # adopts the transaction instead of creating a duplicate.
        prefix = TIMEOUT_ERROR_PREFIX if isinstance(exc, McpTimeoutError) else ""
        _record_failure(message_id, prefix + str(exc), dead=attempts >= MAX_WRITE_ATTEMPTS)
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


def _deliver(client: McpClient, transaction, payload: dict, outcome_unknown: bool) -> str:
    if outcome_unknown:
        # The previous attempt timed out and may have created the row. Look for
        # an existing transaction with the same account, date and amount and
        # adopt it instead of creating a duplicate (spec #11 idempotency).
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
        if found:
            return str(found[0]["id"])

    txn_id = str(client.call_tool("propose_create_transaction", payload)["id"])

    # Payee: check list_payees, create when missing, link after creation.
    if transaction.payee:
        payees = client.call_tool("list_payees", {}).get("payees") or []
        payee_id = next(
            (
                payee["id"]
                for payee in payees
                if str(payee.get("name", "")).lower() == transaction.payee.lower()
            ),
            None,
        )
        if payee_id is None:
            payee_id = str(
                client.call_tool("propose_create_payee", {"name": transaction.payee})["id"]
            )
        client.call_tool(
            "propose_update_transaction", {"transaction_id": txn_id, "payee": payee_id}
        )

    return txn_id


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