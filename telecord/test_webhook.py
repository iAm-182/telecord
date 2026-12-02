"""Verify a Discord Webhook URL configured in .env (read-only by default; pass --send to post a test embed).

Run:
    python -m telecord.test_webhook
    python -m telecord.test_webhook --send
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import sys

import aiohttp
import discord

from .config import Settings


async def _run(send_test: bool, custom_url: str) -> int:
    settings = Settings.from_env()
    url = (custom_url or settings.discord_webhook_url).strip()
    if not url:
        print("[ERROR] DISCORD_WEBHOOK_URL belum diisi di .env (atau pass --url <webhook_url>).")
        return 1

    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                print(f"[ERROR] Webhook GET gagal: HTTP {resp.status} — {await resp.text()}")
                return 1
            meta = await resp.json()

        print("[OK] Webhook valid!")
        print(f"  Name       : {meta.get('name')}")
        print(f"  Webhook ID : {meta.get('id')}")
        print(f"  Guild ID   : {meta.get('guild_id')}")
        print(f"  Channel ID : {meta.get('channel_id')}")

        if send_test:
            wh = discord.Webhook.from_url(url, session=session)
            embed = discord.Embed(
                title="⚡ TeleCord Webhook Test",
                description="Koneksi webhook ke channel Discord ini aktif dan siap menerima sinkronisasi Telegram.",
                color=discord.Color.green(),
                timestamp=dt.datetime.now(dt.timezone.utc),
            )
            msg = await wh.send(username="TeleCord Bridge", embed=embed, wait=True)
            print(f"[OK] Test message terkirim! message_id={msg.id}")

    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify TeleCord Discord Webhook URL")
    parser.add_argument("--send", action="store_true", help="Kirim pesan embed uji coba ke channel webhook")
    parser.add_argument("--url", default="", help="Override DISCORD_WEBHOOK_URL dari .env")
    args = parser.parse_args()
    sys.exit(asyncio.run(_run(args.send, args.url)))


if __name__ == "__main__":
    main()
