"""Helpers shared by the pipeline tests: stub-server boot and job cycling."""

import socket
import threading
import time

import redis
import uvicorn
from rq import Queue, Worker

import app.db
from app.config import queue_name


def serve_stub(app):
    """Run a stub app on a free loopback port; return thread, server, port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "stub server did not start"
    return thread, server, port


def run_one_job_cycle(redis_url: str) -> None:
    """One worker burst: processes every job currently queued, retries included."""
    # Fork safety: the RQ worker forks a child per job, and a forked child
    # inherits the parent's pooled connections. Disposing here leaves the
    # children their own connections; two processes sharing one backend make
    # psycopg prepared statements collide.
    app.db.get_engine().dispose()
    connection = redis.Redis.from_url(redis_url)
    Worker([Queue(queue_name(), connection=connection)], connection=connection).work(
        burst=True
    )


def forward_sms(client, token: str, body: str):
    """POST one synthetic SMS through the ingest API."""
    return client.post(
        "/sms-transaction",
        json={"api_key": token, "sms_sender": "ALERTS-BANK", "sms": body},
    )
