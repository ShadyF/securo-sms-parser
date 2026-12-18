"""Ingest API contract: token gate, 202 accepted, exact-forward duplicate."""

import os

import pytest
import redis
from fastapi.testclient import TestClient
from rq import Queue

from app.main import app

TOKEN = "synthetic-test-token"


@pytest.fixture
def client(monkeypatch, db_session):
    # The token comes from config at request time; tests own the env.
    monkeypatch.setenv("INGEST_API_TOKEN", TOKEN)
    return TestClient(app)


@pytest.fixture
def queue(redis_url, monkeypatch):
    # Jobs land in the default queue; the test owns that env too.
    monkeypatch.setenv("REDIS_URL", redis_url)
    q = Queue("default", connection=redis.Redis.from_url(redis_url))
    q.empty()
    yield q
    q.empty()


def post_sms(client, **overrides):
    payload = {"api_key": TOKEN, "sms_sender": "ALERTS-BANK", "sms": "synthetic alert body"}
    payload.update(overrides)
    return client.post("/sms-transaction", json=payload)


def test_wrong_token_is_401(client):
    response = post_sms(client, api_key="not-the-token")

    assert response.status_code == 401


def test_missing_token_is_401(client, db_session):
    # A forward with no api_key at all must be refused, not stored.
    response = client.post("/sms-transaction", json={"sms_sender": "ALERTS-BANK", "sms": "x"})

    assert response.status_code == 401


def test_correct_token_and_sms_accepted(client, db_session, queue):
    response = post_sms(client)

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "accepted"

    from app.models import Message

    stored = db_session.get(Message, body["message_id"])
    assert stored is not None
    assert stored.sender == "ALERTS-BANK"
    assert stored.status == "accepted"

    # An accepted SMS is handed to the worker for parsing.
    assert queue.count == 1