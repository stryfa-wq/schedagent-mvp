"""Command-line interface: ``aps demo|solve|insert|validate``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .explain import render_plans
from .io_excel import (
    ExcelFormatError,
    read_schedule_input,
    write_result_workbook,
    write_sample_workbook,
)
from .models import InsertRequest, ScheduleResult
from .orchestrator import plans_payload, run_insert
from .solver_cpsat import solve
from .validator import independent_validate

DEFAULT_OUTPUT = Path("output")
DEFAULT_BASELINE = DEFAULT_OUTPUT / "baseline.json"
DEFAULT_RESULT_XLSX = DEFAULT_OUTPUT / "result.xlsx"
DEFAULT_CERT = DEFAULT_OUTPUT / "cert.txt"


def _load_baseline(path: Path) -> ScheduleResult:
    if not path.exists():
        raise SystemExit(
            f"找不到基线计划 {path}。请先运行: aps solve --excel examples/job_shop_sample/sample.xlsx"
        )
    with path.open("r", encoding="utf-8") as handle:
        return ScheduleResult.model_validate(json.load(handle))


def _save_baseline(result: ScheduleResult, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def cmd_demo(args: argparse.Namespace) -> int:
    excel_path = Path(args.excel)
    write_sample_workbook(excel_path)
    print(f"已生成五 sheet 示例工作簿: {excel_path}")
    print("  sheets: Jobs, Operations, Resources, Changeovers, Calendar")
    print(f"下一步: aps solve --excel {excel_path}")
    return 0


def cmd_solve(args: argparse.Namespace) -> int:
    try:
        problem = read_schedule_input(args.excel)
    except ExcelFormatError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    result = solve(problem)
    report = independent_validate(problem, result.operations)
    _save_baseline(result, Path(args.baseline))
    write_result_workbook(problem, result, Path(args.output), violations=report.violations)
    cert = Path(args.cert)
    cert.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"status={result.status}",
        f"objective={result.objective_value}",
        f"total_tardiness_min={result.total_tardiness_min}",
        f"total_changeover_minutes={result.total_changeover_minutes}",
        f"changeover_count={result.changeover_count}",
        f"makespan_min={result.makespan_min}",
        f"operations={len(result.operations)}",
        f"validation={'PASS' if report.passed else 'FAIL'}",
        f"violations={report.error_count}",
        f"solver_version={result.solver_version}",
    ]
    cert.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"status={result.status} objective={result.objective_value}")
    print(
        f"tardiness={result.total_tardiness_min} min "
        f"changeover={result.total_changeover_minutes} min "
        f"({result.changeover_count} events) makespan={result.makespan_min} min"
    )
    print(f"validation={'PASS' if report.passed else 'FAIL'} violations={report.error_count}")
    for violation in report.violations[:20]:
        print(f"  [{violation.code}] {violation.message}")
    print(f"result: {args.output}")
    print(f"cert:   {args.cert}")
    print(f"baseline: {args.baseline}")
    return 0 if result.status in ("OPTIMAL", "FEASIBLE") and report.passed else 1


def cmd_insert(args: argparse.Namespace) -> int:
    baseline = _load_baseline(Path(args.baseline))
    if args.order:
        request_payload = json.loads(args.order)
        request = InsertRequest.model_validate(request_payload)
    else:
        request = InsertRequest(
            job_id=args.job_id,
            product=args.product,
            quantity=args.quantity,
            due_date=args.due_date,
            priority=args.priority,
            protect=args.protect,
        )
    plans = run_insert(
        baseline,
        request,
        freeze_window_min=args.freeze_window,
        now_min=args.now_min,
    )
    print(render_plans(plans))
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(
                {
                    "request": request.model_dump(mode="json"),
                    "freeze_window_min": args.freeze_window,
                    "plans": plans_payload(plans),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"已写入: {output_path}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    try:
        problem = read_schedule_input(args.excel)
    except ExcelFormatError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.baseline:
        result = _load_baseline(Path(args.baseline))
    else:
        result = solve(problem)
    report = independent_validate(problem, result.operations)
    print(f"validation={'PASS' if report.passed else 'FAIL'}")
    print(
        f"checked: operations={report.checked_operations} "
        f"jobs={report.checked_jobs} resources={report.checked_resources}"
    )
    for violation in report.violations:
        print(f"  [ERROR {violation.code}] {violation.message}")
    for warning in report.warnings:
        print(f"  [WARN {warning.code}] {warning.message}")
    return 0 if report.passed else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aps", description="SchedAgent: deterministic APS kernel + orchestrator"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="生成五 sheet 示例工作簿")
    demo.add_argument(
        "--excel",
        default="examples/job_shop_sample/sample.xlsx",
        help="输出工作簿路径",
    )
    demo.set_defaults(func=cmd_demo)

    solve_p = sub.add_parser("solve", help="求解基线计划")
    solve_p.add_argument("--excel", required=True, help="输入工作簿")
    solve_p.add_argument("--output", default=str(DEFAULT_RESULT_XLSX), help="结果工作簿")
    solve_p.add_argument("--baseline", default=str(DEFAULT_BASELINE), help="基线 JSON")
    solve_p.add_argument("--cert", default=str(DEFAULT_CERT), help="证书文本")
    solve_p.set_defaults(func=cmd_solve)

    insert_p = sub.add_parser("insert", help="急单插单推演（进程内，不经 MCP）")
    insert_p.add_argument("--baseline", default=str(DEFAULT_BASELINE), help="基线 JSON")
    insert_p.add_argument("--order", help="急单 JSON 字符串")
    insert_p.add_argument("--job-id", dest="job_id")
    insert_p.add_argument("--product")
    insert_p.add_argument("--quantity", type=int)
    insert_p.add_argument("--due-date", dest="due_date")
    insert_p.add_argument("--priority", type=int, default=1)
    insert_p.add_argument(
        "--protect",
        choices=["urgent", "high_priority", "min_changeover"],
        default="urgent",
    )
    insert_p.add_argument("--freeze-window", type=int, default=120)
    insert_p.add_argument("--now-min", type=int, default=None)
    insert_p.add_argument("--output", default=None, help="输出 JSON 路径")
    insert_p.set_defaults(func=cmd_insert)

    validate_p = sub.add_parser("validate", help="独立校验排程")
    validate_p.add_argument("--excel", required=True, help="输入工作簿")
    validate_p.add_argument("--baseline", default=None, help="待校验的基线 JSON（默认重新求解）")
    validate_p.set_defaults(func=cmd_validate)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "insert" and not args.order:
        missing = [
            name
            for name in ("job_id", "product", "quantity", "due_date")
            if getattr(args, name) in (None, "")
        ]
        if missing:
            parser.error(
                "insert 需要 --order JSON，或提供 --job-id --product --quantity --due-date"
            )
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
