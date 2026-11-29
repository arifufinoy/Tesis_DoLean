# Corrección natural, puntuación e historial (contrato para web y móvil)

## Corrección natural (PSOLA)

`POST /api/v1/audio-files/{id}/corrections` acepta dos campos nuevos, opcionales:

| Campo | Rango | Por defecto | Efecto |
|---|---|---|---|
| `strength` | 0–1 | `1.0` | Fracción de la desviación que se corrige (0.5 = la mitad, suena más humano). |
| `transition_ms` | 0–300 | `60` | Duración de la transición suave al entrar, salir y entre notas corregidas. |

El algoritmo (`app/dsp/psola.py`) desplaza el tono periodo a periodo: conserva el timbre
(sin voz de "ardilla"), el vibrato y el audio no editado, y evita clics en los bordes. Corre en la
API en segundos, así que `worker_wake_url` llega en `null`. Con `CORRECTION_ALGORITHM=librosa`
se vuelve al método anterior en el worker.

## Puntuación de afinación

`GET /api/v1/analyses/{id}` incluye ahora:

| Campo | Descripción |
|---|---|
| `tuning_score` | 0–100. Cada nota: 100 hasta ±10 cents, baja lineal hasta 0 en ±50 cents; promedio ponderado por duración. |
| `score_label` | `Excelente` (≥90), `Muy bien` (≥75), `Bien` (≥60), `Regular` (≥40), `Por mejorar`. |
| `mean_abs_cents` | Desviación media absoluta (ponderada por duración). |
| `in_tune_ratio` | Fracción del tiempo con \|desviación\| ≤ 20 cents (0–1). |
| `scored_notes` | Notas que entraron en el cálculo. |

Los análisis anteriores se puntuaron con la migración `0006_tuning_score`.

## Historial de progreso

`GET /api/v1/users/me/progress?project_id=&days=&limit=` (Bearer)

```json
{
  "summary": {"recordings": 6, "average_score": 63.0, "best_score": 85.0, "latest_score": 85.0,
              "first_score": 40.0, "improvement": 45.0, "average_mean_abs_cents": 19.0, "trend": "mejorando"},
  "weekly": [{"week_start": "2026-11-23", "recordings": 3, "average_score": 77.7, "best_score": 85.0}],
  "items": [{"analysis_id": "…", "audio_file_id": "…", "audio_filename": "toma-5.wav", "project_id": "…",
             "project_name": "Canto diario", "analyzed_at": "…", "duration_seconds": 12.3, "tuning_score": 85.0,
             "score_label": "Muy bien", "mean_abs_cents": 11.7, "in_tune_ratio": 0.85, "scored_notes": 10}]
}
```

* Una entrada por audio (su análisis completado más reciente), en orden cronológico.
* `trend`: promedio de las 3 últimas grabaciones frente a las 3 anteriores; ±3 puntos = `estable`.
  Con menos de 2 grabaciones: `sin_datos`.
* `weekly`: semanas que empiezan en lunes (UTC).

## Tonalidad y corrección a la escala

Cada análisis guarda la tonalidad detectada (Krumhansl–Schmuckler sobre la duración cantada de
cada clase de altura): `key_tonic` (C…B), `key_mode` (`major`/`minor`), `key_label`
(p. ej. "Re mayor") y `key_confidence` (correlación −1…1). Migración `0007_analysis_key`.

`GET /api/v1/analyses/{id}/key?scale=detected|chromatic|custom&tonic=&mode=` devuelve la
tonalidad detectada, 3 alternativas, el histograma de clases de altura y, para cada nota, la
**nota objetivo sugerida** (`target_midi`, `target_note`, `shift_cents`, `in_scale`).

Corrección automática: en `POST /audio-files/{id}/corrections` se puede enviar `auto` en lugar
de `edits`:

```json
{"analysis_id": "…", "auto": {"scale": "detected", "min_shift_cents": 10}, "strength": 1, "transition_ms": 60}
```

* `scale`: `detected` (escala detectada), `chromatic` (semitono más cercano) o `custom` con
  `tonic` ("C", "Db", "Re"…) y `mode`.
* Las notas a menos de `min_shift_cents` del objetivo no se tocan. Si no queda ninguna:
  422 `nothing_to_correct`.

# Mantenimiento y almacenamiento

* `GET /api/v1/users/me/storage` → `{used_bytes, quota_bytes, available_bytes, percent, audio_files, versions}`.
  Cuenta originales, WAV normalizados y versiones corregidas. Cuota: `USER_STORAGE_QUOTA_BYTES`
  (300 MB). Al superarla, la carga responde **413** `storage_quota_exceeded`.
* Limpieza automática (`app/services/maintenance.py`), cada `MAINTENANCE_INTERVAL_HOURS` (6 h) en
  producción: códigos de correo caducados, sesiones vencidas, cuentas sin verificar de más de
  `UNVERIFIED_ACCOUNT_DAYS` (7) días sin proyectos, trabajos atascados más de `STALE_JOB_MINUTES`
  (60) y objetos del bucket sin registro con más de `ORPHAN_OBJECT_GRACE_HOURS` (24) horas.
* `POST /api/v1/admin/maintenance/cleanup?include_storage=true` (rol admin) la ejecuta al momento y
  devuelve el informe (conteos y errores).
