"""PROTOTYPE (throwaway, issue #25) — SMS list ledger badges, filters, bulk write.

Three variants of /sms via ?variant=A|B|C, gated on SMS_PROTO=1. Ledger
status is STUB, deterministic per message id, in memory. No DB writes.
Bulk write only shows a preview and a fake result. Delete with the branch.
"""

import os

from fastapi import Request
from fastapi.templating import Jinja2Templates
from pathlib import Path

from app.db import db_session
from app.models import Message
from app.web.sms_browser import STATUSES, TONES, WRITE_TONES, list_messages, message_detail

templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))

VARIANTS = {"A": "Badges in rows", "B": "Ledger table", "C": "Gaps first"}
# (securo, sure, rule_has_sure_account) by message id, cycled. written/pending/failed/none.
_STUB = [
    ("written", "none", True), ("written", "written", True), ("failed", "none", True),
    ("none", "none", True), ("written", "pending", True), ("none", "written", True),
    ("written", "none", False), ("pending", "none", True), ("written", "failed", True),
    ("none", "failed", True), ("pending", "written", True), ("none", "none", False),
]


def enabled() -> bool:
    return os.environ.get("SMS_PROTO") == "1"


def stub_ledger(message_id: int, status: str) -> dict:
    securo, sure, has_sure = _STUB[(message_id - 1) % len(_STUB)]
    if status in ("unparsed", "duplicate", "accepted", "skipped_declined"):
        securo, sure = "none", "none"
    if status == "unparsed":
        has_sure = False
    return {"securo": securo, "sure": sure, "has_sure_account": has_sure,
            "unparsed": status == "unparsed"}


def ledger_label(state: dict) -> str:
    if state["securo"] == "written" and state["sure"] == "written":
        return "both"
    if state["securo"] == "written":
        return "securo_only"
    if state["sure"] == "written":
        return "sure_only"
    if state["securo"] == "none" and state["sure"] == "none":
        return "neither"
    return "partial"


def matches_ledger(state: dict, wanted: str | None) -> bool:
    if not wanted:
        return True
    if wanted == "both":
        return state["securo"] == "written" and state["sure"] == "written"
    if wanted == "securo_only":
        return state["securo"] == "written" and state["sure"] != "written"
    if wanted == "sure_only":
        return state["sure"] == "written" and state["securo"] != "written"
    if wanted == "neither":
        return state["securo"] == "none" and state["sure"] == "none"
    if wanted == "missing_sure":
        return state["sure"] != "written"
    if wanted == "missing_securo":
        return state["securo"] != "written"
    if wanted == "failed_any":
        return "failed" in (state["securo"], state["sure"])
    if wanted == "pending_any":
        return "pending" in (state["securo"], state["sure"])
    return True


LEDGER_FILTERS = [
    ("", "All ledgers"), ("both", "Both ledgers"), ("securo_only", "Securo only"),
    ("sure_only", "Sure only"), ("neither", "Not written anywhere"),
    ("missing_sure", "Not in Sure yet"), ("missing_securo", "Not in Securo yet"),
    ("failed_any", "Failed in a ledger"), ("pending_any", "Pending in a ledger"),
]


def render_proto(request: Request, sender, status, ledger, selected_id, variant):
    with db_session() as session:
        rows = list_messages(session, sender, status)
        senders = sorted({s for (s,) in session.query(Message.sender).distinct()})
        detail = message_detail(session, selected_id) if selected_id else None
    for row in rows:
        row["ledger"] = stub_ledger(row["id"], row["status"])
        row["ledger_label"] = ledger_label(row["ledger"])
    rows = [r for r in rows if matches_ledger(r["ledger"], ledger)]
    if detail:
        detail["ledger"] = stub_ledger(detail["id"], detail["status"])
    return templates.TemplateResponse(request, f"sms/proto/{variant.lower()}.html", {
        "messages": rows, "senders": senders, "sender": sender, "status": status,
        "ledger": ledger, "total": len(rows), "detail": detail, "selected": selected_id,
        "statuses": STATUSES, "tones": TONES, "write_tones": WRITE_TONES,
        "ledger_filters": LEDGER_FILTERS, "variant": variant, "variants": VARIANTS,
        "names": {}, "nav_active": "sms", "proto": True,
    })
