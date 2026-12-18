#!/bin/sh
# One image, two processes: the first argument selects the role.
set -e

role="${1:-web}"

case "$role" in
  web)
    # Migrations apply at startup so a fresh database is ready to serve.
    # Web owns migrations; from #13 the worker must wait for this, not run it
    # itself — two concurrent `alembic upgrade head` runs can race.
    /app/.venv/bin/alembic upgrade head
    exec /app/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
    ;;
  worker)
    exec /app/.venv/bin/rq worker "${QUEUE:-default}"
    ;;
  *)
    exec "$@"
    ;;
esac
