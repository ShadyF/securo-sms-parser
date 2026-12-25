"""Stub Sure REST server for tests.

Mirrors the Sure API endpoints the client reads (we-promise/sure,
app/controllers/api/v1): the paginated account and category lists
(``{accounts|categories, pagination}``, per_page clamped to 1..100 with a
default of 25), the usage endpoint that reports the API key's scopes, and
the transaction create with its nature sign and external_id dedupe.
Auth is the X-Api-Key header; a wrong key answers 401 like Sure. Synthetic
data only: the repo is public.
"""

import asyncio

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse


class SureStubState:
    """Mutable behavior knobs the tests set before calling the client."""

    def __init__(self, key: str = "sure-key-synthetic"):
        self.key = key
        # Every request as (path, query params).
        self.calls: list[tuple[str, dict]] = []
        self.accounts: list[dict] = []
        self.categories: list[dict] = []
        # The key's scopes as Sure stores them: ["read"] or ["read_write"].
        self.scopes: list[str] = ["read_write"]
        # The first N list calls answer HTTP 500.
        self.fail_lists_times = 0
        # When true, list pages answer a malformed item list.
        self.malformed_lists = False
        # When true, list pages leave total_pages out of the pagination.
        self.omit_total_pages = False
        # Seconds every list call sleeps before answering (timeouts).
        self.list_delay = 0.0
        # When set, every call answers this status as Sure's 403 or 401.
        self.refuse_status = None
        # When set, every list call answers 301 to this location.
        self.redirect_to = None
        # Every transaction create body, in order.
        self.posts: list[dict] = []
        # Stored transactions by (account_id, external_id, source).
        self.transactions: dict[tuple, dict] = {}
        # When set, every create answers this HTTP status.
        self.fail_posts_status = None
        # 1-based numbers of the creates (counted in posts) that answer 500.
        self.fail_post_numbers: set[int] = set()
        # Every request to an endpoint the stub does not serve, as (method, path).
        self.unserved: list[tuple[str, str]] = []
        # Extra headers on a scripted create failure (Retry-After on a 429).
        self.fail_posts_headers: dict = {}
        # Seconds every create sleeps before answering (timeouts).
        self.post_delay = 0.0

    def calls_to(self, path: str) -> list[dict]:
        return [params for called, params in self.calls if called == path]


def _per_page(raw) -> int:
    # Sure's safe_per_page_param: 1..100 as given, above 100 clamps, else 25.
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 25
    if 1 <= value <= 100:
        return value
    return 100 if value > 100 else 25


def _page(raw) -> int:
    # Sure's safe_page_param: a positive page number, else 1.
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 1
    return value if value > 0 else 1


def make_sure_app(state: SureStubState) -> FastAPI:
    app = FastAPI()

    def refused(request: Request):
        # A scripted refusal: 403 is Sure's insufficient_scope answer.
        if state.refuse_status == 403:
            return JSONResponse(
                {"error": "insufficient_scope", "message": "This action requires the 'read' scope"},
                status_code=403,
            )
        # A missing or wrong key answers 401, as Sure's authenticate_request!.
        if request.headers.get("x-api-key") != state.key or state.refuse_status == 401:
            return JSONResponse(
                {"error": "unauthorized", "message": "Access token or API key is invalid, expired, or missing"},
                status_code=401,
            )
        return None

    async def paginated(request: Request, key: str, items: list[dict]):
        # Record the call, then answer one page in Sure's envelope.
        params = dict(request.query_params)
        state.calls.append((request.url.path, params))
        if state.list_delay:
            await asyncio.sleep(state.list_delay)
        if state.redirect_to:
            return RedirectResponse(state.redirect_to, status_code=301)
        if (denied := refused(request)) is not None:
            return denied
        if state.fail_lists_times > 0:
            state.fail_lists_times -= 1
            return JSONResponse({"error": "internal_server_error"}, status_code=500)
        if state.malformed_lists:
            return {key: [{"id": None}], "pagination": {"page": 1, "per_page": 25, "total_count": 1, "total_pages": 1}}

        per_page, page = _per_page(params.get("per_page")), _page(params.get("page"))
        total_pages = max(1, -(-len(items) // per_page))
        start = (page - 1) * per_page
        pagination = {
            "page": page,
            "per_page": per_page,
            "total_count": len(items),
            "total_pages": total_pages,
        }
        if state.omit_total_pages:
            del pagination["total_pages"]
        return {key: items[start : start + per_page], "pagination": pagination}

    @app.get("/api/v1/accounts")
    async def accounts(request: Request):
        return await paginated(request, "accounts", state.accounts)

    @app.get("/api/v1/categories")
    async def categories(request: Request):
        return await paginated(request, "categories", state.categories)

    @app.post("/api/v1/transactions")
    async def create_transaction(request: Request):
        # Record the body, then answer like Sure's create: a write needs a
        # read_write key, a repeat of (account, external_id, source) answers
        # the stored copy with 200, and the amount's sign follows nature.
        body = await request.json()
        state.posts.append(body)
        if state.post_delay:
            await asyncio.sleep(state.post_delay)
        if (denied := refused(request)) is not None:
            return denied
        if "read_write" not in state.scopes:
            return JSONResponse(
                {"error": "insufficient_scope", "message": "This action requires the 'write' scope"},
                status_code=403,
            )
        if state.fail_posts_status:
            return JSONResponse(
                {"error": "scripted"},
                status_code=state.fail_posts_status,
                headers=state.fail_posts_headers,
            )
        if len(state.posts) in state.fail_post_numbers:
            return JSONResponse({"error": "internal_server_error"}, status_code=500)

        fields = body.get("transaction") or {}
        if not fields.get("account_id"):
            return JSONResponse({"error": "validation_failed"}, status_code=422)
        if fields.get("source") and not fields.get("external_id"):
            return JSONResponse({"error": "validation_failed"}, status_code=422)

        # The idempotent repeat: the stored copy, unchanged, with 200.
        source = fields.get("source") or "api"
        key = (fields["account_id"], fields.get("external_id"), source)
        if fields.get("external_id") and key in state.transactions:
            return JSONResponse(state.transactions[key], status_code=200)

        # Sure's calculate_signed_amount: nature decides, else the sign given.
        amount = float(fields.get("amount"))
        nature = str(fields.get("nature") or "").lower()
        if nature in ("income", "inflow"):
            amount = -abs(amount)
        elif nature in ("expense", "outflow"):
            amount = abs(amount)
        stored = {
            "id": f"20000000-0000-4000-8000-{len(state.transactions) + 1:012d}",
            "amount": amount,
            "name": fields.get("name"),
            "category_id": fields.get("category_id"),
            "account_id": fields["account_id"],
            "external_id": fields.get("external_id"),
        }
        state.transactions[key if fields.get("external_id") else (stored["id"],)] = stored
        return JSONResponse(stored, status_code=201)

    @app.get("/api/v1/usage")
    async def usage(request: Request):
        # Any scope may read usage; the body names the key's own scopes.
        state.calls.append((request.url.path, dict(request.query_params)))
        if (denied := refused(request)) is not None:
            return denied
        return {
            "api_key": {"name": "Synthetic key", "scopes": state.scopes},
            "rate_limit": {"tier": "noop", "limit": None},
        }

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def unserved(request: Request, path: str):
        # Any other endpoint (e.g. a transfer link call) is recorded and
        # answers 404, so a test can prove the app never called it.
        state.unserved.append((request.method, request.url.path))
        return JSONResponse({"error": "not_found"}, status_code=404)

    return app
