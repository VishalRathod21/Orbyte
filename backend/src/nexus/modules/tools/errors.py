"""Problem types of the tools API (Phase 6, ADR-0045)."""

from __future__ import annotations

from typing import ClassVar


class ToolError(Exception):
    status: ClassVar[int] = 400
    title: ClassVar[str] = "Bad Request"
    code: str = "invalid_tool_request"
    detail: ClassVar[str] = "The request could not be processed"

    def __init__(self, detail: str | None = None, *, code: str | None = None) -> None:
        super().__init__(code or type(self).code)
        self.message = detail or self.detail
        if code is not None:
            self.code = code


class ToolServerNotFoundError(ToolError):
    status, title, code = 404, "Not Found", "tool_server_not_found"
    detail = "No tool server with this name is configured"


class ToolNotFoundError(ToolError):
    status, title, code = 404, "Not Found", "tool_not_found"
    detail = "The tool does not exist"


class ToolAlreadyRegisteredError(ToolError):
    status, title, code = 409, "Conflict", "tool_already_registered"
    detail = "This tool is already registered in the workspace"


class UnsupportedToolSchemaError(ToolError):
    status, title, code = 422, "Unprocessable Content", "unsupported_tool_schema"
    detail = "The tool's argument schema uses features Nexus does not validate"


class ExternalToolsNotEnabledError(ToolError):
    status, title, code = 403, "Forbidden", "external_tools_not_enabled"
    detail = (
        "This tool server is operated outside the deployment; the workspace has not enabled "
        "external processing"
    )


class ToolsDisabledByPolicyError(ToolError):
    status, title, code = 403, "Forbidden", "tools_disabled_by_policy"
    detail = "Registered tools are switched off for this workspace"


class ToolServerError(ToolError):
    status, title, code = 502, "Bad Gateway", "tool_server_error"
    detail = "The tool server did not answer correctly"


class UserSessionRequiredError(ToolError):
    status, title, code = 403, "Forbidden", "user_session_required"
    detail = "Tools are managed by signed-in users"
