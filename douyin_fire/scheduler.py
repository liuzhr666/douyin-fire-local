from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta

from .config import AppConfig


SCHEDULED_CUTOFF = time(23, 59)


class ScheduleMissedError(RuntimeError):
    """Raised when a waiting invocation is too late to deliver safely."""


@dataclass(frozen=True)
class ScheduleDecision:
    target: datetime
    delay_seconds: float


def scheduled_deadline(config: AppConfig, now: datetime) -> datetime:
    local_now = now.astimezone()
    if not config.send_time <= local_now.time() < SCHEDULED_CUTOFF:
        raise ScheduleMissedError("Scheduled invocation is outside today's send window.")
    return local_now.replace(hour=SCHEDULED_CUTOFF.hour, minute=SCHEDULED_CUTOFF.minute, second=0, microsecond=0)


def plan_wait(config: AppConfig, now: datetime) -> ScheduleDecision:
    local_now = now.astimezone()
    target = local_now.replace(
        hour=config.send_time.hour,
        minute=config.send_time.minute,
        second=0,
        microsecond=0,
    )
    grace_end = target + timedelta(minutes=config.schedule_grace_minutes)
    if local_now > grace_end:
        raise ScheduleMissedError(
            f"Configured time {config.send_time:%H:%M} passed more than "
            f"{config.schedule_grace_minutes} minute(s) ago; refusing a late catch-up run."
        )
    return ScheduleDecision(target=target, delay_seconds=max(0.0, (target - local_now).total_seconds()))


def verify_wait_target(config: AppConfig, now: datetime, target: datetime) -> None:
    """Refuse a sleep/resume or clock-change run outside its original time window."""
    local_now = now.astimezone()
    if local_now.date() != target.date() or local_now < target:
        raise ScheduleMissedError("The configured wait target was not reached on its original local date.")
    grace_end = target + timedelta(minutes=config.schedule_grace_minutes)
    if local_now > grace_end:
        raise ScheduleMissedError(
            f"Configured time {config.send_time:%H:%M} passed more than "
            f"{config.schedule_grace_minutes} minute(s) ago; refusing a late catch-up run."
        )
