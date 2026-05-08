from __future__ import annotations

from pathlib import Path

from aiohttp import web

from .storage import Storage


class MetricsHttpServer:
    def __init__(self, *, db_path: Path, host: str, port: int) -> None:
        self.db_path = db_path
        self.host = host
        self.port = port
        self.runner: web.AppRunner | None = None
        self.site: web.TCPSite | None = None

    async def start(self) -> None:
        app = web.Application()
        app.add_routes(
            [
                web.get("/health", self.health),
                web.get("/metrics", self.metrics),
                web.get("/orders", self.metrics),
            ]
        )
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, self.host, self.port)
        await self.site.start()

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "db_path": str(self.db_path)})

    async def metrics(self, request: web.Request) -> web.Response:
        storage = Storage(self.db_path)
        try:
            return web.json_response(storage.report())
        finally:
            storage.close()
