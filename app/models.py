"""Tables: checks (one per monitored job), pings (each report a job sends), incidents (each outage)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, utcnow

# Stored alert state. "late" is only a display state (past due but still inside the grace period).
NEW, UP, DOWN = "new", "up", "down"


class Check(Base):
    __tablename__ = "checks"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    ping_key: Mapped[str] = mapped_column(
        String(36), unique=True, index=True, default=lambda: str(uuid.uuid4())
    )
    period_seconds: Mapped[int] = mapped_column(Integer)
    grace_seconds: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(10), default=NEW)
    last_ping_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_ping_ok: Mapped[bool | None] = mapped_column(Boolean)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    pings: Mapped[list[Ping]] = relationship(
        back_populates="check", cascade="all, delete-orphan", passive_deletes=True
    )
    incidents: Mapped[list[Incident]] = relationship(
        back_populates="check", cascade="all, delete-orphan", passive_deletes=True
    )

    @property
    def due_at(self) -> datetime | None:
        """When the next ping is expected."""
        if self.last_ping_at is None:
            return None
        return self.last_ping_at + timedelta(seconds=self.period_seconds)

    @property
    def alert_at(self) -> datetime | None:
        """When a missing ping becomes an incident (due time plus grace)."""
        due = self.due_at
        return None if due is None else due + timedelta(seconds=self.grace_seconds)

    def display_status(self, now: datetime) -> str:
        """new | up | late | down"""
        if self.status == DOWN:
            return DOWN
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
    ok: Mapped[bool] = mapped_column(Boolean)
    exit_code: Mapped[int | None] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(Text, default="")
    source_ip: Mapped[str] = mapped_column(String(64), default="")

    check: Mapped[Check] = relationship(back_populates="pings")


class Incident(Base):
    __tablename__ = "incidents"

    id: Mapped[int] = mapped_column(primary_key=True)
    check_id: Mapped[int] = mapped_column(ForeignKey("checks.id", ondelete="CASCADE"), index=True)
    reason: Mapped[str] = mapped_column(String(10))  # "late" or "failed"
    detail: Mapped[str] = mapped_column(Text, default="")
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)

    check: Mapped[Check] = relationship(back_populates="incidents")
