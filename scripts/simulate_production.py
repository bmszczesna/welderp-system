"""Create a batch of demonstration orders through the WeldERP HTTP API."""

import argparse
from datetime import date, timedelta
from getpass import getpass
from uuid import uuid4

import httpx


def api(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    if not response.is_success:
        raise RuntimeError(f"{method} {path}: HTTP {response.status_code} — {response.text}")
    return response.json()


def simulate(client, operator, count, today=None):
    today = today or date.today()
    batch = uuid4().hex[:12]
    stocked, empty = [
        api(client, "POST", "/api/warehouse/materials", json={
            "name": f"Symulacja {batch} — {label}",
            "unit": "kg",
            "opening_quantity": quantity,
        })
        for label, quantity in (("stal", count * 5), ("materiał niedostępny", 0))
    ]
    results = []
    for index in range(count):
        on_time, overdue = index % 3 == 0, index % 3 == 1
        deadline = today + timedelta(days=-2 if overdue else 7)
        material = stocked if on_time or overdue else empty
        created = api(client, "POST", "/orders/", json={
            "order_number": f"SIM-{batch}-{index + 1}",
            "client_name": "Symulacja produkcji",
            "date_received": f"{today - timedelta(days=7)}T08:00:00",
            "date_deadline": f"{deadline}T15:00:00",
            "parts": [{
                "part_name": "Rama",
                "material": material["name"],
                "warehouse_material_id": material["id"],
                "planned_quantity": "5",
                "steps": [{"step_name": "Cięcie"}, {"step_name": "Spawanie"}],
            }],
        })
        order_path = f"/orders/{created['order_id']}"
        if on_time:
            api(operator, "PUT", f"{order_path}/status", params={"status": "IN_PROGRESS"})
            part = created["parts"][0]
            for step in part["steps"]:
                api(operator, "PUT", f"/steps/{step['id']}/completion", json={"is_completed": True})
            api(operator, "PUT", f"/parts/{part['id']}/material-usage", json={
                "material_quantity": "3.5",
                "material_unit": "kg",
            })
            api(operator, "PUT", f"{order_path}/status", params={"status": "QUALITY_CHECK"})
        results.append(api(client, "GET", order_path))
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="Adres instancji testowej WeldERP")
    parser.add_argument("--username", required=True, help="Login kierownika w instancji testowej")
    parser.add_argument("--operator", required=True, help="Login operatora w instancji testowej")
    parser.add_argument("--count", type=int, default=12, help="Liczba zleceń (domyślnie 12)")
    args = parser.parse_args()
    if not 3 <= args.count <= 100:
        parser.error("--count musi być liczbą z zakresu 3–100")

    base_url = args.url.rstrip("/")
    with httpx.Client(base_url=base_url, timeout=15) as client, httpx.Client(base_url=base_url, timeout=15) as operator:
        try:
            user = api(client, "POST", "/login/", json={"username": args.username, "password": getpass("Hasło kierownika: ")})
            if user["user"]["role"] != "manager":
                raise RuntimeError("Symulator wymaga konta kierownika do utworzenia materiałów")
            user = api(operator, "POST", "/login/", json={"username": args.operator, "password": getpass("Hasło operatora: ")})
            if user["user"]["role"] != "operator":
                raise RuntimeError("Symulator wymaga konta operatora do realizacji zleceń")
            for order in simulate(client, operator, args.count):
                print(f"{order['order_number']}  {order['status']}")
        except (httpx.HTTPError, RuntimeError) as error:
            parser.exit(1, f"Symulacja przerwana: {error}\n")


if __name__ == "__main__":
    main()
