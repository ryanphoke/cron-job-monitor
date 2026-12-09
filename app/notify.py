"""Alert delivery to Slack (incoming webhook) and email (SMTP).

Channels are enabled by configuration. With none configured, alerts are only logged,
which is handy for local testing.
"""

from __future__ import annotations

import logging
import smtplib
import time
from dataclasses import dataclass
from email.message import EmailMessage

import httpx

from app.config import settings

log = logging.getLogger("monitor.notify")

EMOJI = {"down": ":red_circle:", "failed": ":red_circle:", "recovered": ":large_green_circle:"}
LABEL = {"down": "DOWN", "failed": "FAILED", "recovered": "RECOVERED"}


@dataclass(frozen=True)
class Alert:
    kind: str  # "down" (late), "failed" (job reported failure) or "recovered"
    check_name: str
    summary: str  # one line, e.g. "No ping for 1d 0h (expected every day, grace 30 min)"
    detail: str = ""  # optional output the job sent with its failure ping

    @property
    def subject(self) -> str:
        return f"[{LABEL[self.kind]}] {self.check_name}"


def send_alert(alert: Alert) -> None:
    """Deliver an alert on every configured channel. Never raises."""
    log.warning("ALERT %s: %s", alert.subject, alert.summary)
    if settings.slack_webhook_url:
        _try("slack", _send_slack, alert)
    if settings.smtp_host and settings.email_to:
        _try("email", _send_email, alert)


def _try(channel: str, fn, alert: Alert, attempts: int = 3) -> None:
    for attempt in range(1, attempts + 1):
        try:
            fn(alert)
            return
        except Exception as exc:  # a broken channel must never stop the checker
            log.error("%s delivery failed (attempt %d/%d): %s", channel, attempt, attempts, exc)
            if attempt < attempts:
                time.sleep(2 ** attempt)


def _send_slack(alert: Alert) -> None:
    text = f"{EMOJI[alert.kind]} *{alert.check_name}* is *{LABEL[alert.kind]}*\n{alert.summary}"
    if alert.detail:
        text += f"\n```{alert.detail[-1500:]}```"
    text += f"\n<{settings.base_url}/|Open status page>"
    resp = httpx.post(settings.slack_webhook_url, json={"text": text}, timeout=10)
    resp.raise_for_status()


def _send_email(alert: Alert) -> None:
    msg = EmailMessage()
    msg["Subject"] = alert.subject
    msg["From"] = settings.email_from or settings.smtp_user
    msg["To"] = ", ".join(settings.email_to)
    body = f"{alert.check_name} is {LABEL[alert.kind]}.\n\n{alert.summary}\n"
    if alert.detail:
        body += f"\nOutput from the job:\n\n{alert.detail[-5000:]}\n"
    body += f"\nStatus page: {settings.base_url}/\n"
    msg.set_content(body)

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_starttls:
            smtp.starttls()
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(msg)
