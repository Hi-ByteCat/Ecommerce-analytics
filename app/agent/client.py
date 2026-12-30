"""Embedded AnalyticsAgentClient for unit tests, offline evaluations, and the HTTP gateway.

Pure Harness layer: mirrors DeerFlowClient so offline eval and live API run the exact same code path.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path

from sqlalchemy.orm import Session

from .contracts import RoutingMode, RunBudget, TraceSink
from .middlewares import MiddlewareChain
from .runtime import AgentOrchestrator, EventRecord, LLMCompleter, RunSnapshot, StreamBridge
from .skills import SkillRegistry
from .tools import ToolRegistry
from .verifier import DeterministicVerifier


class AnalyticsAgentClient:
    """High-level embedded client driving the persistent AgentOrchestrator lifecycle."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        llm: LLMCompleter,
        *,
        registry: ToolRegistry | None = None,
        skill_registry: SkillRegistry | None = None,
        middleware_factory: Callable[[], MiddlewareChain] | None = None,
        verifier: DeterministicVerifier | None = None,
        stream_bridge: StreamBridge | None = None,
        trace_sink: TraceSink | None = None,
        artifact_root: Path | None = None,
        max_repair_rounds: int = 2,
    ) -> None:
        self.orchestrator = AgentOrchestrator(
            session_factory=session_factory,
            llm=llm,
            registry=registry,
            skill_registry=skill_registry,
            middleware_factory=middleware_factory,
            verifier=verifier,
            stream_bridge=stream_bridge,
            trace_sink=trace_sink,
            artifact_root=artifact_root,
            max_repair_rounds=max_repair_rounds,
        )

    @property
    def stream_bridge(self) -> StreamBridge:
        return self.orchestrator.stream_bridge

    def create_run(
        self,
        user_id: int,
        question: str,
        *,
        source_id: int | None = None,
        routing_mode: RoutingMode = 'staged_router',
        thread_id: str | None = None,
    ) -> RunSnapshot:
        return self.orchestrator.create_run(
            user_id=user_id,
            question=question,
            source_id=source_id,
            routing_mode=routing_mode,
            thread_id=thread_id,
        )

    async def run(
        self,
        user_id: int,
        question: str,
        *,
        source_id: int | None = None,
        routing_mode: RoutingMode = 'staged_router',
        thread_id: str | None = None,
        budget: RunBudget | None = None,
    ) -> RunSnapshot:
        created = self.create_run(
            user_id=user_id,
            question=question,
            source_id=source_id,
            routing_mode=routing_mode,
            thread_id=thread_id,
        )
        return await self.orchestrator.execute_run(created.id, user_id, budget=budget)

    async def execute_run(
        self,
        run_id: str,
        user_id: int,
        *,
        budget: RunBudget | None = None,
    ) -> RunSnapshot:
        return await self.orchestrator.execute_run(run_id, user_id, budget=budget)

    async def approve(
        self,
        run_id: str,
        approval_id: str,
        user_id: int,
        *,
        approve: bool = True,
        reason: str | None = None,
        budget: RunBudget | None = None,
    ) -> RunSnapshot:
        return await self.orchestrator.approve_and_resume(
            run_id=run_id,
            approval_id=approval_id,
            user_id=user_id,
            approve=approve,
            reason=reason,
            budget=budget,
        )

    def cancel(self, run_id: str, user_id: int, *, reason: str = '用户取消') -> RunSnapshot:
        return self.orchestrator.cancel_run(run_id, user_id, reason=reason)

    def get_run(self, run_id: str, user_id: int) -> RunSnapshot:
        return self.orchestrator.get_run(run_id, user_id)

    def list_runs(self, user_id: int, *, limit: int = 15) -> list[RunSnapshot]:
        return self.orchestrator.list_runs(user_id, limit=limit)

    def get_events(self, run_id: str, user_id: int, *, after_seq: int = 0) -> list[EventRecord]:
        return self.orchestrator.get_events(run_id, user_id, after_seq=after_seq)

    async def stream_events(self, run_id: str, user_id: int, *, after_seq: int = 0) -> AsyncIterator[EventRecord]:
        async for ev in self.orchestrator.stream_events(run_id, user_id, after_seq=after_seq):
            yield ev
