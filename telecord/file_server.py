from __future__ import annotations

import hashlib
import hmac
import logging
import time
from pathlib import Path
from urllib.parse import quote

from aiohttp import web

from .db import Database

log = logging.getLogger("telecord.file_server")


class SignedFileServer:
    """Lightweight HTTP server with HMAC-signed tokens for oversized Telegram files."""

    def __init__(
        self,
        *,
        db: Database,
        host: str,
        port: int,
        public_url: str,
        secret: str,
        default_ttl_hours: int = 168,
    ) -> None:
        self.db = db
        self.host = host
        self.port = port
        self.public_url = public_url.rstrip("/")
        self.secret = secret
        self.default_ttl_hours = default_ttl_hours
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.bound_port: int = port

    def sign(self, token: str, exp: int) -> str:
        payload = f"{token}:{exp}".encode("utf-8")
        return hmac.new(self.secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()

    def verify(self, token: str, exp: int, sig: str) -> bool:
        if not token or not sig:
            return False
        expected = self.sign(token, exp)
        return hmac.compare_digest(expected, sig)

    def build_url(self, token: str, filename: str, expires_at: int) -> str:
        sig = self.sign(token, expires_at)
        safe_name = quote(filename, safe=".-_() ")
        return f"{self.public_url}/dl/{token}/{safe_name}?exp={expires_at}&sig={sig}"

    def build_stream_url(self, token: str, filename: str, expires_at: int) -> str:
        sig = self.sign(token, expires_at)
        safe_name = quote(filename, safe=".-_() ")
        return f"{self.public_url}/stream/{token}/{safe_name}?exp={expires_at}&sig={sig}"

    def create_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/health", self._handle_health)
        app.router.add_get("/dl/{token}", self._handle_download)
        app.router.add_get("/dl/{token}/{filename:.*}", self._handle_download)
        app.router.add_get("/stream/{token}", self._handle_stream)
        app.router.add_get("/stream/{token}/{filename:.*}", self._handle_stream)
        return app

    async def start(self) -> None:
        app = self.create_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        # Capture actual port when bound to port 0 in tests
        sockets = self._site._server.sockets if self._site._server else []  # type: ignore[attr-defined]
        if sockets:
            self.bound_port = int(sockets[0].getsockname()[1])
        log.info(
            "File server listening on http://%s:%s (public: %s)",
            self.host,
            self.bound_port,
            self.public_url,
        )

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def _handle_health(self, request: web.Request) -> web.Response:
        stats = await self.db.get_stats()
        return web.json_response(
            {
                "ok": True,
                "service": "telecord-file-server",
                "routes_active": stats["routes_active"],
                "downloads_tracked": stats["downloads_total"],
            }
        )

    async def _handle_download(self, request: web.Request) -> web.StreamResponse:
        return await self._serve_signed_file(request, disposition="attachment")

    async def _handle_stream(self, request: web.Request) -> web.StreamResponse:
        return await self._serve_signed_file(request, disposition="inline")

    async def _serve_signed_file(
        self, request: web.Request, *, disposition: str
    ) -> web.StreamResponse:
        token = request.match_info.get("token", "").strip()
        sig = request.query.get("sig", "").strip()
        exp_raw = request.query.get("exp", "").strip()

        try:
            exp = int(exp_raw)
        except ValueError:
            return web.json_response({"error": "invalid exp parameter"}, status=403)

        if not self.verify(token, exp, sig):
            return web.json_response({"error": "invalid signature"}, status=403)

        now = int(time.time())
        if exp > 0 and now > exp:
            return web.json_response({"error": "download link expired"}, status=410)

        record = await self.db.get_download(token)
        if not record:
            return web.json_response({"error": "file token not found"}, status=404)

        if record.expires_at > 0 and now > record.expires_at:
            return web.json_response({"error": "download record expired"}, status=410)

        file_path = Path(record.local_path)
        if not file_path.is_file():
            return web.json_response({"error": "file missing on disk"}, status=404)

        await self.db.increment_download_count(token)

        safe_disp = record.filename.replace('"', "'").replace("\r", "").replace("\n", "")
        headers = {
            "Content-Disposition": f'{disposition}; filename="{safe_disp}"',
            "X-TeleCord-SHA256": record.sha256,
        }
        return web.FileResponse(path=file_path, headers=headers)
