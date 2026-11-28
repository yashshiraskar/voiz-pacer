"""Scheduler: finds borrowers who are due and pushes them onto the dial queue.

Runs as N replicas (one per pacer pod) for high availability.
"""
import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime

from .clock import SimClock
from .compliance import within_calling_window
from .config import PacerConfig
from .store import Store

log = logging.getLogger("pacer.scheduler")


@dataclass
class QueueItem:
    borrower_id: int
    enqueued_at: datetime


class Scheduler:
    def __init__(self, name: str, store: Store, queue: asyncio.Queue, clock: SimClock, cfg: PacerConfig):
        self.name = name
        self.store = store
        self.queue = queue
        self.clock = clock
        self.cfg = cfg

    async def tick(self) -> int:
        now = self.clock.now()
        recovered = await self.store.reap_expired_leases(now)
        if recovered:
            log.info("%s reaped %d expired borrower leases", self.name, recovered)

        if not within_calling_window(now, self.cfg):
            return 0

        headroom = self.cfg.queue_high_watermark - self.queue.qsize()
        if headroom <= 0:
            return 0

        limit = min(self.cfg.batch_size, headroom)
        due = await self.store.claim_due(
            now, self.cfg.max_attempts_per_day, limit, self.cfg.queue_lease_s
        )
        for b in due:
            await self.queue.put(QueueItem(b.id, now))
        if due:
            log.info("%s enqueued %d borrowers (queue=%d)", self.name, len(due), self.queue.qsize())
        return len(due)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("%s tick failed", self.name)
            await self.clock.sleep(self.cfg.scheduler_tick_s)