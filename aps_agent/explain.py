"""Deterministic template rendering for insert plans.

No LLM, no network, no solver.  Given an :class:`InsertPlan` (or the raw
fields) render the fixed, planner-readable text format described in v0.3.
"""

from __future__ import annotations

from .models import minutes_to_datetime

from .models import InsertPlan

STRATEGY_LABELS = {
    "urgent": "保护急单",
    "high_priority": "保护高优先级",
    "min_changeover": "最小换线",
}


def format_minutes(minutes: int) -> str:
    """Render a duration as e.g. ``4h`` or ``1h30m`` or ``45m``."""
    minutes = max(0, int(minutes))
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return f"{hours}h{rest}m"
    if hours:
        return f"{hours}h"
    return f"{rest}m"


def format_clock(epoch_date, minutes: int | None) -> str:
    if minutes is None:
        return "未知"
    if epoch_date is None:
        return f"{minutes // 60:02d}:{minutes % 60:02d}"
    return minutes_to_datetime(epoch_date, minutes).strftime("%Y-%m-%d %H:%M")


def render_plan(plan: InsertPlan, *, epoch_date=None) -> str:
    label = STRATEGY_LABELS.get(plan.strategy, plan.strategy)
    urgent_id = plan.urgent_job_id or "急单"
    if plan.urgent_job_on_time and plan.urgent_completion_min is not None and epoch_date is not None:
        on_time = f"{urgent_id} 准时（完成 {format_clock(epoch_date, plan.urgent_completion_min)}）"
    elif plan.urgent_job_on_time:
        on_time = f"{urgent_id} 准时"
    elif plan.urgent_completion_min is not None and plan.urgent_due_min is not None:
        on_time = (
            f"{urgent_id} 延迟 "
            f"{format_minutes(plan.urgent_completion_min - plan.urgent_due_min)}"
        )
    else:
        on_time = f"{urgent_id} 未排入"

    if plan.affected_orders:
        impacts = "；".join(
            f"{item.order_id} 延迟 {format_minutes(item.delay_min)}，原因：{item.reason}"
            for item in plan.affected_orders
        )
    else:
        impacts = "无既有订单延迟"

    changeover = f"换线 {plan.changeover_delta:+d}"
    line = f"方案 {plan.strategy}（{label}）：{on_time}；{impacts}；{changeover}"
    if not plan.validation_passed:
        line += "；[校验未通过]"
    if plan.message:
        line += f"；[说明：{plan.message}]"
    return line


def render_plans(plans: list[InsertPlan]) -> str:
    """Render all plans, one per line, marking the recommended one.

    Shared by ``aps insert`` and the MCP ``insert_order`` / ``explain_impact``
    tools so the text is identical across CLI and MCP clients.
    """
    return "\n".join(
        plan.rendered_text + (" [推荐]" if plan.recommended else "")
        for plan in plans
    )
