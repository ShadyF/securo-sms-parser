"""Sure REST client: JSON over HTTP with the X-Api-Key header.

The endpoint shapes (paginated lists, the usage endpoint that reports the
key's scopes) are verified against a stub server in tests that mirrors
Sure's API (we-promise/sure, app/controllers/api/v1); the real Sure
instance is never contacted from this repo.
"""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional

import httpx

from app.ledger import SURE, LedgerAuthError, LedgerError, LedgerRejectedError
from app.pipeline import auth_episode

# Short enough that a hung Sure call fails the attempt instead of stalling
# the page or the worker; tests lower it further.
SURE_TIMEOUT = 10.0

# Sure caps per_page at 100; asking for the cap means the fewest calls.
PER_PAGE = 100

# A guard against a server that never reports the last page: 100 pages of
# 100 items is far beyond any real account or category list.
MAX_PAGES = 100

# The scope a key needs for writes; a "read" key gets 403 on every write.
WRITE_SCOPE = "read_write"


class SureError(LedgerError):
    """Sure answered with an error or not at all (retryable)."""

    def __init__(self, message: str, status: Optional[int] = None, payload: Optional[dict] = None):
        super().__init__(message, payload)
        # The HTTP status, when Sure answered; the error class follows it.
        self.status = status


class SureAuthError(SureError, LedgerAuthError):
    """HTTP 401 (key refused) or 403 (key lacks the scope). Retries cannot
    fix it; the refusal joins Sure's auth episode."""


class SureRejectedError(SureError, LedgerRejectedError):
    """HTTP 404 or 422: Sure refused the write as invalid (Rejected write).
    Resending the same data cannot fix it."""


class SureRateLimitError(SureError):
    """HTTP 429: Sure asks the caller to wait ``retry_after`` seconds."""

    def __init__(self, message: str, retry_after: Optional[int], payload: Optional[dict] = None):
        super().__init__(message, status=429, payload=payload)
        # None when Sure sent no usable Retry-After: the normal backoff applies.
        self.retry_after = retry_after


class SureTimeoutError(SureError):
    """The call timed out: the outcome is unknown."""


# The owner-facing text of each auth status; the Inbox and the notification
# reason classes read these words back (notify.reason_class).
AUTH_MESSAGES = {
    401: "Sure refused the API key (401)",
    403: "Sure API key is read-only (403)",
}

# The longest Retry-After the worker honours. A longer ask still waits this
# long, so a broken header never parks a write for days.
MAX_RETRY_AFTER = 3600


def retry_after_seconds(value: Optional[str]) -> Optional[int]:
    """Seconds to wait from a Retry-After header: delta seconds or an HTTP
    date. None when the header is missing or unreadable."""
    if not value:
        return None

    # The usual form: a whole number of seconds.
    text = value.strip()
    if text.isdigit():
        return min(int(text), MAX_RETRY_AFTER)

    # The other form: an HTTP date; a date in the past means "now".
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    seconds = int((when - datetime.now(timezone.utc)).total_seconds())
    return min(max(seconds, 0), MAX_RETRY_AFTER)


class SureClient:
    def __init__(self, url: str, key: str):
        self._url = url.rstrip("/")
        self._headers = {"X-Api-Key": key, "Accept": "application/json"}
        # Read at construction so tests can lower SURE_TIMEOUT per test.
        self._timeout = SURE_TIMEOUT

    def get(self, path: str, params: Optional[dict] = None) -> dict:
        """One GET under the base URL; the JSON object Sure answered."""
        return self._request("GET", path, params=params)

    def post(self, path: str, body: dict) -> dict:
        """One POST of a JSON body under the base URL; the JSON object Sure
        answered. The HTTP status rides on any SureError, so the caller's
        retry policy can tell the error classes apart (#39)."""
        return self._request("POST", path, json=body)

    def _request(self, method: str, path: str, **kwargs) -> dict:
        # Transport failures become SureError, so callers see one error type.
        try:
            response = httpx.request(
                method,
                f"{self._url}{path}",
                headers=self._headers,
                timeout=self._timeout,
                **kwargs,
            )
        except httpx.TimeoutException as exc:
            raise SureTimeoutError(f"{method} {path}: timed out") from exc
        except httpx.HTTPError as exc:
            raise SureError(f"{method} {path}: transport error: {exc}") from exc

        # Sure answers errors as {error, message}; keep it for the caller.
        payload = _json_or_empty(response)
        detail = payload if isinstance(payload, dict) else {}
        status = response.status_code

        # A refused or read-only key joins Sure's auth episode. The stamp
        # tells the caller whether this refusal started it, so only the
        # first one notifies.
        if status in AUTH_MESSAGES:
            exc = SureAuthError(
                f"{method} {path}: {AUTH_MESSAGES[status]}", status=status, payload=detail
            )
            exc.episode = auth_episode.mark(SURE, read_only=status == 403)
            raise exc
        # Redirects are not followed, so the key never goes to another host;
        # the owner points SURE_API_URL at the final URL instead.
        if 300 <= status < 400:
            raise SureError(
                f"{method} {path}: Sure redirected to {response.headers.get('location', '?')};"
                " set SURE_API_URL to the final URL",
                status=status,
            )

        # A missing record or a failed validation is a rejected write: the
        # same data would fail again, so the caller stops at once (#39).
        if status in (404, 422):
            raise SureRejectedError(
                f"{method} {path}: Sure rejected the request (HTTP {status})",
                status=status,
                payload=detail,
            )

        # Rate limited: the caller waits as long as Sure asks, then retries.
        if status == 429:
            raise SureRateLimitError(
                f"{method} {path}: HTTP 429 rate limited",
                retry_after_seconds(response.headers.get("retry-after")),
                payload=detail,
            )

        # Every other error (5xx above all) takes the normal retry path.
        if status >= 400:
            raise SureError(f"{method} {path}: HTTP {status}", status=status, payload=detail)

        # A success must carry a JSON object; anything else is malformed.
        if not isinstance(payload, dict) or not payload:
            raise SureError(f"{method} {path}: invalid JSON response", status=status)

        # Sure answered with the key accepted: its auth episode is over. A
        # read does not end a read-only key's episode (auth_episode.clear).
        auth_episode.clear(SURE, wrote=method != "GET")
        return payload

    def list_all(self, path: str, key: str) -> list[dict]:
        """Every item of a paginated list, all pages read in order.

        Sure answers ``{<key>: [...], pagination: {page, per_page,
        total_count, total_pages}}``. Each item must carry an id and a name
        (the trust boundary: a picker never renders a malformed list).
        """
        items: list[dict] = []
        page = 1
        while True:
            # One page at the per-page cap; the item list must be well formed.
            body = self.get(path, {"page": page, "per_page": PER_PAGE})
            chunk = body.get(key)
            if not isinstance(chunk, list) or not all(
                isinstance(item, dict) and item.get("id") and item.get("name") for item in chunk
            ):
                raise SureError(f"GET {path}: malformed {key} list")
            items.extend(chunk)

            # Stop on the last page the server reports. A server that omits
            # the total is read until an empty page, so no item is dropped.
            pagination = body.get("pagination") if isinstance(body.get("pagination"), dict) else {}
            total_pages = pagination.get("total_pages")
            if not chunk or (isinstance(total_pages, int) and page >= total_pages):
                return items

            # The next page, within the guard against an endless list.
            page += 1
            if page > MAX_PAGES:
                raise SureError(f"GET {path}: more than {MAX_PAGES} pages")

    def accounts(self) -> list[dict]:
        """Every account the key can see."""
        return self.list_all("/api/v1/accounts", "accounts")

    def categories(self) -> list[dict]:
        """Every category of the key's family."""
        return self.list_all("/api/v1/categories", "categories")

    def create_transaction(self, fields: dict) -> dict:
        """POST /api/v1/transactions; the transaction Sure stored.

        Sure answers 201 for a new transaction and 200 with the existing one
        when the account already holds this external_id and source, so a
        repeat never makes a second copy. The answer must carry its id.
        """
        # Sure reads every field from the outer "transaction" object.
        created = self.post("/api/v1/transactions", {"transaction": fields})

        # The id is what the write row stores; an answer without it is malformed.
        if not created.get("id"):
            raise SureError("POST /api/v1/transactions: no transaction id in the answer")
        return created

    def key_scopes(self) -> Optional[list[str]]:
        """The API key's scopes from GET /api/v1/usage, or None when Sure
        does not report them. A read key can call it, so this never writes."""
        # OAuth answers carry no api_key object: the scopes stay unknown.
        api_key = self.get("/api/v1/usage").get("api_key")
        scopes = api_key.get("scopes") if isinstance(api_key, dict) else None
        if not isinstance(scopes, list):
            return None
        return [str(scope) for scope in scopes]


def _json_or_empty(response: httpx.Response):
    # Error bodies are best effort: an HTML error page reads as no payload.
    try:
        return response.json()
    except ValueError:
        return {}
