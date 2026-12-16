"""Excel round-trip and error-reporting tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import load_workbook

from aps_agent.io_excel import (
    ExcelFormatError,
    read_schedule_input,
    sample_problem,
    write_result_workbook,
    write_sample_workbook,
)
from aps_agent.solver_cpsat import solve


def test_sample_workbook_has_five_sheets_and_round_trips(tmp_path: Path):
    path = write_sample_workbook(tmp_path / "sample.xlsx")
    workbook = load_workbook(path)
    assert workbook.sheetnames == ["Jobs", "Operations", "Resources", "Changeovers", "Calendar"]
    workbook.close()

    problem = read_schedule_input(path)
    original = sample_problem()
    assert [job.job_id for job in problem.jobs] == [job.job_id for job in original.jobs]
    assert len(problem.operations) == len(original.operations)
    assert len(problem.calendar) == len(original.calendar)


def test_missing_column_reports_sheet_column_and_row(tmp_path: Path):
    path = write_sample_workbook(tmp_path / "broken.xlsx")
    workbook = load_workbook(path)
    workbook["Jobs"].cell(row=1, column=4, value="not_due_date")
    workbook.save(path)
    workbook.close()
    with pytest.raises(ExcelFormatError) as excinfo:
        read_schedule_input(path)
    message = str(excinfo.value)
    assert "Jobs" in message
    assert "due_date" in message


def test_bad_cell_reports_row_and_column(tmp_path: Path):
    path = write_sample_workbook(tmp_path / "bad_quantity.xlsx")
    workbook = load_workbook(path)
    workbook["Jobs"].cell(row=2, column=3, value="not-a-number")
    workbook.save(path)
    workbook.close()
    with pytest.raises(ExcelFormatError) as excinfo:
        read_schedule_input(path)
    error = excinfo.value
    assert error.sheet == "Jobs"
    assert error.column == "quantity"
    assert error.row == 2


def test_unknown_resource_in_operations_is_reported(tmp_path: Path):
    path = write_sample_workbook(tmp_path / "bad_resource.xlsx")
    workbook = load_workbook(path)
    workbook["Operations"].cell(row=2, column=6, value="M-UNKNOWN")
    workbook.save(path)
    workbook.close()
    with pytest.raises(ExcelFormatError) as excinfo:
        read_schedule_input(path)
    assert "unknown resource" in str(excinfo.value)


def test_result_workbook_contains_schedule_and_violations(tmp_path: Path):
    problem = sample_problem()
    result = solve(problem)
    path = write_result_workbook(problem, result, tmp_path / "result.xlsx")
    workbook = load_workbook(path)
    assert "Summary" in workbook.sheetnames
    assert "Schedule" in workbook.sheetnames
    assert "Gantt" in workbook.sheetnames
    assert workbook["Summary"]["B4"].value == result.status
    workbook.close()
