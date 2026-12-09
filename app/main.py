"""HTTP API: ping endpoints for jobs, a small API to manage checks, and the status page."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import checker, monitor, notify
from app.config import settings
from app.db import SessionLocal, get_session, init_db, utcnow
from app.durations import describe_period, format_duration, parse_duration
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


app = FastAPI(title="Script Health Monitor", version="1.0.0", lifespan=lifespan)
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


# --------------------------------------------------------------------------- pings
# Jobs call these. The ping key in the URL is the only credential, so it is a random UUID.

async def _ping(request: Request, background: BackgroundTasks, key: str,
                ok: bool, exit_code: int | None = None) -> PlainTextResponse:
    body = (await request.body())[-monitor.MAX_BODY:].decode("utf-8", errors="replace")
    source_ip = request.client.host if request.client else ""

    def work() -> notify.Alert | None:
        with SessionLocal() as session:
            check_id = session.scalar(select(Check.id).where(Check.ping_key == key))
            if check_id is None:
                raise HTTPException(404, "unknown check")
            return monitor.record_ping(session, check_id, ok=ok, now=utcnow(),
                                       exit_code=exit_code, body=body, source_ip=source_ip)

    alert = await run_in_threadpool(work)
    if alert:
        background.add_task(notify.send_alert, alert)  # respond to the job right away
    return PlainTextResponse("OK\n")


PING_METHODS = ["GET", "POST", "HEAD"]


@app.api_route("/ping/{key}", methods=PING_METHODS, tags=["pings"])
async def ping_success(key: str, request: Request, background: BackgroundTasks):
    """The job finished successfully."""
    return await _ping(request, background, key, ok=True)


@app.api_route("/ping/{key}/fail", methods=PING_METHODS, tags=["pings"])
async def ping_fail(key: str, request: Request, background: BackgroundTasks):
    """The job failed. POST a body (for example the last lines of its log) to include it in the alert."""
    return await _ping(request, background, key, ok=False)


@app.api_route("/ping/{key}/{exit_code}", methods=PING_METHODS, tags=["pings"])
async def ping_exit_code(key: str, exit_code: int, request: Request, background: BackgroundTasks):
    """Report a shell exit code: 0 is success, anything else is a failure. Use with `$?`."""
    return await _ping(request, background, key, ok=exit_code == 0, exit_code=exit_code)


# --------------------------------------------------------------------------- checks API

def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    if settings.api_key and not secrets.compare_digest(x_api_key or "", settings.api_key):
        raise HTTPException(401, "missing or invalid X-API-Key header")


class CheckIn(BaseModel):
    name: str = Field(min_length=1, max_length=100, examples=["nightly-backup"])
    period: str = Field(default="1d", description='How often the job runs: "15m", "1h", "1d", "daily"…')
    grace: str = Field(default="30m", description="How late a ping may be before alerting")

    @field_validator("period", "grace")
    @classmethod
    def _valid_duration(cls, v: str) -> str:
        parse_duration(v)
        return v


class CheckOut(BaseModel):
    id: int
    name: str
    status: str
    ping_url: str
    period_seconds: int
    grace_seconds: int
    last_ping_at: datetime | None
    last_ping_ok: bool | None
    next_due_at: datetime | None


def _out(check: Check) -> CheckOut:
    return CheckOut(
        id=check.id, name=check.name, status=check.display_status(utcnow()),
        ping_url=f"{settings.base_url}/ping/{check.ping_key}",
        period_seconds=check.period_seconds, grace_seconds=check.grace_seconds,
        last_ping_at=check.last_ping_at, last_ping_ok=check.last_ping_ok,
        next_due_at=check.due_at,
    )


api = [Depends(require_api_key)]


@app.post("/api/checks", status_code=201, response_model=CheckOut, dependencies=api, tags=["checks"])
def create_check(data: CheckIn, session: Session = Depends(get_session)):
    check = Check(name=data.name, period_seconds=parse_duration(data.period),
                  grace_seconds=parse_duration(data.grace))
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
    check = session.get(Check, check_id)
    if not check:
        raise HTTPException(404, "check not found")
    return _out(check)


@app.delete("/api/checks/{check_id}", status_code=204, dependencies=api, tags=["checks"])
def delete_check(check_id: int, session: Session = Depends(get_session)):
    check = session.get(Check, check_id)
    if not check:
        raise HTTPException(404, "check not found")
    session.delete(check)
    session.commit()


# --------------------------------------------------------------------------- status page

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


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def status_page(request: Request, session: Session = Depends(get_session)):
    now = utcnow()
    checks = session.scalars(select(Check).order_by(Check.name)).all()
    rows = [
        {
            "name": c.name,
            "status": c.display_status(now),
            "schedule": describe_period(c.period_seconds),
            "grace": format_duration(c.grace_seconds),
            "last_ping": _ago(c.last_ping_at, now),
            "last_ok": c.last_ping_ok,
            "next_due": _until(c.due_at, now),
        }
        for c in checks
    ]
    order = {"down": 0, "late": 1, "up": 2, "new": 3}
    rows.sort(key=lambda r: (order[r["status"]], r["name"]))
    counts = {s: sum(r["status"] == s for r in rows) for s in order}

    incidents = session.execute(
        select(Incident, Check.name).join(Check)
        .order_by(Incident.opened_at.desc()).limit(8)
    ).all()
    recent = [
        {
            "name": name,
            "reason": "Reported failure" if inc.reason == "failed" else "Missed its schedule",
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
