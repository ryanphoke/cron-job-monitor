import os
import tempfile
from pathlib import Path

# Configure before the app is imported: settings are read once at import time.
# Tests use a temporary SQLite file, or PostgreSQL if TEST_DATABASE_URL is set (as in CI).
_DB = Path(tempfile.mkdtemp()) / "test.db"
os.environ.update(
    DATABASE_URL=os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_DB.as_posix()}",
    API_KEY="test-key",
    RUN_CHECKER="false",
    BASE_URL="http://monitor.test",
    SLACK_WEBHOOK_URL="",
    SMTP_HOST="",
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import notify  # noqa: E402
from app.db import Base, engine  # noqa: E402
from app.main import app  # noqa: E402

API = {"X-API-Key": "test-key"}


@pytest.fixture(autouse=True)
def clean_db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield


@pytest.fixture
def alerts(monkeypatch):
    """Capture alerts instead of sending them."""
    sent: list[notify.Alert] = []
    monkeypatch.setattr(notify, "send_alert", sent.append)
    return sent


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def make_check(client):
    def make(name="nightly-backup", **fields):
        payload = {"name": name, "grace": "30m", **fields}
        if "cron" not in fields:
            payload.setdefault("period", "1d")
        resp = client.post("/api/checks", json=payload, headers=API)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        data["path"] = data["ping_url"].removeprefix("http://monitor.test")
        return data

    return make


@pytest.fixture
def settings_override(monkeypatch):
    """Change settings for one test, e.g. settings_override(status_page_password="x")."""
    from dataclasses import replace

    from app import main

    def override(**changes):
        monkeypatch.setattr(main, "settings", replace(main.settings, **changes))

    return override
