"""Fill an empty database with realistic demo jobs and history (for screenshots and demos).

    python scripts/seed_demo.py            # uses DATABASE_URL, like the app
    python scripts/seed_demo.py --reset    # delete all checks first

No alerts are sent.
"""

from __future__ import annotations

import argparse
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import delete, select  # noqa: E402

from app import monitor  # noqa: E402
from app.db import SessionLocal, init_db, utcnow  # noqa: E402
from app.models import Check, Incident  # noqa: E402

M, H, D = 60, 3600, 86400

# name, period, grace, ping history as (seconds ago, ok). Oldest first.
JOBS = [
    ("nightly-db-backup", D, 30 * M,
     [(4 * D + 7 * H, True), (3 * D + 7 * H, False), (3 * D + 6 * H, True),
      (2 * D + 7 * H, True), (D + 7 * H, True), (7 * H, True)]),
    ("shopify-order-sync", 15 * M, 5 * M,
     [(49 * M, True), (34 * M, True), (19 * M, True), (4 * M, True)]),
    ("invoice-reminder-emails", D, H,
     [(2 * D + 2 * H, True), (D + 2 * H, True), (2 * H, False)]),
    ("crm-to-sheets-export", H, 10 * M,
     [(3 * H + 4 * M, True), (2 * H + 4 * M, True), (H + 4 * M, True)]),
    ("weekly-sales-report", 7 * D, 2 * H, [(9 * D, True), (2 * D, True)]),
    ("competitor-price-scraper", 6 * H, 30 * M,
     [(D + 7 * H, True), (D + H, True), (19 * H, True), (13 * H + 20 * M, True), (7 * H + 20 * M, True)]),
    ("lead-enrichment", D, H, []),
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="delete all existing checks first")
    args = parser.parse_args()

    init_db()
    now = utcnow()
    with SessionLocal() as session:
        if args.reset:
            session.execute(delete(Check))
            session.commit()
        elif session.scalar(select(Check.id).limit(1)):
            sys.exit("Database already has checks. Use --reset to replace them.")

        for name, period, grace, history in JOBS:
            check = Check(name=name, period_seconds=period, grace_seconds=grace,
                          created_at=now - timedelta(days=10))
            session.add(check)
            session.commit()
            for ago, ok in history:
                monitor.record_ping(session, check.id, ok=ok, now=now - timedelta(seconds=ago),
                                    exit_code=None if ok else 1,
                                    body="" if ok else "SMTP error: 535 authentication failed")

        # Overdue jobs become incidents, dated when their grace period actually ran out.
        monitor.find_overdue(session, now)
        for incident in session.scalars(select(Incident).where(Incident.reason == "late")):
            incident.opened_at = incident.check.alert_at
        session.commit()
    print(f"Seeded {len(JOBS)} demo checks.")


if __name__ == "__main__":
    main()
