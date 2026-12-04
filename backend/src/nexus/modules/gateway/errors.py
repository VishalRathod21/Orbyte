"""Gateway errors mapped to RFC 9457 responses. ``code`` is the stable, machine-readable part.

Details are fixed strings: nothing from a provider's answer is ever relayed to a client.
"""

from __future__ import annotations

from typing import ClassVar


class GatewayError(Exception):
    status: ClassVar[int] = 502
    title: ClassVar[str] = "Bad Gateway"
    code: ClassVar[str] = "provider_error"
    detail: ClassVar[str] = "The model provider could not complete the request"

    def __init__(self, *, retry_after: int | None = None, cause: str | None = None) -> None:
        super().__init__(self.code)
        self.retry_after = retry_after
        # Phase 2: the provider error class behind this response (never sent to clients); the
        # fallback decision reads it.
        self.cause = cause


class ModelNotFoundError(GatewayError):
    status, title, code = 404, "Not Found", "model_not_found"
    detail = "Unknown model alias"


class TemperatureNotSupportedError(GatewayError):
    status, title, code = 422, "Unprocessable Content", "temperature_not_supported"
    detail = "This model alias does not accept a temperature"


class ExternalInferenceNotEnabledError(GatewayError):
    status, title, code = 403, "Forbidden", "external_inference_not_enabled"
    detail = (
        "This workspace is local-only. An owner or admin must enable external inference before "
        "content can be sent to an external model provider"
    )


class QualityModelsNotEnabledError(GatewayError):
    """A ``tier = "quality"`` route was named by a workspace that has not opted in (G2.12)."""

    status, title, code = 403, "Forbidden", "quality_models_not_enabled"
    detail = (
        "Quality models are not enabled for this workspace. An owner or admin must enable them "
        "before this model alias can be used"
    )


class QualityConcurrencyLimitedError(GatewayError):
    """G2.13: this workspace already has its quality-model requests in flight."""

    status, title, code = 429, "Too Many Requests", "quality_concurrency_limited"
    detail = (
        "This workspace already has the maximum number of quality-model requests in progress; "
        "try again when one finishes"
    )


class QualityQuotaExceededError(GatewayError):
    """G2.13: the workspace's daily quality-model request quota is used up (UTC day)."""

    status, title, code = 429, "Too Many Requests", "quality_quota_exceeded"
    detail = "This workspace has used its daily quota of quality-model requests"


class QualityLimiterUnavailableError(GatewayError):
    """G2.13: the quality-model limits can't be checked (Redis down): fail closed."""

    status, title, code = 503, "Service Unavailable", "quality_limiter_unavailable"
    detail = "Quality-model requests are temporarily unavailable; try again shortly"


class SystemInferenceRefusedError(GatewayError):
    """A task asked for a model call the system path does not allow (G3.5 follow-up, ADR-0040).

    Raised for a context that is not a task with an approved purpose, and for a route that is
    external or quality-tier. Never reaches a client: only tasks call the system path.
    """

    status, title, code = 403, "Forbidden", "system_inference_refused"
    detail = "This model route is not available to system tasks"


class ProviderNotConfiguredError(GatewayError):
    status, title, code = 503, "Service Unavailable", "provider_not_configured"
    detail = "The provider for this model alias is not configured"


class GatewaySaturatedError(GatewayError):
    status, title, code = 503, "Service Unavailable", "gateway_saturated"
    detail = "Too many model requests are in progress; try again shortly"


class ProviderRateLimitedResponseError(GatewayError):
    status, title, code = 429, "Too Many Requests", "provider_rate_limited"
    detail = "The model provider's rate limit was reached"


class UsageRecordingFailedError(GatewayError):
    """The provider answered, but the required usage event could not be written.

    The answer is withheld: a successful inference is never reported without its usage record.
    """

    status, title, code = 500, "Internal Server Error", "usage_recording_failed"
    detail = "The request could not be completed"


class ProviderFailedError(GatewayError):
    """Provider 4xx/5xx, a broken connection or an unusable answer."""


class ProviderUnreachableError(GatewayError):
    status, title, code = 502, "Bad Gateway", "provider_unreachable"
    detail = "The model provider could not be reached"


class WorkspaceQuotaExceededError(GatewayError):
    """The workspace used its daily model-request allowance (Phase 2, ADR-0041)."""

    status, title, code = 429, "Too Many Requests", "workspace_quota_exceeded"
    detail = "This workspace has used its model requests for today"


class WorkspaceQuotaUnavailableError(GatewayError):
    status, title, code = 503, "Service Unavailable", "quota_unavailable"
    detail = "The request limit cannot be checked right now; try again shortly"


class ProviderCircuitOpenError(GatewayError):
    """The provider failed repeatedly; requests are refused for a short cooldown (ADR-0041)."""

    status, title, code = 503, "Service Unavailable", "provider_circuit_open"
    detail = "The model provider is failing; try again shortly"


class ProviderTimeoutResponseError(GatewayError):
    status, title, code = 504, "Gateway Timeout", "provider_timeout"
    detail = "The model provider did not answer within the deadline"
