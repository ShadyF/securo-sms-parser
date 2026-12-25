"""Notifications (#19, #40): the events fire through apprise to APPRISE_URLS
(the ntfy topic). Payload rules per the approved design: sender, event, short
reason, deep link — never SMS bodies, amounts, payees, or account names. The
short reason is a fixed class (reason_class), never the raw provider error:
a provider error can echo the prompt, and the prompt holds the SMS body."""

from urllib.parse import quote

from apprise import Apprise

from app import config
from app.web.inbox import keys

# ntfy priority names accepted by the apprise ntfy plugin: high is 4, the
# design's "high"; max (5) is reserved for paging-level alerts nobody set.
HIGH = "high"
NORMAL = "default"


# The failure class (#7) and its one fixed notification reason. The kinds
# come from the actual raise sites in app/jobs.py and app/llm.py.
REASONS_BY_KIND = {
    "auth": "MCP 401",
    "timeout": "timed out",
    "no_provider": "not configured",
    "no_transaction": "no transaction",
    "rejected": "rejected",
    "no_account": "no account",
    "other": "other error",
}

# Sure's auth refusals (#39), matched on the words app.sure.client writes:
# each names the fix the owner needs, where Securo's 401 is always the token.
SURE_AUTH_REASONS = (
    ("Sure refused the API key (401)", "401 key refused"),
    ("Sure API key is read-only (403)", "403 read-only key"),
    # The words of rows stored before #39 on the integration branch.
    ("Sure refused the key (401)", "401 key refused"),
    ("Sure refused the key (403)", "403 read-only key"),
)


def reason_class(error, kind: str | None = None) -> str:
    """The fixed reason class of a stored failure: the only error text a
    notification may carry. The error_kind column answers first; "other"
    never masks a more specific text class, and the text scan is the
    fallback for rows stored before #7."""
    # An auth failure is Securo's 401 unless the text is one of Sure's.
    if kind == "auth" and error:
        for text, reason in SURE_AUTH_REASONS:
            if text in error:
                return reason
    if kind and kind != "other" and kind in REASONS_BY_KIND:
        return REASONS_BY_KIND[kind]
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
    if "HTTP 429" in error:
        return "HTTP 429"
    return "other error"


def _add_targets(ap, urls: list, priority: str, click) -> None:
    # The ntfy URL sets priority and click per URL, so each target is added
    # with the event's parameters.
    for url in urls:
        target = f"{url}{'&' if '?' in url else '?'}priority={priority}"
        if click:
            target += f"&click={quote(click, safe='')}"
        ap.add(target)


def push(title: str, body: str, priority: str, click) -> None:
    """One apprise send to every APPRISE_URLS target at one priority.

    No targets configured: nothing is sent.
    """
    urls = config.apprise_targets()
    if not urls:
        return
    ap = Apprise()
    _add_targets(ap, urls, priority, click)
    ap.notify(body=body, title=title, timeout=5)


# The settings test notification (#20): normal priority, a 10 s timeout, and
# a fixed payload that never carries SMS content (owner decision).
TEST_TIMEOUT = 10.0
TEST_TITLE = "Test from Securo SMS"
TEST_BODY = "Settings test from the Securo SMS parser."


def _failure_reasons(services: list, result) -> list:
    """One short reason per failed service: the service name plus the first
    explanation apprise captured. ntfy logs HTTP send failures at WARNING and
    dispatch at ERROR, so both levels count, ERROR first. Falls back to the
    failed service list when no log line explains the failure."""
    failed = [s for s in services if not s]
    if not failed:
        return []
    errors = [e.message for e in result.logs() if getattr(e, "level", "") == "ERROR"]
    warnings = [e.message for e in result.logs() if getattr(e, "level", "") == "WARNING"]
    messages = (errors + warnings)[:1]
    if len(failed) == 1 and messages:
        return [f"{failed[0].name}: {messages[0]}"[:200]]
    return [f"failed: {', '.join(s.name for s in failed)}"]


def send_test() -> dict:
    """The settings test notification: one send to every target at normal
    priority with the 10 s timeout. Returns {"targets", "sent", "ok",
    "errors"}; errors carries the reason text the failed block shows. Never
    contacts anything when no target is configured."""
    urls = config.apprise_targets()
    if not urls:
        return {"targets": 0, "sent": 0, "ok": False, "errors": []}
    base = config.public_base_url()
    click = f"{base}/settings" if base else None
    ap = Apprise()
    _add_targets(ap, urls, NORMAL, click)
    result = ap.notify(body=TEST_BODY, title=TEST_TITLE, timeout=TEST_TIMEOUT)
    services = list(result.results)
    sent = sum(1 for s in services if s)
    return {
        "targets": len(urls),
        "sent": sent,
        "ok": sent == len(urls),
        "errors": _failure_reasons(services, result),
    }


def _send(title: str, body: str, priority: str, click) -> None:
    # A failed notification never breaks the pipeline: the item still waits
    # in the Inbox queue.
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
        _link(keys.suggestion_key(suggestion_id)),
    )


def event_format_variation(sender: str, suggestion_id: int) -> None:
    """A known format with new wording (design: normal priority)."""
    _send(
        f"Format variation · {sender}",
        "Known format, new wording. Review the proposed rule.",
        NORMAL,
        _link(keys.suggestion_key(suggestion_id)),
    )


def event_unparsed(sender: str, message_id: int) -> None:
    """The LLM could not parse the message (design: normal priority)."""
    _send(
        f"Unparsed SMS · {sender}",
        "No rule matched and the LLM could not parse it.",
        NORMAL,
        _link(keys.unparsed_key(message_id)),
    )


def event_dead_letter(
    sender: str,
    item_key: str,
    kind: str,
    reason: str,
    exhausted: bool,
    stopped: bool = False,
    note: str = "",
) -> None:
    """A job is dead-lettered (design: high priority). kind names the job
    and its ledger, e.g. "Sure write" or "LLM parse"; reason is a fixed
    class. exhausted=False is the terminal case that never retried: with
    stopped=True the ledger refused the call (a rejected write), otherwise
    the job did not run (no provider configured). ``note`` is a fixed extra
    sentence, e.g. that a transfer leg may already exist; it never carries
    SMS text, amounts, payees or account names."""
    # The body names what failed and how; the fixed note follows it.
    if exhausted:
        body = f"{kind} failed {config.MAX_ATTEMPTS} of {config.MAX_ATTEMPTS} times: {reason}."
    elif stopped:
        body = f"{kind} stopped at once: {reason}."
    else:
        body = f"{kind} did not run: {reason}."
    if note:
        body = f"{body} {note}"
    _send(f"Dead letter · {sender}", body, HIGH, _link(item_key))


def event_no_account(sender: str, rule_id: int, label: str, item_key: str) -> None:
    """A rule has no account for a ledger, so its SMS wait (design: normal
    priority). One per refusal row: the caller fires it only for the SMS
    that opens the row. The text names the rule number, the sender and the
    ledger, never an SMS, an amount, a payee or an account name."""
    _send(
        f"No {label} account · {sender}",
        f"Rule #{rule_id} has no {label} account. Its SMS wait in the Inbox "
        "until you add one and write them.",
        NORMAL,
        _link(item_key),
    )


# Sure's auth episode text per refused status (#39): what Sure said, and
# what the owner must fix. A status Sure did not send reads as a refusal.
SURE_AUTH_EVENTS = {
    401: ("Sure key refused", "Sure refused the API key. Sure writes stop until you replace it."),
    403: (
        "Sure key is read-only",
        "The Sure API key is read-only. Sure writes stop until you set a read_write key.",
    ),
}


def event_auth_episode(ledger_name: str, status) -> None:
    """A Sure auth episode started (design: high priority). One per
    episode: the caller fires it only when the episode starts. The text
    names the ledger and the refusal, never an SMS or a transaction."""
    title, body = SURE_AUTH_EVENTS.get(status, SURE_AUTH_EVENTS[401])
    _send(title, body, HIGH, _link(keys.auth_key(ledger_name)))


def event_token_expired() -> None:
    """Securo refused the MCP token (design: high priority). One per
    episode: the caller fires it only when the episode starts."""
    _send(
        "Securo token expired",
        "Securo refused the MCP token. Writes stop until you rotate it.",
        HIGH,
        _link("token"),
    )