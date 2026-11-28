
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from pacer.clock import IST, SimClock
from pacer.compliance import within_calling_window
from pacer.config import PacerConfig
from pacer.dispatcher import Dispatcher
from pacer.logging_utils import PIIRedactingFilter, setup_logging
from pacer.scheduler import QueueItem, Scheduler
from pacer.slots import SlotPool
from pacer.store import Store
from pacer.telephony import MockTelephony, RateLimited


def make_row(bid: int, next_at: datetime, phone: str = "9876543210"):
    return {
        "id": bid,
        "lender_id": "LENDER_A",
        "name": "Test Borrower",
        "phone": phone,
        "amount_due": 25000,
        "next_attempt_at": next_at.isoformat(),
    }


def test_compliance_window_1900_is_blocked():
    cfg = PacerConfig()
    assert within_calling_window(datetime(2026, 11, 24, 8, 0, 0, tzinfo=IST), cfg)
    assert within_calling_window(datetime(2026, 11, 24, 18, 59, 59, tzinfo=IST), cfg)

    # Original bug: 19:00..19:59 returned True
    assert not within_calling_window(datetime(2026, 11, 24, 19, 0, 0, tzinfo=IST), cfg)
    assert not within_calling_window(datetime(2026, 11, 24, 19, 20, 0, tzinfo=IST), cfg)
    assert not within_calling_window(datetime(2026, 11, 24, 19, 41, 0, tzinfo=IST), cfg)

    # UTC 13:45 == IST 19:15 -> must be blocked
    assert not within_calling_window(
        datetime(2026, 11, 24, 13, 45, 0, tzinfo=timezone.utc), cfg
    )


def test_dispatcher_blocks_out_of_window_queued_item():
    async def go():
        cfg = PacerConfig()
        clock = SimClock(datetime(2026, 11, 24, 19, 5, tzinfo=IST), speed=1000.0)
        store = Store(clock)
        store.seed([make_row(1, datetime(2026, 11, 24, 18, 55, tzinfo=IST))])
        queue = asyncio.Queue()
        tel = MockTelephony(clock, seed=1, hang_rate=0.0)
        slots = SlotPool(2)
        disp = Dispatcher(store, queue, tel, slots, clock, cfg)

        await disp.handle(QueueItem(1, clock.now()))
        assert len(tel.cdrs) == 0
        b = await store.get(1)
        assert b.attempts == 0
        assert b.status == "pending"

    asyncio.run(go())


def test_slot_pool_never_leaks_on_exception():
    async def go():
        pool = SlotPool(1)
        try:
            async with pool:
                assert pool.free == 0
                raise asyncio.TimeoutError("simulated hang")
        except asyncio.TimeoutError:
            pass

        assert pool.free == 1

    asyncio.run(go())


def test_hung_call_releases_slot_and_reschedules():
    async def go():
        cfg = PacerConfig(dial_timeout_s=5, retry_base_minutes=30)
        clock = SimClock(datetime(2026, 11, 24, 10, 0, tzinfo=IST), speed=1000.0)
        store = Store(clock)
        store.seed([make_row(1, clock.now())])
        queue = asyncio.Queue()
        tel = MockTelephony(clock, seed=1, hang_rate=1.0)
        slots = SlotPool(1)
        disp = Dispatcher(store, queue, tel, slots, clock, cfg)

        await disp.handle(QueueItem(1, clock.now()))
        assert slots.free == 1
        b = await store.get(1)
        assert b.status == "pending"
        assert b.last_outcome == "timeout"

    asyncio.run(go())


def test_multi_replica_scheduler_and_duplicate_ptp_guard():
    async def go():
        cfg = PacerConfig(scheduler_replicas=3, batch_size=50)
        clock = SimClock(datetime(2026, 11, 24, 10, 0, tzinfo=IST), speed=1000.0)
        store = Store(clock)
        store.seed([make_row(i, clock.now()) for i in range(1, 11)])
        queue = asyncio.Queue()

        scheds = [
            Scheduler(f"s-{i}", store, queue, clock, cfg)
            for i in range(3)
        ]
        counts = await asyncio.gather(*(s.tick() for s in scheds))
        assert sum(counts) == 10
        assert queue.qsize() == 10

        # Simulate borrower 1 closing as PTP, then stale duplicate QueueItem arrives
        await store.close(1, "ptp")
        tel = MockTelephony(clock, seed=1, hang_rate=0.0)
        slots = SlotPool(2)
        disp = Dispatcher(store, queue, tel, slots, clock, cfg)

        await disp.handle(QueueItem(1, clock.now()))
        assert len(tel.cdrs) == 0

    asyncio.run(go())


def test_rate_limited_does_not_burn_attempts(monkeypatch=None):
    async def go():
        cfg = PacerConfig()
        clock = SimClock(datetime(2026, 11, 24, 10, 0, tzinfo=IST), speed=1000.0)
        store = Store(clock)
        store.seed([make_row(1, clock.now())])
        queue = asyncio.Queue()
        tel = MockTelephony(clock, seed=1, hang_rate=0.0)

        async def always_429(bid, phone):
            tel.rate_limited += 1
            raise RateLimited("429 Too Many Requests")

        tel.dial = always_429
        slots = SlotPool(2)
        disp = Dispatcher(store, queue, tel, slots, clock, cfg)

        await disp.handle(QueueItem(1, clock.now()))

        b = await store.get(1)
        assert b.attempts == 0
        assert b.status == "pending"
        assert queue.qsize() == 0  # no immediate tight-loop re-enqueue

    asyncio.run(go())


def test_lease_reaper_recovers_stranded_borrower():
    async def go():
        clock = SimClock(datetime(2026, 11, 24, 10, 0, tzinfo=IST), speed=1000.0)
        store = Store(clock)
        store.seed([make_row(1, clock.now())])

        b = await store.try_claim_for_dial(
            1, clock.now(), max_attempts=3, lease_s=60
        )
        assert b is not None and b.status == "in_progress"

        await store.insert_attempt(1, 1, clock.now())

        reaped = await store.reap_expired_leases(
            clock.now() + timedelta(seconds=61)
        )
        assert reaped == 1

        after = await store.get(1)
        assert after.status == "pending"
        assert after.last_outcome == "lease_expired"

    asyncio.run(go())


def test_logs_redact_pii(tmp_path):
    log_file = tmp_path / "pacer.log"
    setup_logging(str(log_file))

    child = logging.getLogger("pacer.dispatcher")
    child.info(
        "dialing borrower=1 name=Vivaan Gupta phone=9526018159 "
        "due=INR 30140 attempt=1"
    )

    content = log_file.read_text()
    assert "9526018159" not in content
    assert "Vivaan" not in content
    assert "30140" not in content