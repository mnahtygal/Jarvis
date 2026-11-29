"""Brain v2 request orchestration.

Phase 12 adds a bounded Developer Agent bridge before the unchanged router used
by all non-developer requests.
"""

from __future__ import annotations

import logging
import re
import time
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from typing import Any

from core.brain_request_context import (
    BrainRequestContext,
    reset_active_request_context,
    set_active_request_context,
)
from core.brain_status_v2 import (
    BRAIN_VERSION,
    publish_brain_v2_failure,
    publish_brain_v2_status,
)
from core.developer_bridge import (
    DEVELOPER_CONFIRMATION_REQUIRED,
    DeveloperBridgeResult,
    enforce_developer_result_truthfulness,
    execute_developer_request,
    invalidate_pending_developer_action,
    PLANNING_ONLY_NOTICE,
)
from core.execution_strategy import (
    ExecutionStrategy,
    determine_execution_strategy,
)
from core.memory_authorization_policy import MEMORY_CORRECTION, remove_unsupported_memory_claims
from core.memory_decision import MemoryDecision, MemoryType, decide_memory
from core.memory_observability import (
    begin_memory_retrieval_diagnostics,
    get_memory_retrieval_diagnostics,
    reset_memory_retrieval_diagnostics,
)
from core.memory_persistence import (
    MemoryPersistenceResult,
    memory_capture_result,
)
from core.planner import PlanResult, analyze_plan
from core.plan_validator import PlanValidationResult, validate_plan
from core.request_classifier import ContextPolicy, RequestIntent, classify_request
from core.result_evaluator import (
    EvaluationResult,
    evaluate_developer_result,
    evaluate_response,
)
from core.router import route
from core.route_trace import (
    begin_route_trace,
    get_actual_route,
    reset_route_trace,
    set_actual_route,
)


logger = logging.getLogger(__name__)

@dataclass
class BrainResult:
    """Structured result returned by the Brain v2 orchestration layer."""

    response: str
    route_type: str = "legacy_router"
    intent: RequestIntent | None = None
    context_policy: ContextPolicy | None = None
    execution_strategy: ExecutionStrategy | None = None
    evaluation: EvaluationResult | None = None
    memory_decision: MemoryDecision | None = None
    memory_persisted: bool = False
    memory_persistence_target: str = "none"
    memory_persistence_status: str = "not_applicable"
    plan: PlanResult | None = None
    requires_plan: bool = False
    plan_step_count: int = 0
    plan_categories: tuple[str, ...] = ()
    planner_confidence: float = 0.0
    plan_validation: PlanValidationResult | None = None
    plan_valid: bool = True
    plan_validation_status: str = "not_required"
    unsupported_plan_categories: tuple[str, ...] = ()
    plan_capabilities: tuple[str, ...] = ()
    unsupported_plan_capabilities: tuple[str, ...] = ()
    plan_execution_ready: bool = False
    unresolved_plan_steps: int = 0
    actual_route: str | None = None
    developer_result: DeveloperBridgeResult | None = None
    developer_status: str | None = None
    developer_capability_id: str | None = None
    developer_tool_invoked: bool = False
    developer_tool_success: bool | None = None
    developer_error_code: str | None = None
    developer_argument_summary: tuple[str, ...] = ()
    used_llm: bool | None = None
    approval_kind: str = "none"
    approval_pending: bool = False
    pending_action_id: str | None = None
    inspected_paths: tuple[str, ...] = ()
    uninspected_paths: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict, repr=False)


_EXECUTABLE_APPROVAL_LANGUAGE = re.compile(
    r"(?:reply(?:\s+exactly)?\s+['\"]?approve|"
    r"request(?:ing)?\s+(?:explicit\s+)?approval|"
    r"approval\s+to\s+(?:proceed|continue|implement|execute|make)|"
    r"would\s+you\s+like\s+me\s+to\s+continue)",
    re.I,
)

_RETENTION_NOTE = "Memory status: This turn did not save or update long-term memory."


def _enforce_conversational_approval_truthfulness(response: str) -> str:
    """Make conversational approval language explicitly non-authorizing."""

    if not isinstance(response, str) or _EXECUTABLE_APPROVAL_LANGUAGE.search(response) is None:
        return response
    return PLANNING_ONLY_NOTICE


def process_request(command: str) -> BrainResult:
    """Process a command through the existing router.

    Developer requests use the bounded bridge. The existing router still
    executes every non-developer request exactly once. Any unrelated request
    invalidates a pending mutation before normal routing.
    """

    if not isinstance(command, str):
        raise TypeError("command must be a string")

    normalized_command = command.strip()
    started_at = time.perf_counter()
    classifier_started = time.perf_counter()
    classification = classify_request(normalized_command)
    classifier_ms = (time.perf_counter() - classifier_started) * 1000
    if classification.intent is not RequestIntent.DEVELOPER:
        invalidate_pending_developer_action()
    execution_strategy = determine_execution_strategy(classification)
    memory_decision = decide_memory(normalized_command, classification)
    plan = analyze_plan(normalized_command)
    plan_validation = validate_plan(plan)
    plan_categories = tuple(step.category for step in plan.steps)
    request_context = BrainRequestContext(
        context_policy=classification.context_policy,
    )
    trace_token = begin_route_trace()
    context_token = set_active_request_context(request_context)
    memory_diagnostics_token = begin_memory_retrieval_diagnostics(
        semantic_memory_permitted=(
            classification.context_policy.use_semantic_memory
        )
    )
    developer_result: DeveloperBridgeResult | None = None
    confirmation_ms = 0.0
    memory_retrieval_diagnostics = None
    memory_claim_corrected = False

    try:
        if classification.intent is RequestIntent.DEVELOPER:
            developer_request = classification.developer_request
            if developer_request is None:
                raise RuntimeError("developer classification is missing a request")
            developer_started = time.perf_counter()
            developer_result = execute_developer_request(developer_request)
            developer_elapsed_ms = (
                time.perf_counter() - developer_started
            ) * 1000
            if developer_result.status == DEVELOPER_CONFIRMATION_REQUIRED:
                confirmation_ms = developer_elapsed_ms
            developer_result = enforce_developer_result_truthfulness(
                developer_result
            )
            if developer_result.approval_kind == "planning":
                set_actual_route("developer_planning")
            elif developer_result.tool_invoked:
                set_actual_route("developer_tool")
            elif developer_result.status in {
                DEVELOPER_CONFIRMATION_REQUIRED,
                "cancelled",
            }:
                set_actual_route("developer_confirmation")
            else:
                set_actual_route("developer_unsupported")
            response = developer_result.response
        else:
            response = route(normalized_command)
            if get_actual_route() == "llm_fallback" and isinstance(response, str):
                response, memory_claim_corrected = remove_unsupported_memory_claims(response)
            response = _enforce_conversational_approval_truthfulness(response)
            if memory_claim_corrected:
                response = f"{response}\n\n{MEMORY_CORRECTION}" if response else MEMORY_CORRECTION
        actual_route = get_actual_route()
        with suppress(Exception):
            snapshot = get_memory_retrieval_diagnostics()
            if snapshot is not None:
                memory_retrieval_diagnostics = snapshot.to_safe_dict()
    except Exception:
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        policy = classification.context_policy
        publish_brain_v2_failure(
            actual_route=get_actual_route(),
            intent=classification.intent.value,
            execution_strategy=execution_strategy.value,
            context_sources=(
                source
                for enabled, source in (
                    (policy.use_exact_memory, "exact_memory"),
                    (policy.use_semantic_memory, "semantic_memory"),
                    (policy.use_recent_history, "recent_history"),
                    (policy.use_last_topic, "last_topic"),
                )
                if enabled
            ),
            memory_should_store=memory_decision.should_store,
            memory_type=memory_decision.memory_type.value,
            memory_confidence=memory_decision.confidence,
            requires_plan=plan.requires_plan,
            plan_step_count=len(plan.steps),
            plan_categories=plan_categories,
            planner_confidence=plan.confidence,
            plan_valid=plan_validation.valid,
            plan_validation_status=plan_validation.status,
            unsupported_plan_categories=plan_validation.unsupported_categories,
            plan_capabilities=plan_validation.capabilities_resolved,
            unsupported_plan_capabilities=(
                plan_validation.unsupported_capabilities
            ),
            plan_execution_ready=plan_validation.execution_ready,
            unresolved_plan_steps=plan_validation.unresolved_step_count,
            processing_ms=elapsed_ms,
        )
        logger.exception("Brain v2 request execution failed")
        raise
    finally:
        reset_route_trace(trace_token)
        reset_memory_retrieval_diagnostics(memory_diagnostics_token)
        reset_active_request_context(context_token)

    processing_ms = (time.perf_counter() - started_at) * 1000
    evaluation = (
        evaluate_developer_result(developer_result)
        if developer_result is not None
        else evaluate_response(response)
    )
    if developer_result is not None or not (
        evaluation.success and evaluation.quality == "good"
    ):
        persistence_result = MemoryPersistenceResult(
            False, "none", "skipped", "request evaluation was not successful",
        )
    elif actual_route == "memory_authorization_required":
        persistence_result = MemoryPersistenceResult(
            False, "none", "approval_required", "trusted authorization required",
        )
    else:
        persistence_result = memory_capture_result(memory_decision)
    if (
        actual_route == "llm_fallback"
        and not memory_claim_corrected
        and persistence_result.status == "approval_required"
        and memory_decision.memory_type in {MemoryType.EXACT_FACT, MemoryType.PREFERENCE}
    ):
        response = f"{response}\n\n{_RETENTION_NOTE}"
    policy = classification.context_policy
    context_sources = [
        source
        for enabled, source in (
            (policy.use_exact_memory, "exact_memory"),
            (policy.use_semantic_memory, "semantic_memory"),
            (policy.use_recent_history, "recent_history"),
            (policy.use_last_topic, "last_topic"),
        )
        if enabled
    ]
    metadata = {
        "command_length": len(normalized_command),
        "route_type": (
            "developer_bridge" if developer_result is not None else "legacy_router"
        ),
        "intent": classification.intent.value,
        "context_policy": asdict(classification.context_policy),
        "context_sources": context_sources,
        "execution_strategy": execution_strategy.value,
        "evaluation": asdict(evaluation),
        "memory_decision": {
            "should_store": memory_decision.should_store,
            "memory_type": memory_decision.memory_type.value,
            "confidence": memory_decision.confidence,
            "reason": memory_decision.reason,
        },
        "should_store_memory": memory_decision.should_store,
        "memory_type": memory_decision.memory_type.value,
        "memory_confidence": memory_decision.confidence,
        "memory_persistence": {
            "persisted": persistence_result.persisted,
            "target": persistence_result.target,
            "status": persistence_result.status,
            "reason": persistence_result.reason,
        },
        "memory_persisted": persistence_result.persisted,
        "memory_persistence_target": persistence_result.target,
        "memory_persistence_status": persistence_result.status,
        "semantic_memory_retrieval": memory_retrieval_diagnostics,
        "requires_plan": plan.requires_plan,
        "plan_step_count": len(plan.steps),
        "plan_categories": list(plan_categories),
        "planner_confidence": plan.confidence,
        "plan_valid": plan_validation.valid,
        "plan_validation_status": plan_validation.status,
        "unsupported_plan_categories": list(
            plan_validation.unsupported_categories
        ),
        "plan_capabilities": list(plan_validation.capabilities_resolved),
        "unsupported_plan_capabilities": list(
            plan_validation.unsupported_capabilities
        ),
        "plan_execution_ready": plan_validation.execution_ready,
        "unresolved_plan_steps": plan_validation.unresolved_step_count,
        "actual_route": actual_route,
        "classifier_ms": classifier_ms,
        "developer_recognition_ms": classification.developer_recognition_ms,
        "confirmation_ms": confirmation_ms,
        "llm_called": bool(
            actual_route == "llm_fallback"
            or (developer_result and developer_result.model_invoked)
        ),
        "final_route": actual_route,
        "final_status": developer_result.status if developer_result else None,
        "approval_matched": bool(
            developer_result
            and classification.developer_request
            and classification.developer_request.mode == "approval"
        ),
        "approval_kind": (
            developer_result.approval_kind if developer_result else "none"
        ),
        "approval_pending": bool(
            developer_result and developer_result.approval_pending
        ),
        "pending_action_id": (
            developer_result.pending_action_id if developer_result else None
        ),
        "llm_fallback_used": actual_route == "llm_fallback",
        "developer": {
            "status": developer_result.status if developer_result else None,
            "capability_id": (
                developer_result.capability_id if developer_result else None
            ),
            "tool_invoked": (
                developer_result.tool_invoked if developer_result else False
            ),
            "tool_success": (
                developer_result.tool_success if developer_result else None
            ),
            "error_code": (
                developer_result.error_code if developer_result else None
            ),
            "safe_argument_summary": list(
                developer_result.safe_argument_summary if developer_result else ()
            ),
            "verification_kind": (
                developer_result.verification_kind if developer_result else None
            ),
            "repair_count": (
                developer_result.repair_count if developer_result else None
            ),
            "verification_count": (
                developer_result.verification_count if developer_result else None
            ),
            "final_state": (
                developer_result.final_state if developer_result else None
            ),
            "inspected_paths": list(
                developer_result.inspected_paths if developer_result else ()
            ),
            "uninspected_paths": list(
                developer_result.uninspected_paths if developer_result else ()
            ),
        },
        "processing_ms": processing_ms,
    }
    logger.debug(
        "Brain v2 request completed intent=%s strategy=%s route=%s "
        "developer_status=%s approval_matched=%s invoked=%s llm_called=%s "
        "classifier_ms=%.2f developer_recognition_ms=%.2f confirmation_ms=%.2f "
        "llm_fallback=%s "
        "quality=%s processing_ms=%.2f",
        metadata["intent"],
        metadata["execution_strategy"],
        actual_route,
        developer_result.status if developer_result else None,
        metadata["approval_matched"],
        developer_result.tool_invoked if developer_result else False,
        metadata["llm_called"],
        classifier_ms,
        classification.developer_recognition_ms,
        confirmation_ms,
        metadata["llm_fallback_used"],
        metadata["evaluation"]["quality"],
        processing_ms,
    )

    result = BrainResult(
        response=response,
        route_type=(
            "developer_bridge" if developer_result is not None else "legacy_router"
        ),
        intent=classification.intent,
        context_policy=classification.context_policy,
        execution_strategy=execution_strategy,
        evaluation=evaluation,
        memory_decision=memory_decision,
        memory_persisted=persistence_result.persisted,
        memory_persistence_target=persistence_result.target,
        memory_persistence_status=persistence_result.status,
        plan=plan,
        requires_plan=plan.requires_plan,
        plan_step_count=len(plan.steps),
        plan_categories=plan_categories,
        planner_confidence=plan.confidence,
        plan_validation=plan_validation,
        plan_valid=plan_validation.valid,
        plan_validation_status=plan_validation.status,
        unsupported_plan_categories=plan_validation.unsupported_categories,
        plan_capabilities=plan_validation.capabilities_resolved,
        unsupported_plan_capabilities=plan_validation.unsupported_capabilities,
        plan_execution_ready=plan_validation.execution_ready,
        unresolved_plan_steps=plan_validation.unresolved_step_count,
        actual_route=actual_route,
        developer_result=developer_result,
        developer_status=developer_result.status if developer_result else None,
        developer_capability_id=(
            developer_result.capability_id if developer_result else None
        ),
        developer_tool_invoked=(
            developer_result.tool_invoked if developer_result else False
        ),
        developer_tool_success=(
            developer_result.tool_success if developer_result else None
        ),
        developer_error_code=(
            developer_result.error_code if developer_result else None
        ),
        developer_argument_summary=(
            developer_result.safe_argument_summary if developer_result else ()
        ),
        used_llm=bool(
            actual_route == "llm_fallback"
            or (developer_result and developer_result.model_invoked)
        ),
        approval_kind=(
            developer_result.approval_kind if developer_result else "none"
        ),
        approval_pending=bool(
            developer_result and developer_result.approval_pending
        ),
        pending_action_id=(
            developer_result.pending_action_id if developer_result else None
        ),
        inspected_paths=(
            developer_result.inspected_paths if developer_result else ()
        ),
        uninspected_paths=(
            developer_result.uninspected_paths if developer_result else ()
        ),
        metadata=metadata,
    )
    publish_brain_v2_status(result)
    return result
