"""Consume exact-memory approval and persist through the same trusted repository."""

from __future__ import annotations

from collections.abc import Callable
from time import monotonic

from core.exact_memory_approval import (
    ExactMemoryApprovalEngine,
    ExactMemoryOperation,
    ExactMemoryProposal,
)
from core.exact_memory_repository import ExactMemoryPersistenceResult, ExactMemoryRepository
from core.memory_approval import DEFAULT_MAX_PENDING, InteractionSource, MemoryApprovalError


class ApprovedExactMemoryPersistence:
    """Own one approval engine bound to the repository used for all writes."""

    def __init__(
        self,
        repository: ExactMemoryRepository,
        *,
        clock: Callable[[], float] = monotonic,
        max_pending: int = DEFAULT_MAX_PENDING,
    ) -> None:
        if type(repository) is not ExactMemoryRepository:
            raise TypeError("an ExactMemoryRepository instance is required")
        self._repository = repository
        self._engine = ExactMemoryApprovalEngine(
            repository.lookup, clock=clock, max_pending=max_pending,
        )

    def propose(
        self,
        *,
        interaction_id: str,
        source: InteractionSource,
        operation: ExactMemoryOperation,
        memory_key: str,
        proposed_value: str | None = None,
    ) -> ExactMemoryProposal:
        return self._engine.propose(
            interaction_id=interaction_id, source=source, operation=operation,
            memory_key=memory_key, proposed_value=proposed_value,
        )

    def cancel(self, *, interaction_id: str, source: InteractionSource, command: str) -> ExactMemoryProposal:
        return self._engine.cancel(interaction_id=interaction_id, source=source, command=command)

    def cleanup_expired(self) -> int:
        return self._engine.cleanup_expired()

    def approve_and_persist(
        self, *, interaction_id: str, source: InteractionSource, command: str,
    ) -> ExactMemoryPersistenceResult:
        try:
            proposal = self._engine.approve(
                interaction_id=interaction_id, source=source, command=command,
            )
        except MemoryApprovalError:
            return ExactMemoryPersistenceResult("unauthorized")
        return self._repository._persist(proposal)
