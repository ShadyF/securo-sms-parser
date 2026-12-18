# One image for both processes; the entrypoint picks web (uvicorn) or worker (rq).
FROM python:3.13-slim

# uv only: the binary is copied from the official uv image, never pip-installed.
# Pinned tag keeps builds reproducible; bump with `uv lock` releases.
COPY --from=ghcr.io/astral-sh/uv:0.12.3 /uv /uvx /usr/local/bin/

ENV UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

COPY pyproject.toml uv.lock ./
# Dependencies install from the lockfile alone, so source edits stay cache-friendly.
RUN uv sync --frozen --no-dev --no-install-project

COPY app ./app
COPY alembic.ini ./
COPY migrations ./migrations
COPY entrypoint.sh /entrypoint.sh

# Second pass installs the project itself; frozen lockfile pins every version.
RUN uv sync --frozen --no-dev && chmod +x /entrypoint.sh

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"]
CMD ["web"]
