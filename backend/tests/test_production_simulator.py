from datetime import date

import pytest

from scripts.simulate_production import simulate


@pytest.mark.usefixtures("authenticated_client")
def test_simulator_creates_distinct_production_scenarios(client):
    orders = simulate(client, client.for_role("operator"), 3, today=date(2026, 12, 7))
    active, overdue, shortage = orders

    assert active["status"] == "QUALITY_CHECK"
    assert active["parts"][0]["material_quantity"] == 3.5
    assert all(step["is_completed"] for step in active["parts"][0]["steps"])
    assert overdue["status"] == "IN_QUEUE" and overdue["date_deadline"].startswith("2026-12-05")
    assert shortage["status"] == "IN_QUEUE" and not shortage["materials_ready"]
