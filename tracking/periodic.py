"""
Background checks that run inside the TCP receiver (every ~10 minutes, from its heartbeat loop), so they work on a
server with no cron or systemd timers. Each task runs at most once per its interval and never raises.

* fleet document expiry and vehicle service reminders: hourly between 08:00 and 20:00 local time (each document at most weekly)
* "No data (offline)" alert rules: every minute
* trips and visits (tracking/timeline.py): every minute, in a thread of its own because the receiver's database thread
  must stay free for the trackers
* incident auto-escalation (not acknowledged in time): every minute

The receiver calls run() every heartbeat (5 s); each task throttles itself.
"""
from __future__ import annotations

import logging
import threading
import time

from django.utils import timezone

log = logging.getLogger("fleet.periodic")
_last: dict[str, float] = {}


def _due(name: str, every_s: float) -> bool:
    now = time.monotonic()
    if now - _last.get(name, -1e12) < every_s:
        return False
    _last[name] = now
    return True


def _reminders():
    from . import fleet
    if not 8 <= timezone.localtime().hour < 20:
        _last.pop("reminders", None)  # try again at 08:00
        return
    from . import maintenance
    for name, fn in (("document", fleet.send_reminders), ("service", maintenance.send_reminders)):
        res = fn()
        if res["count"]:
            log.info("%s reminders: %s", name, res)


def _offline():
    from . import rules
    rules.check_offline()


def _escalate():
    from . import incidents
    n = incidents.auto_escalate()
    if n:
        log.info("auto-escalated %d incident(s)", n)


_timeline_thread: threading.Thread | None = None


def _timeline_pass():
    from django.db import close_old_connections, connection

    from . import timeline
    try:
        close_old_connections()
        timeline.update_all()
        until = time.monotonic() + 45
        while time.monotonic() < until and timeline.geocode_next():
            time.sleep(1.5)
    except Exception:
        log.exception("timeline pass failed")
    finally:
        connection.close()


def _timeline():
    global _timeline_thread
    if _timeline_thread and _timeline_thread.is_alive():
        return
    _timeline_thread = threading.Thread(target=_timeline_pass, name="fleet-timeline", daemon=True)
    _timeline_thread.start()


TASKS = [("timeline", 60, _timeline), ("reminders", 3600, _reminders), ("offline", 60, _offline), ("escalate", 60, _escalate)]


def run() -> None:
    for name, every, fn in TASKS:
        try:
            if _due(name, every):
                fn()
        except Exception:
            log.exception("periodic task %s failed", name)
