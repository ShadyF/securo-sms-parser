"""Ingest API: POST /sms-transaction, the path kept from the old proxy so
Tasker profiles do not change. The only unauthenticated route."""

import hmac
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import text

import app.config as config
from app.db import db_session
from app.pipeline.jobs import enqueue_parse
from app.models import Message, hash_body

# First key of the two-key advisory lock: keeps ingest locks in their own
# key space, apart from any one-key lock elsewhere.
INGEST_LOCK_NAMESPACE = 5001

router = APIRouter()


class SmsForward(BaseModel):
    # api_key is optional so a missing token is a clean 401, not a 422.
    api_key: str | None = None
    sms_sender: str
    sms: str


@router.post("/sms-transaction", status_code=202)
def ingest_sms(forward: SmsForward) -> dict:
    # Constant-time comparison on bytes so any Unicode token input is safe;
    # wrong or missing token is refused with 401.
    token = config.ingest_token()
    if not hmac.compare_digest(
        (forward.api_key or "").encode("utf-8"), token.encode("utf-8")
    ):
        raise HTTPException(status_code=401)

    # A Duplicate is any forward whose SMS text hashes like an earlier one:
    # no time window and no sender check (owner decision). It is stored too,
    # but never reprocessed.
    body_hash = hash_body(forward.sms)
    with db_session() as session:
        # Serialize concurrent identical forwards: the advisory xact lock is
        # released at commit, so the check-then-insert cannot race.
        session.execute(
            text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:body_hash))"),
            {"namespace": INGEST_LOCK_NAMESPACE, "body_hash": body_hash},
        )

        earlier = (
            session.query(Message.id)
            .filter(
                Message.body_hash == body_hash,
                # Rows whose enqueue failed have no job; a resend must be
                # able to reprocess them instead of counting as a Duplicate.
                Message.enqueued_at.isnot(None),
            )
            .first()
        )
        status = "duplicate" if earlier is not None else "accepted"
        message = Message(
            sender=forward.sms_sender, body=forward.sms, body_hash=body_hash, status=status
        )
        # Mark the row inside the locked transaction: a concurrent identical
        # forward then sees it and becomes a Duplicate.
        if status == "accepted":
            message.enqueued_at = datetime.now(timezone.utc)
        session.add(message)
        session.flush()
        message_id = message.id

    if status == "accepted":
        try:
            enqueue_parse(message_id)
        except Exception:
            # Enqueue failed (e.g. Redis down): clear the marker so a resend
            # is processed as new; the sender still sees a server error.
            with db_session() as session:
                session.query(Message).filter(Message.id == message_id).update(
                    {Message.enqueued_at: None}
                )
            raise

    return {"message_id": message_id, "status": status}