"""Config: environment variables only, per the spec's Configuration table.

Read at call time so tests can set the env per test; secrets arrive via env in
deployment (homelab SOPS), never from files in this repo.
"""

import os


def database_url() -> str:
    return os.environ["DATABASE_URL"]


def redis_url() -> str:
    return os.environ.get("REDIS_URL", "redis://localhost:6379/0")


def queue_name() -> str:
    return os.environ.get("QUEUE", "default")


def ingest_token() -> str:
    # Fail closed when unset: an unconfigured token must not accept anything.
    return os.environ["INGEST_API_TOKEN"]


def securo_mcp_url() -> str:
    return os.environ["SECURO_MCP_URL"]


def securo_mcp_token() -> str:
    return os.environ["SECURO_MCP_TOKEN"]