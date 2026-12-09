"""Races that must still produce exactly one alert. These need PostgreSQL's row locks
(SQLite has no SELECT ... FOR UPDATE), so they run only when TEST_DATABASE_URL is PostgreSQL."""

import threading
from datetime import timedelta

import pytest

from app import monitor
from app.db import SessionLocal, engine, utcnow
from app.models import Incident

pytestmark = pytest.mark.skipif(
    engine.dialect.name != "postgresql", reason="row locking needs PostgreSQL"
)

WORKERS = 8


def race(fn):
    """Run fn in WORKERS threads released at the same moment; collect what they return."""
    barrier = threading.Barrier(WORKERS)
    results, errors = [], []

    def worker():
        try:
            barrier.wait()
            with SessionLocal() as session:
                results.append(fn(session))
        except Exception as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(WORKERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors, errors
    return results


def incident_count():
    with SessionLocal() as s:
        return s.query(Incident).count()


def test_checker_waits_for_a_ping_in_progress(make_check):
    """A ping arriving while the checker runs: the checker must wait, then see the fresh ping."""
    check = make_check(period="1h", grace="5m")
    with SessionLocal() as s:
        monitor.record_ping(s, check["id"], kind=monitor.SUCCESS, now=utcnow() - timedelta(hours=2))

    found = []

    def run_checker():
        with SessionLocal() as session:
            found.append(monitor.find_overdue(session, utcnow()))

    with SessionLocal() as ping_session:
        locked = monitor._lock(ping_session, check["id"])  # a ping holds the row lock...
        checker_thread = threading.Thread(target=run_checker)
        checker_thread.start()
        checker_thread.join(1)
        assert checker_thread.is_alive(), "checker should block on the locked row"
        locked.last_ping_at = utcnow()  # ...and records the job as just finished
        ping_session.commit()
    checker_thread.join(10)

    assert found == [[]]  # re-checked under the lock: not overdue any more, no alert
    assert incident_count() == 0


def test_simultaneous_failure_pings_send_one_alert(make_check):
    check = make_check()
    results = race(lambda s: monitor.record_ping(s, check["id"], kind=monitor.FAIL, now=utcnow()))
    assert sum(alert is not None for alert in results) == 1
    assert incident_count() == 1
