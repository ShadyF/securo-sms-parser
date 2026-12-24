"""PROTOTYPE (throwaway, issue #24) — Settings ledger section and two-account rule editor.

Three variants of the ledger section on /settings and three of the rule
editor on /rules, via ?variant=A|B|C, gated on LEDGER_PROTO=1. Key presence,
the active ledger, both account lists, and every rule's Sure picks are STUB,
in memory. The ?keys= scenario (both|securo|sure) fakes which ledger keys
are set. Nothing reaches Securo or Sure. Delete with the branch.
"""

import os
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Form, Request
from starlette.responses import RedirectResponse

router = APIRouter()

SETTINGS_VARIANTS = {"A": "Ledger cards", "B": "Switch on top", "C": "Ledger table"}
EDITOR_VARIANTS = {"A": "Stacked pickers", "B": "Ledger grid", "C": "Ledger tabs"}
SCENARIOS = {"both": "Both keys set", "securo": "Only Securo key", "sure": "Only Sure key"}

# Synthetic account lists; ids are fake and never match a real ledger.
SECURO_ACCOUNTS = [
    {"id": "sec-acc-1", "name": "Bank A Current"},
    {"id": "sec-acc-2", "name": "Bank A Credit Card"},
    {"id": "sec-acc-3", "name": "Wallet B"},
    {"id": "sec-acc-4", "name": "Savings"},
]
SURE_ACCOUNTS = [
    {"id": "11111111-aaaa-4aaa-8aaa-000000000001", "name": "Bank A · Current"},
    {"id": "11111111-aaaa-4aaa-8aaa-000000000002", "name": "Bank A · Visa"},
    {"id": "11111111-aaaa-4aaa-8aaa-000000000003", "name": "Wallet B"},
    {"id": "11111111-aaaa-4aaa-8aaa-000000000004", "name": "Savings pot"},
]

# In-memory proto state: the active ledger and each rule's Sure picks,
# keyed by rule id as (sure_account_id, sure_to_account_id).
STATE = {"active": "securo"}
SURE_PICKS: dict[int, tuple[str, str]] = {}


def enabled() -> bool:
    return os.environ.get("LEDGER_PROTO") == "1"


def _query(request: Request) -> dict:
    """The page query; HTMX fragments read it from HX-Current-URL so the
    variant and scenario follow the editor into its fragments."""
    params = dict(request.query_params)
    current = request.headers.get("hx-current-url")
    if current:
        for key, values in parse_qs(urlparse(current).query).items():
            params.setdefault(key, values[0])
    return params


def ledgers(request: Request) -> dict:
    """Which keys are set and which ledger is active, for one request.
    With one key only, that ledger is active and locked."""
    params = _query(request)
    keys = params.get("keys") if params.get("keys") in SCENARIOS else "both"
    has = {"securo": keys in ("both", "securo"), "sure": keys in ("both", "sure")}
    locked = keys != "both"
    active = keys if locked else STATE["active"]
    return {"keys": keys, "has": has, "locked": locked, "active": active, "scenarios": SCENARIOS}


def variant(request: Request, variants: dict) -> str | None:
    if not enabled():
        return None
    value = _query(request).get("variant")
    return value if value in variants else None


def sure_pick(rule_id: int) -> tuple[str, str]:
    """A rule's Sure picks; unseen rules get a stub pick, every third none."""
    if rule_id not in SURE_PICKS:
        acc = "" if rule_id % 3 == 0 else SURE_ACCOUNTS[(rule_id - 1) % 2]["id"]
        SURE_PICKS[rule_id] = (acc, "")
    return SURE_PICKS[rule_id]


def rules_without_sure(rule_ids: list[int]) -> int:
    return sum(1 for rid in rule_ids if not sure_pick(rid)[0])


def settings_context(request: Request) -> dict:
    """Everything the ledger section needs: stub key rows and summary."""
    led = ledgers(request)
    from app.db import db_session
    from app.models import Rule
    from sqlalchemy import select

    with db_session() as session:
        rule_ids = list(session.execute(select(Rule.id)).scalars())
    missing = rules_without_sure(rule_ids)
    return {
        "led": led,
        "variant": variant(request, SETTINGS_VARIANTS),
        "variants": SETTINGS_VARIANTS,
        "rule_total": len(rule_ids),
        "rules_missing_sure": missing,
        "securo_rows": [
            ("SECURO_MCP_URL", "https://securo.example.test/mcp" if led["has"]["securo"] else ""),
            ("SECURO_MCP_TOKEN", "secret" if led["has"]["securo"] else ""),
        ],
        "sure_rows": [
            ("SURE_API_URL", "https://sure.example.test" if led["has"]["sure"] else ""),
            ("SURE_API_KEY", "secret" if led["has"]["sure"] else ""),
        ],
        "accounts_count": {"securo": len(SECURO_ACCOUNTS), "sure": len(SURE_ACCOUNTS)},
    }


def editor_context(request: Request, rule_id: int | None) -> dict:
    """The Sure side of the editor and the active-ledger facts."""
    sure_value, sure_to = sure_pick(rule_id) if rule_id else ("", "")
    return {
        "proto_variant": variant(request, EDITOR_VARIANTS),
        "proto_variants": EDITOR_VARIANTS,
        "led": ledgers(request),
        "sure_accounts": SURE_ACCOUNTS,
        "sure_value": sure_value,
        "sure_to_value": sure_to,
    }


def decorate_rules(rules: list[dict]) -> None:
    """Add the stub Sure names to each closed row."""
    names = {a["id"]: a["name"] for a in SURE_ACCOUNTS}
    for rule in rules:
        sure, sure_to = sure_pick(rule["id"])
        rule["sure_account_name"] = names.get(sure, "")
        rule["sure_to_account_name"] = names.get(sure_to, "")


@router.post("/settings/proto-active")
def set_active(request: Request, active: str = Form(...), back: str = Form(default="/settings")):
    # PROTOTYPE: flips the in-memory active ledger only.
    if active in ("securo", "sure"):
        STATE["active"] = active
    if not back.startswith("/settings"):
        back = "/settings"
    return RedirectResponse(back + "#ledgers", status_code=303)
