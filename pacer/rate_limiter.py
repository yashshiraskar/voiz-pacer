
"""Sliding-window call-start rate limiter synchronized to SimClock."""
import asyncio
from collections import deque
from datetime import datetime

from .clock import SimClock


class SlidingWindowRateLimiter:
    """Enforces at most `max_calls` starts in any rolling `window_s` sim seconds.

    In multi-pod production on AWS, swap this implementation for a Redis Lua
    sliding-window counter keyed by trunk_id so all ECS tasks share the cap.
    """

    def __init__(self, max_calls: int, window_s: float, clock: SimClock):
        if max_calls < 1:
            raise ValueError("max_calls must be >= 1")
        self.max_calls = max_calls
        self.window_s = float(window_s)
        self.clock = clock
        self._starts: deque[datetime] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = self.clock.now()

                while (
                    self._starts
                    and (now - self._starts[0]).total_seconds() > self.window_s
                ):
                    self._starts.popleft()

                if len(self._starts) < self.max_calls:
                    self._starts.append(now)
                    return

                oldest = self._starts[0]
                wait_s = (
                    self.window_s
                    - (now - oldest).total_seconds()
                    + 0.05
                )
                await self.clock.sleep(max(wait_s, 0.05))