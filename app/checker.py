"""The scheduled checker: finds jobs whose ping is overdue and sends alerts.

Three ways to run it:

* Inside the web app as a background task (default, RUN_CHECKER=true).
* As a one-shot command from cron, a Kubernetes CronJob, etc.:
      python -m app.checker --once
* As an AWS Lambda function on an EventBridge schedule: handler "app.checker.lambda_handler".
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import datetime

from app import monitor, notify
from app.config import settings
from app.db import SessionLocal, init_db, utcnow

log = logging.getLogger("monitor.checker")


def run_once(now: datetime | None = None) -> list[notify.Alert]:
    now = now or utcnow()
    with SessionLocal() as session:
        alerts = monitor.find_overdue(session, now)
        monitor.prune_pings(session, settings.ping_retention)
    for alert in alerts:  # sent after commit, so a slow channel never holds a lock
        notify.send_alert(alert)
    return alerts


async def run_forever(interval: int) -> None:
    log.info("checker started, running every %ss", interval)
    while True:
        try:
            await asyncio.to_thread(run_once)
        except Exception:
            log.exception("checker run failed")
        await asyncio.sleep(interval)


def lambda_handler(event, context):  # pragma: no cover - thin AWS wrapper
    init_db()
    alerts = run_once()
    return {"alerts": [a.subject for a in alerts]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Check for overdue jobs and send alerts.")
    parser.add_argument("--once", action="store_true", help="run a single pass and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init_db()
    if args.once:
        alerts = run_once()
        log.info("done, %d alert(s) sent", len(alerts))
    else:
        asyncio.run(run_forever(settings.check_interval_seconds))


if __name__ == "__main__":
    main()
