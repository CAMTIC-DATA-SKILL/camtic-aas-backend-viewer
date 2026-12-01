"""독립 TSDB 워커 실행 진입점 (python -m workers.tsdb)."""

from __future__ import annotations

import asyncio
import signal

from utils.log_setup import LogSetup

from .service import run_tsdb_worker


async def _main() -> None:
    LogSetup.configure()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    await run_tsdb_worker(stop)


if __name__ == "__main__":
    asyncio.run(_main())
