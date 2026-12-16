"""Excel input/output for SchedAgent.

The workbook is the primary planner-facing interface.  Input sheets are:

``Jobs``, ``Operations``, ``Resources``, ``Changeovers`` and ``Calendar``.

All read errors name the sheet, column and row so a planner can fix the
workbook without reading a Python traceback.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable

from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.chart.series import Series
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import ValidationError

from .models import (
    CalendarWindow,
    Changeover,
    Job,
    Operation,
    Resource,
    ScheduleInput,
    ScheduleResult,
    ScheduledOperation,
    minutes_to_datetime,
)

SHEETS = ("Jobs", "Operations", "Resources", "Changeovers", "Calendar")

REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "Jobs": ("job_id", "product", "quantity", "due_date", "priority"),
    "Operations": (
        "op_id",
        "job_id",
        "seq",
        "duration_min",
        "eligible_resources",
    ),
    "Resources": ("resource_id",),
    "Changeovers": ("from_family", "to_family", "minutes"),
    "Calendar": ("resource_id", "day", "shift_start_min", "shift_end_min"),
}

OPTIONAL_COLUMNS: dict[str, tuple[str, ...]] = {
    "Jobs": ("release_date", "material_ready_date"),
    "Operations": ("name", "family"),
    "Resources": ("name",),
    "Changeovers": (),
    "Calendar": ("date",),
}

HEADER_FILL = PatternFill("solid", fgColor="1F4E78")
HEADER_FONT = Font(name="Arial", bold=True, color="FFFFFF")
BODY_FONT = Font(name="Arial")
TITLE_FONT = Font(name="Arial", bold=True, size=14)
THIN_BORDER = Border(
    left=Side(style="thin", color="D9E2F3"),
    right=Side(style="thin", color="D9E2F3"),
    top=Side(style="thin", color="D9E2F3"),
    bottom=Side(style="thin", color="D9E2F3"),
)


class ExcelFormatError(ValueError):
    """A workbook error that points at a sheet, column and row."""

    def __init__(
        self,
        message: str,
        *,
        sheet: str | None = None,
        column: str | None = None,
        row: int | None = None,
    ) -> None:
        self.sheet = sheet
        self.column = column
        self.row = row
        location = []
        if sheet:
            location.append(f"sheet={sheet}")
        if column:
            location.append(f"column={column}")
        if row is not None:
            location.append(f"row={row}")
        prefix = f"Excel 错误 ({', '.join(location)}): " if location else "Excel 错误: "
        super().__init__(prefix + message)


def _normalize_header(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _read_sheet_rows(
    workbook: Workbook, sheet_name: str, required: Iterable[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    if sheet_name not in workbook.sheetnames:
        raise ExcelFormatError(
            f"缺少工作表 {sheet_name!r}；模板必须包含 {', '.join(SHEETS)}",
            sheet=sheet_name,
        )
    worksheet = workbook[sheet_name]
    header_cells = next(worksheet.iter_rows(min_row=1, max_row=1, values_only=True), None)
    if header_cells is None:
        raise ExcelFormatError("工作表为空，缺少表头", sheet=sheet_name)
    headers = [_normalize_header(cell) for cell in header_cells]
    # Drop trailing empty header cells created by formatting an entire row.
    while headers and not headers[-1]:
        headers.pop()
    if not headers:
        raise ExcelFormatError("工作表缺少表头", sheet=sheet_name)
    if len(headers) != len(set(headers)):
        duplicates = sorted({item for item in headers if headers.count(item) > 1})
        raise ExcelFormatError(
            f"表头重复: {', '.join(duplicates)}", sheet=sheet_name, column=duplicates[0]
        )
    missing = [column for column in required if column not in headers]
    if missing:
        raise ExcelFormatError(
            f"缺少必填列: {', '.join(missing)}；现有列: {', '.join(headers)}",
            sheet=sheet_name,
            column=missing[0],
        )

    rows: list[dict[str, Any]] = []
    for row_index, values in enumerate(
        worksheet.iter_rows(min_row=2, values_only=True), start=2
    ):
        # Skip completely empty rows (common when a user pre-formats a sheet).
        if values is None or all(value is None or str(value).strip() == "" for value in values):
            continue
        row: dict[str, Any] = {}
        for index, header in enumerate(headers):
            value = values[index] if index < len(values) else None
            if isinstance(value, str):
                value = value.strip()
            if value == "":
                value = None
            row[header] = value
        row["__row__"] = row_index
        rows.append(row)
    return rows, headers


def _validate_rows(
    sheet_name: str,
    rows: list[dict[str, Any]],
    model: type,
    required: Iterable[str],
    optional: Iterable[str] = (),
) -> list[Any]:
    allowed = set(required) | set(optional)
    result = []
    for row in rows:
        row_number = row["__row__"]
        payload = {key: value for key, value in row.items() if key != "__row__" and key in allowed}
        # Remove None for optional fields so Pydantic defaults apply.
        for key in list(payload):
            if payload[key] is None and key in set(optional):
                payload.pop(key)
        try:
            result.append(model.model_validate(payload))
        except ValidationError as exc:
            first = exc.errors()[0]
            location = first.get("loc", ())
            column = str(location[0]) if location else None
            detail = first.get("msg", "字段校验失败")
            raise ExcelFormatError(
                f"数据校验失败: {detail}",
                sheet=sheet_name,
                column=column,
                row=row_number,
            ) from exc
    return result


def read_schedule_input(path: str | Path) -> ScheduleInput:
    """Read the five-sheet workbook into a validated :class:`ScheduleInput`."""
    workbook_path = Path(path)
    if not workbook_path.exists():
        raise ExcelFormatError(f"文件不存在: {workbook_path}")
    try:
        workbook = load_workbook(workbook_path, data_only=True, read_only=False)
    except Exception as exc:  # openpyxl raises several exception types
        raise ExcelFormatError(f"无法读取工作簿: {exc}") from exc

    try:
        jobs_rows, _ = _read_sheet_rows(workbook, "Jobs", REQUIRED_COLUMNS["Jobs"])
        ops_rows, _ = _read_sheet_rows(
            workbook, "Operations", REQUIRED_COLUMNS["Operations"]
        )
        resources_rows, _ = _read_sheet_rows(
            workbook, "Resources", REQUIRED_COLUMNS["Resources"]
        )

        # Changeovers and Calendar are optional for a minimal problem.
        if "Changeovers" in workbook.sheetnames:
            changeovers_rows, _ = _read_sheet_rows(
                workbook, "Changeovers", REQUIRED_COLUMNS["Changeovers"]
            )
        else:
            changeovers_rows = []
        if "Calendar" in workbook.sheetnames:
            calendar_rows, _ = _read_sheet_rows(
                workbook, "Calendar", REQUIRED_COLUMNS["Calendar"]
            )
        else:
            calendar_rows = []

        jobs = _validate_rows(
            "Jobs", jobs_rows, Job, REQUIRED_COLUMNS["Jobs"], OPTIONAL_COLUMNS["Jobs"]
        )
        operations = _validate_rows(
            "Operations",
            ops_rows,
            Operation,
            REQUIRED_COLUMNS["Operations"],
            OPTIONAL_COLUMNS["Operations"],
        )
        resources = _validate_rows(
            "Resources",
            resources_rows,
            Resource,
            REQUIRED_COLUMNS["Resources"],
            OPTIONAL_COLUMNS["Resources"],
        )
        changeovers = _validate_rows(
            "Changeovers",
            changeovers_rows,
            Changeover,
            REQUIRED_COLUMNS["Changeovers"],
        )
        calendar = _validate_rows(
            "Calendar",
            calendar_rows,
            CalendarWindow,
            REQUIRED_COLUMNS["Calendar"],
            OPTIONAL_COLUMNS["Calendar"],
        )
    finally:
        workbook.close()

    try:
        return ScheduleInput(
            jobs=jobs,
            operations=operations,
            resources=resources,
            changeovers=changeovers,
            calendar=calendar,
        )
    except ValidationError as exc:
        first = exc.errors()[0]
        location = ".".join(str(item) for item in first.get("loc", ()))
        raise ExcelFormatError(
            f"工作簿跨表引用校验失败: {first.get('msg', 'invalid')}",
            sheet=location or None,
        ) from exc


def _style_header(worksheet: Any, row: int = 1) -> None:
    for cell in worksheet[row]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = THIN_BORDER


def _style_body(worksheet: Any, start_row: int = 2) -> None:
    for row in worksheet.iter_rows(min_row=start_row):
        for cell in row:
            cell.font = BODY_FONT
            cell.border = THIN_BORDER


def _autosize(worksheet: Any) -> None:
    for column_cells in worksheet.columns:
        length = 0
        letter = get_column_letter(column_cells[0].column)
        for cell in column_cells:
            if cell.value is None:
                continue
            length = max(length, len(str(cell.value)))
        worksheet.column_dimensions[letter].width = min(max(length + 2, 10), 48)


def _write_table(
    worksheet: Any,
    headers: list[str],
    rows: list[list[Any]],
    *,
    date_columns: set[str] | None = None,
) -> None:
    worksheet.append(headers)
    _style_header(worksheet)
    for row in rows:
        worksheet.append(row)
    _style_body(worksheet, start_row=2)
    worksheet.freeze_panes = "A2"
    for column_index, header in enumerate(headers, start=1):
        if date_columns and header in date_columns:
            for row_index in range(2, len(rows) + 2):
                worksheet.cell(row=row_index, column=column_index).number_format = "yyyy-mm-dd"
    _autosize(worksheet)


def _job_rows(jobs: list[Job]) -> list[list[Any]]:
    return [
        [
            job.job_id,
            job.product,
            job.quantity,
            job.due_date,
            job.priority,
            job.release_date,
            job.material_ready_date,
        ]
        for job in jobs
    ]


def _operation_rows(operations: list[Operation]) -> list[list[Any]]:
    return [
        [
            operation.op_id,
            operation.job_id,
            operation.seq,
            operation.name,
            operation.duration_min,
            ", ".join(operation.eligible_resources),
            operation.family,
        ]
        for operation in operations
    ]


def _resource_rows(resources: list[Resource]) -> list[list[Any]]:
    return [[resource.resource_id, resource.name] for resource in resources]


def _changeover_rows(changeovers: list[Changeover]) -> list[list[Any]]:
    return [[item.from_family, item.to_family, item.minutes] for item in changeovers]


def _calendar_rows(
    calendar: list[CalendarWindow], epoch_date: date | None
) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for item in calendar:
        calendar_date = item.calendar_date
        if calendar_date is None and epoch_date is not None:
            calendar_date = epoch_date + timedelta(days=item.day - 1)
        rows.append(
            [
                item.resource_id,
                item.day,
                item.shift_start_min,
                item.shift_end_min,
                calendar_date,
            ]
        )
    return rows


def write_input_workbook(problem: ScheduleInput, path: str | Path) -> Path:
    """Write a problem back to the five-sheet template format."""
    workbook = Workbook()
    workbook.remove(workbook.active)
    sheets = {
        "Jobs": (
            [
                "job_id",
                "product",
                "quantity",
                "due_date",
                "priority",
                "release_date",
                "material_ready_date",
            ],
            _job_rows(problem.jobs),
            {"due_date", "release_date", "material_ready_date"},
        ),
        "Operations": (
            ["op_id", "job_id", "seq", "name", "duration_min", "eligible_resources", "family"],
            _operation_rows(problem.operations),
            set(),
        ),
        "Resources": (["resource_id", "name"], _resource_rows(problem.resources), set()),
        "Changeovers": (
            ["from_family", "to_family", "minutes"],
            _changeover_rows(problem.changeovers),
            set(),
        ),
        "Calendar": (
            ["resource_id", "day", "shift_start_min", "shift_end_min", "date"],
            _calendar_rows(problem.calendar, problem.epoch_date),
            {"date"},
        ),
    }
    for sheet_name in SHEETS:
        headers, rows, date_columns = sheets[sheet_name]
        worksheet = workbook.create_sheet(sheet_name)
        _write_table(worksheet, headers, rows, date_columns=date_columns)
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    return output_path


def sample_problem() -> ScheduleInput:
    """Build the deterministic job-shop example used by ``aps demo``.

    Three resources, eight existing orders, five working days.  Due dates and
    durations are deliberately tight enough that an urgent order creates a real
    trade-off instead of a trivial insert.
    """
    epoch = date(2026, 12, 15)
    jobs = [
        Job(job_id="J-001", product="Housing", quantity=100, due_date=date(2026, 12, 16), priority=1),
        Job(job_id="J-002", product="Housing", quantity=80, due_date=date(2026, 12, 16), priority=2),
        Job(job_id="J-003", product="Bracket", quantity=200, due_date=date(2026, 12, 16), priority=2),
        Job(job_id="J-004", product="Bracket", quantity=150, due_date=date(2026, 12, 17), priority=3),
        Job(job_id="J-005", product="Shaft", quantity=300, due_date=date(2026, 12, 17), priority=2),
        Job(job_id="J-006", product="Shaft", quantity=120, due_date=date(2026, 12, 18), priority=3),
        Job(job_id="J-007", product="Housing", quantity=60, due_date=date(2026, 12, 18), priority=3),
        Job(job_id="J-008", product="Bracket", quantity=90, due_date=date(2026, 12, 19), priority=4),
    ]
    resources = [
        Resource(resource_id="CNC-1", name="CNC 加工中心"),
        Resource(resource_id="Assembly-1", name="装配线 1"),
        Resource(resource_id="Test-1", name="测试台 1"),
    ]
    # Routing templates are defined per product.  Durations are for the
    # template quantity shown in the Jobs sheet; insert_reroute scales them.
    templates = {
        "Housing": [
            ("CNC", "CNC-1", 120, "H"),
            ("Assembly", "Assembly-1", 180, "H"),
            ("Test", "Test-1", 60, "H"),
        ],
        "Bracket": [
            ("CNC", "CNC-1", 90, "B"),
            ("Assembly", "Assembly-1", 120, "B"),
            ("Test", "Test-1", 45, "B"),
        ],
        "Shaft": [
            ("CNC", "CNC-1", 180, "S"),
            ("Assembly", "Assembly-1", 120, "S"),
            ("Test", "Test-1", 60, "S"),
        ],
    }
    operations: list[Operation] = []
    for job in jobs:
        for seq, (name, resource_id, duration, family) in enumerate(
            templates[job.product], start=1
        ):
            operations.append(
                Operation(
                    op_id=f"{job.job_id}-OP{seq}",
                    job_id=job.job_id,
                    seq=seq,
                    name=name,
                    duration_min=duration,
                    eligible_resources=[resource_id],
                    family=family,
                )
            )
    changeovers = [
        Changeover(from_family="H", to_family="B", minutes=30),
        Changeover(from_family="B", to_family="H", minutes=30),
        Changeover(from_family="H", to_family="S", minutes=45),
        Changeover(from_family="S", to_family="H", minutes=45),
        Changeover(from_family="B", to_family="S", minutes=20),
        Changeover(from_family="S", to_family="B", minutes=20),
    ]
    # One 8-hour shift per day for five days.
    calendar = [
        CalendarWindow(resource_id=resource.resource_id, day=day, shift_start_min=480, shift_end_min=960)
        for resource in resources
        for day in range(1, 6)
    ]
    return ScheduleInput(
        epoch_date=epoch,
        jobs=jobs,
        operations=operations,
        resources=resources,
        changeovers=changeovers,
        calendar=calendar,
    )


def write_sample_workbook(path: str | Path) -> Path:
    return write_input_workbook(sample_problem(), path)


def read_result_json(path: str | Path) -> ScheduleResult:
    with Path(path).open("r", encoding="utf-8") as handle:
        return ScheduleResult.model_validate(json.load(handle))


def write_result_json(result: ScheduleResult, path: str | Path) -> Path:
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return output_path


def _schedule_rows(problem: ScheduleInput, result: ScheduleResult) -> list[list[Any]]:
    assert problem.epoch_date is not None
    rows: list[list[Any]] = []
    for op in sorted(result.operations, key=lambda item: (item.start_min, item.resource_id, item.op_id)):
        start_dt = minutes_to_datetime(problem.epoch_date, op.start_min)
        end_dt = minutes_to_datetime(problem.epoch_date, op.end_min)
        rows.append(
            [
                op.op_id,
                op.job_id,
                op.seq,
                op.name,
                op.resource_id,
                op.start_min,
                op.end_min,
                op.duration_min,
                start_dt.strftime("%Y-%m-%d %H:%M"),
                end_dt.strftime("%Y-%m-%d %H:%M"),
                op.family,
            ]
        )
    return rows


def write_result_workbook(
    problem: ScheduleInput,
    result: ScheduleResult,
    path: str | Path,
    *,
    violations: list[Any] | None = None,
) -> Path:
    """Write a planner-facing result workbook with schedule and Gantt chart."""
    workbook = Workbook()
    workbook.remove(workbook.active)

    summary = workbook.create_sheet("Summary")
    summary["A1"] = "SchedAgent 排产结果"
    summary["A1"].font = TITLE_FONT
    summary_rows = [
        ("status", result.status),
        ("objective_value", result.objective_value),
        ("total_tardiness_min", result.total_tardiness_min),
        ("total_changeover_minutes", result.total_changeover_minutes),
        ("changeover_count", result.changeover_count),
        ("makespan_min", result.makespan_min),
        ("solve_seconds", round(result.solve_seconds, 3)),
        ("solver_version", result.solver_version),
        ("validation", "PASS" if not violations else "FAIL"),
        ("violations", len(violations or [])),
    ]
    summary.append([])
    summary.append(["指标", "值"])
    _style_header(summary, row=3)
    for key, value in summary_rows:
        summary.append([key, value])
    _style_body(summary, start_row=4)
    _autosize(summary)

    schedule_sheet = workbook.create_sheet("Schedule")
    schedule_headers = [
        "op_id",
        "job_id",
        "seq",
        "name",
        "resource_id",
        "start_min",
        "end_min",
        "duration_min",
        "start_time",
        "end_time",
        "family",
    ]
    _write_table(
        schedule_sheet,
        schedule_headers,
        _schedule_rows(problem, result),
    )

    # Job-level due-date / tardiness summary is useful even without a Gantt.
    job_sheet = workbook.create_sheet("JobsSummary")
    job_headers = ["job_id", "product", "quantity", "priority", "due_date", "completion", "tardiness_min"]
    job_rows: list[list[Any]] = []
    assert problem.epoch_date is not None
    for job in problem.jobs:
        ends = [op.end_min for op in result.operations if op.job_id == job.job_id]
        completion = max(ends) if ends else None
        tardiness = (
            max(0, completion - problem.due_minutes(job)) if completion is not None else None
        )
        completion_text = (
            minutes_to_datetime(problem.epoch_date, completion).strftime("%Y-%m-%d %H:%M")
            if completion is not None
            else ""
        )
        job_rows.append(
            [
                job.job_id,
                job.product,
                job.quantity,
                job.priority,
                job.due_date,
                completion_text,
                tardiness,
            ]
        )
    _write_table(job_sheet, job_headers, job_rows, date_columns={"due_date"})

    gantt_sheet = workbook.create_sheet("Gantt")
    gantt_headers = [
        "resource_id",
        "op_id",
        "job_id",
        "label",
        "start_min",
        "duration_min",
        "end_min",
    ]
    gantt_rows = []
    for op in sorted(
        result.operations, key=lambda item: (item.resource_id, item.start_min, item.op_id)
    ):
        gantt_rows.append(
            [
                op.resource_id,
                op.op_id,
                op.job_id,
                f"{op.resource_id} | {op.op_id}",
                op.start_min,
                op.duration_min,
                op.end_min,
            ]
        )
    _write_table(gantt_sheet, gantt_headers, gantt_rows)

    if gantt_rows:
        chart = BarChart()
        chart.type = "bar"
        chart.grouping = "stacked"
        chart.overlap = 100
        chart.title = "Gantt (minutes from epoch)"
        chart.y_axis.title = "Resource / operation"
        chart.x_axis.title = "Minutes"
        chart.y_axis.delete = False
        chart.x_axis.delete = False
        data = Reference(
            gantt_sheet,
            min_col=5,
            max_col=6,
            min_row=1,
            max_row=len(gantt_rows) + 1,
        )
        categories = Reference(
            gantt_sheet,
            min_col=4,
            min_row=2,
            max_row=len(gantt_rows) + 1,
        )
        chart.add_data(data, titles_from_data=True)
        chart.set_categories(categories)
        if len(chart.series) >= 1:
            offset_series: Series = chart.series[0]
            offset_series.graphicalProperties.noFill = True
            offset_series.graphicalProperties.line.noFill = True
        chart.height = max(8, min(30, 0.5 * len(gantt_rows) + 4))
        chart.width = 24
        gantt_sheet.add_chart(chart, "I2")

    if violations:
        violation_sheet = workbook.create_sheet("Violations")
        _write_table(
            violation_sheet,
            ["code", "message", "op_id", "job_id", "resource_id"],
            [
                [
                    getattr(item, "code", ""),
                    getattr(item, "message", str(item)),
                    getattr(item, "op_id", "") or "",
                    getattr(item, "job_id", "") or "",
                    getattr(item, "resource_id", "") or "",
                ]
                for item in violations
            ],
        )

    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    return output_path


def write_schedule_json(
    problem: ScheduleInput, operations: list[ScheduledOperation], path: str | Path
) -> Path:
    """Write a standalone schedule JSON (useful for hand-built validator tests)."""
    payload = {
        "input": problem.model_dump(mode="json"),
        "operations": [op.model_dump(mode="json") for op in operations],
    }
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return output_path
