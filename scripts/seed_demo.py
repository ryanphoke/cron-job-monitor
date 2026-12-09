"""Fill an empty database with realistic demo jobs and history (for screenshots and demos).

    python scripts/seed_demo.py            # uses DATABASE_URL, like the app
    python scripts/seed_demo.py --reset    # delete all checks first

No alerts are sent.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from croniter import croniter  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import monitor  # noqa: E402
from app.db import SessionLocal, init_db, utcnow  # noqa: E402
from app.models import Check, Incident  # noqa: E402

M, H, D = 60, 3600, 86400


def cron_runs(expr: str, tz: str, count: int, now: datetime) -> list[float]:
    """Seconds-ago of the last `count` times `expr` fired, oldest first."""
    it = croniter(expr, now.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz)))
    times = [it.get_prev(datetime).astimezone(timezone.utc).replace(tzinfo=None) for _ in range(count)]
    return [(now - t).total_seconds() for t in reversed(times)]


def history(starts_ago: list[float], run_seconds: float, fails: tuple[int, ...] = ()):
    """(start seconds ago, run seconds, ok) for each run. `fails` are indexes of failed runs."""
    n = len(starts_ago)
    failed = {i % n for i in fails}
    return [(ago, run_seconds, i not in failed) for i, ago in enumerate(starts_ago)]


def jobs(now: datetime):
    weekday_9am = ("0 9 * * 1-5", "America/New_York")
    monday_7am = ("0 7 * * 1", "America/Chicago")
    return [
        # name, period, (cron, tz), grace, runs, extra
        ("nightly-db-backup", D, None, 30 * M,
         history([4 * D + 7 * H, 3 * D + 7 * H, 3 * D + 6 * H, 2 * D + 7 * H, D + 7 * H, 7 * H],
                 4 * M + 12, fails=(1,)), {}),
        ("shopify-order-sync", 15 * M, None, 5 * M,
         history([49 * M, 34 * M, 19 * M, 4 * M], 38), {}),
        ("invoice-reminder-emails", None, weekday_9am, H,
         history(cron_runs(*weekday_9am, 3, now), 95, fails=(-1,)), {}),
        ("crm-to-sheets-export", H, None, 10 * M,
         history([3 * H + 5 * M, 2 * H + 5 * M, H + 5 * M], 62), {}),
        ("weekly-sales-report", None, monday_7am, 2 * H,
         history(cron_runs(*monday_7am, 2, now), 3 * M + 40), {}),
        ("competitor-price-scraper", 6 * H, None, 30 * M,
         history([D + 7 * H, D + H, 19 * H, 13 * H + 20 * M, 7 * H + 21 * M], 75), {}),
        ("data-warehouse-load", D, None, H,
         history([2 * D + 12 * M, D + 12 * M], 31 * M), {"start_ago": 12 * M}),
        ("legacy-ftp-import", D, None, H,
         history([3 * D, 2 * D], 2 * M), {"paused": True}),
        ("lead-enrichment", D, None, H, [], {}),
    ]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="delete all existing checks first")
    args = parser.parse_args()

    init_db()
    now = utcnow()
    at = lambda ago: now - timedelta(seconds=ago)  # noqa: E731
    with SessionLocal() as session:
        if args.reset:
            session.execute(delete(Check))
            session.commit()
        elif session.scalar(select(Check.id).limit(1)):
            sys.exit("Database already has checks. Use --reset to replace them.")

        seeded = jobs(now)
        for name, period, cron, grace, runs, extra in seeded:
            check = Check(name=name, period_seconds=period, grace_seconds=grace,
                          cron=cron[0] if cron else None, timezone=cron[1] if cron else "UTC",
                          created_at=at(10 * D))
            session.add(check)
            session.commit()
            for start_ago, run_seconds, ok in runs:
                monitor.record_ping(session, check.id, kind=monitor.START, now=at(start_ago))
                monitor.record_ping(
                    session, check.id, kind=monitor.SUCCESS if ok else monitor.FAIL,
                    now=at(start_ago - run_seconds), exit_code=None if ok else 1,
                    body="" if ok else "SMTP error: 535 authentication failed")
            if "start_ago" in extra:
                monitor.record_ping(session, check.id, kind=monitor.START, now=at(extra["start_ago"]))
            if extra.get("paused"):
                monitor.pause(session, check.id, now)

        # Overdue jobs become incidents, dated when their grace period actually ran out.
        monitor.find_overdue(session, now)
        for incident in session.scalars(select(Incident).where(Incident.reason == "late")):
            incident.opened_at = incident.check.alert_at
        session.commit()
    print(f"Seeded {len(seeded)} demo checks.")


if __name__ == "__main__":
    main()
