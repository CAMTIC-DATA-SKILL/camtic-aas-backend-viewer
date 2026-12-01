"""독립 MCAP 레코더 실행 진입점 (python -m workers.mcap)."""

from __future__ import annotations

import asyncio
import signal

from utils.log_setup import LogSetup

from .service import run_mcap_recorder


async def _main() -> None:
    LogSetup.configure()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    await run_mcap_recorder(stop)


if __name__ == "__main__":
    asyncio.run(_main())
