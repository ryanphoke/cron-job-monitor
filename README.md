# Script & Cron Job Health Monitor with Slack Alerts

[![tests](https://github.com/ryanphoke/cron-job-monitor/actions/workflows/tests.yml/badge.svg)](https://github.com/ryanphoke/cron-job-monitor/actions/workflows/tests.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Scheduled scripts fail silently. A backup stops running, a sync job hits an
expired password, a scraper breaks when a website changes, and nobody notices
for weeks. This service catches exactly that.

Each script or cron job pings a unique URL when it finishes. If a ping doesn't
arrive on schedule, or the job reports a failure, you get a Slack or email
alert, and a "recovered" message when it's working again.

- **Register a check** with an expected schedule: "daily, with 30 minutes' grace", or a
  cron expression in the job's timezone, such as weekdays at 9:00 in New York
- **One line to add monitoring** to any script: `curl https://.../ping/<id>`, or a tiny Python helper
- **Alerts by Slack and email** when a job is late, fails, or **hangs** after starting,
  plus a **recovered** message
- **One alert per incident**: no alert spam every minute while a job is down
- **Status page** with every job, its last run, how long it took, and its status,
  with an optional password
- **Pause** a check during maintenance so it doesn't alert

**Stack:** Python · FastAPI · PostgreSQL (SQLite for local runs) · SQLAlchemy · background checker (or cron / AWS Lambda + EventBridge) · Slack webhooks · SMTP email · Docker · pytest

---

## See it work

![A Python job crashes in the terminal, and seconds later a FAILED alert with the traceback appears in Slack, followed by a RECOVERED alert when it runs successfully](docs/img/demo.gif)

*A Python job using the one-line helper crashes. The FAILED alert, with its traceback, reaches Slack within seconds. The next successful run sends RECOVERED.*

---

## Status page

![Status page showing 9 jobs: 2 down, 1 late, 4 up (one running now), 1 waiting for its first ping and 1 paused](docs/img/status_page.png)

Problems sort to the top. **Late** means the ping is overdue but still inside
the grace period, so no alert has been sent yet. **Down** means an alert was
sent. Each job shows how long its last run took, and whether it's running
right now. The page refreshes every 30 seconds and never shows ping URLs. To
share it with a client, set `STATUS_PAGE_PASSWORD` and it will ask for that
password.

---

## Add monitoring to any script in one line

Create a check (see [Quick start](#quick-start)) and you get a ping URL like
`https://monitor.example.com/ping/7bac016a-22a6-443e-9c35-53df9b4ffa9f`.
Then pick the line that fits:

**Cron job or shell script.** `$?` is the exit code, so success and failure are both reported:

```bash
0 2 * * * /opt/scripts/backup.sh; curl -fsS -m 10 --retry 5 https://monitor.example.com/ping/<id>/$?
```

**Include the error output in the alert.** POST the last lines of the log to `/fail`:

```bash
/opt/scripts/backup.sh > /tmp/backup.log 2>&1 \
  && curl -fsS -m 10 --retry 5 https://monitor.example.com/ping/<id> \
  || tail -50 /tmp/backup.log | curl -fsS -m 10 --retry 5 --data-binary @- https://monitor.example.com/ping/<id>/fail
```

**Also catch jobs that hang, and record run time.** Ping `/start` first. If the
job doesn't finish within its grace period, you get a "has not finished" alert:

```bash
curl -fsS -m 10 https://monitor.example.com/ping/<id>/start; /opt/scripts/backup.sh; curl -fsS -m 10 --retry 5 https://monitor.example.com/ping/<id>/$?
```

**Windows Task Scheduler / PowerShell:**

```powershell
.\sync.ps1; Invoke-RestMethod "https://monitor.example.com/ping/<id>/$LASTEXITCODE"
```

**Python:** copy [client/healthping.py](client/healthping.py) (standard library
only) into the project:

```python
from healthping import monitor

@monitor("https://monitor.example.com/ping/<id>")
def main():
    run_nightly_report()
```

or wrap any block with `with monitor(url): ...`. It sends the start ping for
you, so run time and hung jobs are tracked automatically. If the code raises,
the full traceback is sent with the failure ping and appears in the alert, and
the exception is re-raised as usual. If the monitor itself can't be reached, the
helper logs a warning and **never breaks the job**.

### Ping endpoints

| URL | Meaning |
|---|---|
| `/ping/<id>` | Success |
| `/ping/<id>/fail` | Failure |
| `/ping/<id>/start` | The job started (optional): enables hung-job alerts and run times |
| `/ping/<id>/<exit code>` | `0` is success, anything else is failure |

All accept `GET`, `POST` and `HEAD`. A POST body (up to 10 KB, such as log
output) is stored with the ping and included in failure alerts.

---

## How alerting works

```
            first ping            ping overdue past grace, job reports
  NEW ──────────────────▶ UP ─────────────────────────────────────▶ DOWN
                          ▲      failure, or started but never finished
                          │                                          │
                          └─────────────── success ping ─────────────┘
                                        ("recovered" alert)
```

- An alert goes out **only when the status changes**: UP → DOWN sends one
  "down" or "failed" alert, and DOWN → UP sends one "recovered" alert.
- While a job stays down, more failure pings and checker runs send nothing.
  One incident means one alert, not one per minute.
- Each change is made with the check's row locked (`SELECT ... FOR UPDATE`),
  so two checker instances, or a checker racing an incoming ping, can't both send it.
- A new check doesn't alert until its first ping arrives, so you can create
  checks before deploying the jobs.
- A **paused** check never alerts, and pausing closes any open incident. It
  resumes on its next success ping, or with the resume endpoint.
- With a **cron schedule**, the next ping is expected at the next time the
  expression fires after the last ping, in the check's timezone. A weekday-only
  job isn't reported missing on Saturday, and 9:00 stays 9:00 local time
  through daylight saving changes.
- Every incident is recorded with when it started and how long it lasted.

What the alerts look like in Slack:

<img src="docs/img/slack_alerts.png" alt="Slack alerts: a FAILED job with its traceback, its RECOVERED message, and two jobs DOWN for missing their schedules" width="620">

*Real alerts from a test run. A job failed and sent its traceback, recovered a minute later, and two other jobs were flagged by the checker when they missed their schedules.*

---

## Quick start

```bash
cp .env.example .env        # set API_KEY, BASE_URL, and SLACK_WEBHOOK_URL and/or SMTP_*
docker compose up -d        # app + PostgreSQL on http://localhost:8000 (set PORT to change)
```

Create a check:

```bash
curl -X POST http://localhost:8000/api/checks \
  -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"name": "nightly-backup", "period": "1d", "grace": "30m"}'
```

```json
{
  "id": 1,
  "name": "nightly-backup",
  "status": "new",
  "ping_url": "http://localhost:8000/ping/7bac016a-22a6-443e-9c35-53df9b4ffa9f",
  "period_seconds": 86400,
  "grace_seconds": 1800,
  ...
}
```

`period` and `grace` accept `90s`, `15m`, `2h`, `1d`, `1w`, `1h30m`, `hourly`,
`daily` or `weekly`. For a job that doesn't run at a fixed interval, give a
cron expression and timezone instead of `period`:

```bash
  -d '{"name": "invoice-reminders", "cron": "0 9 * * 1-5", "timezone": "America/New_York", "grace": "1h"}'
```

To see the status page with sample data:

```bash
docker compose run --rm -v "$(pwd)/scripts:/srv/scripts" app python scripts/seed_demo.py --reset
```

**Without Docker:** `pip install -r requirements.txt`, then
`uvicorn app.main:app`. It uses a local SQLite file unless `DATABASE_URL` is set.

### Checks API

Every request needs the `X-API-Key` header. Interactive docs are at `/docs`.

| Method | Path | |
|---|---|---|
| `POST` | `/api/checks` | Create a check: `name`, `grace`, and `period` or `cron` + `timezone` |
| `GET` | `/api/checks` | List checks with status, ping URL, next due time and last run time |
| `GET` | `/api/checks/{id}` | One check |
| `POST` | `/api/checks/{id}/pause` | Stop alerting, e.g. during maintenance |
| `POST` | `/api/checks/{id}/resume` | Monitor again from the next ping |
| `DELETE` | `/api/checks/{id}` | Delete a check and its history |

---

## Configuration

All settings are environment variables. See [.env.example](.env.example).

| Variable | Default | |
|---|---|---|
| `BASE_URL` | `http://localhost:8000` | Public URL, used in ping URLs and alert links |
| `API_KEY` | (none) | Required for `/api/*`. If unset, the API is open and a warning is logged |
| `STATUS_PAGE_PASSWORD` | (none) | If set, the status page asks for it (any username) |
| `DATABASE_URL` | `sqlite:///./monitor.db` | e.g. `postgresql://user:pass@host:5432/monitor` |
| `RUN_CHECKER` | `true` | Run the checker inside the web app |
| `CHECK_INTERVAL_SECONDS` | `60` | How often the checker runs |
| `PING_RETENTION` | `100` | Pings kept per check |
| `SLACK_WEBHOOK_URL` | (none) | Slack [incoming webhook](https://api.slack.com/messaging/webhooks) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_STARTTLS` | (none), 587, (none), (none), true | Email server |
| `ALERT_EMAIL_FROM`, `ALERT_EMAIL_TO` | (none) | Sender, and a comma-separated list of recipients |

With no Slack or SMTP settings, alerts are written to the log, which is handy for trying it out.

### Where the checker runs

The checker is the part that notices *missing* pings. Pick one:

1. **Inside the web app** (default). A background task runs every `CHECK_INTERVAL_SECONDS`.
2. **Cron or a Kubernetes CronJob.** Set `RUN_CHECKER=false` and run
   `python -m app.checker --once` every minute.
3. **AWS Lambda + EventBridge.** Deploy the `app` package with the handler
   `app.checker.lambda_handler`, and trigger it with an EventBridge rule
   such as `rate(1 minute)`.

Running more than one checker is safe because of the row locks described above.

---

## Project layout

```
app/
  main.py        ping endpoints, checks API, status page
  monitor.py     status changes and the one-alert-per-incident rule
  checker.py     finds overdue jobs (background task, CLI, or Lambda handler)
  notify.py      Slack and email delivery, with retries
  models.py      checks, pings, incidents
  durations.py   "1d", "30m", "daily" parsing and formatting
  templates/status.html
client/healthping.py   drop-in Python helper, no dependencies
examples/              a sample monitored job
scripts/seed_demo.py   demo data for the status page
tests/                 53 tests (2 need PostgreSQL)
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest                                                       # SQLite
TEST_DATABASE_URL=postgresql://user:pass@localhost/test pytest   # PostgreSQL
```

The tests cover duration parsing, API authentication, every ping endpoint,
one alert per incident (repeated failures and repeated checker runs), late
detection with the grace period, cron schedules across timezones and weekends,
hung jobs, pause and resume, recovery, ping pruning, the status page and its
password, and the Python helper against a live server, including a monitor
that can't be reached.

CI runs the suite on both SQLite and PostgreSQL. Two tests run only on
PostgreSQL because they need real row locks: eight failure pings arriving at
once must produce exactly one alert, and a checker that runs while a ping is
being recorded must wait for it rather than alert on a job that just reported
in. Both tests fail if the lock is removed.

## License

MIT
