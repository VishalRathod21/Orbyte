"""Problem types of the agents API (Phase 5, ADR-0044)."""

from __future__ import annotations

from typing import ClassVar


class AgentError(Exception):
    status: ClassVar[int] = 400
    title: ClassVar[str] = "Bad Request"
    code: str = "invalid_agent_request"
    detail: ClassVar[str] = "The request could not be processed"
    retry_after: int | None = None

    def __init__(self, detail: str | None = None, *, code: str | None = None) -> None:
        super().__init__(code or type(self).code)
        self.message = detail or self.detail
        if code is not None:
            self.code = code


class AgentNotFoundError(AgentError):
    status, title, code = 404, "Not Found", "agent_not_found"
    detail = "The agent does not exist"


class AgentRunNotFoundError(AgentError):
    status, title, code = 404, "Not Found", "agent_run_not_found"
    detail = "The run does not exist"


class InvalidAgentConfigError(AgentError):
    status, title, code = 422, "Unprocessable Content", "invalid_agent_config"
    detail = "The agent configuration is invalid"


class AgentNameTakenError(AgentError):
    status, title, code = 409, "Conflict", "agent_name_taken"
    detail = "Another agent in this workspace has that name"


class AgentDisabledError(AgentError):
    status, title, code = 409, "Conflict", "agent_disabled"
    detail = "The agent is disabled"


class AgentModelUnavailableError(AgentError):
    status, title, code = 409, "Conflict", "agent_model_unavailable"
    detail = (
        "The agent's model is not available for agent runs: it must be a configured local, "
        "standard-tier model"
    )


class AgentToolUnavailableError(AgentError):
    status, title, code = 409, "Conflict", "agent_tool_unavailable"
    detail = "A tool the agent names cannot be used by this workspace"


class AgentsUnavailableError(AgentError):
    status, title, code = 503, "Service Unavailable", "agents_unavailable"
    detail = "Agent runs are not available: document search or the model gateway is not configured"


class AgentsDisabledByPolicyError(AgentError):
    status, title, code = 403, "Forbidden", "agents_disabled_by_policy"
    detail = "Agent runs are switched off for this workspace"


class AgentRunLimitError(AgentError):
    status, title, code = 429, "Too Many Requests", "agent_run_limit"
    detail = "This workspace already has the maximum number of active agent runs"
    retry_after = 30


class IdempotencyKeyReusedError(AgentError):
    status, title, code = 409, "Conflict", "idempotency_key_reused"
    detail = "This idempotency key was already used for a run with a different input"


class RunEnqueueFailedError(AgentError):
    status, title, code = 503, "Service Unavailable", "agent_run_enqueue_failed"
    detail = (
        "The run was recorded but could not be queued; retry with the same idempotency key, or "
        "cancel it"
    )
    retry_after = 5


class RunAlreadyFinishedError(AgentError):
    status, title, code = 409, "Conflict", "agent_run_finished"
    detail = "The run has already finished"


class UserSessionRequiredError(AgentError):
    status, title, code = 403, "Forbidden", "user_session_required"
    detail = "Agents are managed and run by signed-in users"
