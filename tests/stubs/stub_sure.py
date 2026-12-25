"""Stub Sure REST server for tests.

Mirrors the Sure API endpoints the client reads (we-promise/sure,
app/controllers/api/v1): the paginated account and category lists
(``{accounts|categories, pagination}``, per_page clamped to 1..100 with a
default of 25) and the usage endpoint that reports the API key's scopes.
Auth is the X-Api-Key header; a wrong key answers 401 like Sure. Synthetic
data only: the repo is public.
"""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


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
        # A missing or wrong key answers 401, as Sure's authenticate_request!.
        if request.headers.get("x-api-key") != state.key:
            return JSONResponse(
                {"error": "unauthorized", "message": "Access token or API key is invalid, expired, or missing"},
                status_code=401,
            )
        return None

    def paginated(request: Request, key: str, items: list[dict]):
        # Record the call, then answer one page in Sure's envelope.
        params = dict(request.query_params)
        state.calls.append((request.url.path, params))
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
        return {
            key: items[start : start + per_page],
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total_count": len(items),
                "total_pages": total_pages,
            },
        }

    @app.get("/api/v1/accounts")
    async def accounts(request: Request):
        return paginated(request, "accounts", state.accounts)

    @app.get("/api/v1/categories")
    async def categories(request: Request):
        return paginated(request, "categories", state.categories)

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

    return app
