"""Pydantic data models for SchedAgent.

All time values in the solver are integer minutes relative to ``epoch_date``
at 00:00.  A due date is interpreted as the *end* of that calendar day.
Calendar ``day`` values are 1-based offsets from ``epoch_date``.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MINUTES_PER_DAY = 24 * 60


def date_to_minutes(day: date, epoch: date, *, end_of_day: bool = False) -> int:
    """Convert a calendar date to minutes relative to ``epoch``."""
    minutes = (day - epoch).days * MINUTES_PER_DAY
    if end_of_day:
        minutes += MINUTES_PER_DAY
    return minutes


def minutes_to_datetime(epoch: date, minutes: int) -> datetime:
    """Convert relative minutes back to a wall-clock datetime for display."""
    return datetime.combine(epoch, time()) + timedelta(minutes=minutes)


def _coerce_date(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return date.fromisoformat(text)
    raise ValueError(f"expected an ISO date (YYYY-MM-DD), got {value!r}")


class Job(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    job_id: str = Field(min_length=1)
    product: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    due_date: date
    # 1 = highest priority, 5 = lowest.  Kept as an integer so the weight
    # table lives in config.json instead of being hard-coded here.
    priority: int = Field(default=3, ge=1, le=5)
    release_date: date | None = None
    material_ready_date: date | None = None
    # Exact ready time in minutes from epoch, for orders inserted "now".
    ready_min: int | None = Field(default=None, ge=0)

    @field_validator("due_date", "release_date", "material_ready_date", mode="before")
    @classmethod
    def _parse_date(cls, value: object) -> object:
        return _coerce_date(value)


class Operation(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    op_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    seq: int = Field(ge=1)
    name: str = ""
    duration_min: int = Field(gt=0)
    eligible_resources: list[str] = Field(min_length=1)
    # Changeover family, e.g. product family.  Same family means no setup.
    family: str = "default"

    @field_validator("eligible_resources", mode="before")
    @classmethod
    def _split_resources(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("eligible_resources")
    @classmethod
    def _unique_resources(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("eligible_resources contains duplicate resource ids")
        return value


class Resource(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    resource_id: str = Field(min_length=1)
    name: str = ""


class Changeover(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    from_family: str = Field(min_length=1)
    to_family: str = Field(min_length=1)
    minutes: int = Field(ge=0)


class CalendarWindow(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    resource_id: str = Field(min_length=1)
    day: int = Field(ge=1)
    shift_start_min: int = Field(ge=0, le=MINUTES_PER_DAY)
    shift_end_min: int = Field(gt=0, le=MINUTES_PER_DAY)
    # Optional wall-clock date for the row.  When present it anchors the
    # problem epoch (day 1 = earliest calendar date) and is cross-checked
    # against ``day``.
    calendar_date: date | None = Field(default=None, alias="date")

    @field_validator("calendar_date", mode="before")
    @classmethod
    def _parse_date(cls, value: object) -> object:
        return _coerce_date(value)

    @model_validator(mode="after")
    def _validate_window(self) -> "CalendarWindow":
        if self.shift_end_min <= self.shift_start_min:
            raise ValueError(
                f"calendar window end ({self.shift_end_min}) must be after start "
                f"({self.shift_start_min})"
            )
        return self


class ScheduleInput(BaseModel):
    """A complete deterministic scheduling problem."""

    model_config = ConfigDict(str_strip_whitespace=True)

    epoch_date: date | None = None
    jobs: list[Job] = Field(min_length=1)
    operations: list[Operation] = Field(min_length=1)
    resources: list[Resource] = Field(min_length=1)
    changeovers: list[Changeover] = Field(default_factory=list)
    calendar: list[CalendarWindow] = Field(default_factory=list)

    @field_validator("epoch_date", mode="before")
    @classmethod
    def _parse_epoch(cls, value: object) -> object:
        return _coerce_date(value)

    @model_validator(mode="after")
    def _validate_references(self) -> "ScheduleInput":
        calendar_dates = [
            window.calendar_date for window in self.calendar if window.calendar_date is not None
        ]
        if self.epoch_date is None and calendar_dates:
            self.epoch_date = min(calendar_dates)
        if self.epoch_date is None:
            dates = [job.due_date for job in self.jobs]
            dates += [job.release_date for job in self.jobs if job.release_date]
            dates += [job.material_ready_date for job in self.jobs if job.material_ready_date]
            self.epoch_date = min(dates)

        job_ids = [job.job_id for job in self.jobs]
        if len(job_ids) != len(set(job_ids)):
            duplicates = sorted({item for item in job_ids if job_ids.count(item) > 1})
            raise ValueError(f"duplicate job_id(s): {', '.join(duplicates)}")

        resource_ids = [resource.resource_id for resource in self.resources]
        if len(resource_ids) != len(set(resource_ids)):
            duplicates = sorted({item for item in resource_ids if resource_ids.count(item) > 1})
            raise ValueError(f"duplicate resource_id(s): {', '.join(duplicates)}")

        op_ids = [operation.op_id for operation in self.operations]
        if len(op_ids) != len(set(op_ids)):
            duplicates = sorted({item for item in op_ids if op_ids.count(item) > 1})
            raise ValueError(f"duplicate op_id(s): {', '.join(duplicates)}")

        known_jobs = set(job_ids)
        known_resources = set(resource_ids)
        for operation in self.operations:
            if operation.job_id not in known_jobs:
                raise ValueError(
                    f"operation {operation.op_id!r} references unknown job {operation.job_id!r}"
                )
            unknown = [r for r in operation.eligible_resources if r not in known_resources]
            if unknown:
                raise ValueError(
                    f"operation {operation.op_id!r} references unknown resource(s): "
                    f"{', '.join(unknown)}"
                )

        ops_by_job: dict[str, list[int]] = {}
        for operation in self.operations:
            ops_by_job.setdefault(operation.job_id, []).append(operation.seq)
        for job_id in job_ids:
            seqs = sorted(ops_by_job.get(job_id, []))
            if not seqs:
                raise ValueError(f"job {job_id!r} has no operations")
            if seqs != list(range(1, len(seqs) + 1)):
                raise ValueError(
                    f"job {job_id!r} operation seq must be contiguous 1..n, got {seqs}"
                )

        pairs: set[tuple[str, str]] = set()
        for changeover in self.changeovers:
            pair = (changeover.from_family, changeover.to_family)
            if pair in pairs:
                raise ValueError(f"duplicate changeover pair {pair!r}")
            pairs.add(pair)

        for window in self.calendar:
            if window.resource_id not in known_resources:
                raise ValueError(
                    f"calendar references unknown resource {window.resource_id!r}"
                )
            if window.calendar_date is not None:
                expected_day = (window.calendar_date - self.epoch_date).days + 1
                if window.day != expected_day:
                    raise ValueError(
                        f"calendar row for {window.resource_id!r} on {window.calendar_date} "
                        f"has day={window.day}, expected {expected_day} from epoch "
                        f"{self.epoch_date}"
                    )
        return self

    # -- helpers ---------------------------------------------------------
    def job(self, job_id: str) -> Job:
        for job in self.jobs:
            if job.job_id == job_id:
                return job
        raise KeyError(job_id)

    def resource(self, resource_id: str) -> Resource:
        for resource in self.resources:
            if resource.resource_id == resource_id:
                return resource
        raise KeyError(resource_id)

    def operations_for_job(self, job_id: str) -> list[Operation]:
        return sorted(
            (operation for operation in self.operations if operation.job_id == job_id),
            key=lambda operation: operation.seq,
        )

    def due_minutes(self, job: Job) -> int:
        assert self.epoch_date is not None
        return date_to_minutes(job.due_date, self.epoch_date, end_of_day=True)

    def ready_minutes(self, job: Job) -> int:
        """Earliest start for the job: release date and material readiness."""
        assert self.epoch_date is not None
        candidates = [0]
        if job.release_date is not None:
            candidates.append(date_to_minutes(job.release_date, self.epoch_date))
        if job.material_ready_date is not None:
            candidates.append(date_to_minutes(job.material_ready_date, self.epoch_date))
        if job.ready_min is not None:
            candidates.append(job.ready_min)
        return max(candidates)

    def calendar_minutes(self, resource_id: str) -> list[tuple[int, int]]:
        """Absolute working windows ``(start, end)`` for a resource."""
        windows: list[tuple[int, int]] = []
        for window in self.calendar:
            if window.resource_id != resource_id:
                continue
            day_offset = (window.day - 1) * MINUTES_PER_DAY
            windows.append(
                (day_offset + window.shift_start_min, day_offset + window.shift_end_min)
            )
        return sorted(windows)

    def changeover_minutes(self, from_family: str, to_family: str) -> int:
        if from_family == to_family:
            return 0
        for changeover in self.changeovers:
            if (
                changeover.from_family == from_family
                and changeover.to_family == to_family
            ):
                return changeover.minutes
        return 0

    def template_job_for_product(self, product: str) -> Job | None:
        """First job (by job_id) with the requested product, used as routing."""
        matches = [job for job in self.jobs if job.product == product]
        return sorted(matches, key=lambda job: job.job_id)[0] if matches else None


class InsertRequest(BaseModel):
    """A structured urgent-order request accepted by the orchestrator."""

    model_config = ConfigDict(str_strip_whitespace=True)

    job_id: str = Field(min_length=1)
    product: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    due_date: date
    priority: int = Field(ge=1, le=5)
    protect: Literal["urgent", "high_priority", "min_changeover"]

    @field_validator("due_date", mode="before")
    @classmethod
    def _parse_due(cls, value: object) -> object:
        return _coerce_date(value)


class AffectedOrder(BaseModel):
    order_id: str
    delay_min: int = Field(ge=0)
    reason: str


class ScheduledOperation(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    op_id: str
    job_id: str
    seq: int = Field(ge=1)
    name: str = ""
    resource_id: str
    start_min: int = Field(ge=0)
    end_min: int = Field(ge=0)
    duration_min: int = Field(gt=0)
    family: str = "default"

    @model_validator(mode="after")
    def _validate_interval(self) -> "ScheduledOperation":
        if self.end_min < self.start_min:
            raise ValueError(
                f"operation {self.op_id!r} ends before it starts "
                f"({self.start_min} > {self.end_min})"
            )
        return self


class ScheduleResult(BaseModel):
    """A solved (or attempted) schedule plus the problem it belongs to."""

    status: str
    objective_value: int | None = None
    operations: list[ScheduledOperation] = Field(default_factory=list)
    input: ScheduleInput
    total_tardiness_min: int = 0
    total_changeover_minutes: int = 0
    changeover_count: int = 0
    makespan_min: int = 0
    solve_seconds: float = 0.0
    solver_version: str | None = None
    message: str | None = None


class InsertPlan(BaseModel):
    """One reroute option shown to a planner."""

    strategy: str
    urgent_job_on_time: bool
    affected_orders: list[AffectedOrder] = Field(default_factory=list)
    changeover_delta: int = 0
    rendered_text: str = ""
    # Extra context useful to callers; kept out of the compact MCP/JSON view.
    urgent_job_id: str = ""
    urgent_due_min: int | None = None
    urgent_completion_min: int | None = None
    urgent_due_date: date | None = None
    changeover_minutes_delta: int = 0
    solver_status: str = "OPTIMAL"
    validation_passed: bool = True
    message: str | None = None
    recommended: bool = False
    schedule: ScheduleResult | None = Field(default=None, exclude=True)
