"""Agents: definitions, starting and following runs (Phase 5, ADR-0044).

Authorization (the router checks the permission, the service enforces the rest):

* ``agents:read`` lists and reads agent definitions;
* ``agents:manage`` creates and changes them, and sees every run of the workspace;
* ``agents:run`` (with ``documents:read`` and ``chat:use``, checked by the router) starts a run.
  A member sees and cancels **their own** runs; a run of someone else is "not found".

User sessions only: an agent and a run record the person who created them. A run is executed by
a tenant task (``task.agent_run``), never in the request.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from pydantic import ValidationError

from nexus.core.logging import get_logger
from nexus.core.pagination import InvalidCursorError, decode_time_id_cursor, encode_cursor
from nexus.core.security.principal import Principal
from nexus.core.tenancy import TenantDatabase
from nexus.modules.admin.overview import policy_enabled
from nexus.modules.agents import repository as repo
from nexus.modules.agents.config import AgentConfig, validate_for
from nexus.modules.agents.errors import (
    AgentDisabledError,
    AgentError,
    AgentModelUnavailableError,
    AgentNameTakenError,
    AgentNotFoundError,
    AgentRunLimitError,
    AgentRunNotFoundError,
    AgentsDisabledByPolicyError,
    AgentsUnavailableError,
    AgentToolUnavailableError,
    IdempotencyKeyReusedError,
    InvalidAgentConfigError,
    RunEnqueueFailedError,
    UserSessionRequiredError,
)
from nexus.modules.approvals import repository as approvals_repo
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from nexus.modules.documents import repository as documents_repo
from nexus.modules.gateway import usage as gateway_usage
from nexus.modules.gateway.service import EXTERNAL_INFERENCE_SETTING, GatewayService
from nexus.modules.tools import registry as tool_registry
from nexus.modules.tools.servers import MCPServers

log = get_logger(__name__)

MANAGE: Final = "agents:manage"
MAX_AGENTS_LISTED: Final = 200
MAX_EVENTS_PAGE: Final = 500
# A running run whose worker has not reported for this long is presumed lost: a cancel ends it
# at once instead of waiting for a worker that may never come back.
STALE_HEARTBEAT: Final = timedelta(minutes=2)

Dispatch = Callable[[Principal, uuid.UUID], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RunPage:
    items: list[repo.RunRow]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class StartedRun:
    run: repo.RunRow
    created: bool  # False: an earlier request with the same idempotency key


class AgentService:
    def __init__(
        self,
        db: TenantDatabase,
        audit: AuditService,
        gateway: GatewayService | None,
        *,
        dispatch: Dispatch,
        retrieval_available: bool,
        default_model: str | None,
        max_active_runs: int,
        servers: MCPServers | None = None,
    ) -> None:
        self.db = db
        self.audit = audit
        self.gateway = gateway
        self._dispatch = dispatch
        self.retrieval_available = retrieval_available
        self.default_model = default_model
        self.max_active_runs = max_active_runs
        self.servers = servers or MCPServers()

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _user(principal: Principal) -> uuid.UUID:
        if principal.user_id is None:  # defence in depth: the routes admit user sessions only
            raise UserSessionRequiredError()
        return principal.user_id

    @staticmethod
    def _creator_filter(principal: Principal) -> uuid.UUID | None:
        """None for managers (every run); otherwise only the caller's own runs."""
        return None if principal.has(MANAGE) else principal.user_id

    def _check(self, template: str, config: dict[str, Any]) -> AgentConfig:
        try:
            parsed = AgentConfig.model_validate(config)
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(p) for p in first.get("loc", ())) or "config"
            raise InvalidAgentConfigError(f"{where}: {first.get('msg', 'invalid')}") from None
        problems = validate_for(template, parsed)
        if problems:
            raise InvalidAgentConfigError("; ".join(problems))
        self._check_model(parsed)
        return parsed

    async def _check_tools(self, session: Any, config: AgentConfig) -> None:
        """Phase 6: every named tool exists in this workspace and may be used now."""
        if all(t == tool_registry.BUILTIN for t in config.tools):
            return
        settings = await gateway_usage.tenant_settings(session)
        try:
            await tool_registry.resolve(
                session, config.tools, self.servers,
                external_ok=settings.get(EXTERNAL_INFERENCE_SETTING) is True,
                tools_ok=policy_enabled(settings, "tools_enabled"),
            )  # fmt: skip
        except tool_registry.ToolUnavailable as exc:
            raise AgentToolUnavailableError(
                f"A tool the agent names cannot be used: {exc.code}"
            ) from None

    def _check_model(self, config: AgentConfig) -> None:
        """The model must be a configured local, standard-tier route (the system path's rule)."""
        alias = config.model or self.default_model
        if self.gateway is None or alias is None:
            raise AgentModelUnavailableError()
        route = self.gateway.routes.get(alias)
        if route is None or route.external or route.quality:
            raise AgentModelUnavailableError()

    async def _audit(  # noqa: PLR0917 - the event's parts
        self, session: Any, principal: Principal, action: str, resource: tuple[str, uuid.UUID],
        meta: RequestMeta, details: dict[str, Any] | None = None,
    ) -> None:  # fmt: skip
        await self.audit.record(
            session,
            tenant_id=principal.tenant_id,
            meta=meta,
            event=AuditEvent(
                action, "success", principal.actor_type.value, actor_id=principal.actor_id,
                session_id=principal.session_id, resource_type=resource[0],
                resource_id=str(resource[1]), details=details or {},
            ),
        )  # fmt: skip

    # ------------------------------------------------------------------ agents

    async def create_agent(
        self,
        principal: Principal,
        *,
        name: str,
        description: str,
        template: str,
        config: dict[str, Any],
        meta: RequestMeta,
    ) -> repo.AgentRow:
        user = self._user(principal)
        parsed = self._check(template, config)
        async with self.db.scoped(principal.tenant_context()) as session:
            await self._check_tools(session, parsed)
            try:
                row = await repo.create_agent(
                    session, name=name, description=description, template=template,
                    config=parsed.model_dump(), created_by=user,
                )  # fmt: skip
            except repo.NameTaken:
                raise AgentNameTakenError() from None
            await self._audit(
                session, principal, "agent.created", ("agent", row.id), meta,
                {"template": template, "tools": parsed.tools},
            )  # fmt: skip
        return row

    async def list_agents(self, principal: Principal) -> list[repo.AgentRow]:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            return await repo.list_agents(session, limit=MAX_AGENTS_LISTED)

    async def get_agent(self, principal: Principal, agent_id: uuid.UUID) -> repo.AgentRow:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            row = await repo.get_agent(session, agent_id)
        if row is None:
            raise AgentNotFoundError()
        return row

    async def update_agent(
        self,
        principal: Principal,
        agent_id: uuid.UUID,
        *,
        name: str | None,
        description: str | None,
        config: dict[str, Any] | None,
        enabled: bool | None,
        meta: RequestMeta,
    ) -> repo.AgentRow:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            current = await repo.get_agent(session, agent_id)
            if current is None:
                raise AgentNotFoundError()
            new_config = current.config
            if config is not None:
                checked = self._check(current.template, config)
                await self._check_tools(session, checked)
                new_config = checked.model_dump()
            try:
                row = await repo.update_agent(
                    session, agent_id,
                    name=name if name is not None else current.name,
                    description=description if description is not None else current.description,
                    config=new_config,
                    enabled=enabled if enabled is not None else current.enabled,
                )  # fmt: skip
            except repo.NameTaken:
                raise AgentNameTakenError() from None
            if row is None:
                raise AgentNotFoundError()
            changed = sorted(
                k for k, v in
                (("name", name), ("description", description), ("config", config),
                 ("enabled", enabled))
                if v is not None
            )  # fmt: skip
            await self._audit(
                session, principal, "agent.updated", ("agent", agent_id), meta,
                {"changed": changed, "version": row.version, "enabled": row.enabled},
            )  # fmt: skip
        return row

    # ------------------------------------------------------------------ runs

    async def start_run(
        self,
        principal: Principal,
        agent_id: uuid.UUID,
        *,
        input_text: str,
        idempotency_key: str | None,
        meta: RequestMeta,
    ) -> StartedRun:
        user = self._user(principal)
        if not self.retrieval_available or self.gateway is None:
            raise AgentsUnavailableError()
        async with self.db.scoped(principal.tenant_context()) as session:
            agent = await repo.get_agent(session, agent_id)
            if agent is None:
                raise AgentNotFoundError()
            # Serialises this workspace's starts: the active-run limit and the idempotency key
            # are checked and the run inserted with no concurrent start in between.
            active = await repo.lock_run_starts(session)
            earlier = (
                await repo.run_by_key(session, agent_id, idempotency_key)
                if idempotency_key is not None
                else None
            )
            if earlier is not None:
                if earlier.input != input_text or earlier.created_by != user:
                    raise IdempotencyKeyReusedError()
                started = StartedRun(earlier, created=False)
            else:
                started = StartedRun(
                    await self._new_run(
                        session, principal, agent, input_text, idempotency_key, active, meta
                    ),
                    created=True,
                )
        # Published after the commit (plan §2.3). A replay of a still-queued run publishes again:
        # the task claims a run only once, so a duplicate message is harmless.
        if started.run.status == "queued":
            try:
                await self._dispatch(principal, started.run.id)
            except AgentError:
                raise
            except Exception as exc:
                log.error("agent_run_enqueue_failed", exc_type=type(exc).__name__)
                raise RunEnqueueFailedError() from None
        return started

    async def _new_run(  # noqa: PLR0917 - the start's inputs
        self,
        session: Any,
        principal: Principal,
        agent: repo.AgentRow,
        input_text: str,
        idempotency_key: str | None,
        active: int,
        meta: RequestMeta,
    ) -> repo.RunRow:
        if not agent.enabled:
            raise AgentDisabledError()
        try:
            config = AgentConfig.model_validate(agent.config)
        except ValidationError:
            raise InvalidAgentConfigError() from None
        if not policy_enabled(await gateway_usage.tenant_settings(session), "agents_enabled"):
            raise AgentsDisabledByPolicyError()
        self._check_model(config)
        await self._check_tools(session, config)
        if active >= self.max_active_runs:
            raise AgentRunLimitError()
        assert principal.user_id is not None  # noqa: S101 - checked by _user
        run = await repo.insert_run(
            session, agent_id=agent.id, agent_version=agent.version, input_text=input_text,
            idempotency_key=idempotency_key, created_by=principal.user_id,
        )  # fmt: skip
        await self._audit(
            session, principal, "agent.run_started", ("agent_run", run.id), meta,
            {"agent_id": str(agent.id), "agent_version": agent.version},
        )  # fmt: skip
        return run

    async def citation_states(
        self, principal: Principal, runs: Sequence[repo.RunRow]
    ) -> dict[str, str]:
        """Milestone 4 (E-1): whether each document the runs' answers cited is still available
        (deleted, quarantined, or not visible in this workspace)."""
        ids = [
            i for run in runs
            for i in documents_repo.cited_document_ids((run.output or {}).get("citations"))
        ]  # fmt: skip
        if not ids:
            return {}
        async with self.db.scoped(principal.tenant_context()) as session:
            return await documents_repo.citation_states(session, ids)

    async def get_run(self, principal: Principal, run_id: uuid.UUID) -> repo.RunRow:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            row = await repo.get_run(session, run_id, creator=self._creator_filter(principal))
        if row is None:
            raise AgentRunNotFoundError()
        return row

    async def list_runs(
        self, principal: Principal, *, agent_id: uuid.UUID | None, limit: int,
        cursor: str | None,
    ) -> RunPage:  # fmt: skip
        self._user(principal)
        try:
            after = decode_time_id_cursor(cursor) if cursor else None
        except InvalidCursorError:
            raise AgentError("The cursor is invalid", code="invalid_cursor") from None
        async with self.db.scoped(principal.tenant_context()) as session:
            rows = await repo.list_runs(
                session, agent_id=agent_id, creator=self._creator_filter(principal),
                limit=limit + 1, after=after,
            )  # fmt: skip
        items = rows[:limit]
        more = len(rows) > limit
        next_cursor = (
            encode_cursor(items[-1].created_at.isoformat(), str(items[-1].id))
            if more and items
            else None
        )
        return RunPage(items, next_cursor)

    async def cancel_run(
        self, principal: Principal, run_id: uuid.UUID, *, meta: RequestMeta
    ) -> repo.RunRow:
        """Request cancellation. A queued run (or a running one whose worker is gone) ends now;
        a running one stops before its next step. Cancelling a finished run changes nothing."""
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            visible = await repo.get_run(session, run_id, creator=self._creator_filter(principal))
            if visible is None:
                raise AgentRunNotFoundError()
            locked = await repo.lock_run(session, run_id)
            assert locked is not None  # noqa: S101 - visible above, in the same transaction
            run = locked.run
            if run.finished:
                return run
            await repo.request_cancel(session, run_id)
            now = datetime.now(UTC)
            stale = run.status == "running" and (
                run.heartbeat_at is None
                or now - run.heartbeat_at > STALE_HEARTBEAT
                or (run.deadline_at is not None and now > run.deadline_at + STALE_HEARTBEAT)
            )
            if run.status in ("queued", "awaiting_approval") or stale:
                # Phase 7: a pending approval for this run ends with it.
                pending = await approvals_repo.pending_for_run(session, run_id)
                if pending is not None:
                    await approvals_repo.end(session, pending, "cancelled")
                await repo.set_status(session, run_id, "cancelled")
                await repo.add_event(
                    session, run_id, "finished",
                    {"status": "cancelled", "error_code": None, "steps": run.step_count},
                )  # fmt: skip
                # Milestone 2.2: tool results leave the approvals with the run (the outcome stays).
                await approvals_repo.clear_results(session, run_id)
            await self._audit(
                session, principal, "agent.run_cancelled", ("agent_run", run_id), meta,
                {"status_before": run.status},
            )  # fmt: skip
            refreshed = await repo.get_run(session, run_id, creator=None)
        assert refreshed is not None  # noqa: S101 - the same transaction just read it
        return refreshed

    async def events(
        self, principal: Principal, run_id: uuid.UUID, *, after: int, limit: int
    ) -> tuple[repo.RunRow, list[repo.EventRow]]:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            run = await repo.get_run(session, run_id, creator=self._creator_filter(principal))
            if run is None:
                raise AgentRunNotFoundError()
            rows = await repo.events(
                session, run_id, after=after, limit=min(limit, MAX_EVENTS_PAGE)
            )
        return run, rows
