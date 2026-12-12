#!/bin/sh
set -eu

cd "$(dirname "$0")"

if [ -f .env ]; then
    set -a
    . ./.env
    set +a
fi

export DEBUG="${DEBUG:-true}"
export SECRET_KEY="${SECRET_KEY:-local-development-only}"
export ALLOWED_HOST="${ALLOWED_HOST:-127.0.0.1}"

if [ "${USE_DATABASE_URL:-false}" != "true" ]; then
    unset DATABASE_URL
fi

exec .venv/bin/python manage.py runserver "${HOST:-127.0.0.1}:${PORT:-8000}"
