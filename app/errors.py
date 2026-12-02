"""统一的业务错误：返回 {"error": {"code", "message", "details"}}。"""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse


class APIError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or []


async def api_error_handler(_: Request, exc: APIError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
        },
    )


def not_found(code: str, message: str) -> APIError:
    return APIError(404, code, message)


def conflict(code: str, message: str, details=None) -> APIError:
    return APIError(409, code, message, details)


def bad_request(code: str, message: str, details=None) -> APIError:
    return APIError(400, code, message, details)
