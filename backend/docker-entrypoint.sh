#!/bin/sh
set -e

# The host's disk is ephemeral, so the schema is brought up to date on every
# start. alembic upgrade head is a no-op when the database is already current.
echo "Applying database migrations..."
alembic upgrade head

echo "Starting API on port ${PORT:-7860}..."
# One worker only: the scheduler / push loops run in-process in the app
# lifespan, so more than one worker would duplicate them.
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-7860}"
