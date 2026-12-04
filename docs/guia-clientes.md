---
name: dolean-backend-clientes
description: Cómo consumir correctamente el backend de DoLean desde la app móvil (Expo / React Native) y desde el frontend web (React + Vite). Úsala al implementar autenticación, subida o grabación de audio, análisis, tonalidad, corrección, versiones, progreso o manejo de errores contra la API de DoLean.
---

# Guía para consumir el backend de DoLean (móvil y web)

Manual para quien desarrolla la **app móvil** (`Movil y frontend/DoLean`, Expo + React Native + axios + React Query) y el **frontend web** (`Movil y frontend/DoLean_Frontend`, React + Vite).

También sirve como *skill* para un asistente de código: el encabezado YAML de arriba es el de una skill. Para usarla así, copia este archivo como `.claude/skills/dolean-backend-clientes/SKILL.md` en el repositorio móvil o web.

Referencias:
- `docs/backend.md`: qué contiene el backend y cómo funciona por dentro.
- `/docs` en la API: Swagger con todos los esquemas.
- `postman/Dolean_API_Completa_v3.postman_collection.json`: 65 solicitudes de ejemplo ya validadas contra producción.

---

## 1. Lo esencial en 12 reglas

1. **URL base**: `https://dolean-api.onrender.com/api/v1`. Configúrala con una variable de entorno:
   - móvil: `EXPO_PUBLIC_API_URL`;
   - web: la variable de Vite.

   No la escribas a mano en el código.
2. **El servidor duerme** (plan gratuito de Render): la primera petición puede tardar **~50–60 s**. Usa un timeout de 70 s en la primera llamada y muestra "Despertando el servidor…". Al abrir la app, haz un `GET /health` en segundo plano.
3. **Toda petición protegida** lleva `Authorization: Bearer <access_token>`. El access token dura **15 min**.
4. **Al recibir un 401**, renueva **una sola vez** con `POST /auth/refresh` y repite la petición. Si la renovación falla, cierra la sesión. El refresh token **rota**: guarda siempre el nuevo.
5. **Los errores** vienen siempre como `{"error": {"code", "message", "details"}}`. Decide por `error.code` (o la cabecera `X-Error-Code`), nunca por el texto. `error.message` ya está en español y se puede mostrar.
6. **La cuenta debe verificarse** por correo antes de iniciar sesión, con un código de 6 dígitos o un enlace. Sin verificar, el login devuelve 403 `email_not_verified`.
7. **Audio**: solo **WAV o MP3**, hasta **50 MB** y **3 minutos**, en multipart con el campo **`upload`**. Las grabaciones del navegador (WebM/Opus) o de iOS/Android (M4A/AAC) se rechazan: hay que convertirlas a WAV PCM de 16 bits.
8. **Análisis y corrección son asíncronos**: el POST responde **202** con `job_id`. Consulta `GET /jobs/{job_id}` hasta `completed` o `failed`.
9. **No existe un endpoint que liste los análisis de un audio.** Guarda el `analysis_id` en el dispositivo al crearlo, o búscalo en `GET /users/me/progress`.
10. **`detected_midi` trae decimales**: es la altura real. `deviation_cents` es relativo al semitono más cercano. La nota nominal es `round(detected_midi)`.
11. **Las descargas** (`/audio-files/{id}/download`, `/versions/{id}/download`) **requieren el token**. No puedes poner esa URL directo en `<audio src>` ni en el reproductor: descarga con la cabecera y reproduce el archivo o blob.
12. **Nunca guardes contraseñas.** El refresh token va en almacenamiento seguro:
    - móvil: `expo-secure-store`;
    - web: memoria más `localStorage`, aceptando el riesgo, o una cookie si algún día el backend la emite.

---

## 2. Configuración por plataforma

| | Móvil (Expo) | Web (React + Vite) |
|---|---|---|
| URL base | `EXPO_PUBLIC_API_URL=https://dolean-api.onrender.com/api/v1` | `VITE_API_URL=https://dolean-api.onrender.com/api/v1` |
| CORS | No aplica | El **origen exacto** del sitio debe estar en `CORS_ORIGINS` del backend (panel de Render). Si despliegas en otro dominio (p. ej. Vercel), pide que lo agreguen; si no, el navegador bloquea todas las llamadas |
| Cabeceras legibles | Todas | Solo las expuestas por CORS: `X-Error-Code` y `Retry-After` |
| Tokens | `expo-secure-store` (refresh) y memoria (access) | Memoria (access) y `localStorage` (refresh) |
| Enlaces de correo | Abren la web (`EMAIL_VERIFICATION_URL`, `PASSWORD_RESET_URL`). En la app, pide el **código de 6 dígitos** | Rutas `/verify-email?token=…` y `/reset-password?token=…` (configuradas en el backend). Lee `token` (y `email` si viene) |

Para que el enlace del correo abra la app móvil haría falta configurar *universal links* o *app links* y apuntar esas variables del backend a esa URL. Mientras tanto, el flujo móvil debe ofrecer **escribir el código**.

---

## 3. Autenticación

### 3.1 Flujo completo

```
Registro ──► (correo con código + enlace) ──► Verificar ──► sesión iniciada (tokens)
   │                                            ▲
   └── Login antes de verificar → 403 email_not_verified → pantalla "Verifica tu correo"
                                                 │
                                   Reenviar código (1 por minuto)
```

| Paso | Petición | Respuesta |
|---|---|---|
| Registrar | `POST /auth/register` `{email, password, display_name?}` | 201 `{id, email, verification_required, message, …}` · 409 `email_taken` · 422 contraseña de menos de 8 caracteres |
| Verificar con código | `POST /auth/verify-email` `{email, code}` | 200 **tokens** (ya queda con sesión) · 400 `invalid_code` · 409 `email_already_verified` |
| Verificar con enlace | `POST /auth/verify-email` `{token}` | Igual |
| Reenviar código | `POST /auth/resend-verification` `{email}` | 202 (respuesta genérica) |
| Iniciar sesión | `POST /auth/login` `{email, password}` | 200 tokens · 401 `invalid_credentials` · 403 `email_not_verified` / `account_disabled` · **429 `account_locked`** + cabecera `Retry-After` (segundos) |
| Renovar | `POST /auth/refresh` `{refresh_token}` | 200 tokens nuevos (el refresh anterior queda revocado) · 401 |
| Cerrar sesión | `POST /auth/logout` `{refresh_token}` | 204 |
| Cerrar todas | `POST /auth/logout-all` (Bearer) | 204 |
| Perfil | `GET /users/me` · `PATCH /users/me` `{display_name, bio}` | `{id, email, role, email_verified, display_name, bio, …}` |
| Cambiar contraseña | `PUT /users/me/password` `{current_password, new_password}` | 204 (cierra las demás sesiones) · 400 contraseña actual incorrecta |

Respuesta de tokens:

```json
{"access_token": "…", "refresh_token": "…", "token_type": "bearer", "expires_in": 900}
```

**Reglas de la UI:**
- Tras registrarte, ve a "Verifica tu correo" con el email ya escrito. Cuando el usuario complete los 6 dígitos, envía el formulario solo.
- Con 429 `account_locked`, muestra la espera con `Retry-After` ("Intenta de nuevo en 12 min") y desactiva el botón.
- Validación local de la contraseña: entre 8 y 128 caracteres, que es lo único que exige el backend. Puedes pedir más en la UI, pero no menos.

### 3.2 Recuperación de contraseña

| Paso | Petición | Notas |
|---|---|---|
| Pedir | `POST /auth/forgot-password` `{email}` | 202 genérico. Envía un código y un enlace válidos 30 min; máximo 1 por minuto |
| Validar el código (opcional) | `POST /auth/verify-reset-code` `{email, code}` | 200 `{valid: true}` · 400 `invalid_code`. **No consume** el código; úsalo para habilitar el campo de la nueva contraseña |
| Restablecer | `POST /auth/reset-password` `{email, code, new_password}` o `{token, new_password}` | 200. Cierra **todas** las sesiones; después hay que iniciar sesión otra vez |

### 3.3 Renovación del token (una sola a la vez)

Si llegan varias peticiones con 401 al mismo tiempo, se debe hacer **un solo** refresh y que todas esperen ese resultado. Con dos refresh simultáneos, el segundo usa un token ya rotado y la sesión se cierra.

**Web (fetch):**

```ts
let refreshing: Promise<boolean> | null = null;

async function refreshOnce(): Promise<boolean> {
  refreshing ??= (async () => {
    const refresh = tokens.getRefresh();
    if (!refresh) return false;
    const r = await fetch(`${API}/auth/refresh`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ refresh_token: refresh }),
    });
    if (!r.ok) { tokens.clear(); return false; }
    tokens.set(await r.json());               // guarda access y el NUEVO refresh
    return true;
  })().finally(() => { refreshing = null; });
  return refreshing;
}

export async function api(path: string, init: RequestInit = {}, retry = true): Promise<Response> {
  const headers = new Headers(init.headers);
  const access = tokens.getAccess();
  if (access) headers.set("Authorization", `Bearer ${access}`);
  const res = await fetch(`${API}${path}`, { ...init, headers });
  if (res.status === 401 && retry && !path.startsWith("/auth/")) {
    if (await refreshOnce()) return api(path, init, false);
    onSessionExpired();                        // ir a login
  }
  return res;
}
```

**Móvil (axios):** el mismo patrón en un interceptor de respuesta. `src/shared/api/session-manager.ts` ya lo hace; mantén la promesa compartida y guarda el refresh nuevo en `expo-secure-store` **antes** de reintentar.

---

## 4. Manejo de errores

Formato único:

```json
{"error": {"code": "storage_quota_exceeded", "message": "Superas tu espacio de almacenamiento (298 de 300 MB usados)…", "details": null}}
```

| `code` | HTTP | Qué hacer en la UI |
|---|---|---|
| `validation_error` | 422 | Marcar los campos (`details` trae la lista de Pydantic con `loc` y `msg`) |
| `invalid_credentials` | 401 | "Correo o contraseña incorrectos" |
| `email_not_verified` | 403 | Ir a la verificación con el email |
| `account_disabled` | 403 | Mensaje y soporte |
| `account_locked` | 429 | Espera según `Retry-After` |
| `email_taken` | 409 | Ofrecer iniciar sesión o recuperar la contraseña |
| `invalid_code` | 400 | "Código incorrecto o vencido", con la opción de reenviar |
| `email_already_verified` | 409 | Ir a iniciar sesión |
| `unsupported_audio_format` | 415 | "Solo WAV o MP3" |
| `audio_too_large` / `audio_too_long` | 413 / 422 | "Máximo 50 MB y 3 minutos" |
| `storage_quota_exceeded` | 413 | Mostrar el espacio usado (`GET /users/me/storage`) y enlazar a borrar audios |
| `nothing_to_correct` | 422 | "Ya está afinado con esa escala": no es un fallo |
| `engine_unavailable` | 422 | Reintentar sin `engine` |
| `http_404` | 404 | El recurso no existe o no es tuyo (el backend no distingue entre ambos) |
| `http_409` | 409 | En análisis: ya hay uno en curso (ver §6) |
| `database_unavailable` | 503 | "Servicio no disponible, intenta en un momento" |
| `internal_error` | 500 | Mensaje genérico y opción de reintentar |
| Error de red o timeout | — | Probablemente el servidor está despertando: reintentar una vez con un timeout largo |

---

## 5. Proyectos y audio

| Acción | Petición |
|---|---|
| Crear / listar | `POST /projects` `{name, description?}` · `GET /projects?limit=20&offset=0` → `{items, total, limit, offset}` |
| Ver / editar / borrar | `GET` · `PATCH` · `DELETE /projects/{id}` (borra en cascada audios, análisis y versiones) |
| Subir audio | `POST /projects/{id}/audio-files` multipart, campo **`upload`** → 201 `{id, original_filename, duration_seconds, sample_rate, size_bytes, …}` |
| Listar audios | `GET /projects/{id}/audio-files` → `{items, total, …}` |
| Ver / borrar | `GET` · `DELETE /audio-files/{id}` |
| Descargar original | `GET /audio-files/{id}/download` (Bearer) |
| Espacio usado | `GET /users/me/storage` → `{used_bytes, quota_bytes, available_bytes, percent, audio_files, versions}` |

### 5.1 Subir un archivo

Valida **antes** de subir (extensión `.wav`/`.mp3`, ≤ 50 MB, ≤ 180 s) para no gastar datos ni esperar al servidor.

**Web:**

```ts
const form = new FormData();
form.append("upload", file, file.name);           // file: File o Blob con nombre .wav/.mp3
await api(`/projects/${projectId}/audio-files`, { method: "POST", body: form });
// No pongas Content-Type a mano: el navegador agrega el boundary.
```

**Móvil (React Native):**

```ts
const form = new FormData();
form.append("upload", { uri: fileUri, name: "toma.wav", type: "audio/wav" } as any);
await apiClient.post(`/projects/${projectId}/audio-files`, form, {
  headers: { "Content-Type": "multipart/form-data" },
  timeout: 120_000,                                // subidas grandes con mala señal
});
```

### 5.2 Grabar con el micrófono

| Plataforma | Qué graba por defecto | Qué hacer |
|---|---|---|
| Web (`MediaRecorder`) | WebM/Opus u OGG, **no aceptado** | Decodifica con `AudioContext.decodeAudioData`, mezcla a mono y codifica **WAV PCM de 16 bits** en el navegador (ver `forntend_personal/src/lib/wav.js`) |
| iOS / Android (`expo-audio`) | M4A/AAC, **no aceptado** | Graba PCM y codifica WAV (la app ya tiene `wav-encoder.ts`), o usa una configuración que produzca `.wav` lineal |

Recomendaciones para la grabación:
- Mono y 44,1 kHz; el backend normaliza a WAV mono de 44,1 kHz de todas formas.
- **Desactiva** la cancelación de eco, la supresión de ruido y el control automático de ganancia si la plataforma lo permite: alteran la afinación y los ataques. En web: `getUserMedia({audio: {echoCancellation: false, noiseSuppression: false, autoGainControl: false}})`.
- Corta el silencio inicial y final, y pon un límite de 3 min en el grabador.

---

## 6. Análisis de afinación

Al subir un audio, el backend **ya empieza a calcular** el análisis, así que pedirlo justo después responde rápido.

```
POST /audio-files/{audio_id}/analyses        → 202 {analysis_id, job_id, status, …}
GET  /jobs/{job_id}   (repetir)               → {status: pending|processing|completed|failed, error_message}
GET  /analyses/{analysis_id}                  → resultado completo
```

- **409 al pedir un análisis**: ya hay uno en curso para ese audio. Usa el `analysis_id` que guardaste y consulta `GET /analyses/{id}` hasta que su `status` cambie.
- **Guarda** `analysis_id` por `audio_id` en el dispositivo (AsyncStorage o `localStorage`). Si no lo tienes, búscalo en `GET /users/me/progress?limit=200`: cada `item` trae `audio_file_id` y `analysis_id`.

### 6.1 Consultar un trabajo (sirve para análisis y corrección)

```ts
export async function waitForJob(jobId: string, { timeoutMs = 240_000, onTick }: { timeoutMs?: number; onTick?: (j: Job) => void } = {}) {
  const delays = [800, 1200, 2000, 3000];              // empieza rápido y luego espacia
  const started = Date.now();
  for (let i = 0; ; i++) {
    const job: Job = await (await api(`/jobs/${jobId}`)).json();
    onTick?.(job);
    if (job.status === "completed") return job;
    if (job.status === "failed") throw new Error(job.error_message ?? "El procesamiento falló");
    if (Date.now() - started > timeoutMs) throw new Error("Tardó demasiado; vuelve a intentarlo");
    await new Promise(r => setTimeout(r, delays[Math.min(i, delays.length - 1)]));
  }
}
```

En móvil, detén la consulta cuando la pantalla se desmonta (`AbortController` o `enabled` de React Query) y reanúdala al volver.

### 6.2 Qué mostrar

`GET /analyses/{id}`:

| Campo | Significado | Cómo mostrarlo |
|---|---|---|
| `tuning_score` | 0–100: cada nota vale 100 hasta ±10 cents y baja hasta 0 en ±50, ponderada por duración | Número grande o anillo |
| `score_label` | `Excelente` ≥ 90 · `Muy bien` ≥ 75 · `Bien` ≥ 60 · `Regular` ≥ 40 · `Por mejorar` | Texto bajo la puntuación |
| `mean_abs_cents` | Desviación media en cents | "Desvío medio: 18 c" |
| `in_tune_ratio` | Fracción del **tiempo** dentro de **±20 cents** (0–1) | "Tiempo afinado: 62 %" (no "notas afinadas ±10 c") |
| `scored_notes` | Notas que entraron en la puntuación | — |
| `key_label`, `key_confidence` | Tonalidad detectada ("Re mayor", 0–1) | "Re mayor (91 %)" |
| `notes[]` | `start_time`, `end_time`, `detected_midi` (**con decimales**), `note_name` (C4, F#3…), `frequency_hz`, `deviation_cents`, `confidence` | Piano roll y tabla |

**Piano roll correcto:**
- La altura real se dibuja en `detected_midi`.
- La línea guía de la nota va en `Math.round(detected_midi)`.
- El color sale de `|deviation_cents|`: ≤ 10 verde, ≤ 20 verde claro, ≤ 35 naranja, el resto rojo.
- No sumes `deviation_cents` a `detected_midi`: ya está incluido.

**Nombres de nota:** el backend usa notación inglesa (C, C#, D…). Para el usuario, conviértelos a solfeo:

```ts
const SOLFEO = { C: "Do", "C#": "Do#", D: "Re", "D#": "Re#", E: "Mi", F: "Fa", "F#": "Fa#", G: "Sol", "G#": "Sol#", A: "La", "A#": "La#", B: "Si" };
const toSolfeo = (n: string) => n.replace(/^([A-G]#?)/, m => SOLFEO[m as keyof typeof SOLFEO]);   // "F#4" → "Fa#4"
```

Notas paginadas (análisis muy largos): `GET /analyses/{id}/notes?limit=100&offset=0` → `{items, total, limit, offset}`.

### 6.3 Tonalidad y sugerencias

`GET /analyses/{id}/key?scale=detected|chromatic|custom[&tonic=D&mode=major|minor]`

- `detected`: tonalidad detectada (`label`, `confidence`, `scale[]`) o `null` si no es concluyente.
- `used`: la escala aplicada (`null` con `chromatic`). `alternatives[]` y `margin` acompañan a la detectada.
- `histogram[]`: 12 elementos `{pitch_class: "C"… , weight}` para un gráfico de barras; resalta las notas de `used.scale`.
- `suggestions[]` por nota: `note_id`, `target_midi`, `target_note`, `shift_cents`, `in_scale`. Úsalas para dibujar el objetivo en el piano roll y para prellenar la corrección manual.

---

## 7. Corrección de afinación

`POST /audio-files/{audio_id}/corrections` → 202 `{correction_request_id, job_id, status, status_url, worker_wake_url}`

```json
{
  "analysis_id": "…",
  "auto": {"scale": "detected", "min_shift_cents": 10},
  "strength": 1.0,
  "transition_ms": 60,
  "retune_speed_ms": null,
  "humanize": 0.0,
  "output_format": "wav"
}
```

| Campo | Valores | Para la UI |
|---|---|---|
| `edits` **o** `auto` | `edits`: `[{note_id, target_midi}]` (máx. 64) · `auto`: `{scale: detected/chromatic/custom, tonic?, mode?, min_shift_cents}` | Modo manual (tocar notas) o automático (escala). **Nunca ambos** |
| `strength` | 0–1 (por defecto 1) | Deslizador "Intensidad": menos de 1 conserva parte de la expresión |
| `transition_ms` | 0–300 (por defecto 60) | Deslizador "Suavidad" |
| `retune_speed_ms` | `null` o 0–1000 | "Velocidad de corrección": `null` = natural (por defecto: corrige solo la deriva lenta y conserva el vibrato) · 150–300 = sigue la deriva más de cerca · 0–30 = efecto Auto-Tune |
| `humanize` | 0–1 (por defecto 0) | "Humanizar": corrige menos los desvíos pequeños |
| `engine` | `psola` (por defecto), `praat`, `world` | Normalmente **no lo envíes**. Para un selector avanzado, pide los disponibles con `GET /corrections/engines` → `{default, available}` |

**Recomendaciones:**
- Con `edits`, el `target_midi` debe ser un **entero** (semitono). Calcúlalo como `Math.round(detected_midi)` o tómalo de `suggestions[].target_midi`.
- Si el usuario no eligió ninguna nota, usa `auto` con `scale: "detected"`.
- 422 `nothing_to_correct` significa "ya está afinado con esa escala": muéstralo como un mensaje positivo.
- Tiempos con el motor predeterminado (psola) en el servidor gratuito: pocos segundos para tomas cortas y **~1–2 min** para 3 min de canto, porque ahora separa el soplo y verifica el resultado (con Praat, ~1,5–2 min). Muestra el progreso con `waitForJob`, deja que el usuario salga de la pantalla y avísale al volver.
- `worker_wake_url` llega en `null` con los motores actuales. Si alguna vez viene con un valor, haz `GET` a esa URL (sin esperar la respuesta) mientras el trabajo esté pendiente.

### 7.1 Versiones corregidas

| Acción | Petición |
|---|---|
| Listar | `GET /audio-files/{id}/versions?limit=20` → **array** (no paginado con `items`), la más reciente primero |
| Ver | `GET /versions/{id}` → `{id, size_bytes, content_type, created_at, quality, …}` |
| Descargar | `GET /versions/{id}/download` (Bearer) → `audio/wav` |

`quality` es la verificación que el servidor hace después de corregir (puede ser `null` en versiones antiguas): `mean_abs_to_target_cents` es la distancia media de cada nota a su objetivo ("Error final: 2,6 c") y `mean_abs_error_cents` la precisión de la síntesis. `notes_unverified` cuenta las notas que el detector no pudo medir.

### 7.2 Reproducir audios protegidos

**Web:**

```ts
const res = await api(`/versions/${versionId}/download`);
const url = URL.createObjectURL(await res.blob());
audioElement.src = url;                     // al salir de la pantalla: URL.revokeObjectURL(url)
```

**Móvil (Expo):**

```ts
import * as FileSystem from "expo-file-system";
const target = `${FileSystem.cacheDirectory}version-${versionId}.wav`;
await FileSystem.downloadAsync(`${API}/versions/${versionId}/download`, target, {
  headers: { Authorization: `Bearer ${accessToken}` },
});
// reproducir `target` con expo-audio; reutiliza el archivo si ya existe en caché
```

**Comparación A/B:** carga el original y la versión, y al alternar copia `currentTime` de un reproductor al otro. Así se escucha la misma frase.

---

## 8. Progreso

`GET /users/me/progress?project_id=&days=90&limit=50`

```json
{
  "summary": {"recordings": 6, "average_score": 63.0, "best_score": 85.0, "latest_score": 85.0,
              "first_score": 40.0, "improvement": 45.0, "average_mean_abs_cents": 19.0, "trend": "mejorando"},
  "weekly": [{"week_start": "2026-11-23", "recordings": 3, "average_score": 77.7, "best_score": 85.0}],
  "items": [{"analysis_id": "…", "audio_file_id": "…", "audio_filename": "toma.wav", "project_id": "…",
             "project_name": "Coro", "analyzed_at": "…", "duration_seconds": 12.3, "tuning_score": 85.0,
             "score_label": "Muy bien", "mean_abs_cents": 9.8, "in_tune_ratio": 0.8, "scored_notes": 14}]
}
```

- `trend` puede ser `mejorando`, `estable`, `empeorando` o `sin_datos` (con menos de 3 grabaciones).
- `items` sirve también para "últimas grabaciones" y para encontrar el `analysis_id` de un audio.

---

## 9. Administración

`POST /admin/maintenance/cleanup?include_storage=true` solo funciona con `role = "admin"` (lo dice `GET /users/me`). Muestra la opción solo a administradores; el resto recibe 403.

---

## 10. Errores comunes que ya se vieron

| Error | Correcto |
|---|---|
| Dibujar la altura como `detected_midi + deviation_cents/100` | `detected_midi` ya es la altura real |
| Mostrar `in_tune_ratio` como "notas afinadas ±10 c" | Es **tiempo** dentro de **±20 c** |
| Subir la grabación del navegador o del celular tal cual (WebM/M4A) | Convertir a WAV PCM de 16 bits |
| Poner la URL de descarga en `<audio src>` | Descargar con el token y reproducir el blob o archivo |
| Dos refresh en paralelo | Una sola promesa de refresh compartida |
| Guardar solo el access token | Guardar también el refresh **nuevo** después de cada renovación |
| Esperar `items` en `/versions` | `/versions` devuelve un array |
| Fijar `Content-Type` a mano con `fetch` + `FormData` | Dejar que el navegador lo ponga |
| Tratar `nothing_to_correct` como error rojo | Es un aviso positivo |
| Timeout de 10 s en la primera llamada | 60–70 s mientras el servidor despierta |
| Llamar a la API desde un dominio web nuevo sin avisar | Agregar el origen a `CORS_ORIGINS` en Render |

---

## 11. Lista para dar por terminada una integración

- [ ] La URL base sale de una variable de entorno y apunta a `/api/v1`.
- [ ] Se ve el aviso de "despertando el servidor" y la primera llamada tiene un timeout largo.
- [ ] Registro → verificación por código → sesión iniciada, sin pasos manuales.
- [ ] Login con 403 `email_not_verified` lleva a la verificación; con 429, muestra la espera.
- [ ] Hay renovación automática de tokens con una sola promesa, y se cierra la sesión si falla.
- [ ] La recuperación de contraseña funciona por código (móvil) y por enlace (web).
- [ ] Se valida el archivo antes de subir; la grabación se convierte a WAV.
- [ ] El análisis se espera con `waitForJob`, con manejo de 409 y del `analysis_id` guardado.
- [ ] Hay puntuación, etiqueta, tonalidad, piano roll y tabla de notas en solfeo.
- [ ] La corrección funciona en modo manual y automático, con intensidad, suavidad, velocidad y humanizar.
- [ ] Las versiones se reproducen con el token y hay comparación A/B.
- [ ] Hay pantalla de progreso y de almacenamiento (`storage_quota_exceeded` bien explicado).
- [ ] Todos los errores se deciden por `error.code` y se muestra `error.message`.
- [ ] Se probó contra producción con la colección de Postman v3 como referencia.
