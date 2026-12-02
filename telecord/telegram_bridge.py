from __future__ import annotations

import asyncio
import logging
import mimetypes
import shutil
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from telethon import TelegramClient, events, utils as tg_utils
from telethon.errors import BotMethodInvalidError, FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.types import (
    Channel,
    Chat,
    DocumentAttributeFilename,
    Message,
    MessageMediaDocument,
    MessageMediaPhoto,
    MessageMediaWebPage,
)

from .config import Settings
from .db import Database, SyncRoute
from .models import (
    DispatchResult,
    DownloadedAttachment,
    SyncPayload,
    TelegramChannelInfo,
)
from .utils import (
    build_telegram_post_url,
    extension_allowed,
    format_bytes,
    parse_telegram_link,
    sanitize_dirname,
    sanitize_filename,
    sha256_file,
)

log = logging.getLogger("telecord.telegram")

_MIME_EXT_OVERRIDES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/x-rar-compressed": ".rar",
    "application/vnd.android.package-archive": ".apk",
}

RouteDispatchCallback = Callable[[SyncRoute, SyncPayload], Awaitable[DispatchResult]]
AdHocDispatchCallback = Callable[
    [int, SyncPayload, str, bool], Awaitable[DispatchResult]
]


class TelegramBridge:
    """Telethon MTProto listener, channel resolver, and concurrent file downloader."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        on_route_payload: RouteDispatchCallback,
        on_adhoc_payload: AdHocDispatchCallback,
    ) -> None:
        self.settings = settings
        self.db = db
        self._on_route_payload = on_route_payload
        self._on_adhoc_payload = on_adhoc_payload

        self.client: TelegramClient | None = None
        self.status: str = "unconfigured"
        self.me_label: str = ""
        self.active_downloads: int = 0
        self.queue_pending: int = 0

        self._routes_by_peer: dict[int, list[SyncRoute]] = defaultdict(list)
        self._download_sem = asyncio.Semaphore(settings.max_concurrent_downloads)
        self._album_buffers: dict[tuple[int, int], list[tuple[Message, Any]]] = defaultdict(list)
        self._album_tasks: dict[tuple[int, int], asyncio.Task[None]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._started = False

    @property
    def is_ready(self) -> bool:
        return self.client is not None and self.status == "connected"

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def start(self) -> None:
        if not self.settings.telegram_configured:
            self.status = "unconfigured"
            log.warning(
                "Telegram credentials not configured (TG_API_ID / TG_API_HASH). "
                "Discord features will run normally; configure .env to enable Telegram sync."
            )
            return

        session: Any = (
            StringSession(self.settings.tg_string_session)
            if self.settings.tg_string_session
            else str(self.settings.tg_session_path)
        )

        self.client = TelegramClient(
            session,
            self.settings.tg_api_id,
            self.settings.tg_api_hash,
            connection_retries=10,
            retry_delay=3,
            auto_reconnect=True,
        )
        await self.client.connect()

        if self.settings.tg_mode == "bot":
            await self.client.start(bot_token=self.settings.tg_bot_token)
        else:
            authorized = await self.client.is_user_authorized()
            if not authorized:
                self.status = "needs_login"
                log.warning(
                    "Telegram user session is not authorized yet. "
                    "Run `python -m telecord.tg_login` once to authenticate via phone/OTP."
                )
                return

        me = await self.client.get_me()
        username = getattr(me, "username", "") or ""
        first_name = getattr(me, "first_name", "") or "Telegram"
        self.me_label = f"{first_name} (@{username})" if username else first_name

        await self.reload_routes()

        self.client.add_event_handler(self._handle_new_message, events.NewMessage())
        self.status = "connected"
        self._started = True
        log.info(
            "Telegram bridge connected as %s [mode=%s, active_channels=%d]",
            self.me_label,
            self.settings.tg_mode,
            len(self._routes_by_peer),
        )

    async def stop(self) -> None:
        for task in list(self._album_tasks.values()):
            task.cancel()
        self._album_tasks.clear()

        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()

        if self.client is not None:
            await self.client.disconnect()
            self.client = None
        self.status = "stopped"
        self._started = False

    async def reload_routes(self) -> int:
        routes = await self.db.list_routes(enabled_only=True)
        mapping: dict[int, list[SyncRoute]] = defaultdict(list)
        for r in routes:
            mapping[r.tg_peer_id].append(r)
        self._routes_by_peer = mapping
        return len(routes)

    async def list_channels(self, query: str = "", limit: int = 50) -> list[TelegramChannelInfo]:
        if not self.is_ready or self.client is None:
            raise RuntimeError(f"Telegram belum siap (status: {self.status}).")

        q = (query or "").strip().lower()
        results: list[TelegramChannelInfo] = []
        try:
            async for dialog in self.client.iter_dialogs(limit=250):
                entity = dialog.entity
                if isinstance(entity, Channel):
                    etype = "supergroup" if getattr(entity, "megagroup", False) else "channel"
                elif isinstance(entity, Chat):
                    etype = "group"
                else:
                    continue

                peer_id = int(tg_utils.get_peer_id(entity))
                title = getattr(entity, "title", None) or dialog.name or str(peer_id)
                username = getattr(entity, "username", "") or ""

                if q:
                    haystack = f"{title} {username} {peer_id}".lower()
                    if q not in haystack:
                        continue

                results.append(
                    TelegramChannelInfo(
                        peer_id=peer_id,
                        title=title,
                        username=username,
                        entity_type=etype,
                    )
                )
                if len(results) >= limit:
                    break
        except BotMethodInvalidError as exc:
            raise RuntimeError(
                "Mode TG_MODE=bot tidak diizinkan Telegram untuk list dialog/channel. "
                "Masukkan langsung `@username` atau `-100channel_id` ke `/sync map`, "
                "atau ganti ke `TG_MODE=user`."
            ) from exc
        return results

    async def resolve_source(self, source: str) -> TelegramChannelInfo:
        if not self.is_ready or self.client is None:
            raise RuntimeError(f"Telegram belum siap (status: {self.status}).")

        raw = (source or "").strip()
        if not raw:
            raise ValueError("Source channel Telegram kosong.")

        # Strip t.me URL if pasted
        if raw.startswith(("https://t.me/", "http://t.me/", "t.me/")):
            stripped = raw.split("t.me/", 1)[1].strip("/")
            parts = stripped.split("/")
            if parts[0] == "c" and len(parts) >= 2 and parts[1].isdigit():
                raw = f"-100{parts[1]}"
            else:
                raw = parts[0]

        target: Any = raw
        if raw.lstrip("-").isdigit():
            num = int(raw)
            target = num

        entity: Any = None
        try:
            entity = await self.client.get_entity(target)
        except Exception:
            # Try prepending -100 if positive channel id was provided
            if isinstance(target, int) and target > 0:
                try:
                    entity = await self.client.get_entity(int(f"-100{target}"))
                except Exception:
                    entity = None

        # Fallback: match against joined dialogs by ID or title (user mode)
        if entity is None and self.settings.tg_mode == "user":
            raw_lower = raw.lower().lstrip("@")
            async for dialog in self.client.iter_dialogs(limit=300):
                ent = dialog.entity
                if not isinstance(ent, (Channel, Chat)):
                    continue
                pid = int(tg_utils.get_peer_id(ent))
                uname = (getattr(ent, "username", "") or "").lower()
                title = (getattr(ent, "title", "") or "").lower()
                if str(pid) == raw or uname == raw_lower or title == raw_lower:
                    entity = ent
                    break

        if entity is None:
            raise ValueError(
                f"Channel Telegram `{source}` tidak ditemukan atau akun belum join channel tersebut."
            )

        peer_id = int(tg_utils.get_peer_id(entity))
        title = getattr(entity, "title", None) or getattr(entity, "first_name", None) or str(peer_id)
        username = getattr(entity, "username", "") or ""
        if isinstance(entity, Channel):
            etype = "supergroup" if getattr(entity, "megagroup", False) else "channel"
        elif isinstance(entity, Chat):
            etype = "group"
        else:
            etype = "chat"

        return TelegramChannelInfo(
            peer_id=peer_id,
            title=str(title),
            username=str(username),
            entity_type=etype,
        )

    async def _handle_new_message(self, event: events.NewMessage.Event) -> None:
        chat_id = event.chat_id
        if chat_id is None:
            return
        routes = self._routes_by_peer.get(int(chat_id))
        if not routes:
            return

        msg: Message = event.message
        chat = await event.get_chat()

        if msg.grouped_id:
            key = (int(chat_id), int(msg.grouped_id))
            self._album_buffers[key].append((msg, chat))
            existing = self._album_tasks.get(key)
            if existing and not existing.done():
                existing.cancel()
            self._album_tasks[key] = self._spawn(self._flush_album_after_delay(key))
        else:
            self._spawn(self._process_bundle_for_routes(int(chat_id), chat, [msg], list(routes)))

    async def _flush_album_after_delay(self, key: tuple[int, int]) -> None:
        try:
            await asyncio.sleep(self.settings.album_debounce_seconds)
        except asyncio.CancelledError:
            return

        items = self._album_buffers.pop(key, [])
        self._album_tasks.pop(key, None)
        if not items:
            return

        chat_id = key[0]
        routes = list(self._routes_by_peer.get(chat_id, []))
        if not routes:
            return

        items.sort(key=lambda pair: pair[0].id)
        messages = [pair[0] for pair in items]
        chat = items[0][1]
        await self._process_bundle_for_routes(chat_id, chat, messages, routes)

    async def _process_bundle_for_routes(
        self,
        chat_id: int,
        chat: Any,
        messages: list[Message],
        routes: list[SyncRoute],
    ) -> None:
        if not messages or not routes:
            return

        self.queue_pending += 1
        try:
            for route in routes:
                # Deduplication check per route
                unsynced = []
                for m in messages:
                    if not await self.db.is_message_synced(route.id, chat_id, int(m.id)):
                        unsynced.append(m)
                if not unsynced:
                    continue

                payload = await self._build_payload(
                    chat_id=chat_id,
                    chat=chat,
                    messages=unsynced,
                    download_media=route.download_media,
                    allowed_exts=route.allowed_exts,
                    max_download_mb=route.max_download_mb,
                )

                # Skip empty payloads when sync_text is disabled and there are no attachments
                if not route.sync_text:
                    payload.text = ""
                if not payload.text and not payload.attachments:
                    await self.db.mark_messages_synced(
                        route_id=route.id,
                        tg_peer_id=chat_id,
                        tg_message_ids=payload.message_ids,
                        discord_channel_id=route.discord_channel_id,
                        discord_message_id=0,
                        has_media=False,
                        status="skipped_filtered",
                    )
                    continue

                result = await self._on_route_payload(route, payload)
                if result.ok:
                    await self.db.mark_messages_synced(
                        route_id=route.id,
                        tg_peer_id=chat_id,
                        tg_message_ids=payload.message_ids,
                        discord_channel_id=route.discord_channel_id,
                        discord_message_id=result.discord_message_id,
                        has_media=bool(payload.attachments),
                        status="ok",
                    )
                else:
                    log.error(
                        "Failed dispatching TG %s msg %s -> Discord %s: %s",
                        chat_id,
                        payload.message_ids,
                        route.discord_channel_id,
                        result.error,
                    )
        except Exception:
            log.exception("Unhandled error syncing Telegram bundle from %s", chat_id)
        finally:
            self.queue_pending = max(0, self.queue_pending - 1)

    async def _build_payload(
        self,
        *,
        chat_id: int,
        chat: Any,
        messages: list[Message],
        download_media: bool,
        allowed_exts: str,
        max_download_mb: int,
    ) -> SyncPayload:
        title = getattr(chat, "title", None) or getattr(chat, "first_name", None) or str(chat_id)
        username = getattr(chat, "username", "") or ""

        primary = messages[0]
        msg_ids = [int(m.id) for m in messages]
        texts = [(m.message or "").strip() for m in messages if (m.message or "").strip()]
        combined_text = "\n\n".join(texts)

        sender_name = str(title)
        if primary.post_author:
            sender_name = f"{title} • {primary.post_author}"

        ts = int(primary.date.timestamp()) if primary.date else int(time.time())
        post_url = build_telegram_post_url(username, chat_id, int(primary.id))

        attachments: list[DownloadedAttachment] = []
        if download_media:
            folder_name = sanitize_dirname(username or title, fallback=f"tg_{abs(chat_id)}")
            target_dir = self.settings.download_dir / folder_name
            target_dir.mkdir(parents=True, exist_ok=True)

            for m in messages:
                if not self._is_downloadable_media(m):
                    continue
                att = await self._download_message_media(
                    message=m,
                    target_dir=target_dir,
                    allowed_exts=allowed_exts,
                    max_download_mb=max_download_mb,
                )
                if att is not None:
                    attachments.append(att)

        return SyncPayload(
            tg_peer_id=chat_id,
            tg_title=str(title),
            tg_username=str(username),
            message_ids=msg_ids,
            primary_message_id=int(primary.id),
            sender_name=sender_name,
            text=combined_text,
            post_url=post_url,
            timestamp=ts,
            attachments=attachments,
        )

    @staticmethod
    def _is_downloadable_media(message: Message) -> bool:
        if not message.media:
            return False
        if isinstance(message.media, MessageMediaWebPage):
            return False
        return isinstance(message.media, (MessageMediaPhoto, MessageMediaDocument))

    @staticmethod
    def _extract_media_meta(message: Message) -> tuple[str, int, str]:
        mime_type = "application/octet-stream"
        size_bytes = 0
        raw_name = ""

        if isinstance(message.media, MessageMediaPhoto):
            mime_type = "image/jpeg"
            if message.file and message.file.size:
                size_bytes = int(message.file.size)
            raw_name = f"photo_{message.id}.jpg"
        elif isinstance(message.media, MessageMediaDocument) and message.document:
            doc = message.document
            mime_type = getattr(doc, "mime_type", None) or "application/octet-stream"
            size_bytes = int(getattr(doc, "size", 0) or 0)
            for attr in getattr(doc, "attributes", []) or []:
                if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
                    raw_name = attr.file_name
                    break
            if not raw_name:
                ext = _MIME_EXT_OVERRIDES.get(mime_type) or mimetypes.guess_extension(mime_type) or ".bin"
                prefix = mime_type.split("/", 1)[0] if "/" in mime_type else "file"
                raw_name = f"{prefix}_{message.id}{ext}"

        filename = sanitize_filename(raw_name, fallback=f"media_{message.id}.bin")
        return filename, size_bytes, mime_type

    async def _download_message_media(
        self,
        *,
        message: Message,
        target_dir: Path,
        allowed_exts: str,
        max_download_mb: int,
    ) -> DownloadedAttachment | None:
        if self.client is None:
            return None

        filename, declared_size, mime_type = self._extract_media_meta(message)

        if not extension_allowed(filename, allowed_exts):
            return DownloadedAttachment(
                message_id=int(message.id),
                filename=filename,
                local_path=None,
                size_bytes=declared_size,
                mime_type=mime_type,
                skipped_reason=f"ekstensi tidak cocok filter `{allowed_exts}`",
            )

        if max_download_mb > 0 and declared_size > max_download_mb * 1024 * 1024:
            return DownloadedAttachment(
                message_id=int(message.id),
                filename=filename,
                local_path=None,
                size_bytes=declared_size,
                mime_type=mime_type,
                skipped_reason=(
                    f"ukuran {format_bytes(declared_size)} melebihi batas route "
                    f"{max_download_mb} MB"
                ),
            )

        final_name = sanitize_filename(f"{message.id}_{filename}", fallback=filename)
        final_path = target_dir / final_name
        part_path = target_dir / f".{final_name}.part"

        async with self._download_sem:
            self.active_downloads += 1
            try:
                if not final_path.is_file():
                    for attempt in range(3):
                        try:
                            downloaded = await self.client.download_media(
                                message, file=str(part_path)
                            )
                            if not downloaded:
                                return DownloadedAttachment(
                                    message_id=int(message.id),
                                    filename=filename,
                                    local_path=None,
                                    size_bytes=declared_size,
                                    mime_type=mime_type,
                                    skipped_reason="Telegram mengembalikan media kosong",
                                )
                            src = Path(downloaded)
                            if src != final_path:
                                shutil.move(str(src), str(final_path))
                            break
                        except FloodWaitError as exc:
                            wait_s = int(exc.seconds) + 1
                            log.warning(
                                "Telegram FloodWait %ds downloading msg %s (attempt %d/3)",
                                wait_s,
                                message.id,
                                attempt + 1,
                            )
                            await asyncio.sleep(wait_s)
                        except Exception as exc:
                            if part_path.exists():
                                part_path.unlink(missing_ok=True)
                            if attempt == 2:
                                return DownloadedAttachment(
                                    message_id=int(message.id),
                                    filename=filename,
                                    local_path=None,
                                    size_bytes=declared_size,
                                    mime_type=mime_type,
                                    skipped_reason=f"gagal download: {exc}",
                                )
                            await asyncio.sleep(1.5 * (attempt + 1))

                actual_size = final_path.stat().st_size
                digest = await asyncio.to_thread(sha256_file, final_path)
                return DownloadedAttachment(
                    message_id=int(message.id),
                    filename=filename,
                    local_path=final_path,
                    size_bytes=actual_size,
                    mime_type=mime_type,
                    sha256=digest,
                )
            finally:
                self.active_downloads = max(0, self.active_downloads - 1)

    async def backfill_route(
        self,
        route_id: int,
        limit: int = 10,
        *,
        video_only: bool = False,
    ) -> dict[str, int]:
        if not self.is_ready or self.client is None:
            raise RuntimeError(f"Telegram belum siap (status: {self.status}).")

        route = await self.db.get_route(route_id)
        if not route:
            raise ValueError(f"Route #{route_id} tidak ditemukan.")

        entity = await self.client.get_entity(route.tg_peer_id)
        # limit <= 0 means pull ALL messages in the Telegram channel
        tg_limit: int | None = None if limit <= 0 else min(limit, 5000)
        fetched: list[Message] = []
        async for msg in self.client.iter_messages(entity, limit=tg_limit):
            if isinstance(msg, Message):
                fetched.append(msg)

        # Chronological order (oldest -> newest)
        fetched.reverse()

        # Group albums together while preserving order
        bundles: list[list[Message]] = []
        group_index: dict[int, int] = {}
        for msg in fetched:
            gid = getattr(msg, "grouped_id", None)
            if gid:
                if gid in group_index:
                    bundles[group_index[gid]].append(msg)
                else:
                    group_index[gid] = len(bundles)
                    bundles.append([msg])
            else:
                bundles.append([msg])

        effective_exts = ".mp4,.mov,.mkv,.webm,.avi,.m4v" if video_only else route.allowed_exts
        stats = {"synced": 0, "skipped_dup": 0, "skipped_filtered": 0, "files": 0, "errors": 0}
        for bundle in bundles:
            unsynced = []
            for m in bundle:
                if await self.db.is_message_synced(route.id, route.tg_peer_id, int(m.id)):
                    stats["skipped_dup"] += 1
                else:
                    unsynced.append(m)
            if not unsynced:
                continue

            payload = await self._build_payload(
                chat_id=route.tg_peer_id,
                chat=entity,
                messages=unsynced,
                download_media=route.download_media,
                allowed_exts=effective_exts,
                max_download_mb=route.max_download_mb,
            )
            if video_only:
                valid_vids = [a for a in payload.attachments if a.local_path is not None]
                if not valid_vids:
                    stats["skipped_filtered"] += len(payload.message_ids)
                    continue
                payload.attachments = valid_vids

            if not route.sync_text:
                payload.text = ""
            if not payload.text and not payload.attachments:
                stats["skipped_filtered"] += len(payload.message_ids)
                continue

            result = await self._on_route_payload(route, payload)
            if result.ok:
                await self.db.mark_messages_synced(
                    route_id=route.id,
                    tg_peer_id=route.tg_peer_id,
                    tg_message_ids=payload.message_ids,
                    discord_channel_id=route.discord_channel_id,
                    discord_message_id=result.discord_message_id,
                    has_media=bool(payload.attachments),
                    status="ok",
                )
                stats["synced"] += len(payload.message_ids)
                stats["files"] += result.files_uploaded + result.files_linked + result.files_split
            else:
                stats["errors"] += 1
            await asyncio.sleep(0.5)

        return stats

    async def download_from_link(
        self,
        *,
        link: str,
        discord_channel_id: int,
        large_file_mode: str,
        keep_local: bool,
    ) -> tuple[SyncPayload, DispatchResult]:
        if not self.is_ready or self.client is None:
            raise RuntimeError(f"Telegram belum siap (status: {self.status}).")

        parsed = parse_telegram_link(link)
        if not parsed:
            raise ValueError(
                "Format link Telegram tidak valid. Contoh: `https://t.me/channel/123` "
                "atau `https://t.me/c/1234567890/123`."
            )

        entity = await self.client.get_entity(parsed.chat_ref)
        peer_id = int(tg_utils.get_peer_id(entity))
        primary = await self.client.get_messages(entity, ids=parsed.message_id)
        if not isinstance(primary, Message):
            raise ValueError(f"Pesan #{parsed.message_id} tidak ditemukan di channel tersebut.")

        messages: list[Message] = [primary]
        if primary.grouped_id:
            # Fetch neighboring messages in the same album
            neighbor_ids = list(range(max(1, parsed.message_id - 9), parsed.message_id + 10))
            neighbors = await self.client.get_messages(entity, ids=neighbor_ids)
            album_msgs = [
                m
                for m in neighbors
                if isinstance(m, Message) and m.grouped_id == primary.grouped_id
            ]
            if album_msgs:
                album_msgs.sort(key=lambda m: m.id)
                messages = album_msgs

        payload = await self._build_payload(
            chat_id=peer_id,
            chat=entity,
            messages=messages,
            download_media=True,
            allowed_exts="*",
            max_download_mb=self.settings.default_max_download_mb,
        )
        result = await self._on_adhoc_payload(
            discord_channel_id,
            payload,
            large_file_mode,
            keep_local,
        )
        return payload, result
