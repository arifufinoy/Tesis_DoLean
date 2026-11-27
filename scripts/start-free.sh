#!/bin/sh
# Arranque para el plan gratuito de Render (512 MB): un solo servicio ejecuta migraciones,
# el worker de Celery y la API.
# - MALLOC_ARENA_MAX limita la fragmentación de memoria de glibc.
# - El worker usa un único proceso hijo que se recicla tras cada tarea
#   (--max-tasks-per-child=1), así librosa/numba liberan su memoria al terminar.
set -e
export MALLOC_ARENA_MAX=2
alembic upgrade head
celery -A app.tasks.celery_app.celery_app worker --loglevel=INFO --concurrency=1 --max-tasks-per-child=1 &
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips="*"
