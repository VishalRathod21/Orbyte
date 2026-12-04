"""Problem types of the conversations API (ADR-0042)."""

from __future__ import annotations

from typing import ClassVar


class ConversationError(Exception):
    status: ClassVar[int] = 400
    title: ClassVar[str] = "Bad Request"
    code: str = "invalid_conversation"
    detail: ClassVar[str] = "The request could not be processed"

    def __init__(self, detail: str | None = None, *, code: str | None = None) -> None:
        super().__init__(code or type(self).code)
        self.message = detail or self.detail
        if code is not None:
            self.code = code


class ConversationNotFoundError(ConversationError):
    status, title, code = 404, "Not Found", "conversation_not_found"
    detail = "The conversation does not exist"


class AnswerInProgressError(ConversationError):
    status, title, code = 409, "Conflict", "answer_in_progress"
    detail = "Another answer is being written in this conversation; wait for it to finish"


class InvalidConversationCursorError(ConversationError):
    status, title, code = 400, "Bad Request", "invalid_cursor"
    detail = "The cursor is invalid"


class UserSessionRequiredError(ConversationError):
    status, title, code = 403, "Forbidden", "user_session_required"
    detail = "Conversations belong to a signed-in user"
