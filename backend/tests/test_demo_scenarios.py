from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend import alerts, database, main, models
from backend.main import _build_order_ai_data, app
from backend.migrations import initialize_database
from backend.routers import alerts as alerts_router
from backend.seed_demo import PREFIX, SCENARIOS, seed_demo
from backend.schemas import AlertsListResponse


REFERENCE_DATE = date(2026, 11, 3)
REFERENCE_DATETIME = datetime(2026, 11, 3, 18, tzinfo=timezone.utc)


@pytest.fixture
def demo_database(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(
        database, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False)
    )
    initialize_database(engine)
    seed_demo(engine, reference_date=REFERENCE_DATE)
    yield engine
    engine.dispose()


@pytest.fixture
def demo_client(demo_database):
    with TestClient(app) as client:
        yield client


def get_demo_order(db, number):
    return db.scalar(
        select(models.Order).where(models.Order.order_number == f"{PREFIX}{number:03d}")
    )


def test_all_seeded_orders_match_their_scenarios(demo_database):
    with Session(demo_database) as db:
        for index, scenario in enumerate(SCENARIOS, start=1):
            order = get_demo_order(db, index)
            assert order is not None
            assert order.status == scenario.status
            assert (order.date_received.date() - REFERENCE_DATE).days == scenario.received
            assert (order.date_deadline.date() - REFERENCE_DATE).days == scenario.deadline
            if scenario.completed is None:
                assert order.completed_at is None
            else:
                assert order.completed_at == datetime.combine(
                    REFERENCE_DATE + timedelta(days=scenario.completed), time(14)
                )
            if scenario.no_status_date:
                assert order.status_changed_at is None
                assert order.status_events == []
            else:
                assert order.status_changed_at is not None
                assert order.status_events


def test_demo_deadline_threshold_scenarios(demo_database):
    with Session(demo_database) as db:
        expected_deltas = {21: 9, 22: -10, 25: 0}
        for number, expected_days in expected_deltas.items():
            order = get_demo_order(db, number)
            assert order is not None
            assert order.status == models.OrderStatus.IN_PROGRESS
            assert (order.date_deadline.date() - REFERENCE_DATE).days == expected_days


def test_demo_completed_orders_have_completion_timestamps(demo_database):
    with Session(demo_database) as db:
        completed_orders = [
            get_demo_order(db, number) for number in (13, 14, 23)
        ]
        assert all(order is not None for order in completed_orders)
        assert all(order.status == models.OrderStatus.COMPLETED for order in completed_orders)
        assert all(order.completed_at is not None for order in completed_orders)


def test_archive_report_filters_and_calculates_from_completion_date(
    demo_client, demo_database, monkeypatch
):
    with Session(demo_database) as db:
        db.add_all(
            [
                models.Order(
                    order_number="ARCHIVE-COMPLETED-ON-TIME",
                    client_name="Test",
                    date_received=datetime(2026, 2, 1),
                    date_deadline=datetime(2026, 2, 5, 9),
                    completed_at=datetime(2026, 2, 5, 17),
                    status=models.OrderStatus.ARCHIVED,
                    operator="completed-on-time",
                ),
                models.Order(
                    order_number="ARCHIVE-COMPLETED-LATE",
                    client_name="Test",
                    date_received=datetime(2026, 2, 1),
                    date_deadline=datetime(2026, 2, 4),
                    completed_at=datetime(2026, 2, 5, 12),
                    status=models.OrderStatus.ARCHIVED,
                    operator="completed-late",
                ),
                models.Order(
                    order_number="ARCHIVE-RECEIVED-ONLY",
                    client_name="Test",
                    date_received=datetime(2026, 2, 5),
                    date_deadline=datetime(2026, 2, 6),
                    completed_at=datetime(2026, 2, 6),
                    status=models.OrderStatus.ARCHIVED,
                    operator="received-only",
                ),
            ]
        )
        db.commit()

    captured = {}

    class FakeAI:
        def generate_content(self, prompt):
            captured["prompt"] = prompt
            return SimpleNamespace(text="<p>Raport testowy</p>")

    class FakeHTML:
        def __init__(self, *, string):
            self.string = string

        def write_pdf(self):
            return b"test-pdf"

    monkeypatch.setattr(main, "get_ai_model", lambda: FakeAI())
    monkeypatch.setattr(main, "HTML", FakeHTML)

    response = demo_client.get(
        "/reports/archive-ai-pdf?date_from=2026-02-05&date_to=2026-02-05"
    )

    assert response.status_code == 200
    assert response.content == b"test-pdf"
    assert "completed-on-time" in captured["prompt"]
    assert "completed-late" in captured["prompt"]
    assert "received-only" not in captured["prompt"]
    assert "'procent_terminowych': 50.0" in captured["prompt"]
    assert "'liczba_zlecen_z_mierzalnym_terminem': 2" in captured["prompt"]


def test_legacy_order_without_status_date_has_no_history_and_is_alert_safe(demo_database):
    with Session(demo_database) as db:
        order = get_demo_order(db, len(SCENARIOS))
        assert order is not None
        assert order.status_changed_at is None
        assert order.status_events == []

        calculated = alerts.calculate_order_alert(order, REFERENCE_DATETIME)
        queue_alert = next(item for item in calculated if item.alert_type == "queue_delay")
        assert queue_alert.days_count == 8
        assert AlertsListResponse(total_alerts=len(calculated), items=calculated)


def test_queue_alert_threshold_and_missing_dates_are_safe():
    order = models.Order(
        id=1,
        order_number="QUEUE/TEST",
        client_name="Test",
        status=models.OrderStatus.IN_QUEUE,
        status_changed_at=REFERENCE_DATETIME.replace(tzinfo=None) - timedelta(days=3),
        date_received=None,
    )
    assert alerts.calculate_order_alert(order, REFERENCE_DATETIME) == []

    order.status_changed_at -= timedelta(minutes=1)
    queue_alert = alerts.calculate_order_alert(order, REFERENCE_DATETIME)[0]
    assert queue_alert.alert_type == "queue_delay"
    assert queue_alert.days_count == 3

    order.status_changed_at = None
    assert alerts.calculate_order_alert(order, REFERENCE_DATETIME) == []


def test_kanban_alerts_include_upcoming_deadline_material_shortage_and_correction():
    order = SimpleNamespace(
        id=1,
        order_number="ALERT/TEST",
        client_name="Test",
        status=models.OrderStatus.IN_PROGRESS,
        status_changed_at=None,
        date_received=None,
        date_deadline=REFERENCE_DATETIME.replace(tzinfo=None) + timedelta(days=2),
        needs_correction=True,
        materials_ready=False,
        material_warnings=["Brakuje materiału."],
    )

    calculated = alerts.calculate_order_alert(order, REFERENCE_DATETIME)
    by_type = {item.alert_type: item for item in calculated}

    assert set(by_type) == {
        "deadline_urgent",
        "material_shortage",
        "needs_correction",
    }
    assert by_type["deadline_urgent"].days_count == 2
    assert by_type["material_shortage"].message == "Brakuje materiału."
    assert by_type["needs_correction"].days_count is None


def test_deadline_alerts_use_calendar_days_like_kanban():
    order = SimpleNamespace(
        id=1,
        order_number="DATE/TEST",
        client_name="Test",
        status=models.OrderStatus.IN_PROGRESS,
        status_changed_at=None,
        date_received=None,
        needs_correction=False,
        materials_ready=True,
        date_deadline=datetime.combine(REFERENCE_DATE, time.min),
    )

    today_alerts = alerts.calculate_order_alert(order, REFERENCE_DATETIME)
    assert [(item.alert_type, item.days_count) for item in today_alerts] == [
        ("deadline_urgent", 0)
    ]

    order.date_deadline -= timedelta(days=1)
    overdue_alerts = alerts.calculate_order_alert(order, REFERENCE_DATETIME)
    assert [(item.alert_type, item.days_count) for item in overdue_alerts] == [
        ("deadline_overdue", 1)
    ]

    order.date_deadline = datetime.combine(REFERENCE_DATE + timedelta(days=1), time.min)
    tomorrow_alerts = alerts.calculate_order_alert(order, REFERENCE_DATETIME)
    assert [(item.alert_type, item.days_count) for item in tomorrow_alerts] == [
        ("deadline_urgent", 1)
    ]

    order.date_deadline = datetime.combine(REFERENCE_DATE + timedelta(days=3), time.min)
    assert alerts.calculate_order_alert(order, REFERENCE_DATETIME) == []

    order.date_deadline = None
    assert alerts.calculate_order_alert(order, REFERENCE_DATETIME) == []


def test_single_order_ai_payload_includes_timeline_progress_materials_and_quality():
    step = SimpleNamespace(
        step_name="Spawanie",
        status=models.OrderStatus.IN_PROGRESS,
        is_completed=True,
        completed_at=REFERENCE_DATETIME.replace(tzinfo=None),
        completed_by="Operator",
        operator="Operator",
        production_notes="Spawanie zakończone.",
        material_used="Drut",
        material_quantity=1.5,
        material_unit="kg",
    )
    part = SimpleNamespace(
        part_name="Rama",
        operator="Operator",
        planned_material_name="S235JR",
        planned_quantity=10,
        planned_unit="kg",
        reserved_quantity=4,
        remaining_quantity=8.5,
        shortage_quantity=4.5,
        material="S235JR",
        material_quantity=1.5,
        material_unit="kg",
        material_missing=False,
        steps=[step],
    )
    event = SimpleNamespace(
        from_status=models.OrderStatus.IN_QUEUE,
        to_status=models.OrderStatus.IN_PROGRESS,
        occurred_at=REFERENCE_DATETIME.replace(tzinfo=None),
        reason="Rozpoczęto produkcję",
    )
    order = SimpleNamespace(
        order_number="AI/TEST",
        client_name="Test",
        operator="Operator",
        status=models.OrderStatus.IN_PROGRESS,
        date_received=REFERENCE_DATETIME.replace(tzinfo=None),
        date_deadline=REFERENCE_DATETIME.replace(tzinfo=None) + timedelta(days=2),
        completed_at=None,
        status_changed_at=REFERENCE_DATETIME.replace(tzinfo=None),
        is_approved=False,
        needs_correction=False,
        materials_ready=False,
        material_warnings=["Brakuje materiału."],
        status_events=[event],
        parts=[part],
    )

    payload = _build_order_ai_data(order, REFERENCE_DATETIME)

    assert payload["data_raportu"] == REFERENCE_DATETIME.isoformat()
    assert payload["completed_at"] is None
    assert payload["historia_statusow"][0]["powod"] == "Rozpoczęto produkcję"
    assert payload["czesci"][0]["operacje"][0]["wykonano"] is True
    assert payload["czesci"][0]["operacje"][0]["notatki"] == "Spawanie zakończone."
    assert payload["czesci"][0]["rzeczywiste_zuzycie"]["ilosc"] == 1.5
    assert payload["gotowosc_materialow"]["ostrzezenia"] == ["Brakuje materiału."]


@pytest.mark.parametrize(
    "status",
    [models.OrderStatus.COMPLETED, models.OrderStatus.ARCHIVED],
)
def test_inactive_orders_do_not_have_deadline_alerts(status):
    order = SimpleNamespace(
        id=1,
        order_number="DATE/INACTIVE",
        client_name="Test",
        status=status,
        status_changed_at=None,
        date_received=None,
        date_deadline=datetime.combine(REFERENCE_DATE - timedelta(days=1), time.min),
        needs_correction=True,
        materials_ready=False,
        material_warnings=["Brakuje materiału."],
    )

    assert alerts.calculate_order_alert(order, REFERENCE_DATETIME) == []


def test_alert_api_returns_computed_demo_alerts(demo_client, monkeypatch):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return REFERENCE_DATETIME.replace(tzinfo=None)
            return REFERENCE_DATETIME.astimezone(tz)

    monkeypatch.setattr(alerts_router, "datetime", FrozenDateTime)
    response = demo_client.get("/api/alerts")

    assert response.status_code == 200
    result = AlertsListResponse.model_validate(response.json())
    assert result.total_alerts == len(result.items)

    by_order_and_type = {(item.order_number, item.alert_type): item for item in result.items}
    assert ("DEMO/004", "queue_delay") in by_order_and_type
    assert ("DEMO/004", "deadline_overdue") in by_order_and_type
    assert ("DEMO/022", "deadline_overdue") in by_order_and_type
    assert ("DEMO/025", "deadline_urgent") in by_order_and_type
    assert ("DEMO/026", "queue_delay") in by_order_and_type
    assert all(
        item.status not in (models.OrderStatus.COMPLETED, models.OrderStatus.ARCHIVED)
        for item in result.items
    )
