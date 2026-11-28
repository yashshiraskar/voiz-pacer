
"""Concurrency slots: one slot == one SIP channel on the trunk."""
import asyncio


class SlotPool:
    def __init__(self, capacity: int):
        if capacity < 1:
            raise ValueError("capacity must be at least 1")

        self.capacity = capacity
        self.in_use = 0
        self._semaphore = asyncio.Semaphore(capacity)

    @property
    def free(self) -> int:
        return self.capacity - self.in_use

    async def acquire(self) -> None:
        await self._semaphore.acquire()
        self.in_use += 1

    def release(self) -> None:
        if self.in_use <= 0:
            raise RuntimeError("cannot release a slot that is not acquired")

        self.in_use -= 1
        self._semaphore.release()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        self.release()
        return False