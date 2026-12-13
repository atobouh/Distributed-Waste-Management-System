"""Domain errors that map one-to-one onto the error codes in docs/api/requests.yaml."""

from __future__ import annotations

from typing import Any


class RequestServiceError(Exception):
    """Base error: carries the HTTP status and the error-envelope code."""

    status_code: int = 500
    code: str = "INTERNAL_ERROR"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def extra(self) -> dict[str, Any]:
        """Fields added to the error envelope next to code, message and request_id."""
        return {}


class RequestNotFoundError(RequestServiceError):
    status_code = 404
    code = "REQUEST_NOT_FOUND"


class InvalidIfMatchError(RequestServiceError):
    status_code = 422
    code = "VALIDATION_ERROR"


class PreconditionRequiredError(RequestServiceError):
    status_code = 428
    code = "PRECONDITION_REQUIRED"


class InvalidTransitionError(RequestServiceError):
    status_code = 409
    code = "INVALID_TRANSITION"


class RequestStateConflictError(RequestServiceError):
    """The request changed since the caller read it (CAS lost)."""

    status_code = 409
    code = "REQUEST_STATE_CONFLICT"

    def __init__(self, message: str, *, current_state: str, current_version: int) -> None:
        super().__init__(message)
        self.current_state = current_state
        self.current_version = current_version

    def extra(self) -> dict[str, Any]:
        return {"current": {"state": self.current_state, "version": self.current_version}}


class ValidationError(RequestServiceError):
    """Invalid body, path id or idempotency key (not stored under the key)."""

    status_code = 422
    code = "VALIDATION_ERROR"


class IdempotencyKeyReusedError(RequestServiceError):
    status_code = 422
    code = "IDEMPOTENCY_KEY_REUSED"


class IdempotencyInProgressError(RequestServiceError):
    status_code = 409
    code = "IDEMPOTENCY_IN_PROGRESS"


class LocationsUnavailableError(RequestServiceError):
    """Locations could not be reached; nothing was stored and the key was released."""

    status_code = 503
    code = "LOCATIONS_UNAVAILABLE"


class ServiceUnavailableError(RequestServiceError):
    """The database is unreachable; nothing was changed."""

    status_code = 503
    code = "SERVICE_UNAVAILABLE"
