"""The healthping helper against a real HTTP server running the app."""

import threading
import time

import pytest
import uvicorn

import healthping
from app.main import app


@pytest.fixture
def live_url(make_check):
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        pass
    port = server.servers[0].sockets[0].getsockname()[1]
    check = make_check()
    yield f"http://127.0.0.1:{port}{check['path']}", check
    server.should_exit = True
    thread.join(5)


def test_context_manager_reports_success(live_url, client, alerts):
    url, check = live_url
    with healthping.monitor(url):
        time.sleep(0.2)
    data = client.get(f"/api/checks/{check['id']}", headers={"X-API-Key": "test-key"}).json()
    assert data["status"] == "up"
    assert data["last_duration_seconds"] >= 0.2  # the start ping recorded the run time


def test_decorator_reports_failure_with_traceback_and_reraises(live_url, alerts):
    url, _ = live_url

    @healthping.monitor(url)
    def job():
        raise ValueError("bad row 42")

    with pytest.raises(ValueError):
        job()
    # Alerts go out in a background task after the job gets its response.
    deadline = time.monotonic() + 5
    while not alerts and time.monotonic() < deadline:
        time.sleep(0.05)
    assert alerts[0].kind == "failed"
    assert "ValueError: bad row 42" in alerts[0].detail


def test_ping_failure_never_breaks_the_job():
    # Nothing listens on port 9: the ping fails, the job is unaffected.
    with healthping.monitor("http://127.0.0.1:9/ping/x", retries=1, timeout=1):
        result = 2 + 2
    assert result == 4
    assert healthping.ping("http://127.0.0.1:9/ping/x", retries=1, timeout=1) is False
