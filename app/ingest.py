"""Ingest API: POST /sms-transaction, the path kept from the old proxy so
Tasker profiles do not change. The only unauthenticated route."""

import hmac
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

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
    # Constant-time comparison; wrong or missing token is refused with 401.
    token = config.ingest_token()
    if forward.api_key is None or not hmac.compare_digest(forward.api_key, token):
        raise HTTPException(status_code=401)

    # An exact-forward Duplicate is stored too, but never reprocessed.
    cutoff = datetime.now(timezone.utc) - DEDUPE_WINDOW
    with db_session() as session:
        recent = (
            session.query(Message)
            .filter(
                Message.sender == forward.sms_sender,
                Message.body == forward.sms,
                Message.received_at >= cutoff,
            )
            .first()
        )
        status = "duplicate" if recent is not None else "accepted"
        message = Message(sender=forward.sms_sender, body=forward.sms, status=status)
        session.add(message)
        session.flush()
        message_id = message.id

    if status == "accepted":
        enqueue_parse(message_id)

    return {"message_id": message_id, "status": status}