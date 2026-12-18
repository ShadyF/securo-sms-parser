"""Stub Securo MCP server for tests.

Speaks the same JSON-RPC tools/call contract the client uses, so tests run
against a stub server (issue #13) and never touch the real Securo endpoint.
Tool argument and result shapes are the stub's contract; they mirror what the
spec names (propose_create_transaction, list_payees, propose_create_payee,
propose_update_transaction, list_transactions).
"""

import asyncio
import json
from typing import Optional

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
        self.payees: list[dict] = []
        self.transactions: list[dict] = []
        self._txn_seq = 0
        self._payee_seq = 0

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
    state.transactions.append({"id": txn_id, **arguments})
    return txn_id


def _dispatch(state: StubState, name: str, arguments: dict) -> dict:
    if name == "propose_create_transaction":
        if state.malformed_create:
            return {}
        return {"id": _create(state, arguments)}
    if name == "list_transactions":
        matched = [
            txn
            for txn in state.transactions
            if txn.get("account_id") == arguments.get("account_id")
            and txn.get("date") == arguments.get("date")
            and txn.get("amount") == arguments.get("amount")
        ]
        return {"transactions": matched}
    if name == "list_payees":
        return {"payees": state.payees}
    if name == "propose_create_payee":
        state._payee_seq += 1
        payee = {"id": f"payee-{state._payee_seq}", "name": arguments.get("name", "")}
        state.payees.append(payee)
        return payee
    if name == "propose_update_transaction":
        return {"ok": True}
    return {"error": f"unknown tool {name}"}