"""Problem types of the approvals API (Phase 7, ADR-0046)."""

from __future__ import annotations

from typing import ClassVar


class ApprovalError(Exception):
    status: ClassVar[int] = 400
    title: ClassVar[str] = "Bad Request"
    code: str = "invalid_approval_request"
    detail: ClassVar[str] = "The request could not be processed"

    def __init__(self, detail: str | None = None, *, code: str | None = None) -> None:
        super().__init__(code or type(self).code)
        self.message = detail or self.detail
        if code is not None:
            self.code = code


class ApprovalNotFoundError(ApprovalError):
    status, title, code = 404, "Not Found", "approval_not_found"
    detail = "The approval request does not exist"


class ApprovalAlreadyDecidedError(ApprovalError):
    status, title, code = 409, "Conflict", "approval_already_decided"
    detail = "The approval request is no longer pending"


class ApprovalExpiredError(ApprovalError):
    status, title, code = 409, "Conflict", "approval_expired"
    detail = "The approval request expired; the run has ended"


class SelfApprovalError(ApprovalError):
    status, title, code = 403, "Forbidden", "approval_self_decision"
    detail = "The person who started the run cannot decide its approvals"


class ApprovalResumeFailedError(ApprovalError):
    status, title, code = 503, "Service Unavailable", "approval_resume_failed"
    detail = "The decision was recorded but the run could not be resumed yet; it stays running"


class UserSessionRequiredError(ApprovalError):
    status, title, code = 403, "Forbidden", "user_session_required"
    detail = "Approvals are decided by signed-in users"
