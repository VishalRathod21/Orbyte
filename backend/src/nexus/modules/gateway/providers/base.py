"""Provider interface: one non-streaming chat completion (task G1, ADR-0024).

An adapter turns a :class:`ProviderRequest` into a :class:`ProviderResult` or raises a
:class:`ProviderError` subclass. The error class decides two things the gateway must get right:

* ``sent``: whether the provider could have received the request. Only an error with
  ``sent = False`` may ever be retried, because a retry after transmission could run the same
  inference twice.
* ``error_class``: a fixed, safe label for logs and usage rows. Provider error text is never
  carried: it can echo prompt content.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar, Final, Literal, Protocol

OUTPUT_CAP_PARAMS: Final = frozenset({"max_completion_tokens", "max_tokens"})


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: Literal["system", "user", "assistant"]
    content: str


@dataclass(frozen=True, slots=True)
class ProviderRequest:
    model: str  # the provider's own model id, from the operator's routes file
    messages: Sequence[ChatMessage]
    max_output_tokens: int
    output_cap_param: str  # which request field carries the output cap
    temperature: float | None = None
    # Ollama only (G2.11): the route's reasoning switch; None = not sent (model default).
    think: bool | None = None


@dataclass(frozen=True, slots=True)
class ProviderResult:
    content: str
    finish_reason: str  # normalized: stop | length | content_filter | other
    # Both counts as reported by the provider, or both None. Never estimated.
    input_tokens: int | None
    output_tokens: int | None
    http_status: int | None = None
    provider_request_id: str | None = None


class ProviderError(Exception):
    """A provider attempt failed. Carries no provider text."""

    error_class: ClassVar[str] = "provider_error"
    sent: ClassVar[bool] = True

    def __init__(
        self,
        *,
        http_status: int | None = None,
        retry_after: int | None = None,
        provider_request_id: str | None = None,
    ) -> None:
        super().__init__(self.error_class)
        self.http_status = http_status
        self.retry_after = retry_after
        self.provider_request_id = provider_request_id


class ProviderNotSentError(ProviderError):
    """No connection was established, so no request bytes left this process. Retryable once."""

    error_class = "not_sent"
    sent = False


class ProviderTimeoutError(ProviderError):
    """The deadline passed after transmission may have begun. Ambiguous: never retried."""

    error_class = "provider_timeout"


class ProviderTransportError(ProviderError):
    """The connection failed after it was established. Ambiguous: never retried."""

    error_class = "transport_error"


class ProviderRateLimitedError(ProviderError):
    """HTTP 429. Never retried by the gateway; ``retry_after`` is passed to the client."""

    error_class = "provider_rate_limited"


class ProviderAuthError(ProviderError):
    """HTTP 401 or 403: the operator's key or project is wrong."""

    error_class = "provider_auth_failed"


class ProviderRejectedError(ProviderError):
    """Any other 4xx: the provider refused the request shape or the model id."""

    error_class = "provider_rejected"


class ProviderUnavailableError(ProviderError):
    """HTTP 5xx, or an unexpected status."""

    error_class = "provider_unavailable"


class ProviderInvalidStatusError(ProviderError):
    """An answer whose status code is not a valid HTTP status (outside 100-599).

    ``http_status`` is always None: the number is not a status, so it is never recorded.
    """

    error_class = "invalid_status"


class ProviderMalformedResponseError(ProviderError):
    """A 2xx answer that is not a usable chat completion."""

    error_class = "malformed_response"


# Phase 3 (ADR-0042): a provider may stream. ``stream`` yields text deltas (``str``) and, last,
# exactly one ``ProviderResult`` carrying the full content and the reported usage. Errors are the
# same ``ProviderError`` classes as ``complete``; ``sent`` is True once any byte was received.
StreamItem = str | ProviderResult


class ChatProvider(Protocol):
    name: str
    external: bool

    async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
        """One attempt. ``time_left``: seconds left of the request's total deadline."""
        ...
