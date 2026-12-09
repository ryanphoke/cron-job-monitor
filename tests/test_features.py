"""Cron schedules, pause/resume, start pings (hung jobs and run time), and the status page password."""

from datetime import datetime, timedelta

import pytest
from conftest import API

from app import checker, monitor
from app.db import SessionLocal, utcnow
from app.models import Check, Incident, next_cron_time


def get(client, check):
    return client.get(f"/api/checks/{check['id']}", headers=API).json()


def ping_at(check, kind, now):
    with SessionLocal() as s:
        return monitor.record_ping(s, check["id"], kind=kind, now=now)


# ---------------------------------------------------------------- cron schedules

def test_next_cron_time_uses_the_timezone():
    # 9:00 in New York is 14:00 UTC in winter (EST) and 13:00 UTC in summer (EDT).
    assert next_cron_time("0 9 * * *", "America/New_York", datetime(2026, 1, 15, 12)) == datetime(2026, 1, 15, 14)
    assert next_cron_time("0 9 * * *", "America/New_York", datetime(2026, 7, 15, 12)) == datetime(2026, 7, 15, 13)


def test_create_cron_check(make_check):
    check = make_check(cron="0 2 * * 1-5", timezone="America/New_York", grace="30m")
    assert check["cron"] == "0 2 * * 1-5" and check["period_seconds"] is None
    assert check["schedule"] == "cron 0 2 * * 1-5 (America/New_York)"


@pytest.mark.parametrize("payload", [
    {"cron": "not a cron"},
    {"cron": "0 2 * * *", "period": "1d"},
    {"cron": "0 2 * * *", "timezone": "Mars/Olympus_Mons"},
])
def test_invalid_schedules_rejected(client, payload):
    resp = client.post("/api/checks", json={"name": "x", **payload}, headers=API)
    assert resp.status_code == 422


def test_weekday_job_does_not_alert_on_the_weekend(make_check, alerts):
    # Weekdays at 02:00 New York time (07:00 UTC in December).
    check = make_check(cron="0 2 * * 1-5", timezone="America/New_York", grace="30m")
    friday_run = datetime(2026, 12, 4, 7, 5)  # Friday 02:05 New York
    ping_at(check, monitor.SUCCESS, friday_run)

    assert checker.run_once(datetime(2026, 12, 5, 12)) == []  # Saturday
    assert checker.run_once(datetime(2026, 12, 7, 7, 20)) == []  # Monday 02:20, inside grace
    late = checker.run_once(datetime(2026, 12, 7, 7, 31))  # Monday 02:31
    assert [a.kind for a in late] == ["down"]
    assert "cron 0 2 * * 1-5 (America/New_York)" in late[0].summary


# ---------------------------------------------------------------- pause / resume

def test_pause_silences_a_down_check_and_resume_waits_for_next_ping(client, make_check, alerts):
    check = make_check()
    client.get(check["path"] + "/fail")
    assert len(alerts) == 1

    paused = client.post(f"/api/checks/{check['id']}/pause", headers=API).json()
    assert paused["status"] == "paused"
    with SessionLocal() as s:
        assert s.query(Incident).one().resolved_at is not None  # closed without an alert

    client.get(check["path"] + "/fail")  # failures while paused: no alert
    assert checker.run_once(utcnow() + timedelta(days=5)) == []

    resumed = client.post(f"/api/checks/{check['id']}/resume", headers=API).json()
    assert resumed["status"] == "new"
    assert checker.run_once(utcnow() + timedelta(days=5)) == []  # no alert until it pings again
    assert len(alerts) == 1


def test_success_ping_resumes_a_paused_check_without_alerting(client, make_check, alerts):
    check = make_check()
    client.get(check["path"])
    client.post(f"/api/checks/{check['id']}/pause", headers=API)
    client.get(check["path"])
    assert get(client, check)["status"] == "up"
    assert alerts == []


def test_pause_unknown_check_is_404(client):
    assert client.post("/api/checks/999/pause", headers=API).status_code == 404


# ---------------------------------------------------------------- start pings

def test_start_then_finish_records_run_time(client, make_check):
    check = make_check()
    now = utcnow()
    ping_at(check, monitor.START, now - timedelta(minutes=3))
    assert get(client, check)["running"] is True
    ping_at(check, monitor.SUCCESS, now)
    data = get(client, check)
    assert data["running"] is False
    assert data["last_duration_seconds"] == pytest.approx(180)


def test_start_route_does_not_change_status(client, make_check, alerts):
    check = make_check()
    client.get(check["path"] + "/start")
    assert get(client, check)["status"] == "new"
    assert alerts == []


def test_hung_job_alerts_once(make_check, alerts):
    check = make_check(period="1d", grace="30m")
    now = utcnow()
    ping_at(check, monitor.SUCCESS, now - timedelta(hours=2))
    ping_at(check, monitor.START, now)

    assert checker.run_once(now + timedelta(minutes=29)) == []
    hung = checker.run_once(now + timedelta(minutes=31))
    assert [a.kind for a in hung] == ["down"]
    assert "has not finished" in hung[0].summary
    assert checker.run_once(now + timedelta(hours=3)) == []
    with SessionLocal() as s:
        assert s.query(Incident).one().reason == "hung"


# ---------------------------------------------------------------- status page

def test_status_page_password(client, make_check, settings_override):
    check = make_check()
    settings_override(status_page_password="s3cret")

    resp = client.get("/")
    assert resp.status_code == 401 and "Basic" in resp.headers["www-authenticate"]
    assert client.get("/", auth=("anyone", "wrong")).status_code == 401
    assert client.get("/", auth=("anyone", "s3cret")).status_code == 200
    assert client.get(check["path"]).status_code == 200  # pings don't need it


def test_status_page_shows_new_states(client, make_check):
    make_check("weekday-report", cron="0 9 * * 1-5", timezone="America/New_York")
    paused = make_check("old-import")
    running = make_check("warehouse-load")
    client.post(f"/api/checks/{paused['id']}/pause", headers=API)
    client.get(running["path"] + "/start")

    html = client.get("/").text
    assert "0 9 * * 1-5" in html and "America/New_York" in html
    assert "not monitored" in html
    assert "running now" in html


# ---------------------------------------------------------------- model

def test_alert_at_is_earliest_of_schedule_and_hung():
    now = utcnow()
    check = Check(name="x", period_seconds=3600, grace_seconds=600, status="up",
                  last_ping_at=now, started_at=now + timedelta(minutes=5))
    assert check.alert_at == now + timedelta(minutes=15)  # hung at start + grace
