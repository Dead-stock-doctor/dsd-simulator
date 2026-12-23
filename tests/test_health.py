from fastapi.testclient import TestClient

from app.main import app
from app.settings import settings

client = TestClient(app)


def test_health():
    assert client.get("/health").json() == {"service": "simulator", "status": "ok"}


def test_endpoints_are_todo():
    r = client.post("/replay", json={'sim_day': 1, 'actions': []})
    assert r.status_code == 501 and r.json() == {"todo": "A"}


def test_settings_load():
    assert settings.env == "dev" and settings.log_level
