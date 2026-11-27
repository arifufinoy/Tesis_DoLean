#!/bin/sh
# Arranque para el plan gratuito de Render: un solo servicio web ejecuta migraciones,
# el worker de Celery (en segundo plano, pool solo para ahorrar memoria) y la API.
set -e
alembic upgrade head
celery -A app.tasks.celery_app.celery_app worker --loglevel=INFO --pool=solo &
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips="*"
