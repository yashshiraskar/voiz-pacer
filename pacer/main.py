"""Service entrypoint (what the container runs).

Wires the same components as the simulator. In this repo the queue and store
are in-memory stand-ins for SQS and RDS. Handles SIGTERM graceful draining
and exposes /healthz and /readyz on port 8080 for ECS health checks.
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
from .telephony import MockTelephony

log = logging.getLogger("pacer.main")


async def _health_server(
    slots: SlotPool, stop: asyncio.Event, host: str = "0.0.0.0", port: int = 8080
) -> asyncio.AbstractServer:
    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = await asyncio.wait_for(reader.read(1024), timeout=2.0)
            first_line = req.decode("utf-8", errors="ignore").split("\r\n", 1)[0]
            path = first_line.split(" ")[1] if " " in first_line else "/"

            if path == "/readyz" and stop.is_set():
                status, body = "503 Service Unavailable", b'{"status":"draining"}\n'
            elif path in ("/healthz", "/readyz"):
                status, body = "200 OK", f'{{"status":"ok","in_use":{slots.in_use},"free":{slots.free}}}\n'.encode()
            else:
                status, body = "404 Not Found", b'{"error":"not_found"}\n'

            header = (
                f"HTTP/1.1 {status}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode()
            writer.write(header + body)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    return await asyncio.start_server(handle_client, host, port)


async def serve() -> None:
    concurrency = int(os.getenv("MAX_CONCURRENCY", "40"))
    cfg = PacerConfig(max_concurrency=concurrency, workers=concurrency)
    clock = SimClock(datetime.now(IST), speed=1.0)
    setup_logging(path=os.getenv("LOG_PATH", ""), to_stdout=True)

    store = Store(clock)
    queue: asyncio.Queue = asyncio.Queue()
    slots = SlotPool(cfg.max_concurrency)
    dispatcher = Dispatcher(store, queue, MockTelephony(clock), slots, clock, cfg)
    stop = asyncio.Event()

    loop = asyncio.get_running_loop()

    def _on_signal(sig_name: str) -> None:
        log.info("received %s; entering graceful drain (in_use=%d)", sig_name, slots.in_use)
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _on_signal, sig.name)

    health_srv = await _health_server(slots, stop, port=int(os.getenv("HEALTH_PORT", "8080")))

    worker_tasks = [asyncio.create_task(dispatcher.worker(i, stop)) for i in range(cfg.workers)]
    scheduler_tasks = []
    if os.getenv("RUN_SCHEDULER", "true").lower() == "true":
        scheduler_tasks.append(
            asyncio.create_task(Scheduler("sched", store, queue, clock, cfg).run(stop))
        )

    await stop.wait()

    # Stop scheduling new work immediately; wait for active calls (up to dial_timeout_s + buffer)
    for t in scheduler_tasks:
        t.cancel()
    await asyncio.gather(*scheduler_tasks, return_exceptions=True)

    drain_deadline = cfg.dial_timeout_s + 30
    try:
        await asyncio.wait_for(asyncio.gather(*worker_tasks), timeout=drain_deadline)
    except asyncio.TimeoutError:
        log.warning("drain deadline exceeded; cancelling remaining workers (in_use=%d)", slots.in_use)
        for t in worker_tasks:
            t.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)

    health_srv.close()
    await health_srv.wait_closed()
    log.info("shutdown complete (in_use=%d)", slots.in_use)


if __name__ == "__main__":
    asyncio.run(serve())