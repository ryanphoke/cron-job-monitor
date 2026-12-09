"""HTTP API: ping endpoints for jobs, a small API to manage checks, and the status page."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from croniter import croniter
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import checker, monitor, notify
from app.config import settings
from app.db import SessionLocal, get_session, init_db, utcnow
from app.durations import format_duration, parse_duration
from app.models import Check, Incident

log = logging.getLogger("monitor")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if not settings.api_key:
        log.warning("API_KEY is not set: the /api endpoints are open to anyone")
    task = None
    if settings.run_checker:
        task = asyncio.create_task(checker.run_forever(settings.check_interval_seconds))
    yield
    if task:
        task.cancel()


app = FastAPI(title="Script Health Monitor", version="1.1.0", lifespan=lifespan)
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


# --------------------------------------------------------------------------- pings
# Jobs call these. The ping key in the URL is the only credential, so it is a random UUID.

async def _ping(request: Request, background: BackgroundTasks, key: str,
                kind: str, exit_code: int | None = None) -> PlainTextResponse:
    body = (await request.body())[-monitor.MAX_BODY:].decode("utf-8", errors="replace")
    source_ip = request.client.host if request.client else ""

    def work() -> notify.Alert | None:
        with SessionLocal() as session:
            check_id = session.scalar(select(Check.id).where(Check.ping_key == key))
            if check_id is None:
                raise HTTPException(404, "unknown check")
            return monitor.record_ping(session, check_id, kind=kind, now=utcnow(),
                                       exit_code=exit_code, body=body, source_ip=source_ip)

    alert = await run_in_threadpool(work)
    if alert:
        background.add_task(notify.send_alert, alert)  # respond to the job right away
    return PlainTextResponse("OK\n")


PING_METHODS = ["GET", "POST", "HEAD"]


@app.api_route("/ping/{key}", methods=PING_METHODS, tags=["pings"])
async def ping_success(key: str, request: Request, background: BackgroundTasks):
    """The job finished successfully."""
    return await _ping(request, background, key, monitor.SUCCESS)


@app.api_route("/ping/{key}/start", methods=PING_METHODS, tags=["pings"])
async def ping_start(key: str, request: Request, background: BackgroundTasks):
    """The job started. If it doesn't finish within the grace period, it's reported as hung."""
    return await _ping(request, background, key, monitor.START)


@app.api_route("/ping/{key}/fail", methods=PING_METHODS, tags=["pings"])
async def ping_fail(key: str, request: Request, background: BackgroundTasks):
    """The job failed. POST a body (for example the last lines of its log) to include it in the alert."""
    return await _ping(request, background, key, monitor.FAIL)


@app.api_route("/ping/{key}/{exit_code}", methods=PING_METHODS, tags=["pings"])
async def ping_exit_code(key: str, exit_code: int, request: Request, background: BackgroundTasks):
    """Report a shell exit code: 0 is success, anything else is a failure. Use with `$?`."""
    kind = monitor.SUCCESS if exit_code == 0 else monitor.FAIL
    return await _ping(request, background, key, kind, exit_code=exit_code)


# --------------------------------------------------------------------------- checks API

def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    if settings.api_key and not secrets.compare_digest(
        (x_api_key or "").encode(), settings.api_key.encode()
    ):
        raise HTTPException(401, "missing or invalid X-API-Key header")


class CheckIn(BaseModel):
    name: str = Field(min_length=1, max_length=100, examples=["nightly-backup"])
    period: str | None = Field(
        default=None, description='Run interval: "15m", "1h", "1d", "daily"… Default "1d".')
    cron: str | None = Field(
        default=None, examples=["0 2 * * 1-5"], description="Cron expression, instead of period")
    timezone: str = Field(default="UTC", examples=["America/New_York"],
                          description="Timezone the cron expression runs in")
    grace: str = Field(default="30m", description="How late a ping may be before alerting")

    @model_validator(mode="after")
    def _validate(self) -> "CheckIn":
        if self.period and self.cron:
            raise ValueError("give either period or cron, not both")
        if not self.cron:
            self.period = self.period or "1d"
            parse_duration(self.period)
        elif not croniter.is_valid(self.cron):
            raise ValueError(f"invalid cron expression {self.cron!r}")
        try:
            ZoneInfo(self.timezone)
        except Exception:
            raise ValueError(f"unknown timezone {self.timezone!r}") from None
        parse_duration(self.grace)
        return self


class CheckOut(BaseModel):
    id: int
    name: str
    status: str
    ping_url: str
    schedule: str
    period_seconds: int | None
    cron: str | None
    timezone: str
    grace_seconds: int
    running: bool
    last_ping_at: datetime | None
    last_ping_ok: bool | None
    last_duration_seconds: float | None
    next_due_at: datetime | None


def _out(check: Check) -> CheckOut:
    return CheckOut(
        id=check.id, name=check.name, status=check.display_status(utcnow()),
        ping_url=f"{settings.base_url}/ping/{check.ping_key}",
        schedule=check.schedule_text, period_seconds=check.period_seconds,
        cron=check.cron, timezone=check.timezone, grace_seconds=check.grace_seconds,
        running=check.started_at is not None,
        last_ping_at=check.last_ping_at, last_ping_ok=check.last_ping_ok,
        last_duration_seconds=check.last_duration_seconds, next_due_at=check.due_at,
    )


def _get(session: Session, check_id: int) -> Check:
    check = session.get(Check, check_id)
    if not check:
        raise HTTPException(404, "check not found")
    return check


api = [Depends(require_api_key)]


@app.post("/api/checks", status_code=201, response_model=CheckOut, dependencies=api, tags=["checks"])
def create_check(data: CheckIn, session: Session = Depends(get_session)):
    check = Check(
        name=data.name,
        period_seconds=parse_duration(data.period) if data.period else None,
        cron=data.cron, timezone=data.timezone, grace_seconds=parse_duration(data.grace),
    )
    session.add(check)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(409, f"a check named {data.name!r} already exists")
    return _out(check)


@app.get("/api/checks", response_model=list[CheckOut], dependencies=api, tags=["checks"])
def list_checks(session: Session = Depends(get_session)):
    return [_out(c) for c in session.scalars(select(Check).order_by(Check.name))]


@app.get("/api/checks/{check_id}", response_model=CheckOut, dependencies=api, tags=["checks"])
def get_check(check_id: int, session: Session = Depends(get_session)):
    return _out(_get(session, check_id))


@app.post("/api/checks/{check_id}/pause", response_model=CheckOut, dependencies=api, tags=["checks"])
def pause_check(check_id: int, session: Session = Depends(get_session)):
    """Stop alerting for this check, e.g. during maintenance. A success ping resumes it."""
    _get(session, check_id)
    return _out(monitor.pause(session, check_id, utcnow()))


@app.post("/api/checks/{check_id}/resume", response_model=CheckOut, dependencies=api, tags=["checks"])
def resume_check(check_id: int, session: Session = Depends(get_session)):
    """Monitor again from the next ping."""
    _get(session, check_id)
    return _out(monitor.resume(session, check_id))


@app.delete("/api/checks/{check_id}", status_code=204, dependencies=api, tags=["checks"])
def delete_check(check_id: int, session: Session = Depends(get_session)):
    session.delete(_get(session, check_id))
    session.commit()


# --------------------------------------------------------------------------- status page

basic_auth = HTTPBasic(auto_error=False)


def require_status_password(creds: HTTPBasicCredentials | None = Depends(basic_auth)) -> None:
    """If STATUS_PAGE_PASSWORD is set, ask for it (any username)."""
    password = settings.status_page_password
    if password and not (
        creds and secrets.compare_digest(creds.password.encode(), password.encode())
    ):
        raise HTTPException(401, "password required",
                            headers={"WWW-Authenticate": 'Basic realm="Job status"'})


def _ago(when: datetime | None, now: datetime) -> str:
    if when is None:
        return "never"
    delta = (now - when).total_seconds()
    return "just now" if delta < 30 else f"{format_duration(delta)} ago"


def _until(when: datetime | None, now: datetime) -> str:
    if when is None:
        return "after first ping"
    delta = (when - now).total_seconds()
    return f"in {format_duration(delta)}" if delta >= 0 else f"{format_duration(delta)} overdue"


INCIDENT_TEXT = {"failed": "Reported failure", "late": "Missed its schedule",
                 "hung": "Started but never finished"}
STATUS_ORDER = {"down": 0, "late": 1, "up": 2, "new": 3, "paused": 4}


@app.get("/", response_class=HTMLResponse, include_in_schema=False,
         dependencies=[Depends(require_status_password)])
def status_page(request: Request, session: Session = Depends(get_session)):
    now = utcnow()
    rows = []
    for c in session.scalars(select(Check)).all():
        status = c.display_status(now)
        rows.append({
            "name": c.name,
            "status": status,
            "schedule": c.schedule_text,
            "cron": c.cron,
            "tz": c.timezone,
            "grace": format_duration(c.grace_seconds),
            "last_ping": _ago(c.last_ping_at, now),
            "last_ok": c.last_ping_ok,
            "took": format_duration(c.last_duration_seconds)
                    if c.last_duration_seconds is not None else None,
            "running": format_duration((now - c.started_at).total_seconds())
                       if c.started_at else None,
            "next_due": "not monitored" if status == "paused" else _until(c.due_at, now),
        })
    rows.sort(key=lambda r: (STATUS_ORDER[r["status"]], r["name"]))
    counts = {s: sum(r["status"] == s for r in rows) for s in STATUS_ORDER}

    incidents = session.execute(
        select(Incident, Check.name).join(Check)
        .order_by(Incident.opened_at.desc()).limit(8)
    ).all()
    recent = [
        {
            "name": name,
            "reason": INCIDENT_TEXT.get(inc.reason, inc.reason),
            "opened": _ago(inc.opened_at, now),
            "duration": format_duration(((inc.resolved_at or now) - inc.opened_at).total_seconds()),
            "open": inc.resolved_at is None,
        }
        for inc, name in incidents
    ]
    return templates.TemplateResponse(
        request, "status.html",
        {"rows": rows, "counts": counts, "incidents": recent,
         "all_up": counts["down"] == 0 and counts["late"] == 0,
         "updated": now.strftime("%Y-%m-%d %H:%M UTC")},
    )


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"ok": True}
