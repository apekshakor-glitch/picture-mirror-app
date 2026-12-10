#!/bin/sh
set -e

echo "=== DaRI AI Picture Mirror & Arcade Backend Starting ==="

# Dedicated one-time migration mode (e.g. pre-deploy ECS RunTask: `RUN_MIGRATIONS_ONLY=true`)
if [ "$RUN_MIGRATIONS_ONLY" = "true" ]; then
    echo "Running one-time Alembic database migrations..."
    alembic upgrade head
    echo "Database migrations complete."
    exit 0
fi

# Run Alembic migrations automatically unless explicitly skipped (recommended: SKIP_DB_MIGRATIONS=true on multi-task web service)
if [ "$SKIP_DB_MIGRATIONS" != "true" ] && { [ -n "$DB_HOST" ] || [ -n "$DATABASE_URL" ]; }; then
    echo "Running database migrations..."
    alembic upgrade head
fi

# Allow passing custom command (e.g. `alembic upgrade head`), otherwise launch Uvicorn behind ALB
if [ "$#" -gt 0 ]; then
    exec "$@"
fi

echo "Starting Uvicorn HTTP server on 0.0.0.0:8000..."
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips="*"

