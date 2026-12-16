"""Validator tests.

The core test deliberately hand-builds an overlapping schedule instead of
asking the solver for one: the validator must be able to say FAIL on its own,
independently of CP-SAT.
"""

from __future__ import annotations

from datetime import date

import pytest

from aps_agent.io_excel import sample_problem
from aps_agent.models import (
    CalendarWindow,
    Job,
    Operation,
    Resource,
    ScheduleInput,
    ScheduledOperation,
)
from aps_agent.solver_cpsat import solve
from aps_agent.validator import independent_validate


def _small_problem() -> ScheduleInput:
    return ScheduleInput(
        epoch_date=date(2026, 12, 15),
        jobs=[
            Job(job_id="J-1", product="P", quantity=1, due_date=date(2026, 12, 15), priority=1),
            Job(job_id="J-2", product="P", quantity=1, due_date=date(2026, 12, 15), priority=2),
        ],
        operations=[
            Operation(
                op_id="J-1-OP1", job_id="J-1", seq=1, duration_min=60, eligible_resources=["M-1"]
            ),
            Operation(
                op_id="J-2-OP1", job_id="J-2", seq=1, duration_min=60, eligible_resources=["M-1"]
            ),
        ],
        resources=[Resource(resource_id="M-1"), Resource(resource_id="M-2")],
        calendar=[
            CalendarWindow(resource_id="M-1", day=1, shift_start_min=0, shift_end_min=1440),
            CalendarWindow(resource_id="M-2", day=1, shift_start_min=0, shift_end_min=1440),
        ],
    )


def _scheduled(op_id: str, job_id: str, start: int, duration: int = 60) -> ScheduledOperation:
    return ScheduledOperation(
        op_id=op_id,
        job_id=job_id,
        seq=1,
        resource_id="M-1",
        start_min=start,
        end_min=start + duration,
        duration_min=duration,
    )


def test_handcrafted_overlap_fails_and_names_both_operations():
    problem = _small_problem()
    schedule = [
        _scheduled("J-1-OP1", "J-1", start=480),
        _scheduled("J-2-OP1", "J-2", start=500),  # overlaps [480, 540]
    ]
    report = independent_validate(problem, schedule)
    assert report.passed is False
    overlap = [item for item in report.violations if item.code == "RESOURCE_OVERLAP"]
    assert overlap, "overlap must be reported as RESOURCE_OVERLAP"
    message = overlap[0].message
    assert "J-1-OP1" in message and "J-2-OP1" in message
    assert overlap[0].resource_id == "M-1"


def test_touching_intervals_are_not_an_overlap():
    problem = _small_problem()
    schedule = [
        _scheduled("J-1-OP1", "J-1", start=480),
        _scheduled("J-2-OP1", "J-2", start=540),
    ]
    report = independent_validate(problem, schedule)
    assert report.passed is True
    assert not [item for item in report.violations if item.code == "RESOURCE_OVERLAP"]


def test_missing_operation_fails():
    problem = _small_problem()
    report = independent_validate(problem, [_scheduled("J-1-OP1", "J-1", start=480)])
    assert report.passed is False
    assert any(item.code == "MISSING_OPERATION" for item in report.violations)


def test_ineligible_resource_fails():
    problem = _small_problem()
    schedule = [
        _scheduled("J-1-OP1", "J-1", start=480),
        ScheduledOperation(
            op_id="J-2-OP1",
            job_id="J-2",
            seq=1,
            resource_id="M-2",
            start_min=540,
            end_min=600,
            duration_min=60,
        ),
    ]
    report = independent_validate(problem, schedule)
    assert report.passed is False
    assert any(item.code == "INELIGIBLE_RESOURCE" for item in report.violations)


def test_calendar_violation_fails():
    problem = _small_problem()
    # Shift the working window so [480, 540] is outside it.
    problem.calendar = [
        CalendarWindow(resource_id="M-1", day=1, shift_start_min=0, shift_end_min=60)
    ]
    schedule = [
        _scheduled("J-1-OP1", "J-1", start=480),
        _scheduled("J-2-OP1", "J-2", start=540),
    ]
    report = independent_validate(problem, schedule)
    assert report.passed is False
    assert any(item.code == "CALENDAR_VIOLATION" for item in report.violations)


def test_solver_output_passes_validator():
    problem = sample_problem()
    result = solve(problem)
    assert result.status in ("OPTIMAL", "FEASIBLE")
    report = independent_validate(problem, result.operations)
    assert report.passed is True, [item.message for item in report.violations]
    # Tardiness is a warning, never a feasibility error.
    assert all(item.severity == "warning" for item in report.warnings)


def test_validator_does_not_import_solver():
    import aps_agent.validator as validator_module

    source = open(validator_module.__file__, encoding="utf-8").read()
    assert "solver_cpsat" not in source
    assert "cp_model" not in source
