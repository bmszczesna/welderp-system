"""Regression tests use the isolated client fixture, never the user's database."""

import pytest
from sqlalchemy.orm import Session

from backend import models

pytestmark = pytest.mark.usefixtures('authenticated_client')


def test_get_orders(client):
    response = client.get('/orders/')
    assert response.status_code == 200 and response.json() == []


def test_create_order(client, order_payload):
    response = client.post('/orders/', json=order_payload)
    assert response.status_code == 201
    order = client.get(f"/orders/{response.json()['order_id']}").json()
    assert order['order_number'] == order_payload['order_number']
    assert order['status'] == 'IN_QUEUE'


def test_get_nonexistent_order(client):
    assert client.get('/orders/999999').status_code == 404


def test_invalid_status(client, order_payload):
    order_id = client.post('/orders/', json=order_payload).json()['order_id']
    assert client.put(f'/orders/{order_id}/status?status=XYZ').status_code == 400
    assert client.get(f'/orders/{order_id}').json()['status'] == 'IN_QUEUE'


def test_operator_directory_uses_account_roles(client, db_engine):
    with Session(db_engine) as db:
        db.add(models.Operator(name='Dawny operator'))
        db.commit()
    assert client.post('/register/', json={
        'username': 'ada', 'password': 'hasło', 'full_name': 'Ada Nowak',
    }).status_code == 201
    staff = client.get('/auth/staff').json()
    ada = next(user for user in staff if user['username'] == 'ada')
    directory = client.get('/operators/').json()
    assert {'id': ada['id'], 'name': 'Ada Nowak', 'username': 'ada'} in directory
    assert all(account['name'] != 'Dawny operator' for account in directory)
    assert client.put(f"/auth/staff/{ada['id']}/role", json={'role': 'quality'}).status_code == 200
    assert all(account['username'] != 'ada' for account in client.get('/operators/').json())


def test_sql_injection_login(client):
    assert client.post('/register/', json={'username': 'admin', 'password': 'hasło', 'full_name': 'Administrator'}).status_code == 201
    response = client.post('/login/', json={'username': 'admin', 'password': "' OR '1'='1"})
    assert response.status_code == 401 and 'logged_in' not in response.cookies


def test_order_assignments_use_accounts_and_preserve_legacy_names(client, order_payload, db_engine):
    assert client.post('/register/', json={
        'username': 'ada', 'password': 'hasło', 'full_name': 'Ada Nowak',
    }).status_code == 201
    for entity in (order_payload, order_payload['parts'][0], order_payload['parts'][0]['steps'][0]):
        entity['operator'] = 'ada'
    response = client.post('/orders/', json=order_payload)
    assert response.status_code == 201, response.text
    order_id = response.json()['order_id']
    order_url = f'/orders/{order_id}'
    order = client.get(order_url).json()
    part = order['parts'][0]
    step = part['steps'][0]
    for entity in (order, part, step):
        assert entity['operator'] == 'ada'
        assert entity['operator_display'] == 'Ada Nowak'
    assert client.put(f'{order_url}/operator', params={'operator_name': 'brak-konta'}).status_code == 422

    with Session(db_engine) as db:
        db.get(models.Order, order_id).operator = 'Dawny operator'
        db.commit()
    order_payload['operator'] = 'Dawny operator'
    order_payload.pop('date_received')
    order_payload['parts'][0]['id'] = part['id']
    order_payload['parts'][0]['steps'][0]['id'] = step['id']
    response = client.put(order_url, json=order_payload)
    assert response.status_code == 200, response.text
    assert client.get(order_url).json()['operator_display'] == 'Dawny operator'


def test_xss_in_order_creation(client, order_payload):
    # API storage/JSON contract only; this is not a browser security test.
    order_payload['client_name'] = "<script>alert('hack')</script>"
    response = client.post('/orders/', json=order_payload)
    assert response.status_code == 201
    result = client.get(f"/orders/{response.json()['order_id']}")
    assert result.headers['content-type'] == 'application/json'
    assert result.json()['client_name'] == order_payload['client_name']


def test_nonexistent_order_access(client):
    assert client.get('/orders/99999999').status_code == 404


def test_invalid_http_method(client):
    assert client.delete('/orders/').status_code == 405


def test_invalid_order_id_type(client):
    assert client.get('/orders/abc').status_code == 422
