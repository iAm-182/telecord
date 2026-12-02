from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

from .utils import normalize_allowed_exts


@dataclass(slots=True)
class SyncRoute:
    id: int
    tg_peer_id: int
    tg_source: str
    tg_title: str
    tg_username: str
    discord_guild_id: int
    discord_channel_id: int
    sync_text: bool
    download_media: bool
    large_file_mode: str
    allowed_exts: str
    max_download_mb: int
    keep_local: bool
    use_webhook: bool
    webhook_url: str
    enabled: bool
    synced_count: int
    created_at: int
    updated_at: int


@dataclass(slots=True)
class DownloadRecord:
    token: str
    route_id: int | None
    tg_peer_id: int
    tg_message_id: int
    discord_channel_id: int
    filename: str
    local_path: str
    size_bytes: int
    sha256: str
    mime_type: str
    expires_at: int
    download_count: int
    created_at: int


@dataclass(slots=True)
class DmLogRecord:
    id: int
    actor_user_id: int
    guild_id: int
    target_user_id: int
    target_name: str
    role_id: int | None
    preview: str
    status: str
    error: str
    created_at: int


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_peer_id INTEGER NOT NULL,
    tg_source TEXT NOT NULL,
    tg_title TEXT NOT NULL,
    tg_username TEXT NOT NULL DEFAULT '',
    discord_guild_id INTEGER NOT NULL,
    discord_channel_id INTEGER NOT NULL,
    sync_text INTEGER NOT NULL DEFAULT 1,
    download_media INTEGER NOT NULL DEFAULT 1,
    large_file_mode TEXT NOT NULL DEFAULT 'link',
    allowed_exts TEXT NOT NULL DEFAULT '*',
    max_download_mb INTEGER NOT NULL DEFAULT 500,
    keep_local INTEGER NOT NULL DEFAULT 1,
    use_webhook INTEGER NOT NULL DEFAULT 0,
    webhook_url TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    synced_count INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(tg_peer_id, discord_channel_id)
);

CREATE TABLE IF NOT EXISTS synced_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    route_id INTEGER NOT NULL,
    tg_peer_id INTEGER NOT NULL,
    tg_message_id INTEGER NOT NULL,
    discord_channel_id INTEGER NOT NULL,
    discord_message_id INTEGER NOT NULL DEFAULT 0,
    has_media INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    created_at INTEGER NOT NULL,
    UNIQUE(route_id, tg_peer_id, tg_message_id)
);

CREATE TABLE IF NOT EXISTS downloads (
    token TEXT PRIMARY KEY,
    route_id INTEGER,
    tg_peer_id INTEGER NOT NULL,
    tg_message_id INTEGER NOT NULL,
    discord_channel_id INTEGER NOT NULL,
    filename TEXT NOT NULL,
    local_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    expires_at INTEGER NOT NULL DEFAULT 0,
    download_count INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS dm_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_user_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    target_user_id INTEGER NOT NULL,
    target_name TEXT NOT NULL,
    role_id INTEGER,
    preview TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_routes_tg_peer ON sync_routes(tg_peer_id);
CREATE INDEX IF NOT EXISTS idx_synced_lookup ON synced_messages(route_id, tg_peer_id, tg_message_id);
CREATE INDEX IF NOT EXISTS idx_downloads_sha ON downloads(sha256);
CREATE INDEX IF NOT EXISTS idx_dm_logs_created ON dm_logs(created_at DESC);
"""


def _row_to_route(row: aiosqlite.Row) -> SyncRoute:
    return SyncRoute(
        id=int(row["id"]),
        tg_peer_id=int(row["tg_peer_id"]),
        tg_source=str(row["tg_source"]),
        tg_title=str(row["tg_title"]),
        tg_username=str(row["tg_username"]),
        discord_guild_id=int(row["discord_guild_id"]),
        discord_channel_id=int(row["discord_channel_id"]),
        sync_text=bool(row["sync_text"]),
        download_media=bool(row["download_media"]),
        large_file_mode=str(row["large_file_mode"]),
        allowed_exts=str(row["allowed_exts"]),
        max_download_mb=int(row["max_download_mb"]),
        keep_local=bool(row["keep_local"]),
        use_webhook=bool(row["use_webhook"]),
        webhook_url=str(row["webhook_url"] or ""),
        enabled=bool(row["enabled"]),
        synced_count=int(row["synced_count"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
    )


def _row_to_download(row: aiosqlite.Row) -> DownloadRecord:
    return DownloadRecord(
        token=str(row["token"]),
        route_id=int(row["route_id"]) if row["route_id"] is not None else None,
        tg_peer_id=int(row["tg_peer_id"]),
        tg_message_id=int(row["tg_message_id"]),
        discord_channel_id=int(row["discord_channel_id"]),
        filename=str(row["filename"]),
        local_path=str(row["local_path"]),
        size_bytes=int(row["size_bytes"]),
        sha256=str(row["sha256"]),
        mime_type=str(row["mime_type"]),
        expires_at=int(row["expires_at"]),
        download_count=int(row["download_count"]),
        created_at=int(row["created_at"]),
    )


def _row_to_dm_log(row: aiosqlite.Row) -> DmLogRecord:
    return DmLogRecord(
        id=int(row["id"]),
        actor_user_id=int(row["actor_user_id"]),
        guild_id=int(row["guild_id"]),
        target_user_id=int(row["target_user_id"]),
        target_name=str(row["target_name"]),
        role_id=int(row["role_id"]) if row["role_id"] is not None else None,
        preview=str(row["preview"]),
        status=str(row["status"]),
        error=str(row["error"]),
        created_at=int(row["created_at"]),
    )


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected; call await db.connect() first.")
        return self._conn

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.executescript(SCHEMA_SQL)
        # Safe additive migration for existing DBs
        async with self._conn.execute("PRAGMA table_info(sync_routes)") as cur:
            cols = {str(r["name"]) for r in await cur.fetchall()}
        if "webhook_url" not in cols:
            await self._conn.execute(
                "ALTER TABLE sync_routes ADD COLUMN webhook_url TEXT NOT NULL DEFAULT ''"
            )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    # --- App Meta ---

    async def ensure_file_server_secret(self, configured_secret: str) -> str:
        if configured_secret:
            return configured_secret
        async with self.conn.execute(
            "SELECT value FROM app_meta WHERE key = 'file_server_secret'"
        ) as cur:
            row = await cur.fetchone()
            if row and row["value"]:
                return str(row["value"])
        generated = secrets.token_hex(32)
        await self.conn.execute(
            "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('file_server_secret', ?)",
            (generated,),
        )
        await self.conn.commit()
        return generated

    # --- Sync Routes ---

    async def upsert_route(
        self,
        *,
        tg_peer_id: int,
        tg_source: str,
        tg_title: str,
        tg_username: str,
        discord_guild_id: int,
        discord_channel_id: int,
        sync_text: bool = True,
        download_media: bool = True,
        large_file_mode: str = "link",
        allowed_exts: str = "*",
        max_download_mb: int = 500,
        keep_local: bool = True,
        use_webhook: bool = False,
        webhook_url: str = "",
        enabled: bool = True,
    ) -> SyncRoute:
        now = int(time.time())
        exts = normalize_allowed_exts(allowed_exts)
        mode = (
            large_file_mode
            if large_file_mode in {"link", "split", "meta", "compress"}
            else "link"
        )

        await self.conn.execute(
            """
            INSERT INTO sync_routes (
                tg_peer_id, tg_source, tg_title, tg_username,
                discord_guild_id, discord_channel_id,
                sync_text, download_media, large_file_mode,
                allowed_exts, max_download_mb, keep_local,
                use_webhook, webhook_url, enabled, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tg_peer_id, discord_channel_id) DO UPDATE SET
                tg_source = excluded.tg_source,
                tg_title = excluded.tg_title,
                tg_username = excluded.tg_username,
                discord_guild_id = excluded.discord_guild_id,
                sync_text = excluded.sync_text,
                download_media = excluded.download_media,
                large_file_mode = excluded.large_file_mode,
                allowed_exts = excluded.allowed_exts,
                max_download_mb = excluded.max_download_mb,
                keep_local = excluded.keep_local,
                use_webhook = excluded.use_webhook,
                webhook_url = excluded.webhook_url,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (
                tg_peer_id,
                tg_source,
                tg_title,
                tg_username,
                discord_guild_id,
                discord_channel_id,
                int(sync_text),
                int(download_media),
                mode,
                exts,
                max(0, max_download_mb),
                int(keep_local),
                int(use_webhook),
                webhook_url.strip(),
                int(enabled),
                now,
                now,
            ),
        )
        await self.conn.commit()
        async with self.conn.execute(
            "SELECT * FROM sync_routes WHERE tg_peer_id = ? AND discord_channel_id = ?",
            (tg_peer_id, discord_channel_id),
        ) as cur:
            row = await cur.fetchone()
            assert row is not None
            return _row_to_route(row)

    async def get_route(self, route_id: int) -> SyncRoute | None:
        async with self.conn.execute(
            "SELECT * FROM sync_routes WHERE id = ?", (route_id,)
        ) as cur:
            row = await cur.fetchone()
            return _row_to_route(row) if row else None

    async def list_routes(self, enabled_only: bool = False) -> list[SyncRoute]:
        query = "SELECT * FROM sync_routes"
        if enabled_only:
            query += " WHERE enabled = 1"
        query += " ORDER BY id ASC"
        async with self.conn.execute(query) as cur:
            rows = await cur.fetchall()
            return [_row_to_route(r) for r in rows]

    async def toggle_route(self, route_id: int) -> SyncRoute | None:
        route = await self.get_route(route_id)
        if not route:
            return None
        new_state = not route.enabled
        await self.conn.execute(
            "UPDATE sync_routes SET enabled = ?, updated_at = ? WHERE id = ?",
            (int(new_state), int(time.time()), route_id),
        )
        await self.conn.commit()
        return await self.get_route(route_id)

    async def delete_route(self, route_id: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM sync_routes WHERE id = ?", (route_id,)
        )
        await self.conn.commit()
        return cur.rowcount > 0

    # --- Synced Message Dedup Ledger ---

    async def is_message_synced(
        self, route_id: int, tg_peer_id: int, tg_message_id: int
    ) -> bool:
        async with self.conn.execute(
            """
            SELECT 1 FROM synced_messages
            WHERE route_id = ? AND tg_peer_id = ? AND tg_message_id = ?
            LIMIT 1
            """,
            (route_id, tg_peer_id, tg_message_id),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def mark_messages_synced(
        self,
        *,
        route_id: int,
        tg_peer_id: int,
        tg_message_ids: list[int],
        discord_channel_id: int,
        discord_message_id: int,
        has_media: bool,
        status: str = "ok",
    ) -> None:
        now = int(time.time())
        inserted = 0
        for mid in tg_message_ids:
            cur = await self.conn.execute(
                """
                INSERT OR IGNORE INTO synced_messages (
                    route_id, tg_peer_id, tg_message_id,
                    discord_channel_id, discord_message_id,
                    has_media, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    route_id,
                    tg_peer_id,
                    mid,
                    discord_channel_id,
                    discord_message_id,
                    int(has_media),
                    status,
                    now,
                ),
            )
            inserted += cur.rowcount
        if inserted > 0:
            await self.conn.execute(
                "UPDATE sync_routes SET synced_count = synced_count + ?, updated_at = ? WHERE id = ?",
                (inserted, now, route_id),
            )
        await self.conn.commit()

    # --- Downloads Registry ---

    async def register_download(
        self,
        *,
        route_id: int | None,
        tg_peer_id: int,
        tg_message_id: int,
        discord_channel_id: int,
        filename: str,
        local_path: str,
        size_bytes: int,
        sha256: str,
        mime_type: str = "application/octet-stream",
        ttl_hours: int = 168,
    ) -> DownloadRecord:
        now = int(time.time())
        expires_at = (now + ttl_hours * 3600) if ttl_hours > 0 else 0
        token = secrets.token_urlsafe(18)

        await self.conn.execute(
            """
            INSERT INTO downloads (
                token, route_id, tg_peer_id, tg_message_id,
                discord_channel_id, filename, local_path,
                size_bytes, sha256, mime_type, expires_at,
                download_count, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                token,
                route_id,
                tg_peer_id,
                tg_message_id,
                discord_channel_id,
                filename,
                local_path,
                size_bytes,
                sha256,
                mime_type,
                expires_at,
                now,
            ),
        )
        await self.conn.commit()
        rec = await self.get_download(token)
        assert rec is not None
        return rec

    async def get_download(self, token: str) -> DownloadRecord | None:
        async with self.conn.execute(
            "SELECT * FROM downloads WHERE token = ?", (token,)
        ) as cur:
            row = await cur.fetchone()
            return _row_to_download(row) if row else None

    async def increment_download_count(self, token: str) -> None:
        await self.conn.execute(
            "UPDATE downloads SET download_count = download_count + 1 WHERE token = ?",
            (token,),
        )
        await self.conn.commit()

    # --- DM Logs ---

    async def log_dm(
        self,
        *,
        actor_user_id: int,
        guild_id: int,
        target_user_id: int,
        target_name: str,
        role_id: int | None,
        preview: str,
        status: str,
        error: str = "",
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO dm_logs (
                actor_user_id, guild_id, target_user_id, target_name,
                role_id, preview, status, error, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                actor_user_id,
                guild_id,
                target_user_id,
                target_name,
                role_id,
                preview[:200],
                status,
                error[:300],
                int(time.time()),
            ),
        )
        await self.conn.commit()

    async def list_dm_logs(self, limit: int = 15) -> list[DmLogRecord]:
        async with self.conn.execute(
            "SELECT * FROM dm_logs ORDER BY created_at DESC, id DESC LIMIT ?",
            (max(1, min(limit, 50)),),
        ) as cur:
            rows = await cur.fetchall()
            return [_row_to_dm_log(r) for r in rows]

    # --- Stats ---

    async def get_stats(self) -> dict[str, Any]:
        stats: dict[str, Any] = {}
        queries = {
            "routes_total": "SELECT COUNT(*) FROM sync_routes",
            "routes_active": "SELECT COUNT(*) FROM sync_routes WHERE enabled = 1",
            "messages_synced": "SELECT COUNT(*) FROM synced_messages",
            "downloads_total": "SELECT COUNT(*) FROM downloads",
            "downloads_bytes": "SELECT COALESCE(SUM(size_bytes), 0) FROM downloads",
            "dm_sent": "SELECT COUNT(*) FROM dm_logs WHERE status = 'sent'",
            "dm_failed": "SELECT COUNT(*) FROM dm_logs WHERE status != 'sent'",
        }
        for key, sql in queries.items():
            async with self.conn.execute(sql) as cur:
                row = await cur.fetchone()
                stats[key] = int(row[0]) if row else 0
        return stats
