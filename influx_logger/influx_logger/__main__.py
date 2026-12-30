"""Entry point of the app."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import signal

import aiohttp
from aiohttp import web

from . import __version__
from .service import Service
from .web import create_app

# The ingress of Home Assistant always connects from this address
INGRESS_ADDRESS = "172.30.32.2"


async def main() -> None:
    """Run until HA stops the app."""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    env = os.environ
    data = Path(env.get("DATA_DIR", "/data"))
    allowed = env.get("ALLOWED_REMOTE", INGRESS_ADDRESS) or None
    logging.getLogger(__name__).info("Influx Logger %s starts", __version__)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(name, stop.set)

    async with aiohttp.ClientSession() as session:
        limit = env.get("MEMORY_LIMIT")
        service = Service(
            session,
            data,
            env.get("HA_URL", "http://supervisor/core"),
            env.get("SUPERVISOR_TOKEN", ""),
            int(limit) if limit else None,
        )
        await service.start()
        runner = web.AppRunner(create_app(service, allowed), access_log=None)
        await runner.setup()
        await web.TCPSite(
            runner, env.get("LISTEN", "0.0.0.0"), int(env.get("PORT", "8099"))
        ).start()
        await stop.wait()
        # Save first, open pages must not delay it
        await service.stop()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
