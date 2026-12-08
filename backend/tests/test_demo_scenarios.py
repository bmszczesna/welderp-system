from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend import alerts, database, integrations, main, models
from backend.main import _build_order_ai_data, app
from backend.migrations import initialize_database
from backend.routers import alerts as alerts_router
from backend.seed_demo import PREFIX, SCENARIOS, seed_demo, seed_demo_accounts, seed_warehouse_demo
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
        assert client.post('/login/', json={'username': 'demo', 'password': 'demo123'}).status_code == 200
        yield client


def get_demo_order(db, number):
    return db.scalar(
        select(models.Order).where(models.Order.order_number == f"{PREFIX}{number:03d}")
    )


def test_presentation_demo_is_small_and_ready_for_quality(client, db_engine):
    seed_demo(db_engine, REFERENCE_DATE, include_legacy_account=False, presentation=True)
    seed_warehouse_demo(db_engine, REFERENCE_DATE, presentation=True)

    with Session(db_engine) as db:
        orders = list(db.scalars(select(models.Order)))
        assert len(orders) == 6
        assert {order.status for order in orders} == set(models.OrderStatus)
        assert get_demo_order(db, 2).parts[0].material_missing
        assert {user.username for user in db.scalars(select(models.User))} == {
            'kierownik_demo', 'kontrola_demo', 'operator_demo', 'anna.wrona.demo',
        }
        assert len(list(db.scalars(select(models.WarehouseMaterial)))) == 7
        assert len(list(db.scalars(select(models.WarehouseDelivery)))) == 1
        quality_order = get_demo_order(db, 11)
        quality_id = quality_order.id
        assert all(part.issued_quantity > 0 for part in quality_order.parts)

    assert client.post('/login/', json={
        'username': 'kontrola_demo', 'password': 'KontrolaDemo123!',
    }).status_code == 200
    result = client.put(f'/orders/{quality_id}/approve')
    assert result.status_code == 200, result.text


def test_refresh_demo_accounts_links_old_assignments_without_resetting_password(demo_database):
    with Session(demo_database) as db, db.begin():
        account = db.scalar(select(models.User).where(models.User.username == 'operator_demo'))
        account.full_name = 'Operator demonstracyjny'
        account.hashed_password = models.pwd_context.hash('inne-haslo')
        order = get_demo_order(db, 1)
        order.operator = order.parts[0].operator = 'Jan Majewski (DEMO)'
        order.parts[0].steps[0].operator = 'Jan Majewski (DEMO)'

    assert seed_demo_accounts(demo_database) == {
        'added_accounts': 0, 'renamed_accounts': 1, 'linked_assignments': 3,
    }
    assert not any(seed_demo_accounts(demo_database).values())
    with Session(demo_database) as db:
        account = db.scalar(select(models.User).where(models.User.username == 'operator_demo'))
        assert account.full_name == 'Jan Majewski'
        assert models.pwd_context.verify('inne-haslo', account.hashed_password)
        order = get_demo_order(db, 1)
        assert order.operator == order.parts[0].operator == order.parts[0].steps[0].operator == 'operator_demo'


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

    def fake_gemini(request, *, timeout):
        assert request.full_url.endswith(":generateContent")
        assert request.get_header("X-goog-api-key") == "test-key"
        captured["prompt"] = json.loads(request.data)["contents"][0]["parts"][0]["text"]
        return BytesIO(b'{"candidates":[{"content":{"parts":[{"text":"<p>Raport testowy</p>"}]}}]}')

    class FakeHTML:
        def __init__(self, *, string):
            self.string = string

        def write_pdf(self):
            return b"test-pdf"

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(integrations, "urlopen", fake_gemini)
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


@pytest.mark.parametrize(("code", "detail_fragment"), [(403, "ograniczenia"), (404, "GEMINI_MODEL")])
def test_report_explains_why_gemini_rejected_the_request(demo_client, monkeypatch, code, detail_fragment):
    attempts = []

    def reject_request(request, *, timeout):
        attempts.append(code)
        raise HTTPError(request.full_url, code, "internal provider error", {}, None)

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(integrations, "urlopen", reject_request)
    response = demo_client.get("/reports/ai-pdf")
    assert response.status_code == 502
    assert detail_fragment in response.json()["detail"]
    assert "internal provider error" not in response.json()["detail"]
    assert attempts == [code]


@pytest.mark.parametrize("gemini_status", [200, 429])
def test_report_uses_only_flash_lite_and_handles_a_rate_limit(demo_client, monkeypatch, gemini_status):
    models_called = []
    captured = {}

    def fake_gemini(request, *, timeout):
        model = request.full_url.rsplit("/", 1)[-1].split(":")[0]
        models_called.append(model)
        if gemini_status == 200:
            return BytesIO(b'{"candidates":[{"content":{"parts":[{"text":"<p>Raport</p>"}]}}]}')
        raise HTTPError(request.full_url, 429, "rate limit", {}, None)

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(integrations, "urlopen", fake_gemini)

    def fake_pdf(*, string):
        captured["html"] = string
        return SimpleNamespace(write_pdf=lambda: b"test-pdf")

    monkeypatch.setattr(main, "HTML", fake_pdf)

    response = demo_client.get("/reports/ai-pdf")
    assert response.status_code == 200
    assert response.content == b"test-pdf"
    assert models_called == ["gemini-3.1-flash-lite"]
    if gemini_status == 429:
        assert response.headers["X-WeldERP-Report-Mode"] == "local"
        assert "Gemini zgłosiło limit użycia." in captured["html"]
        assert "Aktywne zlecenia po terminie" in captured["html"]
    else:
        assert response.headers["X-WeldERP-Report-Mode"] == "ai"


@pytest.mark.parametrize("recovery", ["retry", None])
def test_report_recovers_from_temporary_gemini_outage(demo_client, monkeypatch, recovery):
    delays = []
    requested_models = []

    def fake_gemini(request, *, timeout):
        model = request.full_url.rsplit("/", 1)[-1].split(":")[0]
        requested_models.append(model)
        if recovery == "retry" and delays:
            return BytesIO(b'{"candidates":[{"content":{"parts":[{"text":"<p>Raport</p>"}]}}]}')
        raise HTTPError(request.full_url, 503, "temporarily unavailable", {}, None)

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(integrations, "urlopen", fake_gemini)
    monkeypatch.setattr(integrations, "sleep", delays.append)
    monkeypatch.setattr(main, "HTML", lambda *, string: SimpleNamespace(write_pdf=lambda: b"test-pdf"))

    response = demo_client.get("/reports/ai-pdf")
    assert response.status_code == 200
    assert response.content == b"test-pdf"
    assert response.headers["X-WeldERP-Report-Mode"] == ("ai" if recovery else "local")
    if recovery == "retry":
        assert requested_models == ["gemini-3.1-flash-lite"] * 2
        assert delays == [1]
    else:
        assert requested_models == ["gemini-3.1-flash-lite"] * 3
        assert delays == [1, 3]


def test_order_summary_without_ai_renders_a_labeled_facts_table(demo_client, demo_database, monkeypatch):
    with Session(demo_database) as db:
        order = get_demo_order(db, 7)
        order_id, order_number = order.id, order.order_number

    def rate_limited(request, *, timeout):
        raise HTTPError(request.full_url, 429, "rate limit", {}, None)

    captured = {}

    def fake_pdf(*, string):
        captured["html"] = string
        return SimpleNamespace(write_pdf=lambda: b"test-pdf")

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(integrations, "urlopen", rate_limited)
    monkeypatch.setattr(main, "HTML", fake_pdf)

    response = demo_client.get(f"/orders/{order_id}/ai-summary")
    assert response.status_code == 200
    assert response.headers["X-WeldERP-Report-Mode"] == "local"
    assert f'<p class="order-number">{order_number}</p>' in captured["html"]
    assert '<table class="report-facts"><tbody><tr><th scope="row">Klient</th>' in captured["html"]
    assert "Raport bez analizy AI." in captured["html"]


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
