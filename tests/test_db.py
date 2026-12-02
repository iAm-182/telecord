from __future__ import annotations

from pathlib import Path

import pytest

from telecord.db import Database


@pytest.mark.asyncio
async def test_db_routes_dedup_downloads_and_dm_logs(tmp_path: Path) -> None:
    db = Database(tmp_path / "telecord.db")
    await db.connect()
    try:
        # Persistent secret generation
        s1 = await db.ensure_file_server_secret("")
        s2 = await db.ensure_file_server_secret("")
        assert s1 == s2 and len(s1) == 64

        # Route upsert & update
        r1 = await db.upsert_route(
            tg_peer_id=-10011112222,
            tg_source="@drops",
            tg_title="Drops Channel",
            tg_username="drops",
            discord_guild_id=1001,
            discord_channel_id=2002,
            allowed_exts="zip,pdf",
        )
        assert r1.id == 1
        assert r1.allowed_exts == ".zip,.pdf"
        assert r1.enabled is True

        # Upsert same pair updates instead of duplicating
        r1_upd = await db.upsert_route(
            tg_peer_id=-10011112222,
            tg_source="@drops",
            tg_title="Drops Channel Renamed",
            tg_username="drops",
            discord_guild_id=1001,
            discord_channel_id=2002,
            allowed_exts="*",
        )
        assert r1_upd.id == r1.id
        assert r1_upd.tg_title == "Drops Channel Renamed"
        assert len(await db.list_routes()) == 1

        # Toggle pause/resume
        paused = await db.toggle_route(r1.id)
        assert paused is not None and paused.enabled is False
        assert len(await db.list_routes(enabled_only=True)) == 0
        resumed = await db.toggle_route(r1.id)
        assert resumed is not None and resumed.enabled is True

        # Dedup ledger
        assert await db.is_message_synced(r1.id, -10011112222, 42) is False
        await db.mark_messages_synced(
            route_id=r1.id,
            tg_peer_id=-10011112222,
            tg_message_ids=[42, 43],
            discord_channel_id=2002,
            discord_message_id=99999,
            has_media=True,
        )
        assert await db.is_message_synced(r1.id, -10011112222, 42) is True
        # Duplicate insert must not double-count synced_count
        await db.mark_messages_synced(
            route_id=r1.id,
            tg_peer_id=-10011112222,
            tg_message_ids=[42],
            discord_channel_id=2002,
            discord_message_id=99999,
            has_media=True,
        )
        refreshed = await db.get_route(r1.id)
        assert refreshed is not None and refreshed.synced_count == 2

        # Download registration
        dl = await db.register_download(
            route_id=r1.id,
            tg_peer_id=-10011112222,
            tg_message_id=42,
            discord_channel_id=2002,
            filename="big.zip",
            local_path=str(tmp_path / "big.zip"),
            size_bytes=50_000_000,
            sha256="deadbeef",
        )
        await db.increment_download_count(dl.token)
        fetched_dl = await db.get_download(dl.token)
        assert fetched_dl is not None and fetched_dl.download_count == 1

        # DM logs
        await db.log_dm(
            actor_user_id=10,
            guild_id=1001,
            target_user_id=20,
            target_name="user#0001",
            role_id=None,
            preview="Halo member",
            status="sent",
        )
        await db.log_dm(
            actor_user_id=10,
            guild_id=1001,
            target_user_id=21,
            target_name="user#0002",
            role_id=55,
            preview="Halo role",
            status="blocked",
            error="403 Forbidden",
        )
        logs = await db.list_dm_logs(limit=10)
        assert len(logs) == 2

        stats = await db.get_stats()
        assert stats["routes_active"] == 1
        assert stats["messages_synced"] == 2
        assert stats["downloads_total"] == 1
        assert stats["dm_sent"] == 1
        assert stats["dm_failed"] == 1

        assert await db.delete_route(r1.id) is True
        assert await db.get_route(r1.id) is None
    finally:
        await db.close()
