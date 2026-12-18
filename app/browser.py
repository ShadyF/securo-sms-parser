"""SMS browser: every stored message with its parse result and Securo status.

Read-only views over the pipeline tables (issue #16). The matched rule is
recomputed at read time through the rule engine; nothing here owns pipeline
state.
"""

from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.db import db_session
from app.models import Message, Rule, Write
from app.rules_engine import find_transaction

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# Display cap for the list pane; the header reports the true total.
LIST_LIMIT = 200


def list_messages(session: Session, sender: str | None, status: str | None) -> list:
    """List rows as plain dicts: the session closes before the template renders."""
    query = session.query(Message)
    if sender:
        query = query.filter(Message.sender == sender)
    if status:
        query = query.filter(Message.status == status)
    rows = (
        query.order_by(Message.received_at.desc(), Message.id.desc())
        .limit(LIST_LIMIT)
        .all()
    )
    return [
        {
            "id": row.id,
            "sender": row.sender,
            "received_at": row.received_at,
            "status": row.status,
        }
        for row in rows
    ]


def matched_rule(session: Session, message: Message) -> Optional[Rule]:
    """The rule that parses this message, recomputed from current rules.

    Each rule is tried alone through the engine, so the first rule that yields
    a transaction is the one that wins — the same first-match-wins order the
    write path uses. Rows never parsed (queued or Duplicate) have no rule.
    """
    if message.status in ("accepted", "duplicate"):
        return None
    rules = session.query(Rule).filter(Rule.sender == message.sender).all()
    for rule in sorted(rules, key=lambda item: item.position):
        if find_transaction([rule], message.body, message.received_at) is not None:
            return rule
    return None


def llm_parse_info(session: Session, message_id: int) -> Optional[dict]:
    """LLM parse info, once the LLM fallback ticket's table exists.

    Hook for issue #15: llm_parses is not on main yet, so this returns None
    until the table lands; the detail view then shows rule parse plus write
    status only.
    """
    if not inspect(session.get_bind()).has_table("llm_parses"):
        return None
    row = session.execute(
        text(
            "SELECT provider, verdict FROM llm_parses "
            "WHERE message_id = :mid ORDER BY id DESC LIMIT 1"
        ),
        {"mid": message_id},
    ).first()
    if row is None:
        return None
    return {"provider": row[0], "verdict": row[1]}


def message_detail(session: Session, message_id: int) -> Optional[dict]:
    """Everything the detail pane shows for one message, as plain dicts."""
    message = session.get(Message, message_id)
    if message is None:
        return None

    rule = matched_rule(session, message)
    write = session.query(Write).filter(Write.message_id == message_id).one_or_none()

    return {
        "id": message.id,
        "sender": message.sender,
        "body": message.body,
        "received_at": message.received_at,
        "status": message.status,
        "rule": (
            {
                "position": rule.position,
                "regex": rule.regex,
                "type": rule.type,
                "account_id": rule.account_id,
            }
            if rule
            else None
        ),
        "llm": llm_parse_info(session, message_id),
        "write": (
            {
                "securo_transaction_id": write.securo_transaction_id,
                "status": write.status,
                "attempts": write.attempts,
                "last_error": write.last_error,
            }
            if write
            else None
        ),
    }


def _render_page(request: Request, sender, status, selected_id: Optional[int]):
    with db_session() as session:
        messages = list_messages(session, sender, status)
        senders = sorted({s for (s,) in session.query(Message.sender).distinct()})
        total = session.query(Message).count()
        detail = message_detail(session, selected_id) if selected_id else None
        if selected_id and detail is None:
            raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request,
        "sms.html",
        {
            "messages": messages,
            "senders": senders,
            "sender": sender,
            "status": status,
            "total": total,
            "detail": detail,
        },
    )


@router.get("/sms")
def sms_page(
    request: Request,
    sender: str | None = None,
    status: str | None = None,
    sms: str | None = None,
):
    # Selection: ?sms= wins; otherwise the newest listed message.
    if sms is not None:
        try:
            selected = int(sms)
        except ValueError:
            raise HTTPException(status_code=404)
    else:
        selected = None
    with db_session() as session:
        if selected is None:
            rows = list_messages(session, sender, status)
            selected = rows[0]["id"] if rows else None
    return _render_page(request, sender, status, selected)


@router.get("/sms/{message_id}")
def sms_detail_page(request: Request, message_id: int):
    return _render_page(request, None, None, message_id)