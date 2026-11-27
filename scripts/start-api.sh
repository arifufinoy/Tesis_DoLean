#!/bin/sh
# API sola (sin worker): para el plan gratuito con el worker en un servicio aparte
# (scripts/start-worker-web.sh). librosa no se carga en este proceso.
set -e
export MALLOC_ARENA_MAX=2
alembic upgrade head
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips="*"
