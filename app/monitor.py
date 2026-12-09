"""State changes for checks. This is where "one alert per incident" is enforced.

A check's stored status is new, up or down. An alert is produced only when the
status actually changes:

    up/new -> down   (job reported failure, or the ping is overdue past its grace)
    down   -> up     (a success ping arrives: "recovered")

While a check stays down, further failures and checker runs produce no alerts.
Each change happens with the check's row locked (SELECT ... FOR UPDATE on
PostgreSQL), so two checkers or a checker racing a ping cannot both alert.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.durations import describe_period, format_duration
from app.models import DOWN, UP, Check, Incident, Ping
from app.notify import Alert

MAX_BODY = 10_000  # bytes of job output kept per ping


def _lock(session: Session, check_id: int) -> Check:
    return session.scalars(
        select(Check).where(Check.id == check_id).with_for_update()
    ).one()


def _open_incident(session: Session, check: Check) -> Incident | None:
    return session.scalars(
        select(Incident)
        .where(Incident.check_id == check.id, Incident.resolved_at.is_(None))
        .order_by(Incident.opened_at.desc())
    ).first()


def record_ping(
    session: Session,
    check_id: int,
    *,
    ok: bool,
    now: datetime,
    exit_code: int | None = None,
    body: str = "",
    source_ip: str = "",
) -> Alert | None:
    """Store a ping, update the check, and return an alert if its status changed."""
    check = _lock(session, check_id)
    body = body[-MAX_BODY:]
    session.add(
        Ping(check_id=check.id, received_at=now, ok=ok, exit_code=exit_code,
             body=body, source_ip=source_ip)
    )
    check.last_ping_at = now
    check.last_ping_ok = ok
    alert = None

    if ok:
        if check.status == DOWN:
            incident = _open_incident(session, check)
            outage = ""
            if incident:
                incident.resolved_at = now
                outage = f" after {format_duration((now - incident.opened_at).total_seconds())} down"
            alert = Alert("recovered", check.name, f"Received a success ping{outage}.")
        check.status = UP
    elif check.status != DOWN:
        check.status = DOWN
        code = f" (exit code {exit_code})" if exit_code is not None else ""
        session.add(Incident(check_id=check.id, reason="failed", detail=body, opened_at=now))
        alert = Alert("failed", check.name, f"The job reported a failure{code}.", detail=body)
    # else: already down, another failure in the same incident -> no new alert

    session.commit()
    return alert


def find_overdue(session: Session, now: datetime) -> list[Alert]:
    """Mark checks whose ping is overdue past their grace period as down. Returns new alerts."""
    alerts: list[Alert] = []
    candidate_ids = session.scalars(select(Check.id).where(Check.status == UP)).all()
    for check_id in candidate_ids:
        check = _lock(session, check_id)
        # Re-check under the lock: a ping may have arrived since the candidate query.
        if check.status == UP and check.alert_at is not None and now > check.alert_at:
            check.status = DOWN
            silent = format_duration((now - check.last_ping_at).total_seconds())
            summary = (
                f"No ping for {silent}. Expected {describe_period(check.period_seconds)}"
                f" with {format_duration(check.grace_seconds)} grace."
            )
            session.add(Incident(check_id=check.id, reason="late", detail=summary, opened_at=now))
            alerts.append(Alert("down", check.name, summary))
        session.commit()  # releases the row lock
    return alerts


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
