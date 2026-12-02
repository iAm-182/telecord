"""Interactive one-time Telegram login helper for TeleCord (TG_MODE=user).

Run:
    python -m telecord.tg_login

This creates the authorized Telethon session file in DATA_DIR and optionally prints
a portable StringSession plus a quick list of joined channels and their peer IDs.
"""

from __future__ import annotations

import asyncio
import sys

from telethon import TelegramClient, utils as tg_utils
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat

from .config import Settings


async def _main() -> int:
    settings = Settings.from_env()
    if settings.tg_api_id <= 0 or not settings.tg_api_hash:
        print("[ERROR] TG_API_ID dan TG_API_HASH belum diisi di .env")
        print("        Ambil di https://my.telegram.org/apps")
        return 1

    print(f"=== TeleCord Telegram Login ({settings.tg_session_path}.session) ===")
    phone = settings.tg_phone or input("Nomor HP Telegram (contoh +62812xxxx): ").strip()

    client = TelegramClient(
        str(settings.tg_session_path),
        settings.tg_api_id,
        settings.tg_api_hash,
    )
    await client.start(phone=phone)

    me = await client.get_me()
    print(f"\n[OK] Login sukses sebagai: {me.first_name} (@{me.username or '-'}) [id={me.id}]")
    print(f"[OK] Session tersimpan di: {settings.tg_session_path}.session")

    # Export StringSession for headless/VPS deployments
    str_session = StringSession.save(client.session)
    print("\n--- Optional TG_STRING_SESSION (untuk deploy VPS/Docker) ---")
    print(str_session)

    print("\n--- Daftar Channel & Group yang Diikuti (maks 30) ---")
    count = 0
    async for dialog in client.iter_dialogs(limit=150):
        ent = dialog.entity
        if not isinstance(ent, (Channel, Chat)):
            continue
        peer_id = tg_utils.get_peer_id(ent)
        uname = f"@{ent.username}" if getattr(ent, "username", None) else "(private)"
        print(f"  {peer_id:<16} | {uname:<24} | {dialog.name}")
        count += 1
        if count >= 30:
            break

    if count == 0:
        print("  (Belum ada channel/group yang diikuti)")

    await client.disconnect()
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_main()))


if __name__ == "__main__":
    main()
