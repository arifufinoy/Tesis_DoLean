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
