from __future__ import annotations

import asyncio
import datetime as dt
import io
import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from .config import VIDEO_EXTENSIONS, Settings
from .db import Database
from .dispatcher import DiscordDispatcher
from .file_server import SignedFileServer
from .telegram_bridge import TelegramBridge
from .utils import format_bytes, normalize_allowed_exts, split_discord_text

log = logging.getLogger("telecord.discord")


def _check_admin(interaction: discord.Interaction, settings: Settings) -> bool:
    user = interaction.user
    if user.id in settings.admin_user_ids:
        return True
    if isinstance(user, discord.Member):
        if user.guild_permissions.administrator:
            return True
        if settings.admin_role_ids and any(r.id in settings.admin_role_ids for r in user.roles):
            return True
    return False


def _parse_hex_color(raw: str | None) -> discord.Color:
    if not raw:
        return discord.Color.blurple()
    cleaned = raw.strip().lstrip("#")
    try:
        return discord.Color(int(cleaned, 16))
    except ValueError:
        return discord.Color.blurple()


class TeleCordBot(commands.Bot):
    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        file_server: SignedFileServer | None,
    ) -> None:
        intents = discord.Intents.default()
        intents.guilds = True
        intents.members = True
        intents.message_content = True

        super().__init__(
            command_prefix=settings.command_prefix,
            intents=intents,
            help_command=None,
        )
        self.settings = settings
        self.db = db
        self.file_server = file_server
        self.dispatcher = DiscordDispatcher(
            bot=self,
            db=db,
            settings=settings,
            file_server=file_server,
        )
        self.tg_bridge: TelegramBridge | None = None
        self._initial_routes_seeded = False

    async def setup_hook(self) -> None:
        self.tree.add_command(ChannelGroup(self))
        self.tree.add_command(DmGroup(self))
        self.tree.add_command(SyncGroup(self))

        @self.tree.error
        async def on_app_command_error(
            interaction: discord.Interaction, error: app_commands.AppCommandError
        ) -> None:
            orig = getattr(error, "original", error)
            msg = f"❌ Error: `{orig}`"
            log.error("Slash command error in /%s: %s", interaction.command, orig)
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
            except Exception:
                pass

        if self.settings.discord_guild_id:
            guild_obj = discord.Object(id=self.settings.discord_guild_id)
            self.tree.copy_global_to(guild=guild_obj)
            synced = await self.tree.sync(guild=guild_obj)
            log.info(
                "Synced %d slash command groups to guild %s",
                len(synced),
                self.settings.discord_guild_id,
            )
        else:
            synced = await self.tree.sync()
            log.info("Synced %d global slash command groups", len(synced))

    async def on_ready(self) -> None:
        assert self.user is not None
        log.info(
            "Discord bot online as %s (id=%s) in %d guild(s)",
            self.user,
            self.user.id,
            len(self.guilds),
        )
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching,
                name="Telegram ↔ Discord Sync",
            )
        )
        if not self._initial_routes_seeded:
            self._initial_routes_seeded = True
            await self._seed_initial_routes()

    async def _seed_initial_routes(self) -> None:
        if not self.settings.initial_routes or self.tg_bridge is None or not self.tg_bridge.is_ready:
            return
        existing = {
            (r.tg_peer_id, r.discord_channel_id)
            for r in await self.db.list_routes(enabled_only=False)
        }
        for tg_src, dc_channel_id in self.settings.initial_routes:
            try:
                dc_chan = self.get_channel(dc_channel_id) or await self.fetch_channel(dc_channel_id)
                guild_id = int(getattr(getattr(dc_chan, "guild", None), "id", 0))
                info = await self.tg_bridge.resolve_source(tg_src)
                if (info.peer_id, dc_channel_id) in existing:
                    continue
                await self.db.upsert_route(
                    tg_peer_id=info.peer_id,
                    tg_source=tg_src,
                    tg_title=info.title,
                    tg_username=info.username,
                    discord_guild_id=guild_id,
                    discord_channel_id=dc_channel_id,
                    large_file_mode=self.settings.default_large_file_mode,
                    max_download_mb=self.settings.default_max_download_mb,
                    keep_local=self.settings.default_keep_local,
                )
                existing.add((info.peer_id, dc_channel_id))
                log.info("Seeded INITIAL_ROUTES: %s (%s) -> #%s", info.title, info.peer_id, dc_channel_id)
            except Exception as exc:
                log.warning("Failed seeding route %s=%s: %s", tg_src, dc_channel_id, exc)
        await self.tg_bridge.reload_routes()


# ==============================================================================
# /channel — Discord Channel Access, Reading, Messaging & Mirroring
# ==============================================================================


class ChannelGroup(app_commands.Group):
    def __init__(self, bot: TeleCordBot) -> None:
        super().__init__(name="channel", description="Akses, baca, kirim, dan kelola channel Discord")
        self.bot = bot

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _check_admin(interaction, self.bot.settings):
            return True
        await interaction.response.send_message(
            "⛔ Akses ditolak. Butuh permission Administrator atau terdaftar di `ADMIN_USER_IDS`/`ADMIN_ROLE_IDS`.",
            ephemeral=True,
        )
        return False

    @app_commands.command(name="list", description="Daftar semua channel yang bisa diakses bot di server ini")
    @app_commands.describe(category="Filter berdasarkan kategori (opsional)", include_voice="Sertakan voice channel")
    async def list_channels(
        self,
        interaction: discord.Interaction,
        category: discord.CategoryChannel | None = None,
        include_voice: bool = False,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Perintah ini hanya untuk di dalam server.", ephemeral=True)
            return

        me = interaction.guild.me
        lines: list[str] = []
        for ch in interaction.guild.channels:
            if isinstance(ch, discord.CategoryChannel):
                continue
            if not include_voice and isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
                continue
            if category and ch.category_id != category.id:
                continue
            perms = ch.permissions_for(me) if me else None
            can_read = "✅" if (perms and perms.view_channel and perms.read_message_history) else "❌"
            can_send = "✅" if (perms and perms.send_messages) else "❌"
            cat_name = ch.category.name if ch.category else "No Category"
            lines.append(f"`{ch.id}` | {ch.mention} ({cat_name}) — R:{can_read} W:{can_send}")

        if not lines:
            await interaction.response.send_message("Tidak ada channel ditemukan.", ephemeral=True)
            return

        body = "\n".join(lines)
        chunks = split_discord_text(body, limit=3900)
        embed = discord.Embed(
            title=f"📂 Daftar Channel ({len(lines)})",
            description=chunks[0],
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="info", description="Lihat detail metadata, izin bot, dan limit upload sebuah channel")
    async def channel_info(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        me = channel.guild.me
        perms = channel.permissions_for(me)
        pins = await channel.pins() if perms.read_message_history else []
        limit_mb = channel.guild.filesize_limit / (1024 * 1024)

        embed = discord.Embed(
            title=f"# {channel.name}",
            description=channel.topic or "_Tidak ada topic_",
            color=discord.Color.teal(),
        )
        embed.add_field(name="Channel ID", value=f"`{channel.id}`", inline=True)
        embed.add_field(name="Kategori", value=channel.category.name if channel.category else "-", inline=True)
        embed.add_field(name="Slowmode", value=f"{channel.slowmode_delay}s", inline=True)
        embed.add_field(name="Max Upload Server", value=f"{limit_mb:.1f} MB", inline=True)
        embed.add_field(name="Pinned Messages", value=str(len(pins)), inline=True)
        embed.add_field(name="NSFW", value="Ya" if channel.nsfw else "Tidak", inline=True)
        embed.add_field(
            name="Izin Bot",
            value=(
                f"View: {'✅' if perms.view_channel else '❌'} | "
                f"Read: {'✅' if perms.read_message_history else '❌'} | "
                f"Send: {'✅' if perms.send_messages else '❌'} | "
                f"Attach: {'✅' if perms.attach_files else '❌'} | "
                f"Embed: {'✅' if perms.embed_links else '❌'} | "
                f"Webhook: {'✅' if perms.manage_webhooks else '❌'}"
            ),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="read", description="Baca pesan terbaru + lampiran dari sebuah channel")
    @app_commands.describe(channel="Channel target", limit="Jumlah pesan (1-25, default 10)")
    async def read_messages(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        limit: app_commands.Range[int, 1, 25] = 10,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        perms = channel.permissions_for(channel.guild.me)
        if not (perms.view_channel and perms.read_message_history):
            await interaction.followup.send(f"⛔ Bot tidak punya izin baca di {channel.mention}.", ephemeral=True)
            return

        rows: list[str] = []
        async for msg in channel.history(limit=limit):
            ts = int(msg.created_at.timestamp())
            snippet = (msg.content or "").replace("\n", " ").strip()
            if len(snippet) > 140:
                snippet = snippet[:137] + "..."
            att_info = ""
            if msg.attachments:
                names = ", ".join(a.filename for a in msg.attachments[:3])
                att_info = f" 📎[{names}]"
            if not snippet and msg.embeds:
                snippet = f"[Embed: {msg.embeds[0].title or 'tanpa judul'}]"
            rows.append(f"`{msg.id}` <t:{ts}:t> **{msg.author.display_name}**: {snippet or '(kosong)'}{att_info}")

        if not rows:
            await interaction.followup.send(f"Channel {channel.mention} belum punya pesan.", ephemeral=True)
            return

        rows.reverse()
        embed = discord.Embed(
            title=f"📜 {len(rows)} Pesan Terakhir di #{channel.name}",
            description=split_discord_text("\n".join(rows), limit=3900)[0],
            color=discord.Color.blurple(),
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="send", description="Kirim pesan teks / embed + lampiran ke channel tertentu")
    @app_commands.describe(
        channel="Channel tujuan",
        message="Isi pesan (gunakan \\n untuk baris baru)",
        embed_title="Isi untuk mengirim sebagai Embed berwarna (opsional)",
        color_hex="Warna hex embed, misal #26A5E4 (opsional)",
        attachment="File lampiran (opsional)",
    )
    async def send_message(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        message: str,
        embed_title: str | None = None,
        color_hex: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        text = message.replace("\\n", "\n")

        files: list[discord.File] = []
        if attachment is not None:
            data = await attachment.read()
            files.append(discord.File(io.BytesIO(data), filename=attachment.filename))

        if embed_title:
            embed = discord.Embed(
                title=embed_title,
                description=text[:4096],
                color=_parse_hex_color(color_hex),
                timestamp=dt.datetime.now(dt.timezone.utc),
            )
            sent = await channel.send(embed=embed, files=files)
        else:
            chunks = split_discord_text(text, limit=1990)
            sent = await channel.send(content=chunks[0], files=files)
            for extra in chunks[1:]:
                await channel.send(content=extra)

        await interaction.followup.send(
            f"✅ Terkirim ke {channel.mention} — [Jump to Message]({sent.jump_url})",
            ephemeral=True,
        )

    @app_commands.command(name="purge", description="Hapus pesan terbaru di channel (opsional filter member)")
    @app_commands.describe(channel="Channel target", limit="Jumlah pesan (1-100)", member="Hanya hapus pesan member ini")
    async def purge_messages(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        limit: app_commands.Range[int, 1, 100],
        member: discord.Member | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        check = (lambda m: m.author.id == member.id) if member else (lambda _m: True)
        deleted = await channel.purge(limit=limit, check=check)
        await interaction.followup.send(
            f"🧹 Berhasil menghapus **{len(deleted)}** pesan di {channel.mention}.",
            ephemeral=True,
        )

    @app_commands.command(name="mirror", description="Salin/forward pesan + lampiran dari satu channel Discord ke channel lain")
    @app_commands.describe(
        source_channel="Channel asal pesan",
        message_id="ID pesan yang ingin disalin",
        target_channel="Channel tujuan",
    )
    async def mirror_message(
        self,
        interaction: discord.Interaction,
        source_channel: discord.TextChannel,
        message_id: str,
        target_channel: discord.TextChannel,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not message_id.strip().isdigit():
            await interaction.followup.send("❌ `message_id` harus angka.", ephemeral=True)
            return

        src_msg = await source_channel.fetch_message(int(message_id.strip()))
        files: list[discord.File] = []
        for att in src_msg.attachments[:10]:
            data = await att.read()
            files.append(discord.File(io.BytesIO(data), filename=att.filename))

        embed = discord.Embed(
            description=src_msg.content or None,
            color=discord.Color.blue(),
            timestamp=src_msg.created_at,
        )
        embed.set_author(name=f"Mirrored from #{source_channel.name} • {src_msg.author.display_name}", url=src_msg.jump_url)
        sent = await target_channel.send(embed=embed, files=files)
        await interaction.followup.send(
            f"✅ Pesan `{src_msg.id}` berhasil di-mirror ke {target_channel.mention} ([link]({sent.jump_url})).",
            ephemeral=True,
        )


# ==============================================================================
# /dm — Member Messaging (Single DM, Role Broadcast, Member Inspection, Audit)
# ==============================================================================


class DmGroup(app_commands.Group):
    def __init__(self, bot: TeleCordBot) -> None:
        super().__init__(name="dm", description="Kirim DM ke member tertentu atau broadcast berdasarkan role")
        self.bot = bot

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _check_admin(interaction, self.bot.settings):
            return True
        await interaction.response.send_message(
            "⛔ Akses ditolak. Butuh permission Administrator atau terdaftar di `ADMIN_USER_IDS`/`ADMIN_ROLE_IDS`.",
            ephemeral=True,
        )
        return False

    @app_commands.command(name="user", description="Kirim Direct Message (DM) ke satu member")
    @app_commands.describe(
        member="Member tujuan",
        message="Isi pesan (gunakan \\n untuk baris baru)",
        embed_title="Judul embed (opsional)",
        attachment="File lampiran (opsional)",
    )
    async def dm_user(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        message: str,
        embed_title: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if member.bot:
            await interaction.followup.send("⛔ Tidak bisa mengirim DM ke sesama bot.", ephemeral=True)
            return

        text = message.replace("\\n", "\n")
        files: list[discord.File] = []
        if attachment is not None:
            data = await attachment.read()
            files.append(discord.File(io.BytesIO(data), filename=attachment.filename))

        guild_id = interaction.guild_id or 0
        try:
            if embed_title:
                embed = discord.Embed(
                    title=embed_title,
                    description=text[:4096],
                    color=discord.Color.blurple(),
                    timestamp=dt.datetime.now(dt.timezone.utc),
                )
                if interaction.guild:
                    embed.set_footer(text=f"Dari server: {interaction.guild.name}")
                await member.send(embed=embed, files=files)
            else:
                chunks = split_discord_text(text, limit=1990)
                await member.send(content=chunks[0], files=files)
                for extra in chunks[1:]:
                    await member.send(content=extra)

            await self.bot.db.log_dm(
                actor_user_id=interaction.user.id,
                guild_id=guild_id,
                target_user_id=member.id,
                target_name=str(member),
                role_id=None,
                preview=text,
                status="sent",
            )
            await interaction.followup.send(f"✅ DM berhasil terkirim ke {member.mention}.", ephemeral=True)
        except discord.Forbidden as exc:
            await self.bot.db.log_dm(
                actor_user_id=interaction.user.id,
                guild_id=guild_id,
                target_user_id=member.id,
                target_name=str(member),
                role_id=None,
                preview=text,
                status="blocked",
                error=str(exc),
            )
            await interaction.followup.send(
                f"⚠️ Gagal kirim DM ke {member.mention}: user menutup DM dari member server.",
                ephemeral=True,
            )
        except Exception as exc:
            await self.bot.db.log_dm(
                actor_user_id=interaction.user.id,
                guild_id=guild_id,
                target_user_id=member.id,
                target_name=str(member),
                role_id=None,
                preview=text,
                status="error",
                error=str(exc),
            )
            await interaction.followup.send(f"❌ Gagal kirim DM ke {member.mention}: `{exc}`", ephemeral=True)

    @app_commands.command(name="role", description="Broadcast DM ke semua member dengan role tertentu (rate-limited)")
    @app_commands.describe(
        role="Role target",
        message="Isi pesan (gunakan \\n untuk baris baru)",
        embed_title="Judul embed (opsional)",
        delay_sec="Jeda antar DM dalam detik (0.5 - 10.0, default 1.2)",
        attachment="Lampiran file (opsional)",
    )
    async def dm_role(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        message: str,
        embed_title: str | None = None,
        delay_sec: app_commands.Range[float, 0.5, 10.0] = 1.2,
        attachment: discord.Attachment | None = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Perintah ini hanya untuk di dalam server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        if not interaction.guild.chunked:
            await interaction.guild.chunk()

        targets = [m for m in role.members if not m.bot]
        if not targets:
            await interaction.followup.send(f"Tidak ada member (non-bot) di role {role.mention}.", ephemeral=True)
            return

        text = message.replace("\\n", "\n")
        raw_attachment: tuple[bytes, str] | None = None
        if attachment is not None:
            raw_attachment = (await attachment.read(), attachment.filename)

        sent_ok = 0
        blocked = 0
        errors = 0

        for idx, member in enumerate(targets):
            files = (
                [discord.File(io.BytesIO(raw_attachment[0]), filename=raw_attachment[1])]
                if raw_attachment
                else []
            )
            try:
                if embed_title:
                    embed = discord.Embed(
                        title=embed_title,
                        description=text[:4096],
                        color=discord.Color.blurple(),
                        timestamp=dt.datetime.now(dt.timezone.utc),
                    )
                    embed.set_footer(text=f"Dari server: {interaction.guild.name} • Role: {role.name}")
                    await member.send(embed=embed, files=files)
                else:
                    chunks = split_discord_text(text, limit=1990)
                    await member.send(content=chunks[0], files=files)
                    for extra in chunks[1:]:
                        await member.send(content=extra)
                sent_ok += 1
                await self.bot.db.log_dm(
                    actor_user_id=interaction.user.id,
                    guild_id=interaction.guild.id,
                    target_user_id=member.id,
                    target_name=str(member),
                    role_id=role.id,
                    preview=text,
                    status="sent",
                )
            except discord.Forbidden as exc:
                blocked += 1
                await self.bot.db.log_dm(
                    actor_user_id=interaction.user.id,
                    guild_id=interaction.guild.id,
                    target_user_id=member.id,
                    target_name=str(member),
                    role_id=role.id,
                    preview=text,
                    status="blocked",
                    error=str(exc),
                )
            except Exception as exc:
                errors += 1
                await self.bot.db.log_dm(
                    actor_user_id=interaction.user.id,
                    guild_id=interaction.guild.id,
                    target_user_id=member.id,
                    target_name=str(member),
                    role_id=role.id,
                    preview=text,
                    status="error",
                    error=str(exc),
                )

            if idx + 1 < len(targets):
                await asyncio.sleep(delay_sec)

        embed = discord.Embed(
            title=f"📨 Ringkasan Broadcast DM — @{role.name}",
            color=discord.Color.green() if errors == 0 else discord.Color.orange(),
        )
        embed.add_field(name="Total Target", value=str(len(targets)), inline=True)
        embed.add_field(name="✅ Terkirim", value=str(sent_ok), inline=True)
        embed.add_field(name="🚫 DM Ditutup", value=str(blocked), inline=True)
        embed.add_field(name="❌ Error", value=str(errors), inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="members", description="Cek daftar member server atau member dalam role tertentu")
    @app_commands.describe(role="Filter role (opsional)", limit="Maks tampilan (1-50, default 25)")
    async def list_members(
        self,
        interaction: discord.Interaction,
        role: discord.Role | None = None,
        limit: app_commands.Range[int, 1, 50] = 25,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Perintah ini hanya untuk di dalam server.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild.chunked:
            await interaction.guild.chunk()

        pool = role.members if role else interaction.guild.members
        humans = [m for m in pool if not m.bot]
        bots = [m for m in pool if m.bot]

        lines = [f"`{m.id}` | {m.mention} ({m.name})" for m in humans[:limit]]
        more = f"\n... dan **{len(humans) - limit}** member lainnya." if len(humans) > limit else ""

        embed = discord.Embed(
            title=f"👥 Member ({role.name if role else interaction.guild.name})",
            description=("\n".join(lines) + more) if lines else "_Kosong_",
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=f"Human: {len(humans)} • Bot: {len(bots)}")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="history", description="Lihat log pengiriman DM terakhir dari database")
    async def dm_history(
        self,
        interaction: discord.Interaction,
        limit: app_commands.Range[int, 1, 25] = 10,
    ) -> None:
        logs = await self.bot.db.list_dm_logs(limit=limit)
        if not logs:
            await interaction.response.send_message("Belum ada riwayat DM.", ephemeral=True)
            return

        icon = {"sent": "✅", "blocked": "🚫", "error": "❌"}
        lines = [
            f"{icon.get(r.status, '•')} <t:{r.created_at}:R> → **{r.target_name}** (`{r.target_user_id}`): {r.preview[:60]}"
            for r in logs
        ]
        embed = discord.Embed(
            title=f"📋 {len(logs)} Riwayat DM Terakhir",
            description="\n".join(lines)[:4000],
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


# ==============================================================================
# /sync — Telegram <-> Discord Channel Mapping, Backfill & Direct Download
# ==============================================================================


class SyncGroup(app_commands.Group):
    def __init__(self, bot: TeleCordBot) -> None:
        super().__init__(name="sync", description="Sinkronisasi & download antar channel Telegram ke Discord")
        self.bot = bot

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _check_admin(interaction, self.bot.settings):
            return True
        await interaction.response.send_message(
            "⛔ Akses ditolak. Butuh permission Administrator atau terdaftar di `ADMIN_USER_IDS`/`ADMIN_ROLE_IDS`.",
            ephemeral=True,
        )
        return False

    def _require_tg(self) -> TelegramBridge:
        if self.bot.tg_bridge is None or not self.bot.tg_bridge.is_ready:
            state = self.bot.tg_bridge.status if self.bot.tg_bridge else "offline"
            raise RuntimeError(
                f"Telegram bridge belum tersambung (status: `{state}`). "
                "Isi `TG_API_ID`/`TG_API_HASH` di `.env` dan jalankan `python -m telecord.tg_login` untuk mode user."
            )
        return self.bot.tg_bridge

    @app_commands.command(name="channels", description="List channel/group Telegram yang diikuti akun terhubung")
    @app_commands.describe(query="Filter nama/username/ID channel Telegram (opsional)")
    async def tg_channels(
        self,
        interaction: discord.Interaction,
        query: str = "",
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        tg = self._require_tg()
        channels = await tg.list_channels(query=query, limit=35)
        if not channels:
            await interaction.followup.send("Tidak ada channel Telegram yang cocok.", ephemeral=True)
            return

        lines = []
        for ch in channels:
            uname = f"`@{ch.username}`" if ch.username else "_private_"
            lines.append(f"`{ch.peer_id}` | {uname} | **{ch.title}** ({ch.entity_type})")

        embed = discord.Embed(
            title=f"📡 Channel Telegram Tersedia ({len(channels)})",
            description=split_discord_text("\n".join(lines), limit=3900)[0],
            color=discord.Color.from_rgb(38, 165, 228),
        )
        embed.set_footer(text="Copy peer_id (-100...) atau @username untuk dipakai di /sync map")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="map", description="Hubungkan channel Telegram ke channel Discord untuk sinkronisasi otomatis")
    @app_commands.describe(
        tg_source="Channel Telegram (@username, link t.me/..., peer_id -100..., atau nama channel)",
        discord_channel="Channel Discord tujuan sinkronisasi",
        video_only="Preset khusus sinkronisasi VIDEO saja (.mp4,.mov,.mkv,.webm,.avi,.m4v)",
        download_media="Download & kirim media/dokumen Telegram (default: True)",
        sync_text="Sinkronkan juga pesan teks/caption (default: True)",
        large_file_mode="Penanganan file/video > limit Discord: compress | link | split | meta",
        allowed_exts="Filter ekstensi file, misal .mp4,.mov atau * untuk semua (diabaikan jika video_only=True)",
        max_download_mb="Batas ukuran file maksimum yang didownload dari Telegram (MB, 0=unlimited)",
        keep_local="Simpan salinan permanen di folder downloads/ lokal (default: True)",
        use_webhook="Gunakan Discord Webhook agar nama pengirim mengikuti nama channel Telegram",
    )
    @app_commands.choices(
        large_file_mode=[
            app_commands.Choice(name="compress (Auto-compress video via FFmpeg agar play inline di Discord)", value="compress"),
            app_commands.Choice(name="link (Signed HTTP Stream + Download link)", value="link"),
            app_commands.Choice(name="split (Auto-pecah .part001/.part002 ke Discord)", value="split"),
            app_commands.Choice(name="meta (Simpan lokal + kirim metadata embed)", value="meta"),
        ]
    )
    async def map_route(
        self,
        interaction: discord.Interaction,
        tg_source: str,
        discord_channel: discord.TextChannel,
        video_only: bool = False,
        download_media: bool = True,
        sync_text: bool = True,
        large_file_mode: app_commands.Choice[str] | None = None,
        allowed_exts: str = "*",
        max_download_mb: app_commands.Range[int, 0, 4096] | None = None,
        keep_local: bool | None = None,
        use_webhook: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        tg = self._require_tg()
        info = await tg.resolve_source(tg_source)

        mode = large_file_mode.value if large_file_mode else self.bot.settings.default_large_file_mode
        max_mb = (
            max_download_mb
            if max_download_mb is not None
            else self.bot.settings.default_max_download_mb
        )
        keep = keep_local if keep_local is not None else self.bot.settings.default_keep_local
        effective_exts = VIDEO_EXTENSIONS if video_only else normalize_allowed_exts(allowed_exts)

        route = await self.bot.db.upsert_route(
            tg_peer_id=info.peer_id,
            tg_source=tg_source,
            tg_title=info.title,
            tg_username=info.username,
            discord_guild_id=discord_channel.guild.id,
            discord_channel_id=discord_channel.id,
            sync_text=sync_text,
            download_media=True if video_only else download_media,
            large_file_mode=mode,
            allowed_exts=effective_exts,
            max_download_mb=max_mb,
            keep_local=keep,
            use_webhook=use_webhook,
            enabled=True,
        )
        await tg.reload_routes()

        embed = discord.Embed(
            title=f"✅ Sync Route #{route.id} Aktif",
            color=discord.Color.green(),
        )
        tg_ref = f"@{route.tg_username}" if route.tg_username else f"`{route.tg_peer_id}`"
        embed.add_field(name="Telegram Source", value=f"**{route.tg_title}** ({tg_ref})", inline=False)
        embed.add_field(name="Discord Target", value=f"{discord_channel.mention} (`{discord_channel.id}`)", inline=False)
        embed.add_field(
            name="Pengaturan",
            value=(
                f"Media: `{route.download_media}` | Text: `{route.sync_text}` | "
                f"Large File: `{route.large_file_mode}`\n"
                f"Ext Filter: `{route.allowed_exts}` | Max DL: `{route.max_download_mb} MB` | "
                f"Keep Local: `{route.keep_local}` | Webhook: `{route.use_webhook}`"
            ),
            inline=False,
        )
        embed.set_footer(text="Real-time listener langsung aktif. Pakai /sync backfill untuk tarik pesan lama.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="routes", description="Tampilkan semua mapping channel Telegram -> Discord")
    async def list_routes(self, interaction: discord.Interaction) -> None:
        routes = await self.bot.db.list_routes(enabled_only=False)
        if not routes:
            await interaction.response.send_message(
                "Belum ada route sinkronisasi. Buat dengan `/sync map`.",
                ephemeral=True,
            )
            return

        lines: list[str] = []
        for r in routes:
            badge = "🟢 ON" if r.enabled else "⏸️ PAUSED"
            tg_ref = f"@{r.tg_username}" if r.tg_username else str(r.tg_peer_id)
            lines.append(
                f"**#{r.id}** [{badge}] **{r.tg_title}** (`{tg_ref}`) → <#{r.discord_channel_id}>\n"
                f"   ↳ mode:`{r.large_file_mode}` ext:`{r.allowed_exts}` max:`{r.max_download_mb}MB` "
                f"local:`{r.keep_local}` synced:`{r.synced_count}`"
            )

        embed = discord.Embed(
            title=f"🔁 Sync Routes ({len(routes)})",
            description=split_discord_text("\n".join(lines), limit=3900)[0],
            color=discord.Color.from_rgb(38, 165, 228),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="toggle", description="Pause atau aktifkan kembali route sinkronisasi")
    async def toggle_route(self, interaction: discord.Interaction, route_id: int) -> None:
        route = await self.bot.db.toggle_route(route_id)
        if not route:
            await interaction.response.send_message(f"❌ Route #{route_id} tidak ditemukan.", ephemeral=True)
            return
        if self.bot.tg_bridge and self.bot.tg_bridge.is_ready:
            await self.bot.tg_bridge.reload_routes()
        state = "🟢 AKTIF" if route.enabled else "⏸️ DIJEDA"
        await interaction.response.send_message(
            f"Route **#{route.id}** (**{route.tg_title}** → <#{route.discord_channel_id}>) sekarang: {state}",
            ephemeral=True,
        )

    @app_commands.command(name="unmap", description="Hapus route sinkronisasi Telegram -> Discord")
    async def unmap_route(self, interaction: discord.Interaction, route_id: int) -> None:
        deleted = await self.bot.db.delete_route(route_id)
        if not deleted:
            await interaction.response.send_message(f"❌ Route #{route_id} tidak ditemukan.", ephemeral=True)
            return
        if self.bot.tg_bridge and self.bot.tg_bridge.is_ready:
            await self.bot.tg_bridge.reload_routes()
        await interaction.response.send_message(f"🗑️ Route **#{route_id}** berhasil dihapus.", ephemeral=True)

    @app_commands.command(name="backfill", description="Tarik & sinkronkan pesan/video lama dari channel Telegram yang sudah di-map")
    @app_commands.describe(
        route_id="ID route (lihat di /sync routes)",
        limit="Jumlah pesan terakhir (0 = SEMUA isi channel, atau 1-5000; default 25)",
        video_only="Hanya sinkronkan pesan yang berisi video (.mp4/.mov/.mkv/.webm)",
    )
    async def backfill(
        self,
        interaction: discord.Interaction,
        route_id: int,
        limit: app_commands.Range[int, 0, 5000] = 25,
        video_only: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        tg = self._require_tg()
        stats = await tg.backfill_route(route_id=route_id, limit=limit, video_only=video_only)
        embed = discord.Embed(
            title=f"⬇️ Backfill Selesai — Route #{route_id}",
            color=discord.Color.green() if stats["errors"] == 0 else discord.Color.orange(),
        )
        embed.add_field(name="Pesan Tersinkron", value=str(stats["synced"]), inline=True)
        embed.add_field(name="File/Video Terkirim", value=str(stats["files"]), inline=True)
        embed.add_field(name="Skip Duplikat", value=str(stats["skipped_dup"]), inline=True)
        embed.add_field(name="Skip Filter", value=str(stats.get("skipped_filtered", 0)), inline=True)
        embed.add_field(name="Error", value=str(stats["errors"]), inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="download", description="Download file/album langsung dari link post Telegram (t.me/...) ke Discord")
    @app_commands.describe(
        tg_link="Link pesan Telegram (https://t.me/channel/123 atau https://t.me/c/123456/789)",
        discord_channel="Channel Discord tujuan (default: channel ini)",
        large_file_mode="Penanganan file/video > limit Discord: compress | link | split | meta",
        keep_local="Simpan salinan di folder downloads/ lokal",
    )
    @app_commands.choices(
        large_file_mode=[
            app_commands.Choice(name="compress (Auto-compress video via FFmpeg)", value="compress"),
            app_commands.Choice(name="link (Signed HTTP Stream + Download link)", value="link"),
            app_commands.Choice(name="split (Auto-pecah .part001/.part002)", value="split"),
            app_commands.Choice(name="meta (Simpan lokal + metadata)", value="meta"),
        ]
    )
    async def download_link(
        self,
        interaction: discord.Interaction,
        tg_link: str,
        discord_channel: discord.TextChannel | None = None,
        large_file_mode: app_commands.Choice[str] | None = None,
        keep_local: bool | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        tg = self._require_tg()

        target_channel_id = (
            discord_channel.id if discord_channel else (interaction.channel_id or 0)
        )
        if not target_channel_id:
            await interaction.followup.send("❌ Tentukan `discord_channel` tujuan.", ephemeral=True)
            return

        mode = large_file_mode.value if large_file_mode else self.bot.settings.default_large_file_mode
        keep = keep_local if keep_local is not None else self.bot.settings.default_keep_local

        payload, result = await tg.download_from_link(
            link=tg_link,
            discord_channel_id=target_channel_id,
            large_file_mode=mode,
            keep_local=keep,
        )
        if not result.ok:
            await interaction.followup.send(f"❌ Gagal kirim hasil download: `{result.error}`", ephemeral=True)
            return

        await interaction.followup.send(
            f"✅ Download dari **{payload.tg_title}** (`#{payload.primary_message_id}`) selesai → <#{target_channel_id}>\n"
            f"Upload langsung: **{result.files_uploaded}** | Link/Meta: **{result.files_linked}** | Split: **{result.files_split}**",
            ephemeral=True,
        )

    @app_commands.command(name="status", description="Status live TeleCord Bridge (Discord, Telegram, queue, downloads, file server)")
    async def sync_status(self, interaction: discord.Interaction) -> None:
        stats = await self.bot.db.get_stats()
        tg = self.bot.tg_bridge
        tg_state = tg.status if tg else "offline"
        tg_user = tg.me_label if (tg and tg.me_label) else "-"
        active_dl = tg.active_downloads if tg else 0
        pending = tg.queue_pending if tg else 0

        embed = discord.Embed(
            title="⚡ TeleCord Bridge Status",
            color=discord.Color.green() if tg_state == "connected" else discord.Color.orange(),
            timestamp=dt.datetime.now(dt.timezone.utc),
        )
        embed.add_field(
            name="Discord",
            value=f"Online (`{round(self.bot.latency * 1000)} ms`) • {len(self.bot.guilds)} guild",
            inline=True,
        )
        embed.add_field(
            name="Telegram",
            value=f"`{tg_state}` ({self.bot.settings.tg_mode})\n{tg_user}",
            inline=True,
        )
        embed.add_field(
            name="Routes",
            value=f"{stats['routes_active']} aktif / {stats['routes_total']} total",
            inline=True,
        )
        embed.add_field(
            name="Sync & Downloads",
            value=(
                f"Pesan tersinkron: **{stats['messages_synced']}**\n"
                f"Tracked large files: **{stats['downloads_total']}** ({format_bytes(stats['downloads_bytes'])})\n"
                f"Active DL: **{active_dl}** | Queue: **{pending}**"
            ),
            inline=False,
        )
        embed.add_field(
            name="DM Audit",
            value=f"Terkirim: **{stats['dm_sent']}** | Gagal/Blokir: **{stats['dm_failed']}**",
            inline=True,
        )
        fs_val = (
            f"Aktif → `{self.bot.file_server.public_url}`"
            if self.bot.file_server is not None
            else "Nonaktif"
        )
        embed.add_field(name="File Server", value=fs_val, inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)


def register_prefix_commands(bot: TeleCordBot) -> None:
    @bot.command(name="sync_tree")
    async def sync_tree_cmd(ctx: commands.Context[Any]) -> None:
        is_admin = (
            ctx.author.id in bot.settings.admin_user_ids
            or (isinstance(ctx.author, discord.Member) and ctx.author.guild_permissions.administrator)
        )
        if not is_admin:
            await ctx.reply("⛔ Admin only.")
            return
        if ctx.guild:
            bot.tree.copy_global_to(guild=ctx.guild)
            synced = await bot.tree.sync(guild=ctx.guild)
            await ctx.reply(f"✅ Synced {len(synced)} command groups ke server `{ctx.guild.name}`.")
        else:
            synced = await bot.tree.sync()
            await ctx.reply(f"✅ Synced {len(synced)} global command groups.")
