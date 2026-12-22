"""App-wide exception handlers (wave-6 W0-3 seam, filled by E2 / P-204).

FastAPI's default 422 echoes each error's ``input`` (and ``ctx``), so a
validation failure on ``POST /servers`` would hand back the ``env`` secrets
the caller sent, into any proxy or client log of response bodies. Every
``/api/`` path gets a curated 422 instead: ``loc``, a capped ``msg`` and
``type`` only. Paths outside ``/api/`` keep FastAPI's default.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from mcprouter.registry.errors import RegistryError
from mcprouter.secrets import SecretsError

API_PREFIX = "/api/"
MAX_ERRORS = 20
MAX_MSG = 200


async def curated_validation_error(request: Request, exc: Exception) -> Response:
    """422 WITHOUT echoing input on every ``/api/`` path."""
    if not isinstance(exc, RequestValidationError):  # pragma: no cover - registration guard
        raise exc
    if not request.url.path.startswith(API_PREFIX):
        return await request_validation_exception_handler(request, exc)
    detail = [
        {
            "loc": list(e.get("loc", ())),
            "msg": str(e.get("msg", ""))[:MAX_MSG],
            "type": e.get("type"),
        }
        for e in exc.errors()[:MAX_ERRORS]
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


async def curated_secrets_error(request: Request, exc: Exception) -> Response:
    """409 for credential read/write failures (wrong or missing key).

    ``mcprouter.secrets`` guarantees the message is curated — it names the
    variable to set (MCPR_SECRETS_KEY) and never carries key material, env
    values or library internals — so it is safe to return as-is instead of a
    generic 500. Surfaces from servers create/import/refresh and tool
    execution whenever stored credentials cannot be read or written under
    the configured key."""
    if not isinstance(exc, SecretsError):  # pragma: no cover - registration guard
        raise exc
    return JSONResponse(status_code=409, content={"detail": str(exc)[:MAX_MSG]})


def install_error_handlers(app: FastAPI) -> None:
    """Register app-wide exception handlers (idempotent)."""
    app.add_exception_handler(RequestValidationError, curated_validation_error)
    app.add_exception_handler(SecretsError, curated_secrets_error)


@contextmanager
def curated_errors() -> Iterator[None]:
    """Map typed registry errors to their curated message. Anything else
    propagates to FastAPI's generic 500 (no exception text leaks)."""
    try:
        yield
    except RegistryError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message) from None
