from __future__ import annotations

import asyncio
import logging
import signal
import sys
from typing import Any

import aiohttp

from telecord.config import Settings
from telecord.db import Database
from telecord.discord_bot import TeleCordBot, register_prefix_commands
from telecord.dispatcher import DiscordDispatcher
from telecord.file_server import SignedFileServer
from telecord.telegram_bridge import TelegramBridge


def _setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("telethon.network").setLevel(logging.WARNING)
    logging.getLogger("discord.gateway").setLevel(logging.INFO)


async def _inspect_webhook_meta(webhook_url: str) -> tuple[int, int]:
    """Fetch (guild_id, channel_id) from Discord webhook metadata (GET, read-only)."""
    async with aiohttp.ClientSession() as session:
        async with session.get(webhook_url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Discord webhook GET returned HTTP {resp.status}")
            data: dict[str, Any] = await resp.json()
            guild_id = int(data.get("guild_id") or 0)
            channel_id = int(data.get("channel_id") or 0)
            return guild_id, channel_id


async def _seed_webhook_routes(
    settings: Settings, db: Database, tg_bridge: TelegramBridge, log: logging.Logger
) -> None:
    if not settings.webhook_routes or not tg_bridge.is_ready:
        return
    existing = {
        (r.tg_peer_id, r.discord_channel_id)
        for r in await db.list_routes(enabled_only=False)
    }
    for tg_src, hook_url in settings.webhook_routes:
        try:
            guild_id, channel_id = await _inspect_webhook_meta(hook_url)
            info = await tg_bridge.resolve_source(tg_src)
            if (info.peer_id, channel_id) in existing:
                continue
            await db.upsert_route(
                tg_peer_id=info.peer_id,
                tg_source=tg_src,
                tg_title=info.title,
                tg_username=info.username,
                discord_guild_id=guild_id,
                discord_channel_id=channel_id,
                large_file_mode=settings.default_large_file_mode,
                max_download_mb=settings.default_max_download_mb,
                keep_local=settings.default_keep_local,
                use_webhook=True,
                webhook_url=hook_url,
            )
            existing.add((info.peer_id, channel_id))
            log.info(
                "Seeded WEBHOOK_ROUTES: %s (%s) -> Discord channel %s (webhook)",
                info.title,
                info.peer_id,
                channel_id,
            )
        except Exception as exc:
            log.warning("Failed seeding webhook route %s: %s", tg_src, exc)
    await tg_bridge.reload_routes()


async def _run() -> int:
    settings = Settings.from_env()
    _setup_logging(settings.log_level)
    log = logging.getLogger("telecord")

    errors = settings.validate_for_runtime()
    if errors:
        for err in errors:
            log.error("Config error: %s", err)
        log.error("Salin .env.example menjadi .env lalu lengkapi kredensial terlebih dahulu.")
        return 1

    db = Database(settings.db_path)
    await db.connect()

    file_server: SignedFileServer | None = None
    if settings.file_server_enabled:
        secret = await db.ensure_file_server_secret(settings.file_server_secret)
        file_server = SignedFileServer(
            db=db,
            host=settings.file_server_host,
            port=settings.file_server_port,
            public_url=settings.file_server_public_url,
            secret=secret,
            default_ttl_hours=settings.file_server_link_ttl_hours,
        )
        await file_server.start()

    bot: TeleCordBot | None = None
    if settings.has_discord_bot:
        bot = TeleCordBot(settings=settings, db=db, file_server=file_server)
        register_prefix_commands(bot)
        dispatcher = bot.dispatcher
    else:
        log.warning(
            "Running in WEBHOOK-ONLY relay mode (DISCORD_TOKEN not set). "
            "One-way Telegram -> Discord Webhook sync aktif; tambahkan DISCORD_TOKEN untuk /channel, /dm, /sync."
        )
        dispatcher = DiscordDispatcher(
            bot=None,
            db=db,
            settings=settings,
            file_server=file_server,
        )

    tg_bridge = TelegramBridge(
        settings=settings,
        db=db,
        on_route_payload=dispatcher.dispatch_for_route,
        on_adhoc_payload=dispatcher.dispatch_adhoc,
    )
    if bot is not None:
        bot.tg_bridge = tg_bridge

    await tg_bridge.start()
    await _seed_webhook_routes(settings, db, tg_bridge, log)

    stop_event = asyncio.Event()

    def _request_shutdown() -> None:
        log.info("Shutdown signal received, stopping services...")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_shutdown)
        except NotImplementedError:
            pass

    try:
        if bot is not None:
            bot_task = asyncio.create_task(bot.start(settings.discord_token))
            stop_task = asyncio.create_task(stop_event.wait())
            done, pending = await asyncio.wait(
                {bot_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if bot_task in done and not bot_task.cancelled():
                exc = bot_task.exception()
                if exc is not None:
                    raise exc
        else:
            log.info("TeleCord webhook relay running. Press Ctrl+C to stop.")
            await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        log.info("Interrupted by user, shutting down cleanly...")
    finally:
        if bot is not None and not bot.is_closed():
            await bot.close()
        await dispatcher.close()
        await tg_bridge.stop()
        if file_server is not None:
            await file_server.stop()
        await db.close()
        log.info("TeleCord stopped cleanly.")
    return 0


def main() -> None:
    try:
        code = asyncio.run(_run())
    except KeyboardInterrupt:
        code = 0
    sys.exit(code)


if __name__ == "__main__":
    main()
