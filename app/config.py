"""Config: environment variables only, per the spec's Configuration table.

Read at call time so tests can set the env per test; secrets arrive via env in
deployment (homelab SOPS), never from files in this repo.
"""

import os
from typing import Optional
from zoneinfo import ZoneInfo


def database_url() -> str:
    return os.environ["DATABASE_URL"]


def local_tz() -> ZoneInfo:
    """The app's local timezone; receive dates are read in it (#6)."""
    return ZoneInfo(os.environ.get("LOCAL_TZ", "UTC"))


def redis_url() -> str:
    return os.environ.get("REDIS_URL", "redis://localhost:6379/0")


def queue_name() -> str:
    return os.environ.get("QUEUE", "default")


def ingest_token() -> str:
    # Fail closed when unset or empty: an unconfigured token accepts nothing.
    token = os.environ["INGEST_API_TOKEN"]
    if not token:
        raise KeyError("INGEST_API_TOKEN is empty")
    return token


def public_base_url() -> Optional[str]:
    """The frontend's absolute URL, for notification click links (#19).

    The worker has no request to take a host from, so the deployment sets
    this; unset means notifications carry no click link.
    """
    value = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    return value or None


def apprise_targets() -> list:
    """The configured APPRISE_URLS targets, blanks dropped."""
    return [u.strip() for u in os.environ.get("APPRISE_URLS", "").split(",") if u.strip()]


def securo_mcp_url() -> str:
    return os.environ["SECURO_MCP_URL"]


def securo_mcp_token() -> str:
    return os.environ["SECURO_MCP_TOKEN"]


def securo_configured() -> bool:
    """Securo counts as configured when both MCP variables are set; either
    ledger may be unset, and an unset one is never called."""
    return bool(_configured("SECURO_MCP_URL") and _configured("SECURO_MCP_TOKEN"))


def sure_api_url() -> Optional[str]:
    """Sure's base URL (e.g. https://sure.example), trailing slash dropped;
    None when unset."""
    value = _configured("SURE_API_URL")
    return value.rstrip("/") if value else None


def sure_api_key() -> Optional[str]:
    """Sure's API key, sent as X-Api-Key; None when unset. Writes need a
    read_write key."""
    return _configured("SURE_API_KEY")


def sure_configured() -> bool:
    """Sure counts as configured when both its URL and key are set."""
    return bool(sure_api_url() and sure_api_key())


# OpenRouter serves an OpenAI-compatible API at a fixed base URL; the spec's
# Configuration table (#11) names only its key and model.
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def _configured(name: str) -> Optional[str]:
    # Empty counts as unconfigured: a blank env var must not select a provider.
    value = os.environ.get(name, "")
    return value if value else None


# Thinking levels, in increasing effort. "none" asks the provider for no
# reasoning; unset means the request carries no thinking field at all.
THINKING_LEVELS = ("none", "low", "medium", "high", "xhigh")


def _thinking(name: str) -> Optional[str]:
    # Blank counts as unset; a set value must name a known level, fail fast.
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    value = raw.lower()
    if value not in THINKING_LEVELS:
        raise ValueError(f"{name} must be one of {', '.join(THINKING_LEVELS)}, got {raw!r}")
    return value


# The provider chain in spec order (#11): one entry per provider, the single
# source for llm_providers() and the settings cards. base_url_var names the
# env var carrying the base URL, or None when the base URL is fixed in code
# (OPENROUTER_BASE_URL, read at call time). The key and model always come
# from env vars; the key is a secret, the model is not. thinking_var is
# optional: unset leaves the request unchanged.
LLM_PROVIDERS = [
    {
        "name": "openrouter",
        "label": "OpenRouter",
        "base_url_var": None,
        "key_var": "LLM_OPENROUTER_API_KEY",
        "model_var": "LLM_OPENROUTER_MODEL",
        "thinking_var": "LLM_OPENROUTER_THINKING",
    },
    {
        "name": "openai",
        "label": "OpenAI-compatible",
        "base_url_var": "LLM_OPENAI_BASE_URL",
        "key_var": "LLM_OPENAI_API_KEY",
        "model_var": "LLM_OPENAI_MODEL",
        "thinking_var": "LLM_OPENAI_THINKING",
    },
]


def llm_providers() -> list[dict]:
    """Configured LLM providers in spec order (#11 chain); first wins."""
    providers = []

    # A provider counts as configured when its base URL, key, and model are
    # all set; the fixed base URL is read at call time so tests can redirect.
    for spec in LLM_PROVIDERS:
        base = (
            OPENROUTER_BASE_URL
            if spec["base_url_var"] is None
            else _configured(spec["base_url_var"])
        )
        key = _configured(spec["key_var"])
        model = _configured(spec["model_var"])
        if base and key and model:
            # Thinking is validated only for a configured provider, so a
            # stray value for an unconfigured one cannot break the chain.
            providers.append(
                {
                    "name": spec["name"],
                    "base_url": base,
                    "api_key": key,
                    "model": model,
                    "thinking": _thinking(spec["thinking_var"]),
                }
            )

    return providers

# Job retry budget (spec #11): one attempt plus three retries with backoff.
# One shared constant so the queue labels and the notification body quote
# the same real numbers.
RETRY_COUNT = 3
MAX_ATTEMPTS = RETRY_COUNT + 1
