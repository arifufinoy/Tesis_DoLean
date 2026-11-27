#!/bin/sh
# Arranque para el plan gratuito de Render (512 MB): un solo servicio ejecuta migraciones,
# el worker de Celery y la API.
# - MALLOC_ARENA_MAX limita la fragmentación de memoria de glibc.
# - Worker con pool "solo": un único proceso (sin padre + hijo duplicando memoria).
# - librosa solo se carga en el worker (importación diferida) y pYIN se ejecuta por
#   bloques de 8 s, así la memoria no crece con la duración del audio.
set -e
export MALLOC_ARENA_MAX=2
alembic upgrade head
celery -A app.tasks.celery_app.celery_app worker --loglevel=INFO --pool=solo &
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips="*"
