"""FastMCP stdio server exposing four thin tools over the in-process kernel.

This module contains no scheduling logic.  Each tool validates arguments,
calls a module in ``aps_agent`` and returns JSON text.  For local model
clients (DeepSeek Harness, Claude Desktop, Cursor), configure the command as
``aps-mcp`` from the installed environment, or ``uv run python mcp_server/server.py``.

Tool parameters are flat (not wrapped in a ``params`` object) so an LLM client
sees exactly the signatures from the v0.3 design::

    solve_baseline(input_dir, workbook_name="sample.xlsx", output_dir="output")
    insert_order(order_json, baseline_path, freeze_window_min=120, now_min=None)
    validate_schedule(input_dir, workbook_name="sample.xlsx", schedule_path=None)
    explain_impact(insert_result_path)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated

# Allow ``uv run server.py`` / ``python mcp_server/server.py`` from a checkout.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server.fastmcp import FastMCP  # noqa: E402
from pydantic import Field  # noqa: E402

from aps_agent.explain import render_plans  # noqa: E402
from aps_agent.io_excel import read_schedule_input, write_result_workbook  # noqa: E402
from aps_agent.models import InsertPlan, InsertRequest, ScheduleResult  # noqa: E402
from aps_agent.orchestrator import plans_payload, run_insert  # noqa: E402
from aps_agent.solver_cpsat import solve  # noqa: E402
from aps_agent.validator import independent_validate  # noqa: E402

mcp = FastMCP("schedagent_mcp")


def _error(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def _workbook_path(input_dir: str, workbook_name: str) -> Path:
    return Path(input_dir) / workbook_name


def _dump(result: ScheduleResult, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


@mcp.tool(name="solve_baseline", annotations={"readOnlyHint": False, "openWorldHint": False})
def solve_baseline(
    input_dir: Annotated[str, Field(description="包含五 sheet 输入工作簿的目录")],
    workbook_name: Annotated[str, Field(description="工作簿文件名")] = "sample.xlsx",
    output_dir: Annotated[str, Field(description="结果输出目录")] = "output",
) -> str:
    """求解五 sheet Excel 工作簿，写出基线 JSON、结果 Excel 和证书文本。

    返回 JSON：status、objective_value、validation_passed、violations、
    baseline_path、result_xlsx、cert_path。
    """
    try:
        problem = read_schedule_input(_workbook_path(input_dir, workbook_name))
        result = solve(problem)
        output_path = Path(output_dir)
        output_path.mkdir(parents=True, exist_ok=True)
        baseline_path = output_path / "baseline.json"
        _dump(result, baseline_path)
        report = independent_validate(problem, result.operations)
        result_xlsx = write_result_workbook(
            problem, result, output_path / "result.xlsx", violations=report.violations
        )
        cert_path = output_path / "cert.txt"
        cert_path.write_text(
            f"status={result.status}\nobjective={result.objective_value}\n"
            f"validation={'PASS' if report.passed else 'FAIL'}\n"
            f"violations={report.error_count}\n",
            encoding="utf-8",
        )
        return json.dumps(
            {
                "ok": result.status in ("OPTIMAL", "FEASIBLE"),
                "status": result.status,
                "objective_value": result.objective_value,
                "total_tardiness_min": result.total_tardiness_min,
                "total_changeover_minutes": result.total_changeover_minutes,
                "operations": len(result.operations),
                "validation_passed": report.passed,
                "violations": [item.model_dump(mode="json") for item in report.violations],
                "baseline_path": str(baseline_path),
                "result_xlsx": str(result_xlsx),
                "cert_path": str(cert_path),
            },
            ensure_ascii=False,
        )
    except Exception as exc:  # noqa: BLE001 - tool boundary must return JSON
        return _error(f"{type(exc).__name__}: {exc}")


@mcp.tool(name="insert_order", annotations={"readOnlyHint": False, "openWorldHint": False})
def insert_order(
    order_json: Annotated[str, Field(description="急单 JSON 字符串")],
    baseline_path: Annotated[str, Field(description="基线 JSON 文件路径")],
    freeze_window_min: Annotated[int, Field(ge=0, description="冻结窗口分钟数")] = 120,
    now_min: Annotated[int | None, Field(ge=0, description="当前时间（相对 epoch 的分钟）")] = None,
) -> str:
    """对已求解的基线执行急单插单推演，返回三个策略的 JSON 与渲染文本。

    order_json 示例：{"job_id":"P-041","product":"Housing","quantity":200,
    "due_date":"2026-12-16","priority":1,"protect":"urgent"}。
    返回 JSON：request、freeze_window_min、plans（含 affected_orders）、
    rendered_text、insert_result_path。
    """
    try:
        request = InsertRequest.model_validate_json(order_json)
        baseline = ScheduleResult.model_validate_json(
            Path(baseline_path).read_text(encoding="utf-8")
        )
        plans = run_insert(
            baseline,
            request,
            freeze_window_min=freeze_window_min,
            now_min=now_min,
        )
        payload = {
            "ok": True,
            "request": request.model_dump(mode="json"),
            "freeze_window_min": freeze_window_min,
            "plans": plans_payload(plans),
            "rendered_text": render_plans(plans),
        }
        result_path = Path(baseline_path).parent / "insert_result.json"
        result_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        payload["insert_result_path"] = str(result_path)
        return json.dumps(payload, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return _error(f"{type(exc).__name__}: {exc}")


@mcp.tool(name="validate_schedule", annotations={"readOnlyHint": True, "openWorldHint": False})
def validate_schedule(
    input_dir: Annotated[str, Field(description="包含输入工作簿的目录")],
    workbook_name: Annotated[str, Field(description="工作簿文件名")] = "sample.xlsx",
    schedule_path: Annotated[
        str | None, Field(description="待校验的 ScheduleResult JSON；省略则重新求解")
    ] = None,
) -> str:
    """独立校验排程：无重叠、工序顺序、设备资格、日历、齐套/就绪。

    返回 JSON：validation（PASS/FAIL）、violations、warnings、
    checked_operations。
    """
    try:
        problem = read_schedule_input(_workbook_path(input_dir, workbook_name))
        if schedule_path:
            result = ScheduleResult.model_validate_json(
                Path(schedule_path).read_text(encoding="utf-8")
            )
        else:
            result = solve(problem)
        report = independent_validate(problem, result.operations)
        return json.dumps(
            {
                "ok": True,
                "validation": "PASS" if report.passed else "FAIL",
                "violations": [item.model_dump(mode="json") for item in report.violations],
                "warnings": [item.model_dump(mode="json") for item in report.warnings],
                "checked_operations": report.checked_operations,
            },
            ensure_ascii=False,
        )
    except Exception as exc:  # noqa: BLE001
        return _error(f"{type(exc).__name__}: {exc}")


@mcp.tool(name="explain_impact", annotations={"readOnlyHint": True, "openWorldHint": False})
def explain_impact(
    insert_result_path: Annotated[str, Field(description="insert_order 写出的 JSON 文件路径")],
) -> str:
    """读取 insert_result.json，返回可读的插单影响解释文本。

    返回 JSON：text（与 CLI aps insert 相同的渲染文本）、plans。
    """
    try:
        payload = json.loads(Path(insert_result_path).read_text(encoding="utf-8"))
        plans = [InsertPlan.model_validate(item) for item in payload.get("plans", [])]
        if not plans:
            return _error("insert_result 中没有 plans")
        return json.dumps(
            {"ok": True, "text": render_plans(plans), "plans": plans_payload(plans)},
            ensure_ascii=False,
        )
    except Exception as exc:  # noqa: BLE001
        return _error(f"{type(exc).__name__}: {exc}")


def main() -> None:
    """Console-script entry point (``aps-mcp``) for stdio clients."""
    mcp.run()


if __name__ == "__main__":
    main()
