"""Compliance rules for outbound collections calls."""
from datetime import datetime, timedelta

from .clock import IST
from .config import PacerConfig


def _to_ist(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=IST)
    return now.astimezone(IST)


def effective_window_end(now_ist: datetime, cfg: PacerConfig) -> datetime:
    end_dt = now_ist.replace(
        hour=cfg.window_end.hour,
        minute=cfg.window_end.minute,
        second=cfg.window_end.second,
        microsecond=0,
    )
    if cfg.window_end_buffer_s > 0:
        end_dt = end_dt - timedelta(seconds=cfg.window_end_buffer_s)
    return end_dt


def within_calling_window(now: datetime, cfg: PacerConfig) -> bool:
    """Borrowers may only be called in [window_start, window_end - buffer) IST."""
    local = _to_ist(now)
    start_dt = local.replace(
        hour=cfg.window_start.hour,
        minute=cfg.window_start.minute,
        second=cfg.window_start.second,
        microsecond=0,
    )
    end_dt = effective_window_end(local, cfg)
    return start_dt <= local < end_dt


def next_window_start(now: datetime, cfg: PacerConfig) -> datetime:
    """Return the next valid calling window start in IST."""
    local = _to_ist(now)
    start_today = local.replace(
        hour=cfg.window_start.hour,
        minute=cfg.window_start.minute,
        second=0,
        microsecond=0,
    )
    if local < start_today:
        return start_today
    return start_today + timedelta(days=1)


def attempts_remaining(attempts_today: int, cfg: PacerConfig) -> bool:
    return attempts_today < cfg.max_attempts_per_day