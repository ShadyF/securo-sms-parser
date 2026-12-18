"""Ingest API: POST /sms-transaction, the path kept from the old proxy so
Tasker profiles do not change. The only unauthenticated route."""

import hmac
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import text

import app.config as config
from app.db import db_session
from app.jobs import enqueue_parse
from app.models import Message

# Same sender+body forward inside this window is a Duplicate (issue #5 decision).
DEDUPE_WINDOW = timedelta(hours=24)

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

    # An exact-forward Duplicate is stored too, but never reprocessed.
    cutoff = datetime.now(timezone.utc) - DEDUPE_WINDOW
    with db_session() as session:
        # Serialize concurrent identical forwards: the advisory xact lock is
        # released at commit, so the check-then-insert cannot race.
        session.execute(
            text(
                "SELECT pg_advisory_xact_lock(hashtext(:sender), hashtext(:body))"
            ),
            {"sender": forward.sms_sender, "body": forward.sms},
        )

        recent = (
            session.query(Message)
            .filter(
                Message.sender == forward.sms_sender,
                Message.body == forward.sms,
                Message.received_at >= cutoff,
                # Rows whose enqueue failed have no job; a resend must be
                # able to reprocess them instead of hitting the window.
                Message.enqueued_at.isnot(None),
            )
            .first()
        )
        status = "duplicate" if recent is not None else "accepted"
        message = Message(sender=forward.sms_sender, body=forward.sms, status=status)
        # Mark the row inside the locked transaction: a concurrent identical
        # forward then sees it inside the dedupe window.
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