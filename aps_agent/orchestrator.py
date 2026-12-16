"""In-process orchestrator: the "agent" of SchedAgent.

It does three things and nothing else:

1. validate the structured :class:`InsertRequest`;
2. dispatch the three deterministic reroute strategies;
3. render each :class:`InsertResult` into planner-readable text.

It does not do numeric calculation itself, does not call an LLM, and can be
tested without network, MCP or an API key.
"""

from __future__ import annotations

from typing import Literal

from .config import Weights, load_weights
from .explain import render_plan
from .insert_reroute import InsertResult, run as reroute_run
from .models import InsertPlan, InsertRequest, ScheduleResult

Strategy = Literal["urgent", "high_priority", "min_changeover"]


def _recommended(results: list[InsertResult], protect: str) -> str | None:
    """Pick one option deterministically: on-time, least delay, least change.

    ``request.protect`` names the strategy the planner asked to prioritize;
    it wins when it is valid and keeps the urgent job on time.
    """
    valid = [item for item in results if item.validation_passed]
    if not valid:
        return None
    on_time = [item for item in valid if item.urgent_job_on_time]
    pool = on_time or valid
    preferred = [item for item in pool if item.strategy == protect]
    if preferred:
        return preferred[0].strategy
    return sorted(
        pool,
        key=lambda item: (
            sum(order.delay_min for order in item.affected_orders),
            len(item.affected_orders),
            item.changeover_delta,
            item.strategy,
        ),
    )[0].strategy


def _to_plan(result: InsertResult, baseline: ScheduleResult) -> InsertPlan:
    plan = InsertPlan(
        strategy=result.strategy,
        urgent_job_on_time=result.urgent_job_on_time,
        affected_orders=result.affected_orders,
        changeover_delta=result.changeover_delta,
        urgent_job_id=result.urgent_job_id,
        urgent_due_min=result.urgent_due_min,
        urgent_completion_min=result.urgent_completion_min,
        urgent_due_date=result.urgent_due_date,
        changeover_minutes_delta=result.changeover_minutes_delta,
        solver_status=result.solver_status,
        validation_passed=result.validation_passed,
        message=result.message,
        schedule=result.schedule,
    )
    plan.rendered_text = render_plan(plan, epoch_date=baseline.input.epoch_date)
    return plan


def run_insert(
    baseline: ScheduleResult,
    request: InsertRequest | dict,
    freeze_window_min: int = 120,
    *,
    now_min: int | None = None,
    weights: Weights | None = None,
) -> list[InsertPlan]:
    """Run all three reroute strategies for one urgent order.

    ``baseline`` is a solved :class:`ScheduleResult`; ``request`` is the
    structured urgent order.  The returned plans are in a fixed order:
    ``urgent``, ``high_priority``, ``min_changeover``.
    """
    if not isinstance(request, InsertRequest):
        request = InsertRequest.model_validate(request)
    if not baseline.operations:
        raise ValueError("baseline has no scheduled operations; run solve first")
    if baseline.status not in ("OPTIMAL", "FEASIBLE"):
        raise ValueError(f"baseline is not solved (status={baseline.status})")
    if any(job.job_id == request.job_id for job in baseline.input.jobs):
        raise ValueError(f"job_id {request.job_id!r} already exists in the baseline")

    weights = weights or load_weights()
    results = [
        reroute_run(
            baseline.input,
            baseline,
            request,
            strategy,
            freeze_window_min=freeze_window_min,
            now_min=now_min,
            weights=weights,
        )
        for strategy in ("urgent", "high_priority", "min_changeover")
    ]
    recommended = _recommended(results, request.protect)
    plans = [_to_plan(result, baseline) for result in results]
    for plan in plans:
        plan.recommended = plan.strategy == recommended
    return plans


def plans_payload(plans: list[InsertPlan]) -> list[dict]:
    """JSON-friendly plan list without the heavy embedded schedules."""
    return [plan.model_dump(mode="json", exclude={"schedule"}) for plan in plans]
