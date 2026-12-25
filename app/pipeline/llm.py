"""LLM fallback client (#15): one OpenAI-compatible chat call per parse.

The spec (#11) fixes every provider in the chain as an OpenAI-compatible chat
API, so one client serves the whole chain; provider selection lives in
config.llm_providers(). Tests run against stub providers, never the real ones.
"""

import json
from decimal import Decimal, InvalidOperation
from typing import Optional

import httpx

import app.config as config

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
- category: the name from the provided categories that best fits, or null when none fits.
- proposed_category: a name for a new category when category is null, otherwise null.
- account: the name from the provided accounts when one clearly fits, otherwise null.
- proposed_regex: a Python regex matching this message's shape, using the named groups description, amount, currency, day, month, year, payee (a two-digit year YY means 2000+YY), in the same style as the existing rules shown above."""


class LlmError(Exception):
    """The provider call failed or answered unparseable JSON (retryable)."""


def build_messages(
    message,
    rules,
    categories: list,
    accounts: list,
    feedback: Optional[str] = None,
    ledger_label: str = "Securo",
) -> list:
    """The prompt payload: the SMS, the sender's rules, and one ledger's lists.

    The lists are the active ledger's only (spec §7, #29): the LLM picks an
    account from that ledger, and ``ledger_label`` names it in the prompt.
    ``feedback`` tells a repeated ask why the last proposal failed.
    """
    rule_lines = [f"{rule.regex} | {rule.type}" for rule in rules] or ["(none)"]
    category_names = [c.get("name") for c in categories if c.get("name")]
    account_names = [a.get("name") for a in accounts if a.get("name")]
    # One user turn carries the message, its receive date, and the lists the
    # answer must classify against. The receive date is the owner's local
    # calendar day (#6).
    user = (
        f"Receive date: {message.received_at.astimezone(config.local_tz()):%Y-%m-%d}\n"
        f"SMS sender: {message.sender}\n"
        f"SMS body: {message.body}\n"
        f"Existing rules for this sender (regex | type):\n" + "\n".join(rule_lines) + "\n"
        f"{ledger_label} categories: {', '.join(category_names) or '(none)'}\n"
        f"{ledger_label} accounts: {', '.join(account_names) or '(none)'}"
    )
    # A repeated ask carries the failed proposal so the LLM corrects it.
    if feedback:
        user += f"\n{feedback}"
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


# The category step (#21): one SMS that a rule already parsed, one name back.
CATEGORY_PROMPT = """You pick the spending category for one bank transaction for a personal finance app.
Reply with one JSON object and nothing else: {"category": "<name>"} using a name from the provided categories exactly as written, or {"category": null} when none clearly fits."""


def build_category_messages(message, txn, categories: list, ledger_label: str = "Securo") -> list:
    """The category prompt: the SMS, the parsed fields, and the names of
    one ledger's categories (the ledger the write goes to)."""
    names = [c.get("name") for c in categories if c.get("name")]
    user = (
        f"SMS body: {message.body}\n"
        f"Direction: {txn.type}\n"
        f"Amount: {txn.amount} {txn.currency or ''}\n"
        f"Payee: {txn.payee or '(none)'}\n"
        f"Description: {txn.description}\n"
        f"{ledger_label} categories: {', '.join(names) or '(none)'}"
    )
    return [
        {"role": "system", "content": CATEGORY_PROMPT},
        {"role": "user", "content": user},
    ]


def regex_feedback(regex: str, reason: str) -> str:
    """The note a repeated ask carries: the failed regex and why it failed."""
    return (
        f"Your previous proposed_regex was:\n{regex}\n"
        f"It failed: {reason}. Copy the literal text of the SMS exactly, "
        "including repeated spaces, or use \\s+ where spacing may vary, "
        "and propose a corrected regex."
    )


def chat(provider: dict, messages: list) -> str:
    """One chat-completions call; returns the assistant text."""
    # Every provider in the chain serves the OpenAI-compatible route.
    url = provider["base_url"].rstrip("/") + "/chat/completions"
    payload = {"model": provider["model"], "messages": messages}

    # Thinking is per-provider: OpenRouter takes the nested reasoning form,
    # the OpenAI-compatible route takes the flat field. Unset sends nothing.
    thinking = provider.get("thinking")
    if thinking:
        if provider.get("name") == "openrouter":
            payload["reasoning"] = {"effort": thinking}
        else:
            payload["reasoning_effort"] = thinking

    try:
        response = httpx.post(
            url,
            json=payload,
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


# The two transaction verdicts; every other outcome records the LLM output
# but is not a verdict (spec #11 flow step 5).
VERDICTS = ("format_variation", "new")
# The transaction kinds an answer may carry; "declined" is a notice, not a rule.
KINDS = ("outflow", "inflow", "refund", "declined")


def rule_type_for(kind: Optional[str]) -> str:
    """The rule type an answer's kind becomes: a refund is money in (#17)."""
    return "inflow" if kind in ("refund", "inflow") else "outflow"


def normalize_answer(answer: dict, accounts: list, categories: list) -> dict:
    """One answer to suggestion fields: whitelists, refund sign, name mapping.

    Pure: no provider, no database. The kind/verdict whitelists blank what is
    not a known value; a refund amount is flipped so a positive answer cannot
    produce a positive write (#15); account and category names map to the
    live ids of the ledger whose lists were passed (None / "" when the name
    is not in the list).
    """
    kind = answer.get("kind")
    if kind not in KINDS:
        kind = None
    verdict = answer.get("verdict")
    if verdict not in VERDICTS:
        verdict = None

    # Refunds are written as negative amounts: the arithmetic stays Decimal
    # (#10); the flipped value goes back as a plain number. NaN and Infinity
    # compare without raising, so the finiteness check comes first.
    amount = answer.get("amount")
    if kind == "refund":
        try:
            value = Decimal(str(amount))
        except (InvalidOperation, ValueError, TypeError):
            value = None
        if value is not None and value.is_finite() and value > 0:
            amount = float(-value)

    account = answer.get("account")
    category = answer.get("category")
    category_names = {item.get("name") for item in categories}
    return {
        "kind": kind,
        "verdict": verdict,
        "amount": amount,
        "currency": answer.get("currency"),
        "date": answer.get("date"),
        "payee": answer.get("payee"),
        "proposed_regex": str(answer.get("proposed_regex") or ""),
        "account_id": next(
            (a["id"] for a in accounts if a.get("name") == account), None
        ),
        # The category name stays only when it names a live category of the list.
        "category": category if category in category_names else "",
        # One empty value for both ids: None means no id (#11 decision).
        "category_id": next(
            (c["id"] for c in categories if c.get("name") == category), None
        ),
    }
