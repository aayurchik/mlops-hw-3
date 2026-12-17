import os
import httpx
base_url = "http://domain:8001"
headers = {"Authorization": f"Bearer {os.environ['TOKEN_ALICE']}"}

with httpx.Client(base_url=base_url, timeout=10) as client:
    checks = [("/health", {}, 200),
        ("/account", {}, 401),
        ("/account", headers, 200),
        ("/services/upload", headers, 200),
        ("/services/unknown", headers, 422),
        ("/tickets/T100", headers, 200),
        ("/tickets/T101", headers, 404),
        ("/tickets/T200", headers, 404),]

    for path, auth, expected in checks:
        response = client.get(path, headers=auth)
        print(path, response.status_code, response.text)
        assert response.status_code == expected

    print("All domain checks passed")
