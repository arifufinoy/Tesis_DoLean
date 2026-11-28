import logging

from fastapi import HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)


async def http_exception_handler(_: Request, exc: HTTPException) -> JSONResponse:
    detail = exc.detail if isinstance(exc.detail, str) else "La solicitud no pudo procesarse."
    # Los endpoints pueden indicar un código de error propio (p. ej. "email_not_verified") con la
    # cabecera X-Error-Code; se refleja también en el cuerpo para que los clientes no dependan del texto.
    code = (exc.headers or {}).get("X-Error-Code") or f"http_{exc.status_code}"
    return JSONResponse(status_code=exc.status_code, headers=exc.headers, content={"error": {"code": code, "message": detail}})


async def validation_exception_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"error": {"code": "validation_error", "message": "La solicitud no es válida.", "details": jsonable_encoder(exc.errors())}})


async def database_exception_handler(_: Request, exc: SQLAlchemyError) -> JSONResponse:
    logger.exception("Database error", exc_info=exc)
    return JSONResponse(status_code=503, content={"error": {"code": "database_unavailable", "message": "La base de datos no está disponible."}})


async def unhandled_exception_handler(_: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled application error", exc_info=exc)
    return JSONResponse(status_code=500, content={"error": {"code": "internal_error", "message": "Error interno del servidor."}})

