
"""Dispatcher: workers pull borrowers off the queue and place calls."""
import asyncio
import logging
import random
from datetime import timedelta
from typing import Optional

from .clock import SimClock
from .compliance import next_window_start, within_calling_window
from .config import PacerConfig
from .rate_limiter import SlidingWindowRateLimiter
from .retry import RETRYABLE, next_attempt_at
from .scheduler import QueueItem
from .slots import SlotPool
from .store import Store
from .telephony import MockTelephony, RateLimited, TelephonyError

log = logging.getLogger("pacer.dispatcher")


class Dispatcher:
    def __init__(
        self,
        store: Store,
        queue: asyncio.Queue,
        telephony: MockTelephony,
        slots: SlotPool,
        clock: SimClock,
        cfg: PacerConfig,
        rate_limiter: Optional[SlidingWindowRateLimiter] = None,
    ):
        self.store = store
        self.queue = queue
        self.tel = telephony
        self.slots = slots
        self.clock = clock
        self.cfg = cfg
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter(
            cfg.rate_limit_per_min, cfg.rate_window_s, clock
        )

    async def handle(self, item: QueueItem) -> None:
        now = self.clock.now()

        if not within_calling_window(now, self.cfg):
            await self.store.release_claim(
                item.borrower_id,
                next_window_start(now, self.cfg),
            )
            return

        async with self.slots:
            # Recheck compliance after acquiring a concurrency slot.
            now = self.clock.now()
            if not within_calling_window(now, self.cfg):
                await self.store.release_claim(
                    item.borrower_id,
                    next_window_start(now, self.cfg),
                )
                return

            # Claim the borrower before waiting for a rate-limit permit.
            b = await self.store.try_claim_for_dial(
                item.borrower_id,
                now,
                self.cfg.max_attempts_per_day,
                self.cfg.in_progress_lease_s,
            )

            if b is None:
                return

            # Acquire permission as close as possible to the vendor call.
            try:
                await self.rate_limiter.acquire()
            except asyncio.CancelledError:
                await self.store.release_claim(
                    b.id,
                    self.clock.now() + timedelta(seconds=5),
                )
                raise

            # Apply a 5-second safety margin to prevent calls
            # from spilling beyond the 19:00 calling-window cutoff.
            now = self.clock.now()
            if not within_calling_window(
                now + timedelta(seconds=5),
                self.cfg,
            ):
                await self.store.release_claim(
                    b.id,
                    next_window_start(now, self.cfg),
                )
                return

            # Only count an attempt after the rate permit and compliance check.
            attempt_no = await self.store.increment_attempts(b.id)
            started = self.clock.now()
            attempt_id = await self.store.insert_attempt(
                b.id,
                attempt_no,
                started,
            )

            log.info(
                "dialing borrower=%s attempt=%d",
                b.id,
                attempt_no,
            )

            try:
                result = await asyncio.wait_for(
                    self.tel.dial(b.id, b.phone),
                    timeout=self.cfg.dial_timeout_s / self.clock.speed,
                )

            except RateLimited:
                now = self.clock.now()
                jitter = random.uniform(0.5, 3.0)
                retry_at = now + timedelta(
                    seconds=self.cfg.rate_limit_backoff_s + jitter
                )

                await self.store.rollback_rate_limited(
                    b.id,
                    attempt_id,
                    now,
                    retry_at,
                )

                log.warning(
                    "rate_limited borrower=%s attempt=%d retry_at=%s",
                    b.id,
                    attempt_no,
                    retry_at.isoformat(),
                )
                return

            except asyncio.TimeoutError:
                now = self.clock.now()
                await self.store.finish_attempt(
                    attempt_id,
                    now,
                    "timeout",
                )
                await self._after_call(
                    b.id,
                    attempt_no,
                    "timeout",
                )

                log.warning(
                    "dial timeout borrower=%s attempt=%d",
                    b.id,
                    attempt_no,
                )
                return

            except TelephonyError as e:
                now = self.clock.now()
                await self.store.finish_attempt(
                    attempt_id,
                    now,
                    "failed",
                )
                await self._after_call(
                    b.id,
                    attempt_no,
                    "failed",
                )

                log.warning(
                    "dial failed borrower=%s attempt=%d err=%s",
                    b.id,
                    attempt_no,
                    type(e).__name__,
                )
                return

            except asyncio.CancelledError:
                now = self.clock.now()
                await self.store.finish_attempt(
                    attempt_id,
                    now,
                    "cancelled",
                )
                await self.store.release_claim(
                    b.id,
                    now + timedelta(seconds=5),
                )
                raise

            now = self.clock.now()
            await self.store.finish_attempt(
                attempt_id,
                now,
                result.outcome,
            )
            await self._after_call(
                b.id,
                attempt_no,
                result.outcome,
            )

            log.info(
                "call ended borrower=%s attempt=%d outcome=%s",
                b.id,
                attempt_no,
                result.outcome,
            )

    async def _after_call(
        self,
        borrower_id: int,
        attempt_no: int,
        outcome: str,
    ) -> None:
        if (
            outcome in RETRYABLE
            and attempt_no < self.cfg.max_attempts_per_day
        ):
            at = next_attempt_at(
                self.clock.now(),
                attempt_no,
                self.cfg,
            )
            await self.store.schedule_retry(
                borrower_id,
                at,
                outcome,
            )
        else:
            await self.store.close(
                borrower_id,
                outcome,
            )

    async def worker(
        self,
        wid: int,
        stop: asyncio.Event,
    ) -> None:
        while not stop.is_set():
            try:
                item = await asyncio.wait_for(
                    self.queue.get(),
                    timeout=0.5,
                )
            except asyncio.TimeoutError:
                continue

            try:
                # Shutdown may have started while this worker was waiting
                # for an item. Do not start a new call in that situation.
                if stop.is_set():
                    await self.store.release_claim(
                        item.borrower_id,
                        self.clock.now() + timedelta(seconds=5),
                    )
                    log.info(
                        "worker %d released queued borrower %s during shutdown",
                        wid,
                        item.borrower_id,
                    )
                    continue

                # An already-running handle() is allowed to finish naturally.
                await self.handle(item)

            except asyncio.CancelledError:
                raise

            except Exception:
                log.exception(
                    "worker %d: unhandled error for borrower %s",
                    wid,
                    item.borrower_id,
                )

            finally:
                self.queue.task_done()