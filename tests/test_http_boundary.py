import pytest
from fastapi.testclient import TestClient

import app


@pytest.fixture(autouse=True)
def local_parser_limiter(monkeypatch):
    # Parser/header unit tests use a local reference double; live shared quotas
    # are exercised against PostgreSQL in test_rate_limits and verify_multiworker.
    from rate_limits import RateLimits

    monkeypatch.setattr(app, "limits", RateLimits())


def assert_protected(response, status):
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["server-timing"].startswith("app;dur=")


@pytest.mark.parametrize("chunked", [False, True])
def test_oversized_requests_keep_security_headers(chunked):
    content = (b"x" * 4096 for _ in range(3)) if chunked else b"x" * 8193
    assert_protected(TestClient(app.app).post("/api/sandbox", content=content), 413)


def test_rate_limit_keeps_security_headers_and_retry_after():
    for _ in range(240):
        assert app.limits.admit("anonymous", "testclient")
    response = TestClient(app.app).get("/api/overview")
    assert_protected(response, 429)
    assert response.headers["retry-after"] == "60"


@pytest.mark.parametrize("boundary", ["authentication", "admission"])
def test_temporary_database_error_fails_closed_with_protected_503(boundary, monkeypatch):
    import psycopg

    from rate_limits import DatabaseRateLimits

    class UnavailableStore:
        def authenticate(self, _):
            if boundary == "authentication":
                raise psycopg.OperationalError("private connection details must not escape")
            return {"id": "account"}

        def admit(self, *_):
            raise psycopg.errors.LockNotAvailable("private lock details must not escape")

        def scoped(self, *_):
            pytest.fail("An unavailable database must prevent endpoint work")

    monkeypatch.setattr(app, "store", UnavailableStore())
    monkeypatch.setattr(app, "limits", DatabaseRateLimits(lambda: app.store))
    response = TestClient(app.app).post("/api/usage", json={}, headers={"Authorization": "Bearer test"})
    assert_protected(response, 503)
    assert response.headers["retry-after"] == "2"
    assert response.json() == {"detail": "Admission temporarily unavailable"}


@pytest.mark.parametrize("length", ["invalid", "-1"])
def test_invalid_length_keeps_security_headers(length):
    assert_protected(TestClient(app.app).post("/api/sandbox", headers={"Content-Length": length}), 400)


@pytest.mark.parametrize(
    "body",
    [
        b'{"x": NaN}',
        b'{"x": Infinity}',
        b'{"x": -Infinity}',
        b'{"x": 1e400}',
        b'{"x": "\\u0000"}',
        b'{"\\u0000": "value"}',
        b'{"x": "\\ud800"}',
        b'{"x": 1, "x": 2}',
        b"[" * 65 + b"0" + b"]" * 65,
        b"[" * 2000 + b"0" + b"]" * 2000,
        b'{"x": "\xff"}',
        b'{"x":',
    ],
)
def test_unsupported_json_rejected_before_authentication_or_database(body, monkeypatch):
    class UntouchedStore:
        def authenticate(self, _):
            pytest.fail("Malformed JSON must fail before token lookup or database access")

    monkeypatch.setattr(app, "store", UntouchedStore())
    response = TestClient(app.app).post(
        "/api/events",
        content=body,
        headers={"Authorization": "Bearer boundary-test", "Content-Type": "application/json"},
    )
    assert_protected(response, 422)
    assert response.json() == {"detail": "Invalid or unsupported JSON body"}


def test_supported_unicode_nested_json_reaches_authentication(monkeypatch):
    class InvalidTokenStore:
        def authenticate(self, _):
            return None

    monkeypatch.setattr(app, "store", InvalidTokenStore())
    response = TestClient(app.app).post(
        "/api/events",
        json={"properties": {"label": "Lisboa 🌍", "nested": [{"rate": 0.25, "ok": True}]}},
        headers={"Authorization": "Bearer boundary-test"},
    )
    assert_protected(response, 401)


def test_admission_quota_does_not_bound_invalid_bearer_authentication(monkeypatch):
    """Document the remaining pre-admission cost, not a DoS-protection claim."""

    class CountingRejectedTokens:
        calls = 0

        def authenticate(self, _):
            self.calls += 1
            return None

    lookup = CountingRejectedTokens()
    monkeypatch.setattr(app, "store", lookup)
    client = TestClient(app.app)
    statuses = [
        client.get("/api/overview", headers={"Authorization": f"Bearer invalid-{i}"}).status_code
        for i in range(245)
    ]
    assert statuses == [401] * 240 + [429] * 5
    assert lookup.calls == 245


@pytest.mark.parametrize(
    "method, path, allow",
    [
        ("GET", "/api/sandbox", "POST"),
        ("DELETE", "/api/usage", "POST"),
        ("OPTIONS", "/api/overview", "GET"),
        ("PUT", "/api/statements", "GET, POST"),
        ("GET", "/api/webhooks/we_00000000000000000000000000000000/test", "POST"),
    ],
)
def test_wrong_method_on_an_api_route_is_405_with_the_routes_methods(method, path, allow):
    # Found by Schemathesis: the static site answered these with 404, and OPTIONS with "Allow: GET, HEAD".
    response = TestClient(app.app).request(method, path)
    assert_protected(response, 405)
    assert response.headers["allow"] == allow
    assert response.json() == {"detail": "Method Not Allowed"}


def test_unknown_api_path_is_a_protected_json_404():
    response = TestClient(app.app).get("/api/no-such-route")
    assert_protected(response, 404)
    assert response.json() == {"detail": "Not Found"}


def test_openapi_documents_every_error_the_api_answers():
    spec = TestClient(app.app).get("/openapi.json").json()
    operations = {
        (method.upper(), path): op for path, item in spec["paths"].items() for method, op in item.items()
    }
    assert len(operations) == 20
    for (method, path), op in operations.items():
        if path.startswith("/api/"):
            assert {"413", "422", "429", "503"} <= op["responses"].keys(), (method, path)
    assert "401" in operations["GET", "/api/overview"]["responses"]
    assert "404" in operations["POST", "/api/webhooks/{endpoint_id}/test"]["responses"]
    assert "409" in operations["POST", "/api/usage"]["responses"]
    batch = operations["POST", "/api/usage/batch"]["responses"]
    assert "409" in batch and batch["413"]["description"] == "Body larger than 64 KB"
    detail = spec["components"]["schemas"]["Problem"]["properties"]["detail"]
    assert {"type": "string"} in detail["anyOf"]  # domain rules answer with one sentence
