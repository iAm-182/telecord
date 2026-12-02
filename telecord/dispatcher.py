from __future__ import annotations

import asyncio
import datetime as dt
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import aiohttp
import discord

from .config import Settings
from .db import Database, SyncRoute
from .file_server import SignedFileServer
from .models import DispatchResult, DownloadedAttachment, SyncPayload
from .utils import format_bytes, split_discord_text, split_file_chunks

log = logging.getLogger("telecord.dispatcher")

# 256 KB safety margin under Discord payload cap for multipart headers & JSON
_MULTIPART_OVERHEAD_BYTES = 256 * 1024
_DEFAULT_DISCORD_LIMIT = 10 * 1024 * 1024


class DiscordDispatcher:
    """Delivers Telegram SyncPayloads into Discord channels with size-aware routing."""

    def __init__(
        self,
        *,
        bot: Any | None,
        db: Database,
        settings: Settings,
        file_server: SignedFileServer | None = None,
    ) -> None:
        self.bot = bot
        self.db = db
        self.settings = settings
        self.file_server = file_server
        self._webhook_cache: dict[int, discord.Webhook] = {}
        self._http_session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    async def _ensure_http_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession()
        return self._http_session

    async def resolve_channel(self, channel_id: int) -> Any:
        if self.bot is None:
            raise RuntimeError("Discord bot tidak aktif; gunakan webhook_url untuk mode webhook-only.")
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            channel = await self.bot.fetch_channel(channel_id)
        return channel

    def effective_upload_limit(self, channel: Any | None) -> int:
        if self.settings.discord_max_upload_mb > 0:
            raw = self.settings.discord_max_upload_mb * 1024 * 1024
        elif channel is not None:
            guild = getattr(channel, "guild", None)
            raw = int(getattr(guild, "filesize_limit", _DEFAULT_DISCORD_LIMIT) or _DEFAULT_DISCORD_LIMIT)
        else:
            raw = _DEFAULT_DISCORD_LIMIT
        return max(1024 * 1024, raw - _MULTIPART_OVERHEAD_BYTES)

    async def dispatch_for_route(
        self, route: SyncRoute, payload: SyncPayload
    ) -> DispatchResult:
        return await self._deliver(
            channel_id=route.discord_channel_id,
            payload=payload,
            large_file_mode=route.large_file_mode,
            keep_local=route.keep_local,
            use_webhook=route.use_webhook,
            webhook_url=route.webhook_url,
            route_id=route.id,
        )

    async def dispatch_adhoc(
        self,
        discord_channel_id: int,
        payload: SyncPayload,
        large_file_mode: str,
        keep_local: bool,
        webhook_url: str = "",
    ) -> DispatchResult:
        return await self._deliver(
            channel_id=discord_channel_id,
            payload=payload,
            large_file_mode=large_file_mode,
            keep_local=keep_local,
            use_webhook=False,
            webhook_url=webhook_url,
            route_id=None,
        )

    async def _deliver(
        self,
        *,
        channel_id: int,
        payload: SyncPayload,
        large_file_mode: str,
        keep_local: bool,
        use_webhook: bool,
        webhook_url: str,
        route_id: int | None,
    ) -> DispatchResult:
        channel: Any | None = None
        webhook: discord.Webhook | None = None

        if webhook_url:
            session = await self._ensure_http_session()
            webhook = discord.Webhook.from_url(webhook_url, session=session)
        else:
            try:
                channel = await self.resolve_channel(channel_id)
            except Exception as exc:
                return DispatchResult(
                    ok=False,
                    error=f"Channel Discord {channel_id} tidak bisa diakses: {exc}",
                )
            webhook = await self._get_or_create_webhook(channel) if use_webhook else None

        limit = self.effective_upload_limit(channel)

        small_files: list[DownloadedAttachment] = []
        large_files: list[DownloadedAttachment] = []
        skipped_files: list[DownloadedAttachment] = []

        for att in payload.attachments:
            if att.local_path is None or not att.local_path.is_file():
                skipped_files.append(att)
            elif att.size_bytes <= limit:
                small_files.append(att)
            else:
                large_files.append(att)

        first_message_id = 0
        files_uploaded = 0
        files_linked = 0
        files_split = 0
        to_cleanup: list[Path] = []

        # Build main header/text embed
        text_chunks = split_discord_text(payload.text, limit=3800) if payload.text else []
        header_embed = self._build_header_embed(
            payload=payload,
            description=text_chunks[0] if text_chunks else "",
            skipped_files=skipped_files,
        )

        # Pack small files into Discord-safe batches (max 10 files & sum <= limit)
        small_batches = self._pack_batches(small_files, limit)

        try:
            if small_batches:
                for batch_idx, batch in enumerate(small_batches):
                    dfiles = [
                        discord.File(str(att.local_path), filename=att.filename)
                        for att in batch
                        if att.local_path is not None
                    ]
                    emb = header_embed if batch_idx == 0 else None
                    msg = await self._send_message(
                        channel=channel,
                        webhook=webhook,
                        webhook_name=payload.tg_title,
                        embed=emb,
                        files=dfiles,
                    )
                    if first_message_id == 0:
                        first_message_id = int(getattr(msg, "id", 0))
                    files_uploaded += len(batch)
                    if not keep_local:
                        for att in batch:
                            if att.local_path is not None:
                                to_cleanup.append(att.local_path)
            else:
                # Text-only or only large/skipped files: send main header embed
                if text_chunks or skipped_files or not large_files:
                    msg = await self._send_message(
                        channel=channel,
                        webhook=webhook,
                        webhook_name=payload.tg_title,
                        embed=header_embed,
                    )
                    first_message_id = int(getattr(msg, "id", 0))

            # Extra text overflow chunks (if Telegram post > 3800 chars)
            for extra in text_chunks[1:]:
                extra_embed = discord.Embed(description=extra, color=discord.Color.blurple())
                msg = await self._send_message(
                    channel=channel,
                    webhook=webhook,
                    webhook_name=payload.tg_title,
                    embed=extra_embed,
                )
                if first_message_id == 0:
                    first_message_id = int(getattr(msg, "id", 0))

            # Handle oversized files according to large_file_mode
            for att in large_files:
                assert att.local_path is not None
                if large_file_mode == "compress" and self._is_video_attachment(att):
                    compressed = await self._try_compress_video(att.local_path, limit)
                    if compressed is not None and compressed.stat().st_size <= limit:
                        try:
                            out_name = f"{Path(att.filename).stem}.mp4"
                            emb = self._build_header_embed(
                                payload=payload,
                                description=(
                                    f"🎬 Auto-compressed `{att.filename}` "
                                    f"({format_bytes(att.size_bytes)} → {format_bytes(compressed.stat().st_size)})"
                                ),
                                skipped_files=[],
                            )
                            msg = await self._send_message(
                                channel=channel,
                                webhook=webhook,
                                webhook_name=payload.tg_title,
                                embed=emb,
                                files=[discord.File(str(compressed), filename=out_name)],
                            )
                            if first_message_id == 0:
                                first_message_id = int(getattr(msg, "id", 0))
                            files_uploaded += 1
                            if not keep_local:
                                to_cleanup.append(att.local_path)
                            continue
                        finally:
                            shutil.rmtree(compressed.parent, ignore_errors=True)
                    # Fallback cleanly to 'link' if ffmpeg unavailable or video too long to fit under limit
                    effective_mode = "link"
                else:
                    effective_mode = large_file_mode

                if effective_mode == "split":
                    msg_id = await self._send_split_file(
                        channel=channel,
                        webhook=webhook,
                        payload=payload,
                        att=att,
                        chunk_bytes=limit,
                    )
                    if first_message_id == 0:
                        first_message_id = msg_id
                    files_split += 1
                    if not keep_local:
                        to_cleanup.append(att.local_path)
                elif effective_mode == "link" and self.file_server is not None:
                    rec = await self.db.register_download(
                        route_id=route_id,
                        tg_peer_id=payload.tg_peer_id,
                        tg_message_id=att.message_id,
                        discord_channel_id=channel_id,
                        filename=att.filename,
                        local_path=str(att.local_path),
                        size_bytes=att.size_bytes,
                        sha256=att.sha256,
                        mime_type=att.mime_type,
                        ttl_hours=self.settings.file_server_link_ttl_hours,
                    )
                    url = self.file_server.build_url(rec.token, rec.filename, rec.expires_at)
                    stream_url = (
                        self.file_server.build_stream_url(rec.token, rec.filename, rec.expires_at)
                        if self._is_video_attachment(att)
                        else None
                    )
                    emb = self._build_large_file_embed(
                        payload=payload,
                        att=att,
                        download_url=url,
                        stream_url=stream_url,
                        expires_at=rec.expires_at,
                    )
                    msg = await self._send_message(
                        channel=channel,
                        webhook=webhook,
                        webhook_name=payload.tg_title,
                        embed=emb,
                    )
                    if first_message_id == 0:
                        first_message_id = int(getattr(msg, "id", 0))
                    files_linked += 1
                else:
                    # Fallback 'meta' mode (or file_server disabled)
                    emb = self._build_large_file_embed(
                        payload=payload,
                        att=att,
                        download_url=None,
                        stream_url=None,
                        expires_at=0,
                    )
                    msg = await self._send_message(
                        channel=channel,
                        webhook=webhook,
                        webhook_name=payload.tg_title,
                        embed=emb,
                    )
                    if first_message_id == 0:
                        first_message_id = int(getattr(msg, "id", 0))
                    files_linked += 1

        except Exception as exc:
            return DispatchResult(ok=False, error=str(exc))
        finally:
            for p in to_cleanup:
                p.unlink(missing_ok=True)

        return DispatchResult(
            ok=True,
            discord_message_id=first_message_id,
            files_uploaded=files_uploaded,
            files_linked=files_linked,
            files_split=files_split,
        )

    @staticmethod
    def _pack_batches(
        items: list[DownloadedAttachment], max_batch_bytes: int
    ) -> list[list[DownloadedAttachment]]:
        batches: list[list[DownloadedAttachment]] = []
        current: list[DownloadedAttachment] = []
        current_size = 0
        for att in items:
            if current and (len(current) >= 10 or current_size + att.size_bytes > max_batch_bytes):
                batches.append(current)
                current = []
                current_size = 0
            current.append(att)
            current_size += att.size_bytes
        if current:
            batches.append(current)
        return batches

    @staticmethod
    def _build_header_embed(
        *,
        payload: SyncPayload,
        description: str,
        skipped_files: list[DownloadedAttachment],
    ) -> discord.Embed:
        embed = discord.Embed(
            description=description or None,
            color=discord.Color.from_rgb(38, 165, 228),
            timestamp=dt.datetime.fromtimestamp(payload.timestamp, tz=dt.timezone.utc),
        )
        embed.set_author(name=f"Telegram • {payload.sender_name}", url=payload.post_url)
        footer_source = f"@{payload.tg_username}" if payload.tg_username else str(payload.tg_peer_id)
        embed.set_footer(text=f"TG #{payload.primary_message_id} • {footer_source}")

        if skipped_files:
            lines = [
                f"• `{a.filename}` ({format_bytes(a.size_bytes)}) — {a.skipped_reason}"
                for a in skipped_files[:8]
            ]
            embed.add_field(
                name="Media dilewati",
                value="\n".join(lines)[:1024],
                inline=False,
            )
        return embed

    @staticmethod
    def _is_video_attachment(att: DownloadedAttachment) -> bool:
        if (att.mime_type or "").lower().startswith("video/"):
            return True
        return Path(att.filename).suffix.lower() in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}

    @staticmethod
    def _compress_video_sync(source: Path, target_bytes: int) -> Path | None:
        ffmpeg_bin = shutil.which("ffmpeg")
        ffprobe_bin = shutil.which("ffprobe")
        if not ffmpeg_bin or not ffprobe_bin:
            return None

        probe = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(source),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        try:
            duration = float((probe.stdout or "").strip())
        except ValueError:
            return None
        if duration <= 0:
            return None

        # Target 92% of budget to leave MP4 container headroom
        total_kbps = int(((target_bytes * 0.92) * 8) / duration / 1000)
        audio_kbps = 96 if total_kbps >= 350 else 64
        video_kbps = total_kbps - audio_kbps
        # Don't produce unwatchable potato video (< 180 kbps); fallback to signed link instead
        if video_kbps < 180:
            return None

        tmp_dir = Path(tempfile.mkdtemp(prefix="telecord_vid_"))
        out_path = tmp_dir / f"{source.stem}.mp4"
        cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(source),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-b:v",
            f"{video_kbps}k",
            "-maxrate",
            f"{int(video_kbps * 1.15)}k",
            "-bufsize",
            f"{video_kbps * 2}k",
            "-vf",
            "scale='min(1280,iw)':-2",
            "-c:a",
            "aac",
            "-b:a",
            f"{audio_kbps}k",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, timeout=600, check=False)
        if res.returncode != 0 or not out_path.is_file() or out_path.stat().st_size > target_bytes:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return None
        return out_path

    async def _try_compress_video(self, source: Path, target_bytes: int) -> Path | None:
        try:
            return await asyncio.to_thread(self._compress_video_sync, source, target_bytes)
        except Exception as exc:
            log.warning("FFmpeg compress skipped for %s: %s", source.name, exc)
            return None

    @staticmethod
    def _build_large_file_embed(
        *,
        payload: SyncPayload,
        att: DownloadedAttachment,
        download_url: str | None,
        stream_url: str | None = None,
        expires_at: int = 0,
    ) -> discord.Embed:
        icon = "🎬" if (att.mime_type or "").startswith("video/") else "📦"
        embed = discord.Embed(
            title=f"{icon} {att.filename}",
            color=discord.Color.gold(),
            timestamp=dt.datetime.fromtimestamp(payload.timestamp, tz=dt.timezone.utc),
        )
        embed.set_author(name=f"Telegram • {payload.sender_name}", url=payload.post_url)
        embed.add_field(name="Ukuran", value=format_bytes(att.size_bytes), inline=True)
        embed.add_field(name="MIME", value=f"`{att.mime_type}`", inline=True)
        if att.sha256:
            embed.add_field(name="SHA-256", value=f"`{att.sha256[:16]}...`", inline=True)

        if download_url:
            exp_text = f"<t:{expires_at}:R>" if expires_at > 0 else "Permanen"
            links = []
            if stream_url:
                links.append(f"▶ [Play / Stream Video]({stream_url})")
            links.append(f"⬇️ [Download `{att.filename}`]({download_url})")
            embed.add_field(
                name="Akses File",
                value="\n".join(links) + f"\nBerlaku: {exp_text}",
                inline=False,
            )
        if att.local_path:
            embed.add_field(name="Saved Path", value=f"`{att.local_path}`", inline=False)
        embed.set_footer(text=f"TG #{att.message_id} • Melebihi batas upload Discord")
        return embed

    async def _send_split_file(
        self,
        *,
        channel: Any,
        webhook: discord.Webhook | None,
        payload: SyncPayload,
        att: DownloadedAttachment,
        chunk_bytes: int,
    ) -> int:
        assert att.local_path is not None
        tmp_dir = Path(tempfile.mkdtemp(prefix="telecord_split_"))
        first_id = 0
        try:
            parts = await asyncio.to_thread(
                split_file_chunks, att.local_path, chunk_bytes, tmp_dir
            )
            total = len(parts)
            info_embed = discord.Embed(
                title=f"🧩 Split Archive: {att.filename} ({total} parts)",
                description=(
                    f"Ukuran asli: **{format_bytes(att.size_bytes)}**\n"
                    f"SHA-256: `{att.sha256}`\n"
                    f"Gabung (Windows): `copy /b \"{att.filename}.part*\" \"{att.filename}\"`\n"
                    f"Gabung (Linux/macOS): `cat \"{att.filename}.part\"* > \"{att.filename}\"`"
                ),
                color=discord.Color.orange(),
            )
            info_embed.set_author(name=f"Telegram • {payload.sender_name}", url=payload.post_url)
            intro = await self._send_message(
                channel=channel,
                webhook=webhook,
                webhook_name=payload.tg_title,
                embed=info_embed,
            )
            first_id = int(getattr(intro, "id", 0))

            for idx, part_path in enumerate(parts, start=1):
                msg = await self._send_message(
                    channel=channel,
                    webhook=webhook,
                    webhook_name=payload.tg_title,
                    content=f"Part **{idx}/{total}** — `{part_path.name}`",
                    files=[discord.File(str(part_path), filename=part_path.name)],
                )
                if first_id == 0:
                    first_id = int(getattr(msg, "id", 0))
            return first_id
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    async def _get_or_create_webhook(self, channel: Any) -> discord.Webhook | None:
        cid = int(getattr(channel, "id", 0))
        if cid in self._webhook_cache:
            return self._webhook_cache[cid]
        if not hasattr(channel, "webhooks"):
            return None
        try:
            existing = await channel.webhooks()
            for wh in existing:
                if wh.name == "TeleCord Sync":
                    self._webhook_cache[cid] = wh
                    return wh
            created = await channel.create_webhook(name="TeleCord Sync")
            self._webhook_cache[cid] = created
            return created
        except Exception as exc:
            log.debug("Webhook unavailable on channel %s (%s); falling back to bot send.", cid, exc)
            return None

    @staticmethod
    async def _send_message(
        *,
        channel: Any,
        webhook: discord.Webhook | None,
        webhook_name: str,
        content: str | None = None,
        embed: discord.Embed | None = None,
        files: list[discord.File] | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {}
        if content:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if files:
            kwargs["files"] = files

        if webhook is not None:
            kwargs["username"] = (webhook_name or "Telegram")[:80]
            kwargs["wait"] = True
            return await webhook.send(**kwargs)
        return await channel.send(**kwargs)
