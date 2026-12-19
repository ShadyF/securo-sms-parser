"""Ingest API contract: token gate, 202 accepted, same-text Duplicate by body hash."""

import os

import pytest
import redis
from fastapi.testclient import TestClient
from rq import Queue

from app.config import queue_name
from app.main import app

TOKEN = "synthetic-test-token"


@pytest.fixture
def client(monkeypatch, db_session):
    # The token comes from config at request time; tests own the env.
    monkeypatch.setenv("INGEST_API_TOKEN", TOKEN)
    return TestClient(app)


@pytest.fixture
def queue(redis_url, monkeypatch):
    # Jobs land in the per-run test queue; the test owns the Redis env too.
    monkeypatch.setenv("REDIS_URL", redis_url)
    q = Queue(queue_name(), connection=redis.Redis.from_url(redis_url))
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


def test_duplicate_forward_is_stored_and_never_reprocessed(client, db_session, queue):
    # The first forward is accepted and enqueued.
    first = post_sms(client)
    assert first.json()["status"] == "accepted"

    # The same SMS text again is stored as a Duplicate.
    second = post_sms(client)
    assert second.status_code == 202
    assert second.json()["status"] == "duplicate"

    from app.models import Message

    stored = db_session.query(Message).order_by(Message.id).all()
    assert [message.status for message in stored] == ["accepted", "duplicate"]

    # No second job: the duplicate is never reprocessed.
    assert queue.count == 1


def test_non_ascii_token_is_401(client):
    # compare_digest must not crash on non-ASCII input; it is a wrong token.
    response = post_sms(client, api_key="synthetic-tōken-✓")

    assert response.status_code == 401


def test_enqueue_failure_keeps_the_row_and_a_resend_reprocesses(
    client, db_session, queue, monkeypatch
):
    # Redis down at enqueue time: the row must stay, unmarked, so a resend
    # reprocesses it instead of hitting the duplicate window.
    def boom(message_id):
        raise ConnectionError("redis down")

    monkeypatch.setattr("app.pipeline.ingest.enqueue_parse", boom)

    # The failure surfaces as a server error to the sender.
    with pytest.raises(ConnectionError):
        post_sms(client)

    from app.models import Message

    stored = db_session.query(Message).one()
    assert stored.status == "accepted"
    assert stored.enqueued_at is None

    # A resend is processed as new instead of hitting the duplicate window.
    monkeypatch.setattr("app.pipeline.ingest.enqueue_parse", lambda message_id: None)
    retry = post_sms(client)
    assert retry.json()["status"] == "accepted"


def test_empty_configured_token_fails_closed(client, monkeypatch):
    # An empty configured token must not accept anything, tokenless included.
    monkeypatch.setenv("INGEST_API_TOKEN", "")

    with pytest.raises(KeyError):
        post_sms(client, api_key="")

def test_same_text_from_another_sender_is_a_duplicate(client, db_session, queue):
    # Only the SMS text counts: the sender does not change the hash.
    post_sms(client, sms_sender="ALERTS-BANK")

    second = post_sms(client, sms_sender="OTHER-SENDER")

    assert second.json()["status"] == "duplicate"
    assert queue.count == 1


def test_same_text_days_later_is_still_a_duplicate(client, db_session, queue):
    from datetime import datetime, timedelta, timezone

    from app.models import Message

    # Age the first forward well past any time window.
    first = post_sms(client)
    db_session.query(Message).filter(Message.id == first.json()["message_id"]).update(
        {Message.received_at: datetime.now(timezone.utc) - timedelta(days=30)}
    )
    db_session.commit()

    second = post_sms(client)

    assert second.json()["status"] == "duplicate"


def test_different_text_is_accepted(client, db_session, queue):
    post_sms(client, sms="synthetic alert body")

    second = post_sms(client, sms="synthetic alert body.")

    assert second.json()["status"] == "accepted"
    assert queue.count == 2


def test_stored_hash_is_sha256_of_the_text(client, db_session, queue):
    import hashlib

    from app.models import Message

    response = post_sms(client, sms="synthetic ✓ body")

    stored = db_session.get(Message, response.json()["message_id"])
    assert stored.body_hash == hashlib.sha256("synthetic ✓ body".encode()).hexdigest()
