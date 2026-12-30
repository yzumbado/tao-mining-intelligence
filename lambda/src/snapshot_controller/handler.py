"""Snapshot controller Lambda handler entry point."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from src.snapshot import controller

logger = logging.getLogger("tao-pipeline")


def handle(event: dict, context=None) -> dict:
    event = event or {}
    event_time = (event.get("time") or event.get("scheduledTime")
                  or event.get("event_time"))
    if not event_time:
        event_time = datetime.now(timezone.utc)
    return controller.run_tick(event_time)
