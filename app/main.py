"""Web process: FastAPI app — health endpoint and the ingest API."""

from fastapi import FastAPI

from app.ingest import router as ingest_router

app = FastAPI(title="securo-sms-parser")
app.include_router(ingest_router)


@app.get("/health")
def health() -> dict:
    # Green health: the process is up. Deeper dependency checks come with later tickets.
    return {"status": "ok"}