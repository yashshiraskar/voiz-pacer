
"""ECS task scale-in protection for long-running VOIZ Pacer calls.

Protects an ECS task while SIP calls are active and during graceful
shutdown so ECS does not select the task for scale-in prematurely.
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
REQUEST_TIMEOUT_SECONDS = 5


class TaskProtection:
    def __init__(
        self,
        slots: SlotPool,
        check_interval: int = CHECK_INTERVAL_SECONDS,
    ):
        self.slots = slots
        self.check_interval = check_interval

        self.ecs_agent_uri = os.getenv(
            "ECS_AGENT_URI", ""
        ).rstrip("/")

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
        }

        if enabled:
            payload["ExpiresInMinutes"] = (
                PROTECTION_DURATION_MINUTES
            )

        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
            },
            method="PUT",
        )

        try:
            with urllib.request.urlopen(
                request,
                timeout=REQUEST_TIMEOUT_SECONDS,
            ) as response:

                if response.status not in (200, 201):
                    raise RuntimeError(
                        "ECS task protection returned "
                        f"HTTP {response.status}"
                    )

            return True

        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            TimeoutError,
            RuntimeError,
        ) as exc:

            log.warning(
                "Could not update ECS task protection "
                "enabled=%s: %s",
                enabled,
                exc,
            )

            return False

    async def set_protection(
        self,
        enabled: bool,
        force_refresh: bool = False,
    ) -> bool:
        """Update ECS protection without blocking the event loop.

        force_refresh=True sends another request even if protection
        is already enabled. This refreshes the expiry period.
        """

        if self.protected == enabled and not force_refresh:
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
                f"Failed to set protection to {enabled}"
            )

        return success

    async def run(
        self,
        stop: asyncio.Event,
        drain_complete: asyncio.Event,
    ) -> None:
        """Monitor active calls and protect the task during shutdown.

        stop:
            Set when application shutdown begins.

        drain_complete:
            Set only after all workers and active calls have finished.
            Protection remains enabled until this event is set.
        """

        log.info("ECS task protection monitor started")

        try:
            while not drain_complete.is_set():

                active_calls = self.slots.in_use > 0

                # During shutdown, retain protection until the
                # application confirms that draining is complete.
                should_protect = active_calls or stop.is_set()

                if should_protect:
                    # Refresh the 15-minute expiry periodically.
                    await self.set_protection(
                        True,
                        force_refresh=True,
                    )
                else:
                    await self.set_protection(False)

                try:
                    await asyncio.wait_for(
                        drain_complete.wait(),
                        timeout=self.check_interval,
                    )

                except asyncio.TimeoutError:
                    pass

        except asyncio.CancelledError:
            log.warning(
                "Task protection monitor was cancelled"
            )
            raise

        finally:
            # Never disable protection while calls are still active.
            if (
                drain_complete.is_set()
                and self.slots.in_use == 0
            ):
                await self.set_protection(False)

                log.info(
                    "ECS task protection monitor stopped; "
                    "draining complete"
                )
            else:
                log.warning(
                    "Monitor stopped before draining completed; "
                    "leaving task protection unchanged"
                )