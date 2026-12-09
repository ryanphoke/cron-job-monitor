"""Tables: checks (one per monitored job), pings (each report a job sends), incidents (each outage)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, utcnow
from app.durations import describe_period, format_duration

# Stored alert state. "late" and "running" are display states only.
NEW, UP, DOWN, PAUSED = "new", "up", "down", "paused"


def next_cron_time(expr: str, tz: str, after: datetime) -> datetime:
    """First time `expr` fires after `after` (naive UTC), evaluated in timezone `tz`."""
    local = after.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz))
    nxt = croniter(expr, local).get_next(datetime)
    return nxt.astimezone(timezone.utc).replace(tzinfo=None)


class Check(Base):
    __tablename__ = "checks"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    ping_key: Mapped[str] = mapped_column(
        String(36), unique=True, index=True, default=lambda: str(uuid.uuid4())
    )
    # A check has either a fixed period or a cron expression (evaluated in `timezone`).
    period_seconds: Mapped[int | None] = mapped_column(Integer)
    cron: Mapped[str | None] = mapped_column(String(100))
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    grace_seconds: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(10), default=NEW)
    last_ping_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_ping_ok: Mapped[bool | None] = mapped_column(Boolean)
    last_duration_seconds: Mapped[float | None] = mapped_column(Float)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)  # set by /start, cleared on finish
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    pings: Mapped[list[Ping]] = relationship(
        back_populates="check", cascade="all, delete-orphan", passive_deletes=True
    )
    incidents: Mapped[list[Incident]] = relationship(
        back_populates="check", cascade="all, delete-orphan", passive_deletes=True
    )

    @property
    def schedule_text(self) -> str:
        """"every day" or "cron 0 2 * * 1-5 (America/New_York)"."""
        if self.cron:
            return f"cron {self.cron} ({self.timezone})"
        return describe_period(self.period_seconds)

    @property
    def due_at(self) -> datetime | None:
        """When the next ping is expected."""
        if self.last_ping_at is None:
            return None
        if self.cron:
            return next_cron_time(self.cron, self.timezone, self.last_ping_at)
        return self.last_ping_at + timedelta(seconds=self.period_seconds)

    @property
    def hung_at(self) -> datetime | None:
        """When a job that sent /start but never finished counts as hung."""
        if self.started_at is None:
            return None
        return self.started_at + timedelta(seconds=self.grace_seconds)

    @property
    def alert_at(self) -> datetime | None:
        """When a missing ping becomes an incident: due time plus grace, or a hung run."""
        due = self.due_at
        times = [t for t in (due and due + timedelta(seconds=self.grace_seconds), self.hung_at) if t]
        return min(times) if times else None

    def overdue_reason(self, now: datetime) -> str:
        """Alert text for a check whose alert_at has passed."""
        grace = format_duration(self.grace_seconds)
        if self.hung_at and now > self.hung_at:
            ran = format_duration((now - self.started_at).total_seconds())
            return f"Started {ran} ago and has not finished ({grace} allowed)."
        silent = format_duration((now - self.last_ping_at).total_seconds())
        return f"No ping for {silent}. Expected {self.schedule_text} with {grace} grace."

    def display_status(self, now: datetime) -> str:
        """new | up | late | down | paused"""
        if self.status in (DOWN, PAUSED):
            return self.status
        if self.status == NEW or self.due_at is None:
            return NEW
        if now > self.due_at:
            return "late"
        return UP


class Ping(Base):
    __tablename__ = "pings"

    id: Mapped[int] = mapped_column(primary_key=True)
    check_id: Mapped[int] = mapped_column(ForeignKey("checks.id", ondelete="CASCADE"), index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    kind: Mapped[str] = mapped_column(String(10))  # "success", "fail" or "start"
    exit_code: Mapped[int | None] = mapped_column(Integer)
    duration_seconds: Mapped[float | None] = mapped_column(Float)
    body: Mapped[str] = mapped_column(Text, default="")
    source_ip: Mapped[str] = mapped_column(String(64), default="")

    check: Mapped[Check] = relationship(back_populates="pings")


class Incident(Base):
    __tablename__ = "incidents"

    id: Mapped[int] = mapped_column(primary_key=True)
    check_id: Mapped[int] = mapped_column(ForeignKey("checks.id", ondelete="CASCADE"), index=True)
    reason: Mapped[str] = mapped_column(String(10))  # "late", "hung" or "failed"
    detail: Mapped[str] = mapped_column(Text, default="")
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)

    check: Mapped[Check] = relationship(back_populates="incidents")
