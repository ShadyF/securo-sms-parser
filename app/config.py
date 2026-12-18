"""Config: environment variables only, per the spec's Configuration table.

Read at call time so tests can set the env per test; secrets arrive via env in
deployment (homelab SOPS), never from files in this repo.
"""

import os
from typing import Optional


def database_url() -> str:
    return os.environ["DATABASE_URL"]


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


def securo_mcp_url() -> str:
    return os.environ["SECURO_MCP_URL"]


def securo_mcp_token() -> str:
    return os.environ["SECURO_MCP_TOKEN"]


# OpenRouter serves an OpenAI-compatible API at a fixed base URL; the spec's
# Configuration table (#11) names only its key and model.
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def _configured(name: str) -> Optional[str]:
    # Empty counts as unconfigured: a blank env var must not select a provider.
    value = os.environ.get(name, "")
    return value if value else None


def llm_providers() -> list[dict]:
    """Configured LLM providers in spec order (#11 chain); first wins."""
    providers = []

    # OpenRouter: key and model only; its base URL is fixed.
    key = _configured("LLM_OPENROUTER_API_KEY")
    model = _configured("LLM_OPENROUTER_MODEL")
    if key and model:
        providers.append(
            {
                "name": "openrouter",
                "base_url": OPENROUTER_BASE_URL,
                "api_key": key,
                "model": model,
            }
        )

    # OpenAI-compatible: base URL, key, and model all required.
    base = _configured("LLM_OPENAI_BASE_URL")
    key = _configured("LLM_OPENAI_API_KEY")
    model = _configured("LLM_OPENAI_MODEL")
    if base and key and model:
        providers.append(
            {"name": "openai", "base_url": base, "api_key": key, "model": model}
        )

    # Securo's own LLM endpoint: base URL, key, and model all required.
    base = _configured("LLM_SECURO_BASE_URL")
    key = _configured("LLM_SECURO_API_KEY")
    model = _configured("LLM_SECURO_MODEL")
    if base and key and model:
        providers.append(
            {"name": "securo", "base_url": base, "api_key": key, "model": model}
        )

    return providers

# Job retry budget (spec #11): one attempt plus three retries with backoff.
# One shared constant so the queue labels and the notification body quote
# the same real numbers.
RETRY_COUNT = 3
MAX_ATTEMPTS = RETRY_COUNT + 1
