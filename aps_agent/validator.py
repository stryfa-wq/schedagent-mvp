"""Independent schedule validator.

This module deliberately does not import the solver or any CP-SAT model.  It
re-derives every constraint from the problem definition and the scheduled
operations, so a solver bug cannot hide behind its own output.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .models import (
    ScheduleInput,
    ScheduleResult,
    ScheduledOperation,
)

Severity = Literal["error", "warning"]


class Violation(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    code: str
    message: str
    severity: Severity = "error"
    op_id: str | None = None
    job_id: str | None = None
    resource_id: str | None = None


class ValidationReport(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    passed: bool
    violations: list[Violation] = Field(default_factory=list)
    warnings: list[Violation] = Field(default_factory=list)
    checked_operations: int = 0
    checked_jobs: int = 0
    checked_resources: int = 0

    @property
    def error_count(self) -> int:
        return len(self.violations)


def _fail(
    code: str, message: str, *, severity: Severity = "error", **kwargs: str | None
) -> Violation:
    return Violation(code=code, message=message, severity=severity, **kwargs)


def independent_validate(
    problem: ScheduleInput, operations: list[ScheduledOperation]
) -> ValidationReport:
    """Validate a schedule against the problem definition."""
    violations: list[Violation] = []
    warnings: list[Violation] = []

    operations_by_id = {operation.op_id: operation for operation in problem.operations}
    jobs_by_id = {job.job_id: job for job in problem.jobs}
    resources_by_id = {resource.resource_id: resource for resource in problem.resources}

    scheduled_by_id: dict[str, ScheduledOperation] = {}
    for scheduled in operations:
        if scheduled.op_id in scheduled_by_id:
            violations.append(
                _fail(
                    "DUPLICATE_OPERATION",
                    f"operation {scheduled.op_id!r} is scheduled more than once",
                    op_id=scheduled.op_id,
                    job_id=scheduled.job_id,
                    resource_id=scheduled.resource_id,
                )
            )
        scheduled_by_id[scheduled.op_id] = scheduled

    # 1. Completeness and identity.
    for op_id, operation in operations_by_id.items():
        scheduled = scheduled_by_id.get(op_id)
        if scheduled is None:
            violations.append(
                _fail(
                    "MISSING_OPERATION",
                    f"operation {op_id!r} (job {operation.job_id!r}) is not scheduled",
                    op_id=op_id,
                    job_id=operation.job_id,
                )
            )
            continue
        if scheduled.job_id != operation.job_id or scheduled.seq != operation.seq:
            violations.append(
                _fail(
                    "IDENTITY_MISMATCH",
                    f"operation {op_id!r} does not match its job/sequence "
                    f"({scheduled.job_id!r}/{scheduled.seq} vs "
                    f"{operation.job_id!r}/{operation.seq})",
                    op_id=op_id,
                    job_id=operation.job_id,
                )
            )
        if scheduled.duration_min != operation.duration_min:
            violations.append(
                _fail(
                    "DURATION_MISMATCH",
                    f"operation {op_id!r} has duration {scheduled.duration_min} but "
                    f"requires {operation.duration_min}",
                    op_id=op_id,
                    job_id=operation.job_id,
                    resource_id=scheduled.resource_id,
                )
            )
        if scheduled.end_min - scheduled.start_min != operation.duration_min:
            violations.append(
                _fail(
                    "BAD_INTERVAL",
                    f"operation {op_id!r} interval [{scheduled.start_min}, "
                    f"{scheduled.end_min}] does not equal its duration "
                    f"{operation.duration_min}",
                    op_id=op_id,
                    job_id=operation.job_id,
                    resource_id=scheduled.resource_id,
                )
            )
        if scheduled.start_min < 0:
            violations.append(
                _fail(
                    "NEGATIVE_START",
                    f"operation {op_id!r} starts at {scheduled.start_min}",
                    op_id=op_id,
                    job_id=operation.job_id,
                    resource_id=scheduled.resource_id,
                )
            )

    for op_id in scheduled_by_id:
        if op_id not in operations_by_id:
            scheduled = scheduled_by_id[op_id]
            violations.append(
                _fail(
                    "UNKNOWN_OPERATION",
                    f"scheduled operation {op_id!r} does not exist in the input",
                    op_id=op_id,
                    job_id=scheduled.job_id,
                    resource_id=scheduled.resource_id,
                )
            )

    # 2. Resource eligibility.
    for scheduled in operations:
        operation = operations_by_id.get(scheduled.op_id)
        if operation is None:
            continue
        if scheduled.resource_id not in resources_by_id:
            violations.append(
                _fail(
                    "UNKNOWN_RESOURCE",
                    f"operation {scheduled.op_id!r} uses unknown resource "
                    f"{scheduled.resource_id!r}",
                    op_id=scheduled.op_id,
                    job_id=scheduled.job_id,
                    resource_id=scheduled.resource_id,
                )
            )
        elif scheduled.resource_id not in operation.eligible_resources:
            violations.append(
                _fail(
                    "INELIGIBLE_RESOURCE",
                    f"operation {scheduled.op_id!r} is on {scheduled.resource_id!r}, "
                    f"but eligible resources are {operation.eligible_resources}",
                    op_id=scheduled.op_id,
                    job_id=scheduled.job_id,
                    resource_id=scheduled.resource_id,
                )
            )

    # 3. No overlap per resource (plus changeover gaps).
    by_resource: dict[str, list[ScheduledOperation]] = defaultdict(list)
    for scheduled in operations:
        by_resource[scheduled.resource_id].append(scheduled)
    for resource_id, resource_ops in by_resource.items():
        ordered = sorted(resource_ops, key=lambda item: (item.start_min, item.op_id))
        for index, current in enumerate(ordered):
            for previous in ordered[:index]:
                if current.start_min < previous.end_min and current.op_id != previous.op_id:
                    violations.append(
                        _fail(
                            "RESOURCE_OVERLAP",
                            f"operations {previous.op_id!r} [{previous.start_min}, "
                            f"{previous.end_min}] and {current.op_id!r} "
                            f"[{current.start_min}, {current.end_min}] overlap on "
                            f"resource {resource_id!r}",
                            op_id=current.op_id,
                            job_id=current.job_id,
                            resource_id=resource_id,
                        )
                    )
        for previous, current in zip(ordered, ordered[1:]):
            operation = operations_by_id.get(previous.op_id)
            if operation is None:
                continue
            required = problem.changeover_minutes(previous.family, current.family)
            if required and current.start_min < previous.end_min + required:
                violations.append(
                    _fail(
                        "CHANGEOVER_GAP",
                        f"resource {resource_id!r}: {previous.op_id!r} (family "
                        f"{previous.family!r}) -> {current.op_id!r} (family "
                        f"{current.family!r}) needs {required} min changeover, "
                        f"but gap is {current.start_min - previous.end_min} min",
                        op_id=current.op_id,
                        job_id=current.job_id,
                        resource_id=resource_id,
                    )
                )

    # 4. Job precedence, readiness, due dates.
    for job in problem.jobs:
        scheduled_ops = [
            scheduled
            for scheduled in operations
            if scheduled.job_id == job.job_id and scheduled.op_id in operations_by_id
        ]
        if not scheduled_ops:
            continue
        ordered = sorted(scheduled_ops, key=lambda item: item.seq)
        ready = problem.ready_minutes(job)
        if ordered[0].start_min < ready:
            violations.append(
                _fail(
                    "READY_VIOLATION",
                    f"job {job.job_id!r} starts at {ordered[0].start_min} before it is "
                    f"ready at {ready}",
                    op_id=ordered[0].op_id,
                    job_id=job.job_id,
                    resource_id=ordered[0].resource_id,
                )
            )
        for previous, current in zip(ordered, ordered[1:]):
            if previous.end_min > current.start_min:
                violations.append(
                    _fail(
                        "PRECEDENCE_VIOLATION",
                        f"job {job.job_id!r}: operation {previous.op_id!r} ends at "
                        f"{previous.end_min} after {current.op_id!r} starts at "
                        f"{current.start_min}",
                        op_id=current.op_id,
                        job_id=job.job_id,
                        resource_id=current.resource_id,
                    )
                )
        due = problem.due_minutes(job)
        completion = max(item.end_min for item in scheduled_ops)
        if completion > due:
            # Tardiness is allowed by the model; report as a warning so the
            # validator's PASS means "feasible", not "no late jobs".
            warnings.append(
                _fail(
                    "TARDY",
                    f"job {job.job_id!r} completes at {completion}, {completion - due} "
                    f"min after its due time {due}",
                    severity="warning",
                    op_id=ordered[-1].op_id,
                    job_id=job.job_id,
                )
            )

    # 5. Calendar: each operation fits inside a working window.
    for scheduled in operations:
        windows = problem.calendar_minutes(scheduled.resource_id)
        if not windows:
            continue
        fits = any(
            window_start <= scheduled.start_min and scheduled.end_min <= window_end
            for window_start, window_end in windows
        )
        if not fits:
            violations.append(
                _fail(
                    "CALENDAR_VIOLATION",
                    f"operation {scheduled.op_id!r} [{scheduled.start_min}, "
                    f"{scheduled.end_min}] does not fit inside a working window of "
                    f"{scheduled.resource_id!r}",
                    op_id=scheduled.op_id,
                    job_id=scheduled.job_id,
                    resource_id=scheduled.resource_id,
                )
            )

    # 6. Changeover family consistency (scheduled family must match input).
    for scheduled in operations:
        operation = operations_by_id.get(scheduled.op_id)
        if operation is not None and scheduled.family != operation.family:
            violations.append(
                _fail(
                    "FAMILY_MISMATCH",
                    f"operation {scheduled.op_id!r} family {scheduled.family!r} does "
                    f"not match input family {operation.family!r}",
                    op_id=scheduled.op_id,
                    job_id=scheduled.job_id,
                    resource_id=scheduled.resource_id,
                )
            )

    # 7. Material readiness is represented by Job.ready_min / material dates
    # and checked above via ready_minutes; flag jobs with missing routing.
    for job in problem.jobs:
        if not problem.operations_for_job(job.job_id):
            violations.append(
                _fail(
                    "MISSING_ROUTING",
                    f"job {job.job_id!r} has no operations",
                    job_id=job.job_id,
                )
            )

    return ValidationReport(
        passed=not violations,
        violations=violations,
        warnings=warnings,
        checked_operations=len(operations),
        checked_jobs=len(problem.jobs),
        checked_resources=len(problem.resources),
    )


def validate_result(result: ScheduleResult) -> ValidationReport:
    """Validate the schedule carried by a :class:`ScheduleResult`."""
    return independent_validate(result.input, result.operations)
