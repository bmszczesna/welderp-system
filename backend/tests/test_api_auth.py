from datetime import timedelta
from http.cookies import SimpleCookie

import pytest
from sqlalchemy.orm import Session

from backend import auth, models


@pytest.mark.parametrize(('method', 'path'), [
    ('GET', '/orders/'),
    ('PUT', '/orders/1/approve'),
    ('GET', '/uploads/drawing.pdf'),
    ('GET', '/orders/1/pdf'),
    ('GET', '/api/alerts'),
])
def test_application_data_requires_a_session(client, method, path):
    assert client.request(method, path).status_code == 401


def register(client, username, password='test-password', requested_role=None):
    payload = {
        'username': username,
        'password': password,
        'full_name': username.title(),
    }
    if requested_role is not None:
        payload['role'] = requested_role
    return client.post('/register/', json=payload)


def login(client, username, password='test-password'):
    return client.post('/login/', json={'username': username, 'password': password})


def test_registration_assigns_manager_then_operator_without_client_role_input(client):
    assert register(client, 'first-user').status_code == 201
    manager = login(client, 'first-user')
    assert manager.status_code == 200
    assert manager.json()['user']['role'] == 'manager'

    assert register(client, 'role-attempt', requested_role='manager').status_code == 422
    assert register(client, 'second-user').status_code == 201
    operator = login(client, 'second-user')
    assert operator.status_code == 200
    assert operator.json()['user']['role'] == 'operator'
    assert client.get('/auth/me').json()['role'] == 'operator'


def test_duplicate_registration_does_not_replace_the_original_password(client):
    assert register(client, 'existing-user').status_code == 201
    duplicate = client.post('/register/', json={
        'username': 'existing-user',
        'password': 'replacement-password',
        'full_name': 'Different Name',
    })

    assert duplicate.status_code == 400
    assert login(client, 'existing-user').status_code == 200
    assert login(client, 'existing-user', 'replacement-password').status_code == 401


@pytest.mark.parametrize(('username', 'password'), [
    ('missing-user', 'test-password'),
    ('existing-user', 'wrong-password'),
])
def test_failed_login_does_not_create_an_authenticated_session(client, username, password):
    if username == 'existing-user':
        assert register(client, username).status_code == 201

    response = login(client, username, password)

    assert response.status_code == 401
    assert 'welderp_session' not in response.cookies
    assert client.get('/auth/me').status_code == 401


def test_login_cookie_is_http_only_and_session_token_is_not_in_json(client):
    assert register(client, 'cookie-user').status_code == 201

    response = login(client, 'cookie-user')

    assert response.status_code == 200
    assert set(response.json()) == {'message', 'user'}
    assert set(response.json()['user']) == {'id', 'username', 'full_name', 'role'}
    cookies = SimpleCookie()
    for header in response.headers.get_list('set-cookie'):
        cookies.load(header)
    assert cookies[auth.COOKIE]['httponly']
    assert client.get('/auth/me').json()['username'] == 'cookie-user'


def test_logout_revokes_the_server_side_session(client, db_engine):
    assert register(client, 'logout-user').status_code == 201
    assert login(client, 'logout-user').status_code == 200
    assert client.get('/auth/me').status_code == 200
    session_hash = auth.token_hash(client.cookies[auth.COOKIE])
    with Session(db_engine) as db:
        assert db.query(models.UserSession).filter_by(token_hash=session_hash).one()

    response = client.post('/logout/')

    assert response.status_code == 200
    assert response.json()['message'] == 'Wylogowano'
    assert client.get('/auth/me').status_code == 401
    with Session(db_engine) as db:
        assert db.query(models.UserSession).filter_by(token_hash=session_hash).one_or_none() is None


def test_expired_session_and_forged_ui_cookie_do_not_authenticate(client, db_engine):
    assert register(client, 'expired-user').status_code == 201
    assert login(client, 'expired-user').status_code == 200
    with Session(db_engine) as db:
        session = db.query(models.UserSession).one()
        session.expires_at = auth.now() - timedelta(seconds=1)
        db.commit()

    assert client.get('/auth/me').status_code == 401
    client.cookies.clear()
    client.cookies.set('logged_in', 'true')
    assert client.get('/auth/me').status_code == 401


def test_warehouse_endpoints_require_a_manager_role(client):
    material = {'name': 'S235 API auth', 'unit': 'kg', 'opening_quantity': '10'}
    assert client.get('/api/warehouse/materials').status_code == 401
    assert client.post('/api/warehouse/materials', json=material).status_code == 401

    assert register(client, 'manager-user').status_code == 201
    assert login(client, 'manager-user').json()['user']['role'] == 'manager'
    assert client.get('/api/warehouse/materials').status_code == 200
    created = client.post('/api/warehouse/materials', json=material)
    assert created.status_code == 201

    assert register(client, 'operator-user').status_code == 201
    assert login(client, 'operator-user').json()['user']['role'] == 'operator'
    assert client.get('/metadata/material-catalog').status_code == 200
    assert client.get('/api/warehouse/materials').status_code == 403
    assert client.post('/api/warehouse/materials', json={
        'name': 'Nieuprawniony materiał',
        'unit': 'kg',
        'opening_quantity': '10',
    }).status_code == 403


def test_manager_can_assign_quality_without_granting_warehouse_access(client):
    assert register(client, 'production-owner').status_code == 201
    requested = register(client, 'quality-worker', requested_role='quality')
    assert requested.status_code == 201
    assert 'czeka na decyzję kierownika' in requested.json()['message']
    assert login(client, 'quality-worker').json()['user']['role'] == 'operator'
    assert client.get('/auth/staff').status_code == 403
    assert client.put('/orders/1/approve').status_code == 403

    assert login(client, 'production-owner').status_code == 200
    worker = client.get('/auth/staff').json()[0]
    assert worker['quality_role_requested'] is True
    changed = client.put(f"/auth/staff/{worker['id']}/role", json={'role': 'quality'})
    assert changed.status_code == 200
    assert changed.json()['role'] == 'quality'
    assert client.get('/auth/staff').json()[0]['quality_role_requested'] is False

    assert login(client, 'quality-worker').json()['user']['role'] == 'quality'
    assert client.put('/orders/1/approve').status_code == 404
    assert client.get('/api/warehouse/materials').status_code == 403


def test_manager_can_keep_an_operator_and_clear_the_quality_request(client):
    assert register(client, 'production-owner').status_code == 201
    assert register(client, 'quality-worker', requested_role='quality').status_code == 201
    assert login(client, 'production-owner').status_code == 200
    worker = client.get('/auth/staff').json()[0]
    assert worker['quality_role_requested'] is True

    changed = client.put(f"/auth/staff/{worker['id']}/role", json={'role': 'operator'})
    assert changed.status_code == 200
    assert changed.json()['role'] == 'operator'
    assert client.get('/auth/staff').json()[0]['quality_role_requested'] is False


def test_planning_does_not_allow_recording_step_completion(client, order_payload):
    order_payload["parts"][0]["steps"][0]["is_completed"] = True
    response = client.post("/orders/", json=order_payload)
    assert response.status_code == 403
    assert client.get("/orders/").json() == []
