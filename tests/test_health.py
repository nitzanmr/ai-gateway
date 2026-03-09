"""Tests for /health and /v1/models endpoints."""


def test_health_ok(client):
    r = client.get("/health")
    assert r.status_code == 200


def test_health_status_field(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"


def test_health_backends_present(client):
    body = client.get("/health").json()
    assert "backends" in body
    assert "claude" in body["backends"]
    assert "gemini" in body["backends"]
    assert "vision" in body["backends"]


def test_health_database_false_without_db(client):
    """Pool is None when DATABASE_URL is unset — should report false."""
    body = client.get("/health").json()
    assert body["database"] is False


def test_health_claude_model(client):
    body = client.get("/health").json()
    assert body["backends"]["claude"]["model"] == "claude-sonnet-4-6"


def test_health_gemini_model(client):
    body = client.get("/health").json()
    assert body["backends"]["gemini"]["model"] == "gemini-2.5-flash"


def test_health_vision_model(client):
    body = client.get("/health").json()
    assert body["backends"]["vision"]["model"] == "gpt-4o-mini"


# ---------------------------------------------------------------------------
# /v1/models
# ---------------------------------------------------------------------------

def test_models_status(client):
    r = client.get("/v1/models")
    assert r.status_code == 200


def test_models_object(client):
    body = client.get("/v1/models").json()
    assert body["object"] == "list"


def test_models_has_four_models(client):
    body = client.get("/v1/models").json()
    ids = {m["id"] for m in body["data"]}
    assert ids == {"auto", "claude", "gemini", "vision"}


def test_models_owned_by(client):
    body = client.get("/v1/models").json()
    for m in body["data"]:
        assert m["owned_by"] == "ai-gateway"


# ---------------------------------------------------------------------------
# Dashboard routes
# ---------------------------------------------------------------------------

def test_dashboard_index_ok(client):
    r = client.get("/dashboard")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_dashboard_index_trailing_slash(client):
    r = client.get("/dashboard/")
    assert r.status_code == 200
