"""Securo MCP client: JSON-RPC tools/call over HTTP with a bearer token.

The tool contract (names, argument and result shapes) is verified against a
stub server in tests that mirrors Securo's real MCP tools; the real Securo
endpoint is never contacted from this repo.
"""

import json
from typing import Optional

import httpx

from app.pipeline import token_episode

# Short enough that a hung MCP call fails the attempt instead of stalling the
# worker; tests lower it further.
MCP_TIMEOUT = 10.0


class McpError(Exception):
    """The MCP server answered with an error (retryable)."""

    def __init__(self, message: str, payload: Optional[dict] = None):
        super().__init__(message)
        # Tool results can carry their own error detail (e.g.
        # duplicate_payee_name); callers that need it read .payload.
        self.payload = payload or {}


class McpAuthError(McpError):
    """HTTP 401: the bearer JWT is expired. Retries cannot fix it."""

    # True only on the 401 that starts an episode (#19): callers fire the
    # token-expired event on that one, so an episode notifies once.
    episode = False


class McpTimeoutError(McpError):
    """The call timed out: the write outcome is unknown."""


class McpClient:
    def __init__(self, url: str, token: str):
        self._url = url
        self._headers = {"Authorization": f"Bearer {token}"}
        # Read at construction so tests can lower MCP_TIMEOUT per test.
        self._timeout = MCP_TIMEOUT

    def call_tool(self, name: str, arguments: dict) -> dict:
        # JSON-RPC 2.0 envelope; Securo MCP serves tools/call over plain HTTP.
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        try:
            response = httpx.post(
                self._url, json=payload, headers=self._headers, timeout=self._timeout
            )
        except httpx.TimeoutException as exc:
            raise McpTimeoutError(f"{name}: timed out") from exc
        except httpx.HTTPError as exc:
            raise McpError(f"{name}: transport error: {exc}") from exc

        if response.status_code == 401:
            exc = McpAuthError(f"{name}: MCP auth failed (401), token expired")
            exc.episode = token_episode.mark_expired()
            raise exc
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise McpError(f"{name}: HTTP {response.status_code}") from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise McpError(f"{name}: invalid JSON response") from exc
        if "error" in body:
            raise McpError(f"{name}: {body['error']}")

        result = body.get("result") or {}
        # Tool results arrive as a content array; the first text item carries
        # the JSON payload (or plain text for simple results).
        text = ""
        for content in result.get("content") or []:
            if content.get("type") == "text":
                text = content.get("text", "")
                break
        if result.get("isError"):
            raise McpError(f"{name}: tool error: {text}")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            # Plain-text tool result: hand it over as-is. The call succeeded:
            # the token works again, so the episode lifts (#19).
            token_episode.clear()
            return {"text": text}
        # Securo tools answer validation failures as a successful result
        # carrying an "error" key; surface it as a tool error.
        if isinstance(payload, dict) and "error" in payload:
            raise McpError(f"{name}: {payload['error']}", payload=payload)
        # The call succeeded: the token works again, so the episode lifts.
        token_episode.clear()
        return payload