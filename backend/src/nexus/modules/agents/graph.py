"""A small, bounded graph executor for agent runs (Phase 5, ADR-0044).

A graph is a set of named nodes and a start node. A node is an async function that receives the
run's state (a JSON-serialisable ``dict``) and a context, may change the state, and returns the
name of the next node or ``END``. The executor:

* runs at most ``max_steps`` node executions (no infinite loops: a cycle simply runs out of steps,
  and the run fails with ``step_limit``);
* stops at the run's wall-clock deadline (``timed_out``), checked before every step and enforced
  around each node with ``asyncio.timeout``;
* checks for a cancellation request before every step (``cancelled``);
* after every node, hands the new state and the next node to ``checkpoint`` so a run interrupted
  by a worker crash resumes at the next node instead of starting over;
* reports every step through ``emit`` (node name, outcome, duration; never document text).

It knows nothing about models, tools or storage: templates build graphs, the task supplies the
callbacks. The shape (state dict, named nodes, conditional next-node, checkpoint per step) matches
LangGraph's, so a template could move to LangGraph later without changing what is stored.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol

END: Final = "__end__"
State = dict[str, Any]


class NodeContext(Protocol):
    """What a node may use; supplied by the task (model calls, tools, limits)."""

    async def emit(self, event: str, payload: Mapping[str, Any]) -> None: ...


Node = Callable[[State, Any], Awaitable[str]]


class RunStopped(Exception):  # noqa: N818 - control flow, carries the final status
    def __init__(self, status: str, code: str | None = None) -> None:
        super().__init__(code or status)
        self.status = status  # "failed" | "timed_out" | "cancelled"
        self.code = code


class RunSuperseded(Exception):  # noqa: N818 - control flow, like RunStopped
    """The run is no longer running for this executor: another one finished or paused it while
    they overlapped (MW-1). Deliberately NOT a RunStopped: nothing more is written and the run's
    status is left exactly as the other executor set it."""


class ApprovalRequired(RunStopped):
    """A node needs a human decision before it can continue (Phase 7). The run pauses with
    its state; the node runs again, with the decision, when the run resumes."""

    def __init__(self, tool: Any, arguments: dict[str, Any]) -> None:
        super().__init__("awaiting_approval")
        self.tool = tool
        self.arguments = arguments


@dataclass(frozen=True, slots=True)
class Graph:
    nodes: Mapping[str, Node]
    start: str

    def __post_init__(self) -> None:
        if self.start not in self.nodes:
            raise ValueError(f"unknown start node {self.start!r}")


@dataclass(frozen=True, slots=True)
class Limits:
    max_steps: int
    deadline: float  # time.monotonic() value


@dataclass(slots=True)
class Progress:
    node: str
    steps: int
    state: State


async def execute(
    graph: Graph,
    progress: Progress,
    context: Any,
    *,
    limits: Limits,
    cancelled: Callable[[], Awaitable[bool]],
    checkpoint: Callable[[Progress], Awaitable[None]],
    clock: Callable[[], float] = time.monotonic,
) -> State:
    """Run from ``progress`` (a fresh start or a checkpoint) to ``END``. Raises RunStopped."""
    while progress.node != END:
        if await cancelled():
            raise RunStopped("cancelled")
        remaining = limits.deadline - clock()
        if remaining <= 0:
            raise RunStopped("timed_out", "deadline")
        if progress.steps >= limits.max_steps:
            raise RunStopped("failed", "step_limit")
        node = graph.nodes.get(progress.node)
        if node is None:
            raise RunStopped("failed", "unknown_node")
        started = clock()
        try:
            async with asyncio.timeout(remaining):
                next_node = await node(progress.state, context)
        except TimeoutError:
            raise RunStopped("timed_out", "deadline") from None
        if next_node != END and next_node not in graph.nodes:
            raise RunStopped("failed", "unknown_node")
        await context.emit(
            "step",
            {
                "node": progress.node,
                "next": next_node,
                "step": progress.steps + 1,
                "duration_ms": round((clock() - started) * 1000),
            },
        )
        progress = Progress(next_node, progress.steps + 1, progress.state)
        await checkpoint(progress)
    return progress.state
