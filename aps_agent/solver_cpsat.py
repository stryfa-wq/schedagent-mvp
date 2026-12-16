"""CP-SAT baseline solver for the flexible job shop.

One optional interval per (operation, eligible resource) pair, a circuit per
resource for sequence-dependent changeovers, and a weighted-tardiness objective.
The model is intentionally small and deterministic (single worker by default).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

import ortools
from ortools.sat.python import cp_model

from .config import Weights, load_weights
from .metrics import summarize_schedule
from .models import (
    MINUTES_PER_DAY,
    ScheduleInput,
    ScheduleResult,
    ScheduledOperation,
)

Objective = Literal["baseline", "urgent", "high_priority", "min_changeover"]


@dataclass(frozen=True)
class FixedOperation:
    """An operation pinned to its baseline resource and start time."""

    resource_id: str
    start_min: int
    end_min: int | None = None


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def _horizon(problem: ScheduleInput) -> int:
    total_duration = sum(operation.duration_min for operation in problem.operations)
    max_setup = max((item.minutes for item in problem.changeovers), default=0)
    max_due = max((problem.due_minutes(job) for job in problem.jobs), default=0)
    max_calendar_end = max(
        (
            (window.day - 1) * MINUTES_PER_DAY + window.shift_end_min
            for window in problem.calendar
        ),
        default=0,
    )
    # A safe bound: every operation could run sequentially, each preceded by
    # the largest changeover, with a day of slack.
    return (
        max(max_due, max_calendar_end)
        + total_duration
        + len(problem.operations) * max_setup
        + MINUTES_PER_DAY
    )


def solve(
    problem: ScheduleInput,
    *,
    weights: Weights | None = None,
    fixed: dict[str, FixedOperation] | None = None,
    objective: Objective = "baseline",
    urgent_job_id: str | None = None,
    time_limit: float | None = None,
) -> ScheduleResult:
    """Solve ``problem`` and return a :class:`ScheduleResult`.

    ``fixed`` pins baseline operations (used by the insert/reroute path).
    ``objective`` selects the weighted objective; ``urgent`` protects
    ``urgent_job_id`` lexicographically, ``min_changeover`` minimizes
    changeover minutes before tardiness.
    """
    weights = weights or load_weights()
    fixed = fixed or {}
    horizon = _horizon(problem)

    model = cp_model.CpModel()
    starts: dict[str, cp_model.IntVar] = {}
    ends: dict[str, cp_model.IntVar] = {}
    presences: dict[tuple[str, str], cp_model.IntVar] = {}
    intervals: dict[str, list[cp_model.IntervalVar]] = defaultdict(list)

    for operation in problem.operations:
        start = model.new_int_var(0, horizon, f"start_{operation.op_id}")
        end = model.new_int_var(0, horizon, f"end_{operation.op_id}")
        starts[operation.op_id] = start
        ends[operation.op_id] = end

        resource_literals = []
        for resource_id in operation.eligible_resources:
            present = model.new_bool_var(f"present_{operation.op_id}_{resource_id}")
            presences[(operation.op_id, resource_id)] = present
            resource_literals.append(present)
            interval = model.new_optional_interval_var(
                start,
                operation.duration_min,
                end,
                present,
                f"interval_{operation.op_id}_{resource_id}",
            )
            intervals[resource_id].append(interval)
        model.add(sum(resource_literals) == 1)

        if operation.op_id in fixed:
            pinned = fixed[operation.op_id]
            if pinned.resource_id not in operation.eligible_resources:
                raise ValueError(
                    f"fixed operation {operation.op_id!r} is pinned to ineligible "
                    f"resource {pinned.resource_id!r}"
                )
            if pinned.end_min is not None and pinned.end_min != pinned.start_min + operation.duration_min:
                raise ValueError(
                    f"fixed operation {operation.op_id!r} has inconsistent end_min"
                )
            model.add(presences[(operation.op_id, pinned.resource_id)] == 1)
            model.add(start == pinned.start_min)
            if pinned.end_min is not None:
                model.add(end == pinned.end_min)

        # Calendar: the operation must fit entirely inside one working window
        # of the resource it is assigned to.
        for resource_id in operation.eligible_resources:
            present = presences[(operation.op_id, resource_id)]
            windows = problem.calendar_minutes(resource_id)
            if not windows:
                continue
            allowed = [
                (window_start, window_end - operation.duration_min)
                for window_start, window_end in windows
                if window_end - operation.duration_min >= window_start
            ]
            if not allowed:
                model.add(present == 0)
                continue
            merged = _merge_intervals(allowed)
            domain = cp_model.Domain.FromIntervals([[lo, hi] for lo, hi in merged])
            model.add_linear_expression_in_domain(start, domain).only_enforce_if(present)

    # Job precedence and material/release readiness.
    for job in problem.jobs:
        operations = problem.operations_for_job(job.job_id)
        model.add(starts[operations[0].op_id] >= problem.ready_minutes(job))
        for previous, current in zip(operations, operations[1:]):
            model.add(ends[previous.op_id] <= starts[current.op_id])

    changeover_minutes_terms: list[cp_model.LinearExpr] = []
    changeover_event_terms: list[cp_model.LinearExpr] = []

    for resource in problem.resources:
        resource_id = resource.resource_id
        candidates = [
            operation
            for operation in problem.operations
            if resource_id in operation.eligible_resources
        ]
        if not candidates:
            continue
        model.add_no_overlap(intervals[resource_id])

        # Sequence-dependent changeovers via a circuit.  Node 0 is a dummy
        # first/last anchor; each candidate operation has a self-loop whose
        # literal is the negation of its presence on this resource.
        arcs: list[tuple[int, int, cp_model.IntVar]] = []
        empty = model.new_bool_var(f"empty_{resource_id}")
        arcs.append((0, 0, empty))
        candidate_literals = [
            presences[(operation.op_id, resource_id)] for operation in candidates
        ]
        model.add(sum(candidate_literals) == 0).only_enforce_if(empty)
        model.add(sum(candidate_literals) >= 1).only_enforce_if(empty.Not())

        for index, operation in enumerate(candidates, start=1):
            present = presences[(operation.op_id, resource_id)]
            arcs.append((index, index, present.Not()))
            first = model.new_bool_var(f"first_{resource_id}_{operation.op_id}")
            last = model.new_bool_var(f"last_{resource_id}_{operation.op_id}")
            arcs.append((0, index, first))
            arcs.append((index, 0, last))
            model.add_implication(first, present)
            model.add_implication(last, present)

        for i, left in enumerate(candidates, start=1):
            left_present = presences[(left.op_id, resource_id)]
            for j, right in enumerate(candidates, start=1):
                if i == j:
                    continue
                right_present = presences[(right.op_id, resource_id)]
                arc = model.new_bool_var(f"seq_{resource_id}_{left.op_id}_{right.op_id}")
                arcs.append((i, j, arc))
                model.add_implication(arc, left_present)
                model.add_implication(arc, right_present)
                setup = problem.changeover_minutes(left.family, right.family)
                model.add(starts[right.op_id] >= ends[left.op_id] + setup).only_enforce_if(arc)
                if setup:
                    changeover_minutes_terms.append(setup * arc)
                if left.family != right.family:
                    changeover_event_terms.append(arc)
        model.add_circuit(arcs)

    changeover_minutes = (
        sum(changeover_minutes_terms) if changeover_minutes_terms else 0
    )
    changeover_events = sum(changeover_event_terms) if changeover_event_terms else 0

    tardiness_vars: list[cp_model.IntVar] = []
    weighted_tardiness_terms: list[cp_model.LinearExpr] = []
    priority_weight_sum = sum(
        weights.tardiness_weight(job.priority) for job in problem.jobs
    )
    if objective == "urgent" and urgent_job_id is not None:
        urgent_weight = (
            priority_weight_sum
            + max(1, weights.changeover_minute_weight)
            + max(1, weights.changeover_event_weight)
        ) * (horizon + 1) + 1
    else:
        urgent_weight = 0

    for job in problem.jobs:
        operations = problem.operations_for_job(job.job_id)
        completion = ends[operations[-1].op_id]
        due = problem.due_minutes(job)
        tardiness = model.new_int_var(0, horizon, f"tardiness_{job.job_id}")
        model.add(tardiness >= completion - due)
        tardiness_vars.append(tardiness)
        weight = weights.tardiness_weight(job.priority)
        if objective == "urgent" and urgent_job_id == job.job_id:
            weight = urgent_weight
        weighted_tardiness_terms.append(weight * tardiness)

    weighted_tardiness = (
        sum(weighted_tardiness_terms) if weighted_tardiness_terms else 0
    )
    if objective == "min_changeover":
        # Changeover minutes dominate all possible weighted tardiness.
        changeover_priority = priority_weight_sum * (horizon + 1) + 1
        objective_expr = (
            changeover_priority * changeover_minutes
            + weighted_tardiness
            + weights.changeover_event_weight * changeover_events
        )
    else:
        objective_expr = (
            weighted_tardiness
            + weights.changeover_minute_weight * changeover_minutes
            + weights.changeover_event_weight * changeover_events
        )
    model.minimize(objective_expr)

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = (
        time_limit if time_limit is not None else weights.max_time_in_seconds
    )
    solver.parameters.num_search_workers = weights.num_search_workers
    solver.parameters.random_seed = weights.random_seed
    status = solver.solve(model)
    status_name = solver.status_name(status)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return ScheduleResult(
            status=status_name,
            objective_value=None,
            operations=[],
            input=problem,
            solve_seconds=solver.wall_time,
            solver_version=ortools.__version__,
            message=f"CP-SAT returned {status_name}",
        )

    scheduled: list[ScheduledOperation] = []
    for operation in problem.operations:
        chosen_resource = None
        for resource_id in operation.eligible_resources:
            if solver.value(presences[(operation.op_id, resource_id)]):
                chosen_resource = resource_id
                break
        if chosen_resource is None:
            raise RuntimeError(f"no resource selected for operation {operation.op_id!r}")
        scheduled.append(
            ScheduledOperation(
                op_id=operation.op_id,
                job_id=operation.job_id,
                seq=operation.seq,
                name=operation.name,
                resource_id=chosen_resource,
                start_min=solver.value(starts[operation.op_id]),
                end_min=solver.value(ends[operation.op_id]),
                duration_min=operation.duration_min,
                family=operation.family,
            )
        )

    summary = summarize_schedule(problem, scheduled)
    return ScheduleResult(
        status=status_name,
        objective_value=int(round(solver.objective_value)),
        operations=scheduled,
        input=problem,
        total_tardiness_min=summary["total_tardiness_min"],
        total_changeover_minutes=summary["total_changeover_minutes"],
        changeover_count=summary["changeover_count"],
        makespan_min=summary["makespan_min"],
        solve_seconds=solver.wall_time,
        solver_version=ortools.__version__,
        message=None,
    )
