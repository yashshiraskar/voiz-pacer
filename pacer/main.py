
"""Service entrypoint (what the container runs).

Wires the same components as the simulator. In production, the in-memory
queue and store are stand-ins for SQS and RDS.

Handles graceful shutdown, ECS task scale-in protection,
and /healthz and /readyz endpoints.
"""

import asyncio
import logging
import os
import signal
from datetime import datetime

from .clock import IST, SimClock
from .config import PacerConfig
from .dispatcher import Dispatcher
from .logging_utils import setup_logging
from .scheduler import Scheduler
from .slots import SlotPool
from .store import Store
from .task_protection import TaskProtection
from .telephony import MockTelephony

log = logging.getLogger("pacer.main")


async def _health_server(
    slots: SlotPool,
    store: Store,
    stop: asyncio.Event,
    host: str = "0.0.0.0",
    port: int = 8080,
) -> asyncio.AbstractServer:

    async def handle_client(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            req = await asyncio.wait_for(
                reader.read(1024),
                timeout=2.0,
            )

            first_line = (
                req.decode("utf-8", errors="ignore")
                .split("\r\n", 1)[0]
            )
            parts = first_line.split()
            path = parts[1] if len(parts) >= 2 else "/"

            # Check whether the application and database are alive.
            try:
                store.db.execute("SELECT 1").fetchone()
                db_healthy = True
            except Exception:
                db_healthy = False

            if path == "/healthz":
                if db_healthy:
                    status = "200 OK"
                    body = (
                        f'{{"status":"ok","database":"ok",'
                        f'"in_use":{slots.in_use},"free":{slots.free}}}\n'
                    ).encode()
                else:
                    status = "503 Service Unavailable"
                    body = (
                        b'{"status":"unhealthy",'
                        b'"database":"unavailable"}\n'
                    )

            elif path == "/readyz":
                if stop.is_set():
                    status = "503 Service Unavailable"
                    body = b'{"status":"draining"}\n'
                elif not db_healthy:
                    status = "503 Service Unavailable"
                    body = (
                        b'{"status":"not_ready",'
                        b'"database":"unavailable"}\n'
                    )
                else:
                    status = "200 OK"
                    body = (
                        f'{{"status":"ready","database":"ok",'
                        f'"in_use":{slots.in_use},"free":{slots.free}}}\n'
                    ).encode()

            else:
                status = "404 Not Found"
                body = b'{"error":"not_found"}\n'

            header = (
                f"HTTP/1.1 {status}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode()

            writer.write(header + body)
            await writer.drain()

        except Exception:
            log.exception("health endpoint request failed")

        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    return await asyncio.start_server(
        handle_client,
        host,
        port,
    )


def _install_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    stop: asyncio.Event,
    slots: SlotPool,
) -> None:
    """Install signal handlers with a Windows-compatible fallback."""

    def _on_signal(sig_name: str) -> None:
        log.info(
            "received %s; entering graceful drain (in_use=%d)",
            sig_name,
            slots.in_use,
        )
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(
                sig,
                _on_signal,
                sig.name,
            )
        except (NotImplementedError, RuntimeError):
            # Windows event loops may not support add_signal_handler().
            try:
                signal.signal(
                    sig,
                    lambda signum, frame, name=sig.name:
                        loop.call_soon_threadsafe(_on_signal, name),
                )
            except (OSError, ValueError):
                log.warning(
                    "could not install handler for %s",
                    sig.name,
                )


async def serve() -> None:
    concurrency = int(os.getenv("MAX_CONCURRENCY", "40"))
    rate_limit = int(os.getenv("RATE_LIMIT_PER_MIN", "30"))

    cfg = PacerConfig(
        max_concurrency=concurrency,
        workers=concurrency,
        rate_limit_per_min=rate_limit,
    )

    clock = SimClock(
        datetime.now(IST),
        speed=1.0,
    )

    # Send logs to stdout for CloudWatch / ECS awslogs.
    setup_logging(
        path=os.getenv("LOG_PATH", ""),
        to_stdout=True,
    )

    log.info(
        "starting pacer service concurrency=%d rate_limit_per_min=%d",
        concurrency,
        rate_limit,
    )

    store = Store(clock)
    queue: asyncio.Queue = asyncio.Queue()
    slots = SlotPool(cfg.max_concurrency)

    dispatcher = Dispatcher(
        store,
        queue,
        MockTelephony(clock),
        slots,
        clock,
        cfg,
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    # ECS task scale-in protection monitor.
    task_protection = TaskProtection(slots)

    protection_task = asyncio.create_task(
        task_protection.run(stop)
    )

    _install_signal_handlers(
        loop,
        stop,
        slots,
    )

    health_srv = await _health_server(
        slots,
        store,
        stop,
        port=int(os.getenv("HEALTH_PORT", "8080")),
    )

    worker_tasks = [
        asyncio.create_task(
            dispatcher.worker(i, stop)
        )
        for i in range(cfg.workers)
    ]

    scheduler_tasks = []

    if os.getenv("RUN_SCHEDULER", "true").lower() == "true":
        scheduler_tasks.append(
            asyncio.create_task(
                Scheduler(
                    "sched",
                    store,
                    queue,
                    clock,
                    cfg,
                ).run(stop)
            )
        )

    log.info("pacer service started")

    await stop.wait()

    # Stop scheduling new work immediately.
    for task in scheduler_tasks:
        task.cancel()

    await asyncio.gather(
        *scheduler_tasks,
        return_exceptions=True,
    )

    # Allow active calls to finish before forcing cancellation.
    drain_deadline = cfg.dial_timeout_s + 30

    try:
        await asyncio.wait_for(
            asyncio.gather(*worker_tasks),
            timeout=drain_deadline,
        )

    except asyncio.TimeoutError:
        log.warning(
            "drain deadline exceeded; cancelling remaining workers "
            "(in_use=%d)",
            slots.in_use,
        )

        for task in worker_tasks:
            task.cancel()

        await asyncio.gather(
            *worker_tasks,
            return_exceptions=True,
        )

    # Wait for the protection monitor to observe that active calls
    # have finished and disable protection.
    try:
        await asyncio.wait_for(
            protection_task,
            timeout=15,
        )
    except asyncio.TimeoutError:
        log.warning(
            "task protection monitor did not finish within 15 seconds"
        )
        protection_task.cancel()
        await asyncio.gather(
            protection_task,
            return_exceptions=True,
        )

    # Close the health server.
    health_srv.close()
    await health_srv.wait_closed()

    # Close the database connection after workers have finished.
    store.close_connection()

    log.info(
        "shutdown complete (in_use=%d)",
        slots.in_use,
    )


if __name__ == "__main__":
    asyncio.run(serve())