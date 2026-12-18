"""Web process: FastAPI app. Later tickets add the ingest API and frontend."""

from fastapi import FastAPI

app = FastAPI(title="securo-sms-parser")


@app.get("/health")
def health() -> dict:
    # Green health: the process is up. Deeper dependency checks come with later tickets.
    return {"status": "ok"}
