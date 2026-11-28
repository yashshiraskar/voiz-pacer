
"""ECS task scale-in protection for long-running VOIZ Pacer calls.

Protects an ECS task while SIP calls are active so that ECS does not
select the task for scale-in during an ongoing call.
"""

import asyncio
import json
import logging
import os
import urllib.error
import urllib.request

from .slots import SlotPool

log = logging.getLogger("pacer.task_protection")

PROTECTION_DURATION_MINUTES = 15
CHECK_INTERVAL_SECONDS = 10


class TaskProtection:
    def __init__(
        self,
        slots: SlotPool,
        check_interval: int = CHECK_INTERVAL_SECONDS,
    ):
        self.slots = slots
        self.check_interval = check_interval

        # ECS provides this URI to containers when task protection
        # is supported and configured.
        self.ecs_agent_uri = os.getenv("ECS_AGENT_URI", "").rstrip("/")

        self.protected = False
        self._last_error = None

    def _set_protection_sync(self, enabled: bool) -> bool:
        """Call the ECS task protection endpoint synchronously."""

        if not self.ecs_agent_uri:
            log.debug(
                "ECS_AGENT_URI not configured; "
                "task protection is unavailable outside ECS"
            )
            return False

        url = (
            f"{self.ecs_agent_uri}"
            "/task-protection/v1/state"
        )

        payload = {
            "ProtectionEnabled": enabled,
            "ExpiresInMinutes": (
                PROTECTION_DURATION_MINUTES if enabled else None
            ),
        }

        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="PUT",
        )

        try:
            with urllib.request.urlopen(
                request,
                timeout=5,
            ) as response:
                if response.status not in (200, 201):
                    raise RuntimeError(
                        f"ECS task protection returned {response.status}"
                    )

            return True

        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            TimeoutError,
            RuntimeError,
        ) as exc:
            log.warning(
                "could not update ECS task protection enabled=%s: %s",
                enabled,
                exc,
            )
            return False

    async def set_protection(self, enabled: bool) -> bool:
        """Update ECS protection without blocking the event loop."""

        if self.protected == enabled:
            return True

        success = await asyncio.to_thread(
            self._set_protection_sync,
            enabled,
        )

        if success:
            self.protected = enabled
            self._last_error = None

            log.info(
                "ECS task protection %s",
                "enabled" if enabled else "disabled",
            )

        else:
            self._last_error = (
                f"failed to set protection to {enabled}"
            )

        return success

    async def run(self, stop: asyncio.Event) -> None:
        """Monitor active calls and update ECS task protection."""

        log.info("ECS task protection monitor started")

        try:
            while not stop.is_set():
                active_calls = self.slots.in_use > 0

                await self.set_protection(active_calls)

                try:
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=self.check_interval,
                    )
                except asyncio.TimeoutError:
                    pass

        finally:
            # During application shutdown, do not leave the task protected.
            await self.set_protection(False)

            log.info("ECS task protection monitor stopped")