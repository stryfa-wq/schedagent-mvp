"""Small schedule metrics shared by the solver, Excel writer and validator."""

from __future__ import annotations

from collections import defaultdict

from .models import ScheduleInput, ScheduledOperation


def job_completion(operations: list[ScheduledOperation], job_id: str) -> int | None:
    ends = [op.end_min for op in operations if op.job_id == job_id]
    return max(ends) if ends else None


def summarize_schedule(
    problem: ScheduleInput, operations: list[ScheduledOperation]
) -> dict[str, int]:
    """Return tardiness, changeover and makespan metrics for a schedule."""
    completions: dict[str, int] = {}
    for job in problem.jobs:
        completion = job_completion(operations, job.job_id)
        if completion is not None:
            completions[job.job_id] = completion

    total_tardiness = 0
    for job in problem.jobs:
        completion = completions.get(job.job_id)
        if completion is not None:
            total_tardiness += max(0, completion - problem.due_minutes(job))

    by_resource: dict[str, list[ScheduledOperation]] = defaultdict(list)
    for op in operations:
        by_resource[op.resource_id].append(op)

    changeover_minutes = 0
    changeover_count = 0
    for resource_ops in by_resource.values():
        ordered = sorted(resource_ops, key=lambda op: (op.start_min, op.end_min, op.op_id))
        for previous, current in zip(ordered, ordered[1:]):
            minutes = problem.changeover_minutes(previous.family, current.family)
            changeover_minutes += minutes
            if previous.family != current.family:
                changeover_count += 1

    makespan = max((op.end_min for op in operations), default=0)
    return {
        "total_tardiness_min": total_tardiness,
        "total_changeover_minutes": changeover_minutes,
        "changeover_count": changeover_count,
        "makespan_min": makespan,
    }
