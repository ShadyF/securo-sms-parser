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
    # Web owns migrations; two concurrent `alembic upgrade head` runs can race,
    # so the worker waits for the web to apply them before serving jobs.
    head=$(/app/.venv/bin/alembic heads 2>/dev/null | awk '{print $1}')
    if [ -z "$head" ]; then
      echo "worker: cannot read migration heads" >&2
      exit 1
    fi
    deadline=$(( $(date +%s) + 120 ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
      current=$(/app/.venv/bin/alembic current 2>/dev/null | awk '{print $1}')
      [ "$current" = "$head" ] && break
      sleep 1
    done
    if [ "$current" != "$head" ]; then
      echo "worker: migrations not at head ($current); is the web process up?" >&2
      exit 1
    fi
    # --with-scheduler promotes jobs scheduled for a delayed retry (the
    # Retry backoff in jobs.py). Without it, a failed job is scheduled in
    # Redis and never runs again, so the parse stays at attempt 1 forever.
    exec /app/.venv/bin/rq worker --with-scheduler "${QUEUE:-default}"
    ;;
  *)
    exec "$@"
    ;;
esac
