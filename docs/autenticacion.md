# Registro y autenticación (contrato para web y móvil)

Base: `/api/v1/auth`. Todas las respuestas de error tienen la forma
`{"error": {"code": "<código>", "message": "<texto para mostrar>"}}` y el mismo código viaja en la
cabecera `X-Error-Code` (expuesta por CORS junto con `Retry-After`).

## Flujo de registro con verificación de correo

1. `POST /register` `{email, password, display_name?}` → **201**
   `{id, email, role, is_active, email_verified: false, verification_required, message, created_at}`.
   Se envía un correo con un **código de 6 dígitos** y un **enlace** (`EMAIL_VERIFICATION_URL?token=…&email=…`).
2. El usuario verifica de una de dos formas (ambas devuelven una sesión, igual que `/login`):
   * `POST /verify-email` `{email, code}` — pantalla de código en la app/web.
   * `POST /verify-email` `{token}` — la página del enlace toma `token` de la URL.
   → **200** `{access_token, refresh_token, token_type, expires_in}`.
3. `POST /resend-verification` `{email}` → **202** (respuesta siempre igual; máximo un envío por minuto).
   El código nuevo invalida el anterior.

Mientras no verifique, `POST /login` responde **403** `email_not_verified` (si
`EMAIL_VERIFICATION_REQUIRED=true`). Las cuentas creadas antes de esta versión quedaron verificadas.

## Recuperación de contraseña

1. `POST /forgot-password` `{email}` → **202** (genérica; un envío por minuto). Llega código + enlace
   (`PASSWORD_RESET_URL?token=…`).
2. Opcional: `POST /verify-reset-code` `{email, code}` → **200** `{valid: true}` para validar el código
   antes de pedir la nueva contraseña (no lo consume).
3. `POST /reset-password` con `{email, code, new_password}` o `{token, new_password}` → **200**.
   Cierra todas las sesiones, desbloquea la cuenta, la marca como verificada y envía un aviso por correo.

## Sesiones y seguridad

| Endpoint | Descripción |
|---|---|
| `POST /login` | 401 `invalid_credentials`; tras 5 fallos seguidos, **429** `account_locked` durante 15 min (`Retry-After` en segundos). 403 `account_disabled` / `email_not_verified`. |
| `POST /refresh` | Rota el refresh token (el anterior queda revocado). |
| `POST /logout` | Revoca el refresh token enviado. |
| `POST /logout-all` | (Bearer) Revoca todas las sesiones del usuario. |
| `PUT /users/me/password` | Cambia la contraseña, cierra todas las sesiones y avisa por correo. |
| `GET /users/me` | Incluye `email_verified`. |

## Códigos de error

| `code` | HTTP | Cuándo |
|---|---|---|
| `email_taken` | 409 | El correo ya está registrado. |
| `email_not_verified` | 403 | Login sin verificar el correo → mostrar pantalla de código / reenviar. |
| `email_already_verified` | 409 | Se intenta verificar un correo ya verificado → ir al login. |
| `invalid_code` | 400 | Código o enlace incorrecto, caducado, ya usado o agotó sus 5 intentos. |
| `invalid_credentials` | 401 | Correo o contraseña incorrectos. |
| `account_locked` | 429 | Demasiados intentos; esperar `Retry-After` segundos. |
| `account_disabled` | 403 | Cuenta desactivada por un administrador. |
| `validation_error` | 422 | Datos con formato inválido (p. ej. código que no tiene 6 dígitos). |

## Configuración

| Variable | Por defecto | Uso |
|---|---|---|
| `EMAIL_VERIFICATION_REQUIRED` | `true` | `false` permite iniciar sesión sin verificar (transición). |
| `EMAIL_VERIFICATION_EXPIRE_MINUTES` | `30` | Validez del código/enlace de verificación. |
| `PASSWORD_RESET_EXPIRE_MINUTES` | `30` | Validez del código/enlace de recuperación. |
| `EMAIL_VERIFICATION_URL` / `PASSWORD_RESET_URL` | localhost | Páginas del frontend que reciben `?token=`. |
| `AUTH_CODE_MAX_ATTEMPTS` | `5` | Intentos erróneos por código. |
| `AUTH_CODE_RESEND_COOLDOWN_SECONDS` | `60` | Espera mínima entre envíos. |
| `LOGIN_MAX_FAILED_ATTEMPTS` / `LOGIN_LOCKOUT_MINUTES` | `5` / `15` | Bloqueo temporal por fuerza bruta. |

### Correo en producción (Brevo)

Render (plan gratuito) **bloquea los puertos SMTP salientes** (25, 465, 587): conectar a
`smtp.gmail.com` falla con `Network is unreachable`. Por eso en producción los correos salen por la
**API HTTPS de Brevo** (gratis, 300 correos/día, sin tarjeta):

1. Crear cuenta en brevo.com, verificar el remitente (Senders → la cuenta de Gmail del proyecto) y
   crear una API key (SMTP & API → API Keys).
2. En Render (`dolean-api` → Environment): `BREVO_API_KEY=<api key>`,
   `SMTP_FROM_EMAIL=<remitente verificado>`, `SMTP_FROM_NAME=DoLean`.

Con `BREVO_API_KEY` definida se ignora la configuración SMTP. En local, sin esa variable, se usa
SMTP (Mailpit en `http://localhost:8025`).

## Almacenamiento

Tabla `auth_codes` (reemplaza a `recovery_tokens`): `purpose` (`email_verification` |
`password_reset`), `code_hash` (HMAC-SHA256 del código ligado a usuario y propósito),
`link_token_hash` (SHA-256), `attempts`, `expires_at`, `used_at`. En `users`: `email_verified_at`,
`failed_login_attempts`, `locked_until`. Migración `0005_email_verification`.
