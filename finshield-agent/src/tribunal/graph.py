"""Tribunal fan-out, join, bounded retries, deadline, and fallback (FR-502..507)."""

import asyncio
import time
from typing import Literal

from opentelemetry import trace
from pydantic import ValidationError

from src.mcp.server import InvestigationMCPSession
from src.tribunal.agents.device import run_device_compromise_analyst
from src.tribunal.agents.explainer import run_explainer_agent
from src.tribunal.agents.reviewer import run_reviewer_agent
from src.tribunal.agents.social import run_social_engineering_analyst
from src.tribunal.harness import LLMHarness, ModelTier
from src.tribunal.nodes.fallback import fallback_explainer_node
from src.tribunal.nodes.finalize import finalize_node
from src.tribunal.nodes.input_guard import input_guard_node
from src.tribunal.nodes.load_context import load_context_node
from src.tribunal.nodes.output_guard import output_guard_node
from src.tribunal.nodes.verdict_merger import verdict_merger_node
from src.tribunal.protocols import HoldContextLoader, HoldServicePort, InvestigationRepository
from src.tribunal.state import AnalystFinding, InvestigationState, ReviewIssue, ReviewVerdict

_tracer = trace.get_tracer("finshield.tribunal.graph")

MAX_SPECIALIST_RETRIES = 2
DEFAULT_DEADLINE_SECONDS = 30.0

type SpecialistRole = Literal["social_engineering", "device_compromise"]


async def _run_specialist_safe(
    target: SpecialistRole,
    state: InvestigationState,
    *,
    harness: LLMHarness,
    mcp_session: InvestigationMCPSession,
    critique: list[ReviewIssue] | None,
    model_tier: ModelTier,
) -> tuple[AnalystFinding | None, ReviewIssue | None]:
    """Run one specialist; schema/value errors become a structured SCHEMA ReviewIssue (FR-505)."""
    try:
        if target == "social_engineering":
            finding = await run_social_engineering_analyst(
                state,
                harness=harness,
                mcp_session=mcp_session,
                critique=critique,
                model_tier=model_tier,
            )
        else:
            finding = await run_device_compromise_analyst(
                state,
                harness=harness,
                mcp_session=mcp_session,
                critique=critique,
                model_tier=model_tier,
            )
        return finding, None
    except ValueError as exc:
        return None, ReviewIssue(
            target_agent=target,
            kind="SCHEMA",
            detail=f"Specialist output failed validation: {exc}",
        )


async def _execute_llm_pipeline(
    state: InvestigationState,
    *,
    harness: LLMHarness,
    mcp_session: InvestigationMCPSession,
) -> InvestigationState:
    """Run fan-out, join, reviewer retry loop, verdict_merger, explainer, and output_guard."""
    # 3a & 3b. Parallel fan-out + explicit join (FR-502)
    with _tracer.start_as_current_span("tribunal.specialists_fanout"):
        async with asyncio.TaskGroup() as group:
            social_task = group.create_task(
                _run_specialist_safe(
                    "social_engineering",
                    state,
                    harness=harness,
                    mcp_session=mcp_session,
                    critique=None,
                    model_tier="light",
                )
            )
            device_task = group.create_task(
                _run_specialist_safe(
                    "device_compromise",
                    state,
                    harness=harness,
                    mcp_session=mcp_session,
                    critique=None,
                    model_tier="light",
                )
            )
        social_res, social_err = social_task.result()
        device_res, device_err = device_task.result()
    state = state.model_copy(update={"social": social_res, "device": device_res})

    # 4. Reviewer loop with per-specialist retry cap of 2 (FR-503, FR-505)
    attempts = dict(state.attempts)
    pending_schema_issues = [e for e in (social_err, device_err) if e is not None]

    while True:
        with _tracer.start_as_current_span("tribunal.reviewer"):
            if pending_schema_issues:
                verdict = ReviewVerdict(
                    passed=False,
                    issues=pending_schema_issues,
                    retry_targets=sorted({i.target_agent for i in pending_schema_issues}),
                )
                pending_schema_issues = []
            else:
                verdict = await run_reviewer_agent(
                    state, harness=harness, mcp_session=mcp_session
                )

        state = state.model_copy(update={"review": verdict})
        if verdict.passed:
            break

        targets: list[SpecialistRole] = list(dict.fromkeys(verdict.retry_targets)) or [
            "social_engineering",
            "device_compromise",
        ]
        # Check if any target has exhausted the max retry cap (2)
        if any(attempts.get(t, 0) >= MAX_SPECIALIST_RETRIES for t in targets):
            fb = fallback_explainer_node(state, escalated=True)
            return state.model_copy(update=fb)

        # Increment retry counters ONLY for flagged specialists and re-run them in parallel
        for t in targets:
            attempts[t] = attempts.get(t, 0) + 1
        state = state.model_copy(update={"attempts": attempts})

        issues_by_target: dict[SpecialistRole, list[ReviewIssue]] = {
            t: [i for i in verdict.issues if i.target_agent == t] for t in targets
        }
        async with asyncio.TaskGroup() as group:
            rerun_tasks = {
                target: group.create_task(
                    _run_specialist_safe(
                        target,
                        state,
                        harness=harness,
                        mcp_session=mcp_session,
                        critique=issues_by_target[target],
                        model_tier="strong",
                    )
                )
                for target in targets
            }

        updates: dict[str, object] = {}
        new_schema_issues: list[ReviewIssue] = []
        for target, task in rerun_tasks.items():
            finding, err = task.result()
            if target == "social_engineering":
                updates["social"] = finding
            else:
                updates["device"] = finding
            if err is not None:
                new_schema_issues.append(err)
        state = state.model_copy(update=updates)
        pending_schema_issues = new_schema_issues

    # 5. Deterministic verdict_merger (FR-409)
    with _tracer.start_as_current_span("tribunal.verdict_merger"):
        state = state.model_copy(update=verdict_merger_node(state))

    # 6. ExplainerAgent (LLM, no tools)
    with _tracer.start_as_current_span("tribunal.explainer"):
        try:
            brief = await run_explainer_agent(state, harness=harness)
        except ValidationError:
            fb = fallback_explainer_node(state, escalated=False)
            return state.model_copy(update=fb)
    state = state.model_copy(update={"brief": brief})

    # 7. Output guard (FR-804)
    with _tracer.start_as_current_span("tribunal.output_guard"):
        ok, _violations = output_guard_node(state)
        if not ok:
            fb = fallback_explainer_node(state, escalated=False)
            return state.model_copy(update=fb)

    return state.model_copy(update={"status": "COMPLETED"})


async def run_tribunal_graph(
    initial_state: InvestigationState,
    *,
    harness: LLMHarness,
    mcp_session: InvestigationMCPSession,
    context_loader: HoldContextLoader | None = None,
    hold_service: HoldServicePort | None = None,
    repo: InvestigationRepository | None = None,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
) -> InvestigationState:
    """Execute the full Tribunal graph with deterministic guards and a 30s hard deadline."""
    started = time.perf_counter()
    with _tracer.start_as_current_span("tribunal.run_investigation") as span:
        span.set_attribute("hold_id", initial_state.hold_id)
        span.set_attribute("investigation_id", initial_state.investigation_id)

        # 1. load_context (deterministic)
        with _tracer.start_as_current_span("tribunal.load_context"):
            state = initial_state.model_copy(
                update=await load_context_node(initial_state, loader=context_loader)
            )

        # 2. input_guard (deterministic)
        with _tracer.start_as_current_span("tribunal.input_guard"):
            state = state.model_copy(update=input_guard_node(state))

        # 3..7. LLM pipeline under 30s hard deadline; any timeout/breaker/error fails closed
        try:
            state = await asyncio.wait_for(
                _execute_llm_pipeline(state, harness=harness, mcp_session=mcp_session),
                timeout=deadline_seconds,
            )
        except Exception:
            fb = fallback_explainer_node(state, escalated=False)
            state = state.model_copy(update=fb)

        # 8. finalize (deterministic)
        duration_ms = (time.perf_counter() - started) * 1000.0
        token_usage = {
            "prompt_tokens": harness.metrics.prompt_tokens,
            "cached_tokens": harness.metrics.cached_tokens,
            "completion_tokens": harness.metrics.completion_tokens,
        }
        with _tracer.start_as_current_span("tribunal.finalize"):
            fin = await finalize_node(
                state,
                hold_service=hold_service,
                repo=repo,
                token_usage=token_usage,
                cost_usd=harness.metrics.total_cost_usd,
                duration_ms=duration_ms,
            )
            state = state.model_copy(update=fin)

        return state
