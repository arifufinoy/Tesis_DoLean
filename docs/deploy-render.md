# Despliegue de DoLean en Render

## Despliegue actual (gratuito, sin tarjeta)
| Componente | Servicio |
|---|---|
| API | Render Web Service `dolean-api` (free), `scripts/start-api.sh` (sin librosa) |
| Worker Celery | Render Web Service `dolean-worker` (free, 512 MB propios), `scripts/start-worker-web.sh`; la API lo despierta vía `WORKER_WAKE_URL` |
| Redis | Render Key Value `dolean-redis` (free, Oregon, red interna) |
| PostgreSQL | Neon, proyecto `dolean` (free, Oregon). Restauración puntual: ventana de 6 h |
| Audios | Neon Object Storage, proyecto `dolean-audio` (free, Ohio), bucket privado `uploads` |

Variables de almacenamiento: `MINIO_ENDPOINT=<branch>.storage.c-9.us-east-2.aws.neon.tech`,
`MINIO_REGION=us-east-2`, `MINIO_BUCKET=uploads`, `MINIO_SECURE=true`, `MINIO_AUTO_CREATE_BUCKET=false`,
`MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` = credencial de Object storage de Neon (Connect > Storage > Reveal credential).

Por qué dos servicios: librosa/numba ocupan ~400 MB en el worker; API y worker juntos superaban los 512 MB.

Limitaciones del plan gratuito: los servicios se duermen tras 15 min sin tráfico (la API despierta al worker),
y Render puede reiniciarlo en cualquier momento.

## Variante de pago (referencia)

Arquitectura de producción (definida en `render.yaml`):

| Componente | Servicio Render | Plan del blueprint |
|---|---|---|
| API FastAPI (Docker) | Web Service `dolean-api` | starter |
| Worker Celery (análisis y corrección) | Background Worker `dolean-worker` | starter |
| PostgreSQL | Render Postgres `dolean-db` (con backups / PITR) | basic-256mb |
| Redis (broker Celery) | Key Value `dolean-redis`, solo red interna | free |
| Audios | Bucket S3 compatible externo (Cloudflare R2 recomendado) | — |

- **HTTPS**: Render lo emite automáticamente para `*.onrender.com` y dominios propios.
- **Migraciones**: `scripts/start-web.sh` ejecuta `alembic upgrade head` antes de arrancar uvicorn en cada despliegue.
- **Health check**: `/health` (liveness). `/ready` comprueba PostgreSQL, Redis y el bucket.
- **Logs**: stdout de la API y del worker, visibles en la pestaña *Logs* de cada servicio.
- **Secrets**: `JWT_SECRET_KEY` lo genera Render; las claves del bucket y SMTP se cargan a mano (`sync: false`). Nunca en el repositorio.
- Con `ENVIRONMENT=production` la API se niega a arrancar si detecta secretos por defecto o hosts locales.

## Bucket de audio (Cloudflare R2)
1. Crear bucket privado (p. ej. `dolean-audio`).
2. Crear un API token R2 con permiso *Object Read & Write* sobre ese bucket.
3. Valores para Render:
   - `MINIO_ENDPOINT=<ACCOUNT_ID>.r2.cloudflarestorage.com`
   - `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` = credenciales del token
   - `MINIO_BUCKET=dolean-audio`
   - `MINIO_REGION=auto`

## Variables manuales del servicio `dolean-api`
`MINIO_*` (arriba), `CORS_ORIGINS` (URL del frontend web, separadas por coma),
`SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_STARTTLS`, `SMTP_FROM_EMAIL`,
`PASSWORD_RESET_URL`. Si no hay SMTP, dejar `SMTP_HOST` vacío: la recuperación de contraseña responde 202 pero no envía correo.

## App móvil
`EXPO_PUBLIC_API_URL=https://<servicio>.onrender.com/api/v1` en el `.env` de la app (o en EAS).

## Algoritmo de análisis (DSP_ALGORITHM)
- `yin` (por defecto): YIN vectorizado con numpy/scipy (`app/dsp/yin.py`), ejecutado en la propia API
  tras responder (BackgroundTasks). Detecta a 11 025 Hz y refina la frecuencia de cada nota a 44,1 kHz:
  error ≤ 2 cents de C2 a C7. ~0,25 s de CPU por 3 min de audio en un núcleo; en el plan gratuito, segundos.
  Además, al terminar una carga la API analiza el audio en segundo plano (`app/services/analysis_precompute.py`)
  y «Analizar audio» reutiliza ese resultado (o espera al cálculo en curso), así que la respuesta no depende
  de la CPU del plan gratuito. El resultado vive en memoria: tras un reinicio se recalcula normalmente.
- `pyin`: pYIN de librosa en el worker Celery (algoritmo original, ~8 s por segundo de audio en el plan gratuito).
La corrección de afinación sigue ejecutándose en el worker (`dolean-worker`).
