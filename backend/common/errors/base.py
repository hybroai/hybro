from typing import Any


class AppError(Exception):
    code: str
    message: str
    details: dict[str, Any]

    def __init__(
        self,
        message: str,
        code: str = "APP_ERROR",
        details: dict[str, Any] | None = None,
    ):
        self.message = message
        self.code = code
        self.details = details or {}
        super().__init__(message)


class NotFoundError(AppError):
    def __init__(self, entity_type: str, entity_id: str):
        super().__init__(
            f"{entity_type} not found: {entity_id}",
            code="NOT_FOUND",
            details={"entity_type": entity_type, "entity_id": entity_id},
        )


class ValidationError(AppError):
    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message, code="VALIDATION", details=details)


class ExternalServiceError(AppError):
    def __init__(
        self,
        message: str,
        service: str | None = None,
        details: dict[str, Any] | None = None,
    ):
        error_details = dict(details or {})
        if service is not None:
            error_details["service"] = service
        super().__init__(message, code="EXTERNAL_SERVICE", details=error_details)


class ConflictError(AppError):
    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message, code="CONFLICT", details=details)


class UpstreamError(ExternalServiceError):
    def __init__(
        self,
        message: str,
        service: str | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message, service=service, details=details)
        self.code = "UPSTREAM"


__all__ = [
    "AppError",
    "ConflictError",
    "ExternalServiceError",
    "NotFoundError",
    "UpstreamError",
    "ValidationError",
]
