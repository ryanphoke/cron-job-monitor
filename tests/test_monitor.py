from dataclasses import replace
from datetime import timedelta

import pytest
from conftest import API

from app import checker
from app.db import SessionLocal, utcnow
from app.durations import format_duration, parse_duration
from app.models import Check, Incident, Ping


def status_of(client, check_id):
    return client.get(f"/api/checks/{check_id}", headers=API).json()["status"]


def incidents():
    with SessionLocal() as s:
        return s.query(Incident).order_by(Incident.id).all()


# ---------------------------------------------------------------- durations

@pytest.mark.parametrize("text, seconds", [
    ("90", 90), ("45s", 45), ("30m", 1800), ("2h", 7200), ("1d", 86400),
    ("1w", 604800), ("1h30m", 5400), ("daily", 86400), ("Hourly", 3600), (300, 300),
])
def test_parse_duration(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("bad", ["", "abc", "1x", "0", "-5m", "1h foo"])
def test_parse_duration_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)


def test_format_duration():
    assert format_duration(42) == "42 sec"
    assert format_duration(1800) == "30 min"
    assert format_duration(5400) == "1h 30m"
    assert format_duration(90000) == "1d 1h"


# ---------------------------------------------------------------- API

def test_api_requires_key(client):
    assert client.get("/api/checks").status_code == 401
    assert client.get("/api/checks", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/api/checks", headers=API).status_code == 200


def test_create_check_returns_ping_url(make_check):
    check = make_check()
    assert check["status"] == "new"
    assert check["ping_url"].startswith("http://monitor.test/ping/")
    assert check["period_seconds"] == 86400 and check["grace_seconds"] == 1800


def test_duplicate_name_and_bad_period_rejected(client, make_check):
    make_check()
    dup = client.post("/api/checks", json={"name": "nightly-backup"}, headers=API)
    assert dup.status_code == 409
    bad = client.post("/api/checks", json={"name": "x", "period": "soon"}, headers=API)
    assert bad.status_code == 422


def test_delete_check_removes_pings(client, make_check):
    check = make_check()
    client.get(check["path"])
    assert client.delete(f"/api/checks/{check['id']}", headers=API).status_code == 204
    with SessionLocal() as s:
        assert s.query(Ping).count() == 0
    assert client.get(check["path"]).status_code == 404


# ---------------------------------------------------------------- pings

def test_unknown_ping_key_is_404(client):
    assert client.get("/ping/does-not-exist").status_code == 404


def test_success_ping_marks_check_up(client, make_check, alerts):
    check = make_check()
    resp = client.get(check["path"])
    assert resp.status_code == 200 and resp.text == "OK\n"
    assert status_of(client, check["id"]) == "up"
    assert alerts == []  # first ping is not a "recovery"


def test_post_and_head_are_accepted(client, make_check):
    check = make_check()
    assert client.post(check["path"], content=b"backup done, 12 GB").status_code == 200
    assert client.head(check["path"]).status_code == 200


def test_failure_ping_alerts_once_per_incident(client, make_check, alerts):
    check = make_check()
    client.get(check["path"])
    client.post(check["path"] + "/fail", content=b"disk full")
    client.post(check["path"] + "/fail", content=b"disk still full")
    client.get(check["path"] + "/fail")

    assert status_of(client, check["id"]) == "down"
    assert [a.kind for a in alerts] == ["failed"]
    assert alerts[0].detail == "disk full"
    assert len(incidents()) == 1


def test_exit_code_route(client, make_check, alerts):
    check = make_check()
    client.get(check["path"] + "/0")
    assert status_of(client, check["id"]) == "up"
    client.get(check["path"] + "/3")
    assert status_of(client, check["id"]) == "down"
    assert "exit code 3" in alerts[0].summary


def test_recovery_after_failure(client, make_check, alerts):
    check = make_check()
    client.get(check["path"] + "/fail")
    client.get(check["path"])

    assert [a.kind for a in alerts] == ["failed", "recovered"]
    assert status_of(client, check["id"]) == "up"
    assert incidents()[0].resolved_at is not None


def test_large_body_is_truncated(client, make_check):
    check = make_check()
    client.post(check["path"], content=b"x" * 50_000)
    with SessionLocal() as s:
        assert len(s.query(Ping).one().body) == 10_000


# ---------------------------------------------------------------- checker (late jobs)

def test_late_job_alerts_once_then_recovers(client, make_check, alerts):
    check = make_check(period="1d", grace="30m")
    client.get(check["path"])
    now = utcnow()

    # Past due but inside the grace period: shown as late, no alert.
    assert checker.run_once(now + timedelta(days=1, minutes=10)) == []
    # Past grace: one alert.
    late = checker.run_once(now + timedelta(days=1, minutes=31))
    assert [a.kind for a in late] == ["down"]
    assert "No ping for 1d" in late[0].summary
    # Later checker runs during the same incident stay quiet.
    assert checker.run_once(now + timedelta(days=1, hours=2)) == []
    assert checker.run_once(now + timedelta(days=3)) == []

    client.get(check["path"])
    assert [a.kind for a in alerts] == ["down", "recovered"]  # late alert came from run_once
    assert len(incidents()) == 1 and incidents()[0].reason == "late"


def test_new_check_never_alerts(make_check, alerts):
    make_check()
    assert checker.run_once(utcnow() + timedelta(days=30)) == []


def test_display_status_late():
    check = Check(name="x", period_seconds=3600, grace_seconds=600, status="up",
                  last_ping_at=utcnow())
    assert check.display_status(utcnow()) == "up"
    assert check.display_status(utcnow() + timedelta(minutes=65)) == "late"


def test_prune_keeps_newest_pings(client, make_check, monkeypatch):
    monkeypatch.setattr(checker, "settings", replace(checker.settings, ping_retention=3))
    check = make_check()
    for i in range(6):
        client.post(check["path"], content=f"run {i}".encode())
    checker.run_once()
    with SessionLocal() as s:
        assert [p.body for p in s.query(Ping).order_by(Ping.id)] == ["run 3", "run 4", "run 5"]


# ---------------------------------------------------------------- status page

def test_status_page_lists_checks(client, make_check):
    a = make_check("nightly-backup")
    make_check("hourly-sync", period="1h", grace="5m")
    client.get(a["path"] + "/fail")
    page = client.get("/")
    assert page.status_code == 200
    html = page.text
    assert "nightly-backup" in html and "hourly-sync" in html
    assert "1 job down" in html
    assert a["ping_url"].split("/")[-1] not in html  # ping keys stay private
