"""healthping: report a Python job's result to the Script Health Monitor.

Copy this single file into any project. It uses only the standard library.

    from healthping import monitor

    with monitor("https://monitor.example.com/ping/<id>"):
        run_backup()

    # or as a decorator
    @monitor("https://monitor.example.com/ping/<id>")
    def main():
        ...

It pings <url>/start when the job begins (so run time is recorded and a job
that hangs is reported), then <url> on success. If the block raises, it pings
<url>/fail with the traceback (so it appears in the alert) and re-raises.
Pass start=False to skip the start ping.
A monitoring outage never breaks the job itself: ping errors are only logged.
"""

from __future__ import annotations

import functools
import logging
import time
import traceback
import urllib.request

__all__ = ["monitor", "ping"]

log = logging.getLogger("healthping")


def ping(url: str, *, failed: bool = False, started: bool = False, message: str = "",
         timeout: float = 10, retries: int = 3) -> bool:
    """Send one ping (success, failure, or start). Returns True if the monitor accepted it."""
    target = url.rstrip("/") + ("/fail" if failed else "/start" if started else "")
    data = message[-10_000:].encode("utf-8") if message else None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(target, data=data, method="POST" if data else "GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return 200 <= resp.status < 300
        except Exception as exc:
            log.warning("healthping attempt %d/%d failed: %s", attempt, retries, exc)
            if attempt < retries:
                time.sleep(attempt)
    return False


class monitor:
    """Context manager and decorator that pings success or failure."""

    def __init__(self, url: str, *, start: bool = True, **ping_options):
        self.url = url
        self.start = start
        self.ping_options = ping_options

    def __enter__(self):
        if self.start:  # one attempt only: an unreachable monitor must not delay the job
            ping(self.url, started=True, **{**self.ping_options, "retries": 1})
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            ping(self.url, **self.ping_options)
        elif not issubclass(exc_type, KeyboardInterrupt):
            detail = "".join(traceback.format_exception(exc_type, exc, tb))
            ping(self.url, failed=True, message=detail, **self.ping_options)
        return False  # never swallow the job's exception

    def __call__(self, fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with monitor(self.url, start=self.start, **self.ping_options):
                return fn(*args, **kwargs)

        return wrapper
