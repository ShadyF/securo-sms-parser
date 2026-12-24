"""Web process: FastAPI app — health endpoint, the ingest API, and the frontend."""

from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles

from app.web.sms_browser import router as browser_router
from app.pipeline.ingest import router as ingest_router
from app.web.playground import router as playground_router
from app.web.rules_page import router as rules_page_router
from app.web.settings import router as settings_router
from app.web.inbox.routes import router as suggestions_router

# Methods that change state; only these need the cross-site check.
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

app = FastAPI(title="securo-sms-parser")


def _is_cross_site(request: Request) -> bool:
    # Modern browsers say where a request came from; trust that header first.
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site not in ("same-origin", "none")

    # Older browsers send only Origin: it must name this host (or the host
    # the reverse proxy forwarded). Clients without either header, such as
    # Tasker or tests, are not browsers and cannot carry a victim's cookie.
    origin = request.headers.get("origin")
    if origin is None:
        return False
    # X-Forwarded-Host can list several hosts after chained proxies.
    hosts = {request.headers.get("host")}
    forwarded = request.headers.get("x-forwarded-host") or ""
    hosts.update(h.strip() for h in forwarded.split(",") if h.strip())
    return urlsplit(origin).netloc not in hosts


@app.middleware("http")
async def refuse_cross_site_writes(request: Request, call_next):
    # The frontend relies on the reverse proxy's login session, so another
    # site could make the browser post an approve or a rule edit (CSRF).
    # Refuse state-changing requests that a browser marks as cross-site.
    if request.method in UNSAFE_METHODS and _is_cross_site(request):
        return PlainTextResponse("Cross-site request refused", status_code=403)
    return await call_next(request)


app.include_router(ingest_router)
app.include_router(browser_router)
app.include_router(rules_page_router)
app.include_router(suggestions_router)
app.include_router(playground_router)
app.include_router(settings_router)
# PROTOTYPE (#24): stub active-ledger switch; delete with the branch.
from app.web.ledger_proto import router as ledger_proto_router  # noqa: E402
app.include_router(ledger_proto_router)
class RevalidatedStaticFiles(StaticFiles):
    """Static files the browser must revalidate on every load.

    The asset URLs never change between releases, so without this a browser
    keeps a heuristically cached app.css and renders new templates with old
    styles. The ETag check makes an unchanged file a cheap 304.
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", RevalidatedStaticFiles(directory=str(Path(__file__).parent / "static")), name="static")


@app.get("/health")
def health() -> dict:
    # Green health: the process is up. Deeper dependency checks come with later tickets.
    return {"status": "ok"}