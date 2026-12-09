"""State changes for checks. This is where "one alert per incident" is enforced.

A check's stored status is new, up, down or paused. An alert is produced only
when the status actually changes:

    up/new -> down   (job reported failure, missed its schedule, or hung after /start)
    down   -> up     (a success ping arrives: "recovered")

While a check stays down, further failures and checker runs produce no alerts.
Paused checks never alert; a success ping resumes them.

Each change happens with the check's row locked (SELECT ... FOR UPDATE on
PostgreSQL), so two checkers or a checker racing a ping cannot both alert.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.durations import format_duration
from app.models import DOWN, NEW, PAUSED, UP, Check, Incident, Ping
from app.notify import Alert

MAX_BODY = 10_000  # bytes of job output kept per ping
SUCCESS, FAIL, START = "success", "fail", "start"


def _lock(session: Session, check_id: int) -> Check:
    return session.scalars(
        select(Check).where(Check.id == check_id).with_for_update()
    ).one()


def _resolve_open_incident(session: Session, check: Check, now: datetime) -> Incident | None:
    incident = session.scalars(
        select(Incident)
        .where(Incident.check_id == check.id, Incident.resolved_at.is_(None))
        .order_by(Incident.opened_at.desc())
    ).first()
    if incident:
        incident.resolved_at = now
    return incident


def record_ping(
    session: Session,
    check_id: int,
    *,
    kind: str,
    now: datetime,
    exit_code: int | None = None,
    body: str = "",
    source_ip: str = "",
) -> Alert | None:
    """Store a ping, update the check, and return an alert if its status changed."""
    check = _lock(session, check_id)
    ping = Ping(check_id=check.id, received_at=now, kind=kind, exit_code=exit_code,
                body=body[-MAX_BODY:], source_ip=source_ip)
    session.add(ping)

    if kind == START:
        check.started_at = now
        session.commit()
        return None

    if check.started_at is not None:
        ping.duration_seconds = (now - check.started_at).total_seconds()
        check.last_duration_seconds = ping.duration_seconds
        check.started_at = None
    check.last_ping_at = now
    check.last_ping_ok = kind == SUCCESS
    alert = None

    if kind == SUCCESS:
        if check.status == DOWN:
            incident = _resolve_open_incident(session, check, now)
            outage = ""
            if incident:
                outage = f" after {format_duration((now - incident.opened_at).total_seconds())} down"
            alert = Alert("recovered", check.name, f"Received a success ping{outage}.")
        check.status = UP  # also resumes a paused check
    elif check.status in (NEW, UP):
        check.status = DOWN
        code = f" (exit code {exit_code})" if exit_code is not None else ""
        session.add(Incident(check_id=check.id, reason="failed", detail=ping.body, opened_at=now))
        alert = Alert("failed", check.name, f"The job reported a failure{code}.", detail=ping.body)
    # else: already down (same incident) or paused -> no alert

    session.commit()
    return alert


def find_overdue(session: Session, now: datetime) -> list[Alert]:
    """Mark checks that missed their schedule (or hung) as down. Returns new alerts."""
    alerts: list[Alert] = []
    candidate_ids = session.scalars(select(Check.id).where(Check.status == UP)).all()
    for check_id in candidate_ids:
        check = _lock(session, check_id)
        # Re-check under the lock: a ping may have arrived since the candidate query.
        if check.status == UP and check.alert_at is not None and now > check.alert_at:
            hung = check.hung_at is not None and now > check.hung_at
            summary = check.overdue_reason(now)
            check.status = DOWN
            session.add(Incident(check_id=check.id, reason="hung" if hung else "late",
                                 detail=summary, opened_at=now))
            alerts.append(Alert("down", check.name, summary))
        session.commit()  # releases the row lock
    return alerts


def pause(session: Session, check_id: int, now: datetime) -> Check:
    """Stop monitoring a check. Closes any open incident without alerting."""
    check = _lock(session, check_id)
    if check.status != PAUSED:
        _resolve_open_incident(session, check, now)
        check.status = PAUSED
        check.started_at = None
    session.commit()
    return check


def resume(session: Session, check_id: int) -> Check:
    """Monitor a paused check again, starting from its next ping (no alert until then)."""
    check = _lock(session, check_id)
    if check.status == PAUSED:
        check.status = NEW
    session.commit()
    return check


def prune_pings(session: Session, keep: int) -> None:
    """Keep only the newest `keep` pings per check."""
    for check_id in session.scalars(select(Check.id)).all():
        cutoff = session.scalars(
            select(Ping.id).where(Ping.check_id == check_id)
            .order_by(Ping.id.desc()).offset(keep).limit(1)
        ).first()
        if cutoff is not None:
            session.execute(delete(Ping).where(Ping.check_id == check_id, Ping.id <= cutoff))
    session.commit()
