import os
import httpx
from uuid import uuid4
from nimbus.storage.db import get_connection

key = f"test-{uuid4().hex}"
headers = {"Authorization": f"Bearer {os.environ['TOKEN_ALICE']}", "Idempotency-Key": key}
payload = {"service_id": "upload", "subject": "Test ticket", "description": "Idempotency test", "priority": "P2"}

with httpx.Client(base_url="http://domain:8001", headers=headers, timeout=10) as client:
    first = client.post("/tickets", json=payload)
    retry = client.post("/tickets", json=payload)

    assert first.status_code == retry.status_code == 200
    assert first.json()["ticket_id"] == retry.json()["ticket_id"]
    print("first:", first.json(), "retry:", retry.json())

    for changes, expected in [({"priority": "P1"}, 409), ({"service_id": "unknown"}, 422)]:
        response = client.post("/tickets", json={**payload, **changes})
        assert response.status_code == expected
        print(changes, response.status_code)

with get_connection() as conn:
    params = (f"alice:{key}",)
    count = conn.execute("select count(*) as n from domain.tickets where idempotency_key = %s", params).fetchone()["n"]
    assert count == 1
    print("created tickets:", count)
    conn.execute("delete from domain.tickets where idempotency_key = %s", params)

print("all idempotency checks passed")