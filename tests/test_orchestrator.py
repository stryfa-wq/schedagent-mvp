"""Orchestrator tests: no LLM, no MCP, no network, no API key.

These tests prove the "agent" is a deterministic, independently testable
module.  They call ``run_insert`` directly and assert on the three plans.
"""

from __future__ import annotations

from datetime import date

import pytest

from aps_agent.io_excel import sample_problem
from aps_agent.models import InsertRequest
from aps_agent.orchestrator import plans_payload, run_insert
from aps_agent.solver_cpsat import solve

URGENT = InsertRequest(
    job_id="P-041",
    product="Housing",
    quantity=200,
    due_date=date(2026, 12, 16),
    priority=1,
    protect="urgent",
)


@pytest.fixture(scope="module")
def baseline():
    return solve(sample_problem())


def test_three_plans_in_fixed_order(baseline):
    plans = run_insert(baseline, URGENT, freeze_window_min=120)
    assert [plan.strategy for plan in plans] == ["urgent", "high_priority", "min_changeover"]
    assert sum(plan.recommended for plan in plans) == 1


def test_every_plan_has_required_fields(baseline):
    plans = run_insert(baseline, URGENT, freeze_window_min=120)
    for plan in plans:
        assert isinstance(plan.urgent_job_on_time, bool)
        assert isinstance(plan.changeover_delta, int)
        assert plan.rendered_text
        assert plan.validation_passed, plan.message
        assert plan.urgent_job_id == "P-041"
        for order in plan.affected_orders:
            assert order.order_id
            assert order.delay_min >= 0
            assert order.reason
        # Every affected order must be a pre-existing order, not the urgent one.
        assert all(order.order_id != "P-041" for order in plan.affected_orders)


def test_rendered_text_contains_strategy_and_impacts(baseline):
    plans = run_insert(baseline, URGENT, freeze_window_min=120)
    by_strategy = {plan.strategy: plan for plan in plans}
    urgent_text = by_strategy["urgent"].rendered_text
    assert urgent_text.startswith("方案 urgent")
    assert "P-041" in urgent_text
    assert "换线" in urgent_text
    for plan in plans:
        for order in plan.affected_orders:
            assert order.order_id in plan.rendered_text
            assert order.reason in plan.rendered_text


def test_urgent_plan_is_on_time_in_sample(baseline):
    plans = run_insert(baseline, URGENT, freeze_window_min=120)
    urgent = plans[0]
    assert urgent.urgent_job_on_time is True
    assert urgent.urgent_completion_min is not None
    assert urgent.urgent_completion_min <= urgent.urgent_due_min


def test_freeze_window_is_respected(baseline):
    plans = run_insert(baseline, URGENT, freeze_window_min=120)
    now = min(op.start_min for op in baseline.operations)
    limit = now + 120
    for plan in plans:
        assert plan.schedule is not None
        rerouted = {op.op_id: op for op in plan.schedule.operations}
        for before in baseline.operations:
            if before.start_min < limit:
                after = rerouted[before.op_id]
                assert after.resource_id == before.resource_id
                assert after.start_min == before.start_min


def test_no_freeze_window_allows_full_reroute(baseline):
    plans = run_insert(baseline, URGENT, freeze_window_min=0)
    for plan in plans:
        assert plan.validation_passed, plan.message
        assert plan.urgent_job_on_time in (True, False)


def test_duplicate_job_id_is_rejected(baseline):
    existing = InsertRequest(
        job_id="J-001",
        product="Housing",
        quantity=10,
        due_date=date(2026, 12, 16),
        priority=1,
        protect="urgent",
    )
    with pytest.raises(ValueError, match="already exists"):
        run_insert(baseline, existing)


def test_unknown_product_is_rejected(baseline):
    unknown = InsertRequest(
        job_id="P-999",
        product="NoSuchProduct",
        quantity=10,
        due_date=date(2026, 12, 16),
        priority=1,
        protect="urgent",
    )
    with pytest.raises(ValueError, match="no routing template"):
        run_insert(baseline, unknown)


def test_accepts_plain_dict_request(baseline):
    plans = run_insert(
        baseline,
        {
            "job_id": "P-042",
            "product": "Housing",
            "quantity": 200,
            "due_date": "2026-12-16",
            "priority": 1,
            "protect": "high_priority",
        },
    )
    assert len(plans) == 3


def test_plans_payload_is_json_serializable_without_schedule(baseline):
    import json

    payload = plans_payload(run_insert(baseline, URGENT, freeze_window_min=120))
    text = json.dumps(payload, ensure_ascii=False)
    assert "rendered_text" in text
    assert "schedule" not in payload[0]
    assert payload[0]["urgent_job_id"] == "P-041"
