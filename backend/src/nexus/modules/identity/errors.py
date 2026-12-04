"""Identity errors mapped to RFC 9457 responses. Messages are deliberately generic."""

from __future__ import annotations


class IdentityError(Exception):
    status: int = 400
    title: str = "Bad Request"
    detail: str = "The request could not be processed"

    def __init__(self, detail: str | None = None, *, retry_after: int | None = None) -> None:
        super().__init__(detail or self.detail)
        if detail:
            self.detail = detail
        self.retry_after = retry_after

    @property
    def headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.retry_after is not None:
            headers["Retry-After"] = str(self.retry_after)
        if self.status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        return headers


class AmbiguousCredentialsError(IdentityError):
    status, title, detail = 400, "Bad Request", "Send either an API key or a bearer token, not both"


class InvalidInvitationError(IdentityError):
    """Unknown, malformed, expired, revoked or already-used invitation token: one answer."""

    status, title, detail = 400, "Bad Request", "Invalid or expired invitation"


class InvalidCredentialsError(IdentityError):
    """Wrong email/password, unknown account, disabled account: always the same answer."""

    status, title, detail = 401, "Unauthorized", "Invalid credentials"


class UnauthenticatedError(IdentityError):
    status, title, detail = 401, "Unauthorized", "Authentication required"


class ForbiddenError(IdentityError):
    status, title, detail = 403, "Forbidden", "Access denied"


class CsrfRejectedError(IdentityError):
    status, title, detail = 403, "Forbidden", "CSRF validation failed"


class NotFoundError(IdentityError):
    status, title, detail = 404, "Not Found", "Not found"


class ConflictError(IdentityError):
    status, title, detail = 409, "Conflict", "Conflict"


class PolicyViolationError(IdentityError):
    status, title, detail = 422, "Unprocessable Content", "Request violates policy"


class RateLimitedResponseError(IdentityError):
    status, title, detail = 429, "Too Many Requests", "Too many attempts; try again later"


class TemporarilyUnavailableError(IdentityError):
    status, title, detail = 503, "Service Unavailable", "Authentication is temporarily unavailable"
