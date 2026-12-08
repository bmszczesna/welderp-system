"""All API tests use a fresh in-memory database and separate upload storage."""
import os
from datetime import timedelta
from pathlib import Path

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["UPLOAD_DIR"] = str(Path(__file__).resolve().parents[2] / ".test-artifacts" / "uploads")
os.environ["GEMINI_API_KEY"] = ""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend import auth, database, models
from backend.main import app


@pytest.fixture
def db_engine(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    yield engine
    engine.dispose()


@pytest.fixture
def client(db_engine):
    class WorkflowTestClient(TestClient):
        def for_role(self, role):
            if role not in role_clients:
                token = f"test-session-{role}"
                with Session(db_engine) as db:
                    user = models.User(username=f"test-actor-{role}", full_name=role,
                                       hashed_password="unused", role=role)
                    db.add(user)
                    db.flush()
                    db.add(models.UserSession(user_id=user.id, token_hash=auth.token_hash(token),
                                              expires_at=auth.now() + timedelta(hours=1)))
                    db.commit()
                actor = TestClient(app)
                actor.cookies.set(auth.COOKIE, token)
                role_clients[role] = actor
            return role_clients[role]

    role_clients = {}
    with WorkflowTestClient(app) as test_client:
        try:
            yield test_client
        finally:
            for actor in role_clients.values():
                actor.close()


@pytest.fixture
def authenticated_client(client):
    registration = client.post('/register/', json={
        'username': 'order-test-owner', 'password': 'test', 'full_name': 'Kierownik testowy',
    })
    assert registration.status_code == 201
    login = client.post('/login/', json={'username': 'order-test-owner', 'password': 'test'})
    assert login.status_code == 200
    return client


@pytest.fixture
def order_payload(client, db_engine, request):
    from decimal import Decimal
    from sqlalchemy.orm import Session
    from backend import models
    if client.get('/auth/me').status_code != 200:
        request.getfixturevalue('authenticated_client')
    with Session(db_engine) as db:
        item=models.WarehouseMaterial(name='S235 (testy)',name_key='s235 (testy)',unit='kg',
                                      quantity=Decimal('1000'),minimum_quantity=Decimal('0'))
        db.add(item)
        db.commit()
        item_id=item.id
    return {"order_number": "ZL/TEST", "client_name": "Klient testowy",
            "date_received": "2026-10-20T00:00:00", "date_deadline": "2026-10-25T00:00:00",
            "parts": [{"client_key": "part-1", "part_name": "Rama", "material": "S235",
                       "warehouse_material_id":item_id,"planned_quantity":"10",
                       "steps": [{"step_name": "Spawanie"}]}]}


@pytest.fixture
def finish_production(client):
    """Prepare a valid quality handoff through the production and warehouse APIs."""
    def finish(order_id):
        operator = client.for_role("operator")
        order = client.get(f'/orders/{order_id}').json()
        if order['status'] == 'IN_QUEUE':
            assert operator.put(f'/orders/{order_id}/status?status=IN_PROGRESS').status_code == 200
        for part in order['parts']:
            for step in part['steps']:
                assert operator.put(f"/steps/{step['id']}/completion", json={'is_completed': True}).status_code == 200
            quantity = part['material_quantity'] if part['material_quantity'] else '1'
            result = operator.put(f"/parts/{part['id']}/material-usage", json={
                'material_quantity': quantity, 'material_unit': part['planned_unit']})
            assert result.status_code == 200, result.text
        return client.get(f'/orders/{order_id}').json()
    return finish
