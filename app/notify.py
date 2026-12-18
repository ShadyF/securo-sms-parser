"""Notifications (#19): the five events fire through apprise to APPRISE_URLS
(the ntfy topic). Payload rules per the approved design: sender, event, short
reason, deep link — never SMS bodies, amounts, payees, or account names. The
short reason is a fixed class (reason_class), never the raw provider error:
a provider error can echo the prompt, and the prompt holds the SMS body."""

import os
from urllib.parse import quote

from apprise import Apprise

from app import config

# ntfy priority names accepted by the apprise ntfy plugin: high is 4, the
# design's "high"; max (5) is reserved for paging-level alerts nobody set.
HIGH = "high"
NORMAL = "default"


def reason_class(error) -> str:
    """The fixed reason class of a stored error: the only error text a
    notification may carry."""
    if error is None:
        return "other error"
    if "MCP auth failed (401)" in error:
        return "MCP 401"
    if "timed out" in error:
        return "timed out"
    if "no LLM provider" in error:
        return "not configured"
    if "transport error" in error:
        return "transport error"
    if "HTTP 5" in error:
        return "HTTP 5xx"
    return "other error"


def push(title: str, body: str, priority: str, click) -> None:
    """One apprise send to every APPRISE_URLS target at one priority.

    The ntfy URL sets priority and click per URL, so each target is added
    with the event's parameters. No targets configured: nothing is sent.
    """
    urls = [u.strip() for u in os.environ.get("APPRISE_URLS", "").split(",") if u.strip()]
    if not urls:
        return
    ap = Apprise()
    for url in urls:
        target = f"{url}{'&' if '?' in url else '?'}priority={priority}"
        if click:
            target += f"&click={quote(click, safe='')}"
        ap.add(target)
    ap.notify(body=body, title=title, timeout=5)


def _send(title: str, body: str, priority: str, click) -> None:
    # A failed notification never breaks the pipeline: the item still waits
    # in the Needs-you queue.
    try:
        push(title, body, priority, click)
    except Exception:
        pass


def _link(item_key: str):
    base = config.public_base_url()
    return f"{base}/?item={item_key}" if base else None


def event_suggestion_waiting(sender: str, suggestion_id: int) -> None:
    """A pending suggestion waits for approval (design: high priority)."""
    _send(
        f"Suggestion waiting · {sender}",
        "New SMS format. Review the proposed rule.",
        HIGH,
        _link(f"s{suggestion_id}"),
    )


def event_format_variation(sender: str, suggestion_id: int) -> None:
    """A known format with new wording (design: normal priority)."""
    _send(
        f"Format variation · {sender}",
        "Known format, new wording. Review the proposed rule.",
        NORMAL,
        _link(f"s{suggestion_id}"),
    )


def event_unparsed(sender: str, message_id: int) -> None:
    """The LLM could not parse the message (design: normal priority)."""
    _send(
        f"Unparsed SMS · {sender}",
        "No rule matched and the LLM could not parse it.",
        NORMAL,
        _link(f"u{message_id}"),
    )


def event_dead_letter(sender: str, item_key: str, kind: str, reason: str, exhausted: bool) -> None:
    """A job is dead-lettered (design: high priority). kind is "Securo write"
    or "LLM parse"; reason is a fixed class; exhausted=False is the terminal
    case that never retried (no provider configured)."""
    body = (
        f"{kind} failed {config.MAX_ATTEMPTS} of {config.MAX_ATTEMPTS} times: {reason}."
        if exhausted
        else f"{kind} did not run: {reason}."
    )
    _send(f"Dead letter · {sender}", body, HIGH, _link(item_key))


def event_token_expired() -> None:
    """Securo refused the MCP token (design: high priority). One per
    episode: the caller fires it only when the episode starts."""
    _send(
        "Securo token expired",
        "Securo refused the MCP token. Writes stop until you rotate it.",
        HIGH,
        _link("token"),
    )