"""LLM fallback client (#15): one OpenAI-compatible chat call per parse.

The spec (#11) fixes every provider in the chain as an OpenAI-compatible chat
API, so one client serves the whole chain; provider selection lives in
config.llm_providers(). Tests run against stub providers, never the real ones.
"""

import json

import httpx

# Long enough for a real provider, short enough that a hung call fails the
# attempt instead of stalling the worker; tests lower it further.
LLM_TIMEOUT = 30.0

# The JSON contract the prompt promises and the app parses. The stub provider
# (tests/stub_llm.py) answers with exactly this shape.
SYSTEM_PROMPT = """You parse bank alert SMS into transactions for a personal finance app.
Reply with one JSON object and nothing else. Fields:
- verdict: "format_variation" when an existing rule for the sender covers the same transaction shape with new wording; "new" when no existing rule covers the shape; "unparseable" when you cannot extract a transaction.
- kind: "outflow", "inflow", "refund", or "declined". A declined-transaction notice (a payment that was refused or failed) is "declined".
- amount: the number as shown in the message; negative for kind "refund".
- currency: three-letter code, or null.
- date: "YYYY-MM-DD"; use the receive date when the message carries no date.
- payee: the counterparty name, or null.
- notes: extra detail, or null.
- category: the name from the provided Securo categories that best fits, or null when none fits.
- proposed_category: a name for a new category when category is null, otherwise null.
- account: the name from the provided Securo accounts when one clearly fits, otherwise null.
- proposed_regex: a Python regex matching this message's shape, using the named groups description, amount, currency, day, month, year, payee (a two-digit year YY means 2000+YY), in the same style as the existing rules shown above."""


class LlmError(Exception):
    """The provider call failed or answered unparseable JSON (retryable)."""


def build_messages(message, rules, categories: list, accounts: list) -> list:
    """The prompt payload: the SMS, the sender's rules, and Securo's lists."""
    rule_lines = [f"{rule.regex} | {rule.type}" for rule in rules] or ["(none)"]
    category_names = [c.get("name") for c in categories if c.get("name")]
    account_names = [a.get("name") for a in accounts if a.get("name")]
    # One user turn carries the message, its receive date, and the lists the
    # answer must classify against.
    user = (
        f"Receive date: {message.received_at:%Y-%m-%d}\n"
        f"SMS sender: {message.sender}\n"
        f"SMS body: {message.body}\n"
        f"Existing rules for this sender (regex | type):\n" + "\n".join(rule_lines) + "\n"
        f"Securo categories: {', '.join(category_names) or '(none)'}\n"
        f"Securo accounts: {', '.join(account_names) or '(none)'}"
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def chat(provider: dict, messages: list) -> str:
    """One chat-completions call; returns the assistant text."""
    # Every provider in the chain serves the OpenAI-compatible route.
    url = provider["base_url"].rstrip("/") + "/chat/completions"
    try:
        response = httpx.post(
            url,
            json={"model": provider["model"], "messages": messages},
            headers={"Authorization": f"Bearer {provider['api_key']}"},
            timeout=LLM_TIMEOUT,
        )
    except httpx.TimeoutException as exc:
        raise LlmError("provider call timed out") from exc
    except httpx.HTTPError as exc:
        raise LlmError(f"provider transport error: {exc}") from exc

    # A non-200 answer is a retryable provider error.
    if response.status_code != 200:
        raise LlmError(f"provider HTTP {response.status_code}")
    # Pull the assistant text out of the choices array.
    try:
        content = response.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise LlmError(f"unexpected provider response shape: {exc}") from exc
    return content


def parse_answer(content: str) -> dict:
    """Strict JSON first; fall back to the outermost {...} for prose wrappers."""
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        # Providers sometimes wrap the JSON in prose: take the outermost block.
        start, end = content.find("{"), content.rfind("}")
        if start == -1 or end <= start:
            raise LlmError("answer contains no JSON object")
        try:
            parsed = json.loads(content[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LlmError(f"answer JSON invalid: {exc}") from exc
    # The contract promises one JSON object; anything else fails the attempt.
    if not isinstance(parsed, dict):
        raise LlmError("answer JSON is not an object")
    return parsed
