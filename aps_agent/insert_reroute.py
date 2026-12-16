"""Freeze-window insert rerouting with three deterministic strategies.

This module owns the numeric work for inserting an urgent order: it extends
the baseline problem with the urgent job, pins operations inside the freeze
window, calls the CP-SAT solver with the strategy's objective, and derives
the affected orders and their reasons from the two schedules.
"""

from __future__ import annotations

import math
from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from .config import Weights, load_weights
from .metrics import job_completion
from .models import (
    AffectedOrder,
    InsertRequest,
    Job,
    Operation,
    ScheduleInput,
    ScheduleResult,
    ScheduledOperation,
)
from .solver_cpsat import FixedOperation, solve
from .validator import Violation, independent_validate

STRATEGIES: tuple[str, ...] = ("urgent", "high_priority", "min_changeover")


class InsertResult(BaseModel):
    """Raw outcome of one reroute strategy (before template rendering)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    strategy: str
    urgent_job_on_time: bool
    affected_orders: list[AffectedOrder] = Field(default_factory=list)
    changeover_delta: int = 0
    changeover_minutes_delta: int = 0
    urgent_job_id: str = ""
    urgent_due_min: int | None = None
    urgent_completion_min: int | None = None
    urgent_due_date: date | None = None
    solver_status: str = "OPTIMAL"
    validation_passed: bool = True
    violations: list[Violation] = Field(default_factory=list)
    message: str | None = None
    frozen_operation_ids: list[str] = Field(default_factory=list)
    schedule: ScheduleResult | None = Field(default=None, exclude=True)


def default_now_min(baseline: ScheduleResult) -> int:
    """The demo clock: the earliest baseline operation start."""
    if not baseline.operations:
        return 0
    return min(operation.start_min for operation in baseline.operations)


def build_urgent_job(
    problem: ScheduleInput, request: InsertRequest, *, now_min: int
) -> tuple[Job, list[Operation]]:
    """Create the urgent job and its operations from a same-product routing."""
    if any(job.job_id == request.job_id for job in problem.jobs):
        raise ValueError(f"job_id {request.job_id!r} already exists in the baseline")
    template_job = problem.template_job_for_product(request.product)
    if template_job is None:
        known = sorted({job.product for job in problem.jobs})
        raise ValueError(
            f"no routing template for product {request.product!r}; known products: {known}"
        )
    template_ops = problem.operations_for_job(template_job.job_id)
    job = Job(
        job_id=request.job_id,
        product=request.product,
        quantity=request.quantity,
        due_date=request.due_date,
        priority=request.priority,
        ready_min=now_min,
    )
    operations: list[Operation] = []
    for template_op in template_ops:
        scaled = math.ceil(
            template_op.duration_min * request.quantity / template_job.quantity
        )
        operations.append(
            Operation(
                op_id=f"{request.job_id}-OP{template_op.seq}",
                job_id=request.job_id,
                seq=template_op.seq,
                name=template_op.name,
                duration_min=max(1, scaled),
                eligible_resources=list(template_op.eligible_resources),
                family=template_op.family,
            )
        )
    return job, operations


def extend_problem(
    problem: ScheduleInput, job: Job, operations: list[Operation]
) -> ScheduleInput:
    payload = problem.model_dump()
    payload["jobs"] = [*payload["jobs"], job.model_dump()]
    payload["operations"] = [*payload["operations"], *[op.model_dump() for op in operations]]
    return ScheduleInput.model_validate(payload)


def _delay_reason(
    job_id: str,
    problem: ScheduleInput,
    baseline: ScheduleResult,
    result: ScheduleResult,
    urgent_job_id: str,
) -> str:
    baseline_ops = {op.op_id: op for op in baseline.operations}
    new_ops = {op.op_id: op for op in result.operations}
    changed: tuple[ScheduledOperation, ScheduledOperation] | None = None
    for operation in problem.operations_for_job(job_id):
        before = baseline_ops.get(operation.op_id)
        after = new_ops.get(operation.op_id)
        if before is None or after is None:
            continue
        if after.end_min > before.end_min or after.resource_id != before.resource_id:
            changed = (before, after)
            break
    if changed is None:
        return "排程顺延"
    before, after = changed

    prefix = f"改派至 {after.resource_id}，" if after.resource_id != before.resource_id else ""
    predecessors = [
        op
        for op in result.operations
        if op.resource_id == after.resource_id
        and op.op_id != after.op_id
        and op.end_min <= after.start_min
        and op.end_min > before.start_min
    ]
    if predecessors:
        predecessor = max(predecessors, key=lambda op: (op.end_min, op.op_id))
        if predecessor.job_id == urgent_job_id:
            return f"{prefix}{after.resource_id} 被急单 {urgent_job_id} 占用"
        setup = problem.changeover_minutes(predecessor.family, after.family)
        if setup:
            return (
                f"{prefix}{after.resource_id} 被 {predecessor.job_id} 占用，"
                f"换线 {setup} min"
            )
        return f"{prefix}{after.resource_id} 被 {predecessor.job_id} 占用"
    if prefix:
        return prefix.rstrip("，")
    return f"{after.resource_id} 顺序后移"


def _affected_orders(
    problem: ScheduleInput,
    baseline: ScheduleResult,
    result: ScheduleResult,
    urgent_job_id: str,
) -> list[AffectedOrder]:
    affected: list[AffectedOrder] = []
    for job in problem.jobs:
        before = job_completion(baseline.operations, job.job_id)
        after = job_completion(result.operations, job.job_id)
        if before is None or after is None:
            continue
        delay = after - before
        if delay <= 0:
            continue
        affected.append(
            AffectedOrder(
                order_id=job.job_id,
                delay_min=delay,
                reason=_delay_reason(job.job_id, problem, baseline, result, urgent_job_id),
            )
        )
    affected.sort(key=lambda item: (-item.delay_min, item.order_id))
    return affected


def run(
    problem: ScheduleInput,
    baseline: ScheduleResult,
    request: InsertRequest,
    strategy: str,
    *,
    freeze_window_min: int = 120,
    now_min: int | None = None,
    weights: Weights | None = None,
) -> InsertResult:
    """Run one strategy variant of the urgent-order insert."""
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy!r}; expected one of {STRATEGIES}")
    if freeze_window_min < 0:
        raise ValueError("freeze_window_min must be >= 0")
    weights = weights or load_weights()
    now = default_now_min(baseline) if now_min is None else now_min
    job, operations = build_urgent_job(problem, request, now_min=now)
    extended = extend_problem(problem, job, operations)

    freeze_limit = now + freeze_window_min
    frozen = {
        operation.op_id: FixedOperation(
            resource_id=operation.resource_id,
            start_min=operation.start_min,
            end_min=operation.end_min,
        )
        for operation in baseline.operations
        if operation.start_min < freeze_limit
    }

    result = solve(
        extended,
        weights=weights,
        fixed=frozen,
        objective=strategy,  # type: ignore[arg-type]
        urgent_job_id=request.job_id,
    )
    if result.status not in ("OPTIMAL", "FEASIBLE") or not result.operations:
        return InsertResult(
            strategy=strategy,
            urgent_job_on_time=False,
            urgent_job_id=request.job_id,
            urgent_due_min=extended.due_minutes(job),
            urgent_due_date=request.due_date,
            solver_status=result.status,
            validation_passed=False,
            message=result.message or f"CP-SAT returned {result.status}",
            frozen_operation_ids=sorted(frozen),
            schedule=None,
        )

    validation = independent_validate(extended, result.operations)
    urgent_completion = job_completion(result.operations, request.job_id)
    urgent_due = extended.due_minutes(job)
    urgent_on_time = urgent_completion is not None and urgent_completion <= urgent_due

    # The freeze window is a hard contract of the reroute.  Verify it from the
    # schedules (the solver pins it, but an independent check is cheap).
    result_ops = {op.op_id: op for op in result.operations}
    frozen_ok = all(
        op_id in result_ops
        and result_ops[op_id].resource_id == fixed.resource_id
        and result_ops[op_id].start_min == fixed.start_min
        for op_id, fixed in frozen.items()
    )
    violations = list(validation.violations)
    message = None
    if not frozen_ok:
        message = "frozen operations changed during reroute"
        validation_passed = False
    else:
        validation_passed = validation.passed

    return InsertResult(
        strategy=strategy,
        urgent_job_on_time=urgent_on_time,
        affected_orders=_affected_orders(problem, baseline, result, request.job_id),
        changeover_delta=result.changeover_count - baseline.changeover_count,
        changeover_minutes_delta=(
            result.total_changeover_minutes - baseline.total_changeover_minutes
        ),
        urgent_job_id=request.job_id,
        urgent_due_min=urgent_due,
        urgent_completion_min=urgent_completion,
        urgent_due_date=request.due_date,
        solver_status=result.status,
        validation_passed=validation_passed,
        violations=violations,
        message=message,
        frozen_operation_ids=sorted(frozen),
        schedule=result,
    )
