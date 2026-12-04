# DoLean Backend: qué contiene y cómo funciona

DoLean es un backend para cantantes. Analiza la afinación de una grabación de voz y le pone una puntuación. Detecta la tonalidad y corrige la afinación con un sonido natural. También lleva el historial de progreso de cada usuario.

Este documento describe el backend tal como está a finales de noviembre de 2026. Incluye la corrección mejorada y los motores PSOLA (predeterminado), Praat y WORLD.

| | |
|---|---|
| Producción | `https://dolean-api.onrender.com` (API en `/api/v1`, documentación interactiva en `/docs`) |
| Lenguaje y framework | Python 3.11 · FastAPI · SQLAlchemy 2 · Alembic · Pydantic v2 |
| Datos | PostgreSQL (Neon) · almacenamiento S3 compatible (Neon Object Storage / MinIO) · Redis (Render Key Value) |
| Procesamiento de audio | numpy/scipy (YIN, PSOLA) en la API · ffmpeg · Praat (`praat-parselmouth`, opcional) · WORLD (`pyworld`) · librosa/pYIN en el worker Celery |
| Correo | API HTTPS de Brevo (Render bloquea SMTP) · Mailpit en local |
| Despliegue | Render, todo en planes gratuitos (`render.yaml`, Docker) |
| Colección Postman | `postman/Dolean_API_Completa_v3.postman_collection.json` (65 solicitudes, 40 endpoints) |

---

## 1. Arquitectura

```
Cliente (web / móvil / frontend personal)
        │  HTTPS + JWT
        ▼
┌──────────────────────── API FastAPI (Render, 512 MB) ────────────────────────┐
│ endpoints/ → services/ → dsp/  (análisis YIN y corrección PSOLA/Praat/WORLD) │
│        │            │        └ BackgroundTasks: el trabajo corre tras responder│
│        │            └ email (Brevo), auth_codes, scoring, key_suggestions,     │
│        │              storage_usage, maintenance (hilo cada 6 h), audio_cache  │
│        ▼                                                                       │
│  PostgreSQL ◄── SQLAlchemy        Almacenamiento S3 ◄── minio_storage          │
└──────────────────────────────────────────────────────────────────────────────┘
        │ (solo si DSP_ALGORITHM=pyin o CORRECTION_ALGORITHM=librosa)
        ▼
  Redis ──► Worker Celery (servicio aparte; el cliente lo despierta con worker_wake_url)
```

Por defecto, el análisis y la corrección se ejecutan **dentro de la API**: son numpy puro y tardan segundos. El worker Celery solo se usa con los algoritmos antiguos basados en librosa, que necesitan unos 400 MB.

### Estructura de carpetas

| Carpeta | Contenido |
|---|---|
| `app/main.py` | Crea la app, CORS (expone `X-Error-Code` y `Retry-After`), manejadores de error, `/health` y `/ready` raíz, arranque del hilo de mantenimiento |
| `app/api/v1/endpoints/` | `auth`, `users`, `projects`, `audio_files`, `analyses`, `corrections`, `progress`, `admin`, `health` |
| `app/core/` | `config.py` (variables de entorno), `security.py` (JWT, Argon2), `exceptions.py` (formato de error), `logging.py` |
| `app/models/models.py` | Tablas SQLAlchemy |
| `app/schemas/` | Modelos Pydantic de entrada y salida |
| `app/services/` | Lógica de negocio: audio (ffprobe/ffmpeg), correo, códigos, puntuación, tonalidad, cuota, mantenimiento, caché de audio, despertar al worker |
| `app/dsp/` | `yin.py` (altura y segmentación), `pitch.py` (pYIN/librosa y segmentos), `key.py` (tonalidad), `psola.py` (corrección), `engines.py` (motores Praat y WORLD) |
| `app/storage/` | Cliente S3/MinIO |
| `app/tasks/` | Celery y las funciones `run_analysis` / `run_correction` |
| `alembic/versions/` | Migraciones `0001` a `0007` |
| `tests/` | `unit/` (14 archivos) e `integration/` (4, requieren PostgreSQL) |
| `scripts/` | Arranque en Render, evaluación con vocadito, demos, utilidades |
| `artifacts/audio-fixtures/` | Audios de prueba (incluye `melodia_desafinada.wav` para Postman) |

---

## 2. Modelo de datos

| Tabla | Para qué | Campos clave |
|---|---|---|
| `users` | Cuenta | email, password_hash (Argon2), role (`user`/`admin`), is_active, email_verified_at, failed_login_attempts, locked_until |
| `profiles` | Perfil 1:1 | display_name, bio |
| `refresh_sessions` | Sesiones (refresh tokens con rotación) | token_hash, expires_at, revoked_at |
| `auth_codes` | Códigos de verificación y de recuperación | purpose, code_hash, link_token_hash, attempts, expires_at, consumed_at |
| `projects` | Agrupan audios | owner_id, name, description |
| `audio_files` | Audio subido | original_filename, tamaño, duración, frecuencia, canales, storage_key original y normalizado |
| `analyses` | Resultado de un análisis | status, tuning_score, mean_abs_cents, in_tune_ratio, scored_notes, key_tonic, key_mode, key_confidence |
| `note_segments` | Notas detectadas | start_time, end_time, detected_midi (con decimales), note_name, frequency_hz, deviation_cents, confidence |
| `processing_jobs` | Trabajos de análisis o corrección | job_type, status (`pending`/`processing`/`completed`/`failed`), error_message |
| `correction_requests` | Parámetros de una corrección | parameters (JSON: ediciones, modo, escala, motor, intensidad, transición) |
| `processed_versions` | Audio corregido | storage_key, tamaño, correction_request_id |

Borrar un proyecto elimina en cascada sus audios, análisis y versiones. Los archivos que quedan sueltos en el bucket los recoge el mantenimiento.

---

## 3. Endpoints (40)

Todos bajo `/api/v1` salvo los dos de sistema en la raíz. 🔒 = requiere `Authorization: Bearer <access_token>`.

### Sistema
| Método | Ruta | Descripción |
|---|---|---|
| GET | `/health` · `/api/v1/health` | La API responde (`status: ok`, versión) |
| GET | `/ready` · `/api/v1/ready` | PostgreSQL, almacenamiento y Redis disponibles |

### Autenticación
| Método | Ruta | Descripción |
|---|---|---|
| POST | `/auth/register` | Crea la cuenta (`email`, `password`, `display_name?`) y envía un código de 6 dígitos y un enlace. 409 `email_taken` |
| POST | `/auth/verify-email` | `{email, code}` o `{token}` → verifica e inicia sesión. 400 `invalid_code`, 409 `email_already_verified` |
| POST | `/auth/resend-verification` | Reenvía el código (1 por minuto, respuesta genérica) |
| POST | `/auth/login` | Tokens. 401 `invalid_credentials`, 403 `email_not_verified` / `account_disabled`, 429 `account_locked` + `Retry-After` |
| POST | `/auth/refresh` | Rota el refresh token; el anterior queda revocado |
| POST | `/auth/logout` | Revoca un refresh token |
| POST 🔒 | `/auth/logout-all` | Revoca todas las sesiones del usuario |
| POST | `/auth/forgot-password` | Envía un código y un enlace de recuperación (30 min) |
| POST | `/auth/verify-reset-code` | Comprueba el código sin consumirlo |
| POST | `/auth/reset-password` | `{token, new_password}` o `{email, code, new_password}`; cierra todas las sesiones |

### Usuario
| Método | Ruta | Descripción |
|---|---|---|
| GET 🔒 | `/users/me` | Perfil |
| PATCH 🔒 | `/users/me` | `display_name`, `bio` |
| PUT 🔒 | `/users/me/password` | `current_password`, `new_password`; revoca las sesiones y avisa por correo |
| GET 🔒 | `/users/me/storage` | `used_bytes`, `quota_bytes` (300 MB), `available_bytes`, `percent`, `audio_files`, `versions` |
| GET 🔒 | `/users/me/progress` | Historial: `summary` (promedio, mejor, mejora, tendencia), `weekly`, `items`. Filtros `project_id`, `days`, `limit` |

### Proyectos y audios
| Método | Ruta | Descripción |
|---|---|---|
| POST · GET 🔒 | `/projects` | Crear · listar paginado (`limit`, `offset`) |
| GET · PATCH · DELETE 🔒 | `/projects/{id}` | Consultar · editar · eliminar en cascada |
| POST 🔒 | `/projects/{id}/audio-files` | multipart `upload`: WAV/MP3 ≤ 50 MB y ≤ 3 min. Se normaliza a WAV mono 44,1 kHz y **se precalcula el análisis**. 413 `storage_quota_exceeded` |
| GET 🔒 | `/projects/{id}/audio-files` | Listar audios del proyecto |
| GET · DELETE 🔒 | `/audio-files/{id}` | Metadatos · eliminar |
| GET 🔒 | `/audio-files/{id}/download` | Archivo original |

### Análisis y tonalidad
| Método | Ruta | Descripción |
|---|---|---|
| POST 🔒 | `/audio-files/{id}/analyses` | 202 → `analysis_id`, `job_id`. 409 si ya hay uno en curso |
| GET 🔒 | `/jobs/{id}` | Estado del trabajo (análisis o corrección) |
| GET 🔒 | `/analyses/{id}` | Puntuación, etiqueta, desviación media, tonalidad y notas |
| GET 🔒 | `/analyses/{id}/notes` | Notas paginadas |
| GET 🔒 | `/analyses/{id}/key` | Tonalidad detectada, alternativas, histograma de 12 clases y nota objetivo sugerida por nota. `scale=detected` / `chromatic` / `custom` (+`tonic`, `mode`) |

### Corrección
| Método | Ruta | Descripción |
|---|---|---|
| GET 🔒 | `/corrections/engines` | **Nuevo.** Motor predeterminado (`psola`) y motores instalados (`psola`, `praat`, `world`) |
| POST 🔒 | `/audio-files/{id}/corrections` | Ver detalle abajo. 202 → `job_id` |
| GET 🔒 | `/audio-files/{id}/versions` | Versiones corregidas, de la más reciente a la más antigua |
| GET 🔒 | `/versions/{id}` | Metadatos de una versión |
| GET 🔒 | `/versions/{id}/download` | WAV corregido |

Cuerpo de la corrección:

```json
{
  "analysis_id": "…",
  "edits": [{"note_id": "…", "target_midi": 64}],
  "auto": {"scale": "detected", "tonic": null, "mode": null, "min_shift_cents": 10},
  "strength": 1.0,
  "transition_ms": 60,
  "retune_speed_ms": null,
  "humanize": 0.0,
  "engine": "praat",
  "output_format": "wav"
}
```

- Se envía `edits` (manual, hasta 64 notas) **o** `auto` (todas las notas a la escala elegida), pero no ambos.
- `strength` (0–1): parte de la desviación que se corrige.
- `transition_ms` (0–300): suavidad de las transiciones.
- `retune_speed_ms` (0–1000, opcional): velocidad de corrección dentro de cada nota. Vacío = desplazamiento constante, como hasta ahora.
  - 0–30 ms aplana la nota (sonido tipo Auto-Tune).
  - 100–300 ms corrige la deriva lenta (una nota que se va calando) y conserva el vibrato.
- `humanize` (0–1, por defecto 0): corrige menos los desvíos pequeños y del todo los grandes.
- Las notas seguidas con el mismo objetivo se unen siempre y reciben un solo desplazamiento.
- `engine`: `psola` (predeterminado), `praat` o `world`. Si no se envía, se usa `CORRECTION_ALGORITHM`. Si el motor configurado no está instalado se usa `psola`, y si Praat o WORLD fallan con un audio la corrección se repite con `psola`.
- Errores:
  - 422 `nothing_to_correct`: todas las notas ya están afinadas para esa escala.
  - 422 `engine_unavailable`: el motor no está instalado.
  - 422 `validation_error`: datos inválidos.

### Administración
| Método | Ruta | Descripción |
|---|---|---|
| POST 🔒 admin | `/admin/maintenance/cleanup?include_storage=` | Ejecuta la limpieza en el momento (403 para usuarios normales) |

---

## 4. Convenciones de la API

- **Errores**: siempre `{"error": {"code", "message", "details"}}`, con el mismo código en la cabecera `X-Error-Code`. Los códigos propios son:
  - `email_taken`, `email_not_verified`, `email_already_verified`
  - `invalid_credentials`, `invalid_code`, `account_disabled`, `account_locked`
  - `storage_quota_exceeded`, `audio_too_large`, `audio_too_long`, `unsupported_audio_format`
  - `nothing_to_correct`, `engine_unavailable`
  - `validation_error`, `database_unavailable`, `internal_error`

  El resto de los errores HTTP usan `http_<estado>`, por ejemplo `http_404`.
- **Trabajos asíncronos**: el POST responde 202 con `job_id`, y el cliente consulta `GET /jobs/{id}` hasta `completed` o `failed`. `worker_wake_url` solo viene con algoritmos del worker.
- **Paginación**: `limit` y `offset`; la respuesta trae `{items, total, limit, offset}`.
- **Identificadores**: UUID v4. **Fechas**: ISO 8601 en UTC.

---

## 5. Autenticación y seguridad

- **Contraseñas**: Argon2, de 8 a 128 caracteres.
- **JWT**: el access token dura 15 min (HS256). El refresh token dura 30 días y se rota en cada uso; en la base de datos solo se guarda su hash.
- **Verificación de correo** (`EMAIL_VERIFICATION_REQUIRED=true`):
  - código de 6 dígitos y enlace, válidos 30 min;
  - 5 intentos por código;
  - un reenvío por minuto.
- **Bloqueo**: tras 5 inicios de sesión fallidos, la cuenta se bloquea 15 min (429 con `Retry-After`).
- **Recuperación**: por código o por enlace.
  - Al restablecer se cierran todas las sesiones y la cuenta queda verificada y desbloqueada.
  - Cambiar o restablecer la contraseña envía un aviso por correo.
- **Respuestas genéricas** en `resend-verification` y `forgot-password`, para no revelar si un correo existe.
- **Aislamiento**: cada consulta filtra por el dueño del proyecto. Pedir un recurso ajeno devuelve 404.

---

## 6. Procesamiento de audio

### 6.1 Subida y normalización
1. `ffprobe` valida la extensión y el formato (WAV/MP3), el tamaño (≤ 50 MB) y la duración (≤ 180 s).
2. Se comprueba la cuota del usuario: 300 MB, sumando originales, normalizados y versiones.
3. `ffmpeg` normaliza el audio a WAV mono de 44,1 kHz.
4. El original y el normalizado se guardan en el bucket.
5. El análisis se **precalcula** en segundo plano. Así, al pedirlo, la respuesta es casi inmediata.

### 6.2 Análisis de afinación (`app/dsp/yin.py`)
- **YIN** en numpy con remuestreo a 11 025 Hz y saltos de 23 ms. Cubre de C2 a C7.
- **Segmentación robusta al vibrato**:
  - histéresis para no partir una nota por las oscilaciones del vibrato;
  - refinamiento de la altura de cada nota con hasta 16 ventanas;
  - unión de huecos cortos.
- **Puntuación** (`services/scoring.py`):
  - cada nota vale 100 hasta ±10 cents y baja de forma lineal hasta 0 en ±50 cents;
  - el resultado es un promedio ponderado por duración;
  - etiquetas: Excelente (≥ 90), Muy bien (≥ 75), Bien (≥ 60), Regular (≥ 40) y Por mejorar;
  - `in_tune_ratio` es la fracción del tiempo con una desviación de ±20 cents o menos.
- **Tonalidad** (`dsp/key.py`):
  - método Krumhansl–Schmuckler sobre un histograma de clases de altura ponderado por duración;
  - devuelve la confianza, el margen frente a la segunda opción y las alternativas.
- **Sugerencias** (`services/key_suggestions.py`): para cada nota da la nota objetivo más cercana dentro de la escala elegida (detectada, cromática o personalizada) y el desplazamiento en cents.

### 6.3 Corrección de afinación (`app/dsp/psola.py`, `app/dsp/engines.py`)
El proceso es el mismo para los tres motores:

1. **Curva de semitonos** (resolución de 1 ms):
   - las notas seguidas con el mismo objetivo se **unen** (una nota larga partida por el análisis no da saltos);
   - el desplazamiento de cada nota se **recalcula con la misma f0 que usa la síntesis** (objetivo menos la mediana medida en el tramo que se mueve), así el análisis y la corrección no discrepan;
   - por defecto ("natural", `retune_speed_ms=null`) se sigue además la **deriva lenta** de la nota (constante de 300 ms) y se conserva el vibrato;
   - con `retune_speed_ms`, la corrección sigue la altura real con esa constante de tiempo (filtro sin retraso). Ignora glides de más de 0,6 semitonos y vuelve a ser constante en los primeros y últimos 60 ms de la nota;
   - con `humanize`, cada desvío se multiplica por un peso suave: ~0 en desvíos de unos 10 cents con `humanize=1`, ~1 desde 50 cents;
   - se multiplica por `strength` y se suaviza con `transition_ms`;
   - el **ataque** no se toca solo en correcciones pequeñas: termina cuando la altura se estabiliza (máximo 40 ms). En cambios de 1 semitono o más no hay ataque y la rampa de transición cae en la consonante o el silencio previo, para que la vocal empiece ya en la nota nueva (sin "subir" desde la original);
   - en modo automático, las notas de menos de 100 ms se dejan igual.
2. **f0 continua**: YIN cada 5,8 ms, con corrección de saltos de octava. Se rellenan huecos sordos de hasta 30 ms y se descartan las detecciones sonoras de menos de 35 ms.
3. **Síntesis** de la parte sonora con el motor elegido:
   - **praat**: "Manipulation" de Praat (PSOLA con detección de pulsos glotales). Procesa bloques de 10 s. Fue el predeterminado unos días, pero en uso real sonó menos fluido que psola.
   - **psola** (predeterminado):
     - TD-PSOLA propio;
     - las marcas de pitch se anclan en el punto de mayor energía del ciclo y se encadenan por **similitud de forma de onda**, con **precisión fraccional** (interpolación parabólica). Redondear a muestras enteras daba ~8 cents de temblor por ciclo a 440 Hz;
     - los granos se colocan en posiciones fraccionales (interpolación cúbica) y **mezclan los dos ciclos vecinos**: al subir el tono no se repite el mismo ciclo (zumbido metálico) y al bajarlo no hay saltos;
     - la **parte no periódica** (soplo, por encima de 1,5 kHz) se separa con el promedio de los 4 ciclos vecinos y se conserva original; solo se mueven los armónicos. Si no, el aire se vuelve periódico y suena "robótico";
     - normalización exacta del solapamiento con piso (sin modulación de amplitud ni chasquidos).
4. **Verificación**: se vuelve a medir la altura del resultado. Si una nota quedó a más de 2 cents de lo pedido, se re-sintetiza una vez (solo esa zona, desde el original) compensando el resto. El informe queda en `correction_requests.parameters.quality` y la API lo devuelve en `GET /versions/{id}` y `GET /audio-files/{id}/versions` como `quality`: `notes_measured`, `notes_unverified` (el detector no pudo medirlas), `passes`, `mean_abs_error_cents` y `max_abs_error_cents` (lo pedido contra lo obtenido) y `mean_abs_to_target_cents` (distancia a la nota objetivo).
   - **world**: vocoder WORLD (envolvente espectral y aperiodicidad) sobre la f0 limpia de DoLean. Procesa bloques de 8 s para acotar la memoria.
5. **Mezcla**:
   - consonantes, respiraciones y silencios se copian del **original**;
   - la máscara combina YIN con un detector fino de cruces por cero de 4 ms;
   - fundidos de 8 ms con la voz procesada y de 30 ms en los bordes de cada zona;
   - el audio no editado queda idéntico.
6. **Limitador suave** solo en los picos que pasan de 0,95, sin bajar el volumen general.

Coste medido en local con voz real, por cada 3 minutos de audio:

| Motor | Tiempo | Memoria extra |
|---|---|---|
| praat | ~7 s | ~130 MB (80 MB son la librería de Praat, que se carga en la primera corrección) |
| psola | ~6–9 s (antes ~2 s; la separación del soplo y la verificación cuestan) | ~120 MB |
| world | ~22 s | parecida a PSOLA, por procesar en bloques |

Corrección musical medida con vocadito (motor PSOLA, notas de 250 ms o más):

| Ajuste | Error final | Tiempo dentro de ±20 c | Vibrato conservado |
|---|---|---|---|
| Constante (por defecto) | 3,6 c | 59 % | 100 % |
| `retune_speed_ms=200` | 3,1 c | 62 % | 99 % |
| `retune_speed_ms=80` | 2,9 c | 66 % | 97 % |
| `retune_speed_ms=20` | 2,3 c | 76 % | 84 % |
| `humanize=0.5` | 5,7 c (corrige menos a propósito) | 58 % | 100 % |

Mejoras de diciembre de 2026 (psola, 12 grabaciones de vocadito y voz sintética con soplo):

| Medida | Antes | Ahora |
|---|---|---|
| Error final por nota, corrección al semitono más cercano | 3,4 c | 2,6 c |
| Error final por nota, todas las notas +3 semitonos | 3,3 c | 2,6 c |
| Error de la síntesis (lo pedido contra lo obtenido) | — | 0,7–1,6 c |
| Ruido entre armónicos al bajar 4 semitonos | +12,8 dB | +4,3 dB |
| Soplo al subir 3 semitonos (sin separarlo se pierde) | 0 dB | 0 dB |
| Variación espectral añadida (aspereza), +3 semitonos | +2,5 % | −0,9 % |
| Altura al empezar una nota subida 3 semitonos tras una consonante | se quedaba en la nota original | ya en la nota nueva |

Todo el proceso trabaja en float32 y arma las máscaras trama a trama, para no pasar de los 512 MB del plan gratuito.

Con las 40 grabaciones de vocadito, Praat tuvo la mejor precisión final (3,3 cents, frente a 3,6 en psola y 4,5 en world). Psola mostró menos artefactos medidos (5,4 % de tramas fuera de lo pedido, frente a 7,7 % en praat), aunque esa medida usa el mismo detector que psola. En las comparaciones cortas Praat pareció mejor, pero con grabaciones reales psola sonó más fluido y menos robótico, así que volvió a ser el predeterminado. Detalle en `docs/evaluacion/`.

### 6.4 Algoritmos heredados (worker)
- `DSP_ALGORITHM=pyin`: pYIN de librosa en el worker Celery.
- `CORRECTION_ALGORITHM=librosa`: vocoder de fase de librosa, también en el worker.

Se conservan para comparar, pero no se usan en producción.

---

## 7. Mantenimiento, cuota y caché

- **Hilo de mantenimiento**: corre cada 6 h en producción, o bajo demanda con el endpoint de administración. Un bloqueo de PostgreSQL evita dos ejecuciones a la vez. Limpia:
  - códigos de correo usados o caducados;
  - sesiones vencidas o revocadas hace más de 7 días;
  - cuentas sin verificar con más de 7 días y sin proyectos;
  - trabajos atascados más de 60 min, que pasan a `failed`;
  - archivos huérfanos del bucket con más de 24 h.
- **Cuota**: 300 MB por usuario (`USER_STORAGE_QUOTA_BYTES`).
- **Caché de audio**: guarda en disco local el normalizado, para no descargarlo del bucket en cada corrección.

---

## 8. Configuración (variables de entorno principales)

| Variable | Por defecto | Uso |
|---|---|---|
| `DATABASE_URL`, `REDIS_URL` | — | Conexiones |
| `MINIO_ENDPOINT`, `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`, `MINIO_BUCKET`, `MINIO_SECURE` | — | Almacenamiento S3 |
| `JWT_SECRET_KEY`, `ACCESS_TOKEN_EXPIRE_MINUTES`, `REFRESH_TOKEN_EXPIRE_DAYS` | 15 min, 30 días | Sesiones |
| `CORS_ORIGINS` | localhost:3000, 5173 | Orígenes permitidos |
| `BREVO_API_KEY`, `SMTP_*`, `EMAIL_VERIFICATION_URL`, `PASSWORD_RESET_URL` | — | Correo y enlaces |
| `EMAIL_VERIFICATION_REQUIRED`, `AUTH_CODE_MAX_ATTEMPTS`, `AUTH_CODE_RESEND_COOLDOWN_SECONDS` | true, 5, 60 | Verificación |
| `LOGIN_MAX_FAILED_ATTEMPTS`, `LOGIN_LOCKOUT_MINUTES` | 5, 15 | Bloqueo |
| `USER_STORAGE_QUOTA_BYTES`, `AUDIO_MAX_SIZE_BYTES`, `AUDIO_MAX_DURATION_SECONDS` | 300 MB, 50 MB, 180 s | Límites |
| `DSP_ALGORITHM` | `yin` | `yin` (API) o `pyin` (worker) |
| `CORRECTION_ALGORITHM` | `psola` | `psola`, `praat`, `world` (API) o `librosa` (worker) |
| `MAINTENANCE_ENABLED`, `MAINTENANCE_INTERVAL_HOURS`, `UNVERIFIED_ACCOUNT_DAYS`, `STALE_JOB_MINUTES`, `ORPHAN_OBJECT_GRACE_HOURS` | prod, 6 h, 7, 60, 24 | Mantenimiento |
| `WORKER_WAKE_URL` | — | URL pública del worker para despertarlo |

Los secretos se cargan en el panel de Render; nunca van en el repositorio.

---

## 9. Despliegue

- **Render (gratuito)**, según `render.yaml`:
  - servicio `dolean-api` con Docker, que ejecuta `scripts/start-api.sh` (`alembic upgrade head` y luego uvicorn);
  - worker Celery en un servicio aparte;
  - Render Key Value como Redis;
  - PostgreSQL y almacenamiento en Neon.
- **Docker**: `python:3.11-slim` con ffmpeg.
  - Instala `.[dev,engines]`.
  - gcc y g++ se usan solo durante la construcción, para compilar `pyworld`, y después se eliminan.
- **Local**: `compose.yaml` levanta API, PostgreSQL, Redis, MinIO, Mailpit y el worker.
- **CI**: GitHub Actions ejecuta las pruebas con PostgreSQL (`RUN_DB_TESTS=1`). Para incluir las de Praat y WORLD, instala `.[dev,engines]`.

---

## 10. Pruebas y evaluación

- **Unitarias** (`tests/unit`):
  - YIN, vibrato y segmentación;
  - puntuación y tonalidad;
  - PSOLA (precisión, timbre, consonantes, picos, limpieza de f0) y motores;
  - seguridad, validación de audio, correos y contratos.
- **Integración** (`tests/integration`, con PostgreSQL): flujo de autenticación, endpoint de tonalidad, mantenimiento y progreso.
- **Evaluación con vocadito** (`scripts/evaluate_vocadito.py`, `docs/evaluacion/vocadito.md`):
  - análisis: exactitud global 0,851, error mediano de 5,8 cents;
  - notas: F1 0,59–0,60;
  - puntuación frente a las anotaciones: MAE 3,0, Pearson 0,90;
  - corrección: de 24,5 a 13,9 cents.
- **Postman**: `postman/Dolean_API_Completa_v3.postman_collection.json` y la carpeta `postman/collections/Dolean API - Completa v3/`. Tiene 65 solicitudes con pruebas automáticas que cubren los 40 endpoints y los errores esperados.

---

## 11. Límites conocidos

- Plan gratuito de Render:
  - la API "duerme" y la primera llamada tarda ~1 min;
  - tiene 512 MB: con psola un audio de 3 min suma unos 60 MB sobre la base (Praat ~130 MB), y WORLD es el más lento.
- Solo voz monofónica: una persona y sin acompañamiento fuerte.
- No hay un endpoint que liste los análisis de un audio. Los clientes recuerdan el último o lo toman del historial de progreso.
