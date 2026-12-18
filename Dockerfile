# One image for both processes; the entrypoint picks web (uvicorn) or worker (rq).
FROM python:3.13-slim

# uv only: the binary is copied from the official uv image, never pip-installed.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

ENV UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY app ./app
COPY alembic.ini ./
COPY migrations ./migrations
COPY entrypoint.sh /entrypoint.sh

# Frozen lockfile: the image installs exactly what uv.lock pins.
RUN uv sync --frozen --no-dev && chmod +x /entrypoint.sh

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"]
CMD ["web"]
