"""CLI bulk backfill utility for syncing existing videos/files from mapped Telegram channels to Discord.

Works in BOTH Full Bot Mode (DISCORD_TOKEN) and Webhook-Only Mode (WEBHOOK_ROUTES).

Examples:
    # Sync ALL videos across all enabled routes (deduplicated via SQLite)
    python -m telecord.sync_all --video-only --limit 0

    # Sync last 50 videos on Route #1
    python -m telecord.sync_all --route 1 --video-only --limit 50
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

import aiohttp
import discord

from .config import Settings
from .db import Database
from .dispatcher import DiscordDispatcher
from .file_server import SignedFileServer
from .telegram_bridge import TelegramBridge


async def _inspect_webhook_meta(webhook_url: str) -> tuple[int, int]:
    async with aiohttp.ClientSession() as session:
        async with session.get(webhook_url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Discord webhook GET returned HTTP {resp.status}")
            data = await resp.json()
            return int(data.get("guild_id") or 0), int(data.get("channel_id") or 0)


async def _run(route_id: int | None, limit: int, video_only: bool) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    log = logging.getLogger("telecord.sync_all")
    settings = Settings.from_env()

    if not settings.telegram_configured:
        log.error("TG_API_ID / TG_API_HASH belum diisi di .env.")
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

    bot: discord.Client | None = None
    bot_task: asyncio.Task[None] | None = None
    if settings.has_discord_bot:
        intents = discord.Intents.default()
        intents.guilds = True
        bot = discord.Client(intents=intents)
        ready_ev = asyncio.Event()

        @bot.event
        async def on_ready() -> None:
            ready_ev.set()

        bot_task = asyncio.create_task(bot.start(settings.discord_token))
        await asyncio.wait_for(ready_ev.wait(), timeout=30)
        log.info("Discord client connected for bulk sync as %s", bot.user)

    dispatcher = DiscordDispatcher(
        bot=bot,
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

    try:
        await tg_bridge.start()
        if not tg_bridge.is_ready:
            log.error(
                "Telegram belum tersambung (status=%s). Jalankan `python -m telecord.tg_login` dulu.",
                tg_bridge.status,
            )
            return 1

        # Seed WEBHOOK_ROUTES if present and not yet in DB
        if settings.webhook_routes:
            existing = {
                (r.tg_peer_id, r.discord_channel_id)
                for r in await db.list_routes(enabled_only=False)
            }
            for tg_src, hook_url in settings.webhook_routes:
                guild_id, channel_id = await _inspect_webhook_meta(hook_url)
                info = await tg_bridge.resolve_source(tg_src)
                if (info.peer_id, channel_id) not in existing:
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

        # Seed INITIAL_ROUTES if bot is connected
        if settings.initial_routes and bot is not None:
            existing = {
                (r.tg_peer_id, r.discord_channel_id)
                for r in await db.list_routes(enabled_only=False)
            }
            for tg_src, dc_channel_id in settings.initial_routes:
                dc_chan = bot.get_channel(dc_channel_id) or await bot.fetch_channel(dc_channel_id)
                guild_id = int(getattr(getattr(dc_chan, "guild", None), "id", 0))
                info = await tg_bridge.resolve_source(tg_src)
                if (info.peer_id, dc_channel_id) not in existing:
                    await db.upsert_route(
                        tg_peer_id=info.peer_id,
                        tg_source=tg_src,
                        tg_title=info.title,
                        tg_username=info.username,
                        discord_guild_id=guild_id,
                        discord_channel_id=dc_channel_id,
                        large_file_mode=settings.default_large_file_mode,
                        max_download_mb=settings.default_max_download_mb,
                        keep_local=settings.default_keep_local,
                    )
                    existing.add((info.peer_id, dc_channel_id))

        routes = (
            [r]
            if route_id is not None and (r := await db.get_route(route_id)) is not None
            else await db.list_routes(enabled_only=True)
        )
        if not routes:
            log.warning(
                "Belum ada route aktif. Map dulu via `/sync map` di Discord, "
                "atau isi `INITIAL_ROUTES` / `WEBHOOK_ROUTES` di .env."
            )
            return 1

        for r in routes:
            log.info(
                "Backfilling Route #%d: %s -> Discord #%d (limit=%s, video_only=%s)...",
                r.id,
                r.tg_title,
                r.discord_channel_id,
                "ALL" if limit <= 0 else limit,
                video_only,
            )
            stats = await tg_bridge.backfill_route(r.id, limit=limit, video_only=video_only)
            log.info("Route #%d DONE: %s", r.id, stats)
        return 0
    finally:
        await tg_bridge.stop()
        await dispatcher.close()
        if bot is not None and not bot.is_closed():
            await bot.close()
        if bot_task is not None:
            bot_task.cancel()
        await db.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bulk sync existing Telegram channel videos/files to mapped Discord channels"
    )
    parser.add_argument("--route", type=int, default=None, help="Sync hanya Route ID tertentu")
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Jumlah pesan terakhir yang ditarik (0 = SEMUA isi channel, default: 0)",
    )
    parser.add_argument(
        "--video-only",
        action="store_true",
        help="Hanya sinkronkan pesan yang berisi video (.mp4/.mov/.mkv/.webm/.avi/.m4v)",
    )
    args = parser.parse_args()
    sys.exit(asyncio.run(_run(args.route, args.limit, args.video_only)))


if __name__ == "__main__":
    main()
