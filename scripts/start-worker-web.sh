#!/bin/sh
# Worker de Celery como servicio web gratuito de Render (512 MB propios).
# Un servidor HTTP mínimo responde en $PORT para el health check y para que la API
# pueda despertar el servicio (WORKER_WAKE_URL) cuando encola análisis o correcciones.
set -e
export MALLOC_ARENA_MAX=2
python scripts/worker_health.py &
exec celery -A app.tasks.celery_app.celery_app worker --loglevel=INFO --pool=solo
