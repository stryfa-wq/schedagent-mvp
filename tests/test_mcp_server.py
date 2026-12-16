"""Tests for the FastMCP tool layer: MCP must be a thin wrapper.

The tests call the tool functions directly and also go through the real
stdio client, checking that ``insert_order`` output matches the CLI's
orchestrator rendering byte-for-byte.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from aps_agent.explain import render_plans
from aps_agent.io_excel import sample_problem, write_sample_workbook
from aps_agent.models import InsertRequest, ScheduleResult
from aps_agent.orchestrator import run_insert
from aps_agent.solver_cpsat import solve
from mcp_server import server

ORDER = {
    "job_id": "P-041",
    "product": "Housing",
    "quantity": 200,
    "due_date": "2026-12-16",
    "priority": 1,
    "protect": "urgent",
}


@pytest.fixture()
def baseline_file(tmp_path: Path) -> Path:
    problem = sample_problem()
    result = solve(problem)
    path = tmp_path / "baseline.json"
    path.write_text(
        json.dumps(result.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8"
    )
    return path


def test_server_registers_four_tools_with_flat_parameters():
    tools = asyncio.run(server.mcp.list_tools())
    assert sorted(tool.name for tool in tools) == [
        "explain_impact",
        "insert_order",
        "solve_baseline",
        "validate_schedule",
    ]
    schemas = {tool.name: tool.inputSchema for tool in tools}
    assert set(schemas["insert_order"]["properties"]) == {
        "order_json",
        "baseline_path",
        "freeze_window_min",
        "now_min",
    }
    assert "params" not in schemas["insert_order"]["properties"]
    assert set(schemas["solve_baseline"]["properties"]) == {
        "input_dir",
        "workbook_name",
        "output_dir",
    }


def test_insert_order_matches_orchestrator_text(baseline_file: Path):
    baseline = ScheduleResult.model_validate_json(baseline_file.read_text(encoding="utf-8"))
    response = json.loads(
        server.insert_order(
            order_json=json.dumps(ORDER),
            baseline_path=str(baseline_file),
        )
    )
    assert response["ok"] is True
    expected = render_plans(
        run_insert(
            baseline,
            InsertRequest.model_validate(ORDER),
            freeze_window_min=120,
        )
    )
    assert response["rendered_text"] == expected
    assert len(response["plans"]) == 3
    assert Path(response["insert_result_path"]).exists()


def test_solve_baseline_and_validate_schedule_round_trip(tmp_path: Path):
    write_sample_workbook(tmp_path / "sample.xlsx")
    solved = json.loads(
        server.solve_baseline(
            input_dir=str(tmp_path),
            output_dir=str(tmp_path / "out"),
        )
    )
    assert solved["ok"] is True
    assert solved["validation_passed"] is True
    validated = json.loads(
        server.validate_schedule(
            input_dir=str(tmp_path),
            schedule_path=solved["baseline_path"],
        )
    )
    assert validated["validation"] == "PASS"
    assert validated["violations"] == []


def test_explain_impact_reads_insert_result(tmp_path: Path, baseline_file: Path):
    inserted = json.loads(
        server.insert_order(
            order_json=json.dumps(ORDER),
            baseline_path=str(baseline_file),
        )
    )
    explained = json.loads(
        server.explain_impact(insert_result_path=inserted["insert_result_path"])
    )
    assert explained["ok"] is True
    assert explained["text"] == inserted["rendered_text"]


def test_invalid_input_returns_actionable_json_error(tmp_path: Path):
    response = json.loads(
        server.insert_order(
            order_json='{"job_id": "P-041"}',
            baseline_path=str(tmp_path / "missing.json"),
        )
    )
    assert response["ok"] is False
    assert "error" in response


def test_real_stdio_client_lists_and_calls_tool(tmp_path: Path):
    """Spawn the actual stdio server and call a tool through MCP."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    write_sample_workbook(tmp_path / "sample.xlsx")

    async def run() -> None:
        parameters = StdioServerParameters(
            command=server.sys.executable, args=["-m", "mcp_server.server"]
        )
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert sorted(tool.name for tool in tools.tools) == [
                    "explain_impact",
                    "insert_order",
                    "solve_baseline",
                    "validate_schedule",
                ]
                result = await session.call_tool(
                    "solve_baseline",
                    {"input_dir": str(tmp_path), "output_dir": str(tmp_path / "out")},
                )
                assert result.isError is False
                payload = json.loads(result.content[0].text)
                assert payload["ok"] is True
                assert payload["validation_passed"] is True

    asyncio.run(run())
