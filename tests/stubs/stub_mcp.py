"""Stub Securo MCP server for tests.

Speaks the same JSON-RPC tools/call contract the client uses, so tests run
against a stub server (issue #13) and never touch the real Securo endpoint.
Argument and result shapes mirror Securo's real MCP tools (securo-finance/
securo backend/mcp_server/tools: propose_create_transaction,
propose_update_transaction, propose_create_payee, list_payees,
list_transactions, list_accounts, list_categories, propose_create_category),
including the validation errors the real tools return.
"""

import asyncio
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


class StubState:
    """Mutable behavior knobs the tests set before running jobs."""

    def __init__(self, token: str = "stub-mcp-token"):
        self.token = token
        self.calls: list[tuple[str, dict]] = []
        # First N create calls answer HTTP 500 (retryable server error).
        self.fail_create_times = 0
        # First N create calls record the row, then sleep past the client
        # timeout, so the client sees a timeout with an unknown outcome.
        self.timeout_create_times = 0
        self.timeout_sleep = 1.5
        # When true every call answers 401 (expired JWT).
        self.auth_fail = False
        # When true, create answers a result without the transaction id.
        self.malformed_create = False
        # First N update calls answer HTTP 500 (failure after a create).
        self.fail_update_times = 0
        # First N list_accounts calls answer HTTP 500 (retryable server error).
        self.fail_accounts_times = 0
        # When true, list_accounts answers a malformed result body.
        self.malformed_accounts = False
        self.payees: list[dict] = []
        self.transactions: list[dict] = []
        # Securo reference lists the LLM fallback classifies against (#15).
        self.categories: list[dict] = []
        self.accounts: list[dict] = []
        # Linked transfer pairs (#21), as frozensets of two transaction ids.
        self.transfer_pairs: list[frozenset] = []
        self._txn_seq = 0
        self._payee_seq = 0
        self._cat_seq = 0

    def calls_named(self, name: str) -> list[dict]:
        return [arguments for called, arguments in self.calls if called == name]


def make_stub_app(state: StubState) -> FastAPI:
    app = FastAPI()

    @app.post("/mcp")
    async def rpc(request: Request):
        body = await request.json()
        params = body.get("params") or {}
        name = params.get("name", "")
        arguments = params.get("arguments") or {}
        state.calls.append((name, arguments))

        # Bearer gate: the stub only serves the configured token.
        authorization = request.headers.get("authorization", "")
        if state.auth_fail or authorization != f"Bearer {state.token}":
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        # Simulated failures happen before the tool logic runs.
        if name == "propose_create_transaction" and state.fail_create_times > 0:
            state.fail_create_times -= 1
            return JSONResponse({"error": "simulated server error"}, status_code=500)
        if name == "propose_update_transaction" and state.fail_update_times > 0:
            state.fail_update_times -= 1
            return JSONResponse({"error": "simulated server error"}, status_code=500)
        if name == "propose_create_transaction" and state.timeout_create_times > 0:
            state.timeout_create_times -= 1
            # The row is created server-side before the client gives up.
            # asyncio.sleep keeps the loop free so retries get served.
            _create(state, arguments)
            await asyncio.sleep(state.timeout_sleep)
        if name == "list_accounts" and state.fail_accounts_times > 0:
            state.fail_accounts_times -= 1
            return JSONResponse({"error": "simulated server error"}, status_code=500)
        result = _dispatch(state, name, arguments)
        return {
            "jsonrpc": "2.0",
            "id": body.get("id"),
            "result": {"content": [{"type": "text", "text": json.dumps(result)}]},
        }

    return app


def _create(state: StubState, arguments: dict) -> str:
    state._txn_seq += 1
    txn_id = f"txn-{state._txn_seq}"
    state.transactions.append(
        {
            "id": txn_id,
            "date": arguments.get("date"),
            "description": arguments.get("description"),
            "amount": arguments.get("amount"),
            "currency": arguments.get("currency"),
            "type": arguments.get("type"),
            "account_id": arguments.get("account_id"),
            "payee_id": None,
            "notes": arguments.get("notes"),
            # The SMS's category rides on the create (#21).
            "category_id": arguments.get("category_id"),
        }
    )
    return txn_id


def _dispatch(state: StubState, name: str, arguments: dict) -> dict:
    if name == "propose_link_transfer":
        # The real tool pairs exactly one debit and one credit.
        ids = arguments.get("transaction_ids") or []
        legs = [t for t in state.transactions if t["id"] in ids]
        if len(legs) != 2 or {t["type"] for t in legs} != {"debit", "credit"}:
            return {"error": "need one debit and one credit"}
        state.transfer_pairs.append(frozenset(ids))
        return {"kind": "link_transfer", "applied": True}
    if name == "list_transfer_candidates":
        anchor = arguments.get("transaction_id")
        linked = any(anchor in pair for pair in state.transfer_pairs)
        return {"anchor": {"id": anchor}, "linked": linked, "items": []}
    if name == "propose_create_transaction":
        if state.malformed_create:
            return {}
        # The real tool validates before previewing.
        if arguments.get("type") not in ("debit", "credit"):
            return {"error": "type must be 'debit' or 'credit'"}
        if not arguments.get("amount") or arguments["amount"] <= 0:
            return {"error": "amount must be positive"}
        if not arguments.get("description"):
            return {"error": "description is required"}
        txn_id = _create(state, arguments)
        return {
            "kind": "create_transaction",
            "proposed": {k: v for k, v in arguments.items() if k != "apply"},
            "apply_endpoint": "POST /api/transactions",
            "applied": True,
            "id": txn_id,
        }
    if name == "list_transactions":
        items = [
            txn
            for txn in state.transactions
            if (not arguments.get("account_ids")
                or txn.get("account_id") in arguments["account_ids"])
            and (not arguments.get("from_date")
                or (txn.get("date") or "") >= arguments["from_date"])
            and (not arguments.get("to_date")
                or (txn.get("date") or "") <= arguments["to_date"])
            and (not arguments.get("currency")
                or txn.get("currency") == arguments["currency"])
            and (not arguments.get("tx_type")
                or txn.get("type") == arguments["tx_type"])
        ]
        # The real tool returns the total of ALL matches, not just the page.
        total = len(items)
        # The real tool caps pages at 50 rows; honour the requested limit.
        limit = arguments.get("limit")
        if limit:
            items = items[:limit]
        return {"items": items, "total": total}
    if name == "list_payees":
        return {"items": state.payees, "total": len(state.payees)}
    if name == "propose_create_payee":
        payee_name = arguments.get("name", "")
        if not payee_name:
            return {"error": "payee name cannot be empty"}
        existing = next(
            (p for p in state.payees if p["name"].lower() == payee_name.lower()),
            None,
        )
        if existing is not None:
            # The real tool refuses duplicates on apply and shows the match.
            return {
                "kind": "create_payee",
                "existing": existing,
                "applied": False,
                "error": "duplicate_payee_name",
            }
        state._payee_seq += 1
        payee = {"id": f"payee-{state._payee_seq}", "name": payee_name}
        state.payees.append(payee)
        return {
            "kind": "create_payee",
            "proposed": {"name": payee_name},
            "applied": True,
            "payee": payee,
        }
    if name == "propose_update_transaction":
        txn_id = arguments.get("transaction_id")
        txn = next((t for t in state.transactions if t["id"] == txn_id), None)
        if txn is None:
            return {"error": "transaction not found"}
        if "payee_id" in arguments:
            txn["payee_id"] = arguments["payee_id"]
        return {
            "kind": "update_transaction",
            "transaction_id": txn_id,
            "applied": True,
        }
    if name == "list_categories":
        return {"items": state.categories}
    if name == "propose_create_category":
        # The approval flow creates a proposed category on confirm (#18).
        cat_name = arguments.get("name", "")
        if not cat_name:
            return {"error": "category name cannot be empty"}
        existing = next(
            (c for c in state.categories if c["name"].lower() == cat_name.lower()),
            None,
        )
        if existing is not None:
            # The real tool refuses duplicates on apply and shows the match.
            return {
                "kind": "create_category",
                "existing": existing,
                "applied": False,
                "error": "duplicate_category_name",
            }
        state._cat_seq += 1
        category = {"id": f"cat-{state._cat_seq}", "name": cat_name}
        state.categories.append(category)
        return {
            "kind": "create_category",
            "proposed": {"name": cat_name},
            "applied": True,
            "id": category["id"],
            "name": cat_name,
        }
    if name == "list_accounts":
        if state.malformed_accounts:
            return {"items": "not-a-list"}
        return {"items": state.accounts}
    return {"error": f"unknown tool {name}"}