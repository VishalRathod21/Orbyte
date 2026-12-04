"""Agent definitions: templates, limits and tools, validated before storage (Phase 5, ADR-0044).

An agent is configuration, never code: one of the platform's templates with bounded parameters.
Every limit has a hard ceiling here, whatever a workspace asks for.
"""

from __future__ import annotations

from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nexus.modules.tools.registry import TOOL_REF_RE

TEMPLATES: Final = ("rag_qa", "tool_loop")
# Built-in tools (Phase 5). Phase 6 adds registered tools; an agent may only name tools that exist.
BUILTIN_TOOLS: Final = frozenset({"search_documents"})
MAX_STEPS: Final = 20
MAX_TOOL_CALLS: Final = 10
MAX_TIMEOUT_SECONDS: Final = 900


class AgentConfig(BaseModel):
    """Stored in ``agents.config``. Unknown keys are refused."""

    model_config = ConfigDict(extra="forbid")

    # A gateway alias; None = the deployment's default answer model. Agent runs use the gateway's
    # system path, so only local, standard-tier routes work (ADR-0040, ADR-0044).
    model: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,63}$")
    instructions: str = Field(default="", max_length=2000)
    max_steps: int = Field(default=8, ge=1, le=MAX_STEPS)
    max_tool_calls: int = Field(default=4, ge=0, le=MAX_TOOL_CALLS)
    timeout_seconds: int = Field(default=300, ge=10, le=MAX_TIMEOUT_SECONDS)
    max_output_tokens: int = Field(default=512, ge=16, le=4096)
    sources: int = Field(default=5, ge=1, le=10)
    tools: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("tools")
    @classmethod
    def _known_tools(cls, value: list[str]) -> list[str]:
        # Built-in names, or "tool:<id>" for a registered tool (Phase 6). Whether such a tool
        # exists and may be used is checked against the workspace when saved and when run.
        unknown = sorted(t for t in value if t not in BUILTIN_TOOLS and not TOOL_REF_RE.match(t))
        if unknown:
            raise ValueError(f"unknown tools: {unknown}")
        if len(set(value)) != len(value):
            raise ValueError("a tool is listed twice")
        return value

    @field_validator("instructions")
    @classmethod
    def _no_control_characters(cls, value: str) -> str:
        if any(ord(ch) < 32 and ch not in "\n\t" for ch in value):
            raise ValueError("instructions contain a control character")
        return value


Template = Literal["rag_qa", "tool_loop"]


def validate_for(template: str, config: AgentConfig) -> list[str]:
    """Template-specific problems (empty when the combination is valid)."""
    problems: list[str] = []
    if template == "rag_qa" and config.tools:
        problems.append("the rag_qa template uses no tools")
    if template == "tool_loop" and not config.tools:
        problems.append("the tool_loop template needs at least one tool")
    if template == "tool_loop" and config.max_tool_calls == 0:
        problems.append("the tool_loop template needs max_tool_calls of at least 1")
    return problems
