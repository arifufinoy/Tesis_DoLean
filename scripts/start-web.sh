#!/bin/sh
# Arranque de la API en producción: aplica migraciones y levanta uvicorn en el puerto que asigne la plataforma.
set -e
alembic upgrade head
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips="*"
