"""Web process: FastAPI app — health endpoint, the ingest API, and the frontend."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.browser import router as browser_router
from app.ingest import router as ingest_router
from app.playground import router as playground_router
from app.rules_ui import router as rules_ui_router
from app.settings_ui import router as settings_router
from app.suggestions_ui import router as suggestions_router

app = FastAPI(title="securo-sms-parser")
app.include_router(ingest_router)
app.include_router(browser_router)
app.include_router(rules_ui_router)
app.include_router(suggestions_router)
app.include_router(playground_router)
app.include_router(settings_router)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")


@app.get("/health")
def health() -> dict:
    # Green health: the process is up. Deeper dependency checks come with later tickets.
    return {"status": "ok"}