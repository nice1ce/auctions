from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.config import get_settings
from app.db import get_db
from app.main import app


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "instance": get_settings().instance_id,
    }


def test_version(client, api_version):
    response = client.get("/version")
    assert response.status_code == 200
    assert response.json()["version"] == api_version


def test_version_reports_commit_and_instance(client):
    """Lab 6: по /version после развёртывания проверяется, какой образ работает."""
    settings = get_settings()
    body = client.get("/version").json()
    assert body["commit"] == settings.app_commit
    assert body["instance"] == settings.instance_id


def test_commit_comes_from_environment(monkeypatch):
    monkeypatch.setenv("APP_COMMIT", "0123456789abcdef")
    get_settings.cache_clear()
    try:
        assert get_settings().app_commit == "0123456789abcdef"
    finally:
        get_settings.cache_clear()


def test_every_response_has_instance_id_header(client):
    """Lab 4: по заголовку видно, какой экземпляр обработал запрос."""
    instance = get_settings().instance_id
    assert instance
    for path in ("/health", "/version", "/api/auctions", "/api/lots/999999"):
        assert client.get(path).headers["X-Instance-Id"] == instance


def test_readiness_checks_database(client):
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "instance": get_settings().instance_id,
    }


class _BrokenSession:
    def execute(self, *args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))


def test_readiness_returns_503_when_database_is_down(db_session):
    def broken_db():
        yield _BrokenSession()

    app.dependency_overrides[get_db] = broken_db
    with TestClient(app) as test_client:
        response = test_client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["detail"] == "База данных недоступна"
    assert response.headers["X-Instance-Id"] == get_settings().instance_id


def test_instance_id_can_be_set_from_environment(monkeypatch):
    monkeypatch.setenv("INSTANCE_ID", "app-test-7")
    get_settings.cache_clear()
    try:
        assert get_settings().instance_id == "app-test-7"
    finally:
        get_settings.cache_clear()
