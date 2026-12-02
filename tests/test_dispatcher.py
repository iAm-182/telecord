from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import discord
import pytest

from telecord.config import Settings
from telecord.db import Database
from telecord.discord_bot import ChannelGroup, DmGroup, SyncGroup, TeleCordBot, _check_admin
from telecord.dispatcher import DiscordDispatcher
from telecord.file_server import SignedFileServer
from telecord.models import DownloadedAttachment, SyncPayload
from telecord.utils import sha256_file


class FakeGuild:
    def __init__(self, filesize_limit: int) -> None:
        self.id = 777
        self.filesize_limit = filesize_limit


class FakeSentMessage:
    def __init__(self, mid: int) -> None:
        self.id = mid


class FakeChannel:
    def __init__(self, cid: int, filesize_limit: int) -> None:
        self.id = cid
        self.guild = FakeGuild(filesize_limit)
        self.sent: list[dict[str, Any]] = []
        self._next_id = 1000

    async def send(
        self,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
        files: list[discord.File] | None = None,
    ) -> FakeSentMessage:
        captured_files: list[tuple[str, bytes]] = []
        for f in files or []:
            data = f.fp.read()
            captured_files.append((f.filename, data))
            f.close()
        self._next_id += 1
        self.sent.append(
            {
                "id": self._next_id,
                "content": content,
                "embed": embed,
                "files": captured_files,
            }
        )
        return FakeSentMessage(self._next_id)


class FakeBot:
    def __init__(self, channels: dict[int, FakeChannel]) -> None:
        self._channels = channels

    def get_channel(self, cid: int) -> FakeChannel | None:
        return self._channels.get(cid)

    async def fetch_channel(self, cid: int) -> FakeChannel:
        return self._channels[cid]


@pytest.mark.asyncio
async def test_dispatcher_small_batch_link_split_and_meta(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "downloads",
        discord_max_upload_mb=0,
        file_server_link_ttl_hours=24,
    )
    settings.ensure_directories()

    db = Database(settings.db_path)
    await db.connect()

    # Guild filesize limit = 1.5 MB -> effective_limit = 1.5MB - 256KB = 1,310,720 bytes (~1.25 MB)
    channel = FakeChannel(cid=5555, filesize_limit=int(1.5 * 1024 * 1024))
    fake_bot = FakeBot({5555: channel})

    fs = SignedFileServer(
        db=db,
        host="127.0.0.1",
        port=0,
        public_url="http://127.0.0.1",
        secret="dispatch-test-secret",
        default_ttl_hours=24,
    )
    await fs.start()
    fs.public_url = f"http://127.0.0.1:{fs.bound_port}"

    dispatcher = DiscordDispatcher(
        bot=fake_bot,
        db=db,
        settings=settings,
        file_server=fs,
    )

    try:
        route = await db.upsert_route(
            tg_peer_id=-1008888,
            tg_source="@testchan",
            tg_title="Test TG Channel",
            tg_username="testchan",
            discord_guild_id=777,
            discord_channel_id=5555,
            large_file_mode="link",
            keep_local=False,
        )

        # 1. Album of two 800 KB files -> together 1.6 MB > 1.25 MB effective limit -> must pack into 2 Discord messages!
        f1 = tmp_path / "img1.jpg"
        f2 = tmp_path / "img2.jpg"
        f1.write_bytes(b"A" * 800_000)
        f2.write_bytes(b"B" * 800_000)

        album_payload = SyncPayload(
            tg_peer_id=-1008888,
            tg_title="Test TG Channel",
            tg_username="testchan",
            message_ids=[10, 11],
            primary_message_id=10,
            sender_name="Test TG Channel",
            text="Album release caption",
            post_url="https://t.me/testchan/10",
            timestamp=int(time.time()),
            attachments=[
                DownloadedAttachment(10, "img1.jpg", f1, f1.stat().st_size, "image/jpeg", sha256_file(f1)),
                DownloadedAttachment(11, "img2.jpg", f2, f2.stat().st_size, "image/jpeg", sha256_file(f2)),
            ],
        )
        res_album = await dispatcher.dispatch_for_route(route, album_payload)
        assert res_album.ok is True
        assert res_album.files_uploaded == 2
        assert len(channel.sent) == 2
        assert channel.sent[0]["embed"].description == "Album release caption"
        assert channel.sent[0]["files"][0][0] == "img1.jpg"
        assert channel.sent[1]["files"][0][0] == "img2.jpg"
        # keep_local=False deleted uploaded files
        assert not f1.exists() and not f2.exists()

        # 2. Oversized file (2.6 MB > 1.25 MB) in 'link' mode -> signed HTTP link works end-to-end
        channel.sent.clear()
        big_file = tmp_path / "firmware.zip"
        big_bytes = bytes((i * 17) % 256 for i in range(2_600_000))
        big_file.write_bytes(big_bytes)
        big_sha = sha256_file(big_file)

        big_payload = SyncPayload(
            tg_peer_id=-1008888,
            tg_title="Test TG Channel",
            tg_username="testchan",
            message_ids=[20],
            primary_message_id=20,
            sender_name="Test TG Channel",
            text="",
            post_url="https://t.me/testchan/20",
            timestamp=int(time.time()),
            attachments=[
                DownloadedAttachment(20, "firmware.zip", big_file, len(big_bytes), "application/zip", big_sha)
            ],
        )
        res_link = await dispatcher.dispatch_for_route(route, big_payload)
        assert res_link.ok is True
        assert res_link.files_linked == 1
        assert big_file.exists()  # Must stay on disk in link mode!
        embed = channel.sent[0]["embed"]
        dl_field = next(f for f in embed.fields if f.name == "Akses File")
        url_match = re.search(r"\((http://[^)]+)\)", dl_field.value)
        assert url_match is not None
        async with aiohttp.ClientSession() as sess:
            async with sess.get(url_match.group(1)) as resp:
                assert resp.status == 200
                downloaded = await resp.read()
                assert hashlib.sha256(downloaded).hexdigest() == big_sha

        # 2b. Oversized MP4 video in 'link' mode includes BOTH Play/Stream (/stream/) and Download (/dl/) URLs
        channel.sent.clear()
        big_vid = tmp_path / "clip_hd.mp4"
        big_vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"V" * 2_000_000)
        vid_sha = sha256_file(big_vid)
        vid_payload = SyncPayload(
            tg_peer_id=-1008888,
            tg_title="Test TG Channel",
            tg_username="testchan",
            message_ids=[21],
            primary_message_id=21,
            sender_name="Test TG Channel",
            text="",
            post_url="https://t.me/testchan/21",
            timestamp=int(time.time()),
            attachments=[
                DownloadedAttachment(21, "clip_hd.mp4", big_vid, big_vid.stat().st_size, "video/mp4", vid_sha)
            ],
        )
        res_vid_link = await dispatcher.dispatch_adhoc(5555, vid_payload, "link", True)
        assert res_vid_link.ok is True
        vid_field = next(f for f in channel.sent[0]["embed"].fields if f.name == "Akses File")
        assert "/stream/" in vid_field.value and "/dl/" in vid_field.value

        # 2c. Oversized MP4 video in 'compress' mode gracefully falls back to 'link' if compress returns None
        channel.sent.clear()
        orig_try = dispatcher._try_compress_video

        async def _fake_none(src: Path, budget: int) -> None:
            return None

        dispatcher._try_compress_video = _fake_none  # type: ignore[method-assign]
        try:
            res_fb = await dispatcher.dispatch_adhoc(5555, vid_payload, "compress", True)
            assert res_fb.ok is True and res_fb.files_linked == 1
        finally:
            dispatcher._try_compress_video = orig_try  # type: ignore[method-assign]

        # 3. Same oversized file in 'split' mode -> uploads chunks that reassemble identically
        channel.sent.clear()
        res_split = await dispatcher.dispatch_adhoc(
            discord_channel_id=5555,
            payload=big_payload,
            large_file_mode="split",
            keep_local=True,
        )
        assert res_split.ok is True
        assert res_split.files_split == 1
        # 1 intro embed + 2 parts (2.6 MB / ~1.25 MB = 2 parts + small remainder -> 2 or 3 parts)
        part_messages = [m for m in channel.sent if m["files"]]
        assert len(part_messages) >= 2
        reassembled = b"".join(m["files"][0][1] for m in part_messages)
        assert hashlib.sha256(reassembled).hexdigest() == big_sha
        assert big_file.exists()

        # 4. Meta mode + skipped attachment notice
        channel.sent.clear()
        skip_payload = SyncPayload(
            tg_peer_id=-1008888,
            tg_title="Test TG Channel",
            tg_username="testchan",
            message_ids=[30],
            primary_message_id=30,
            sender_name="Test TG Channel",
            text="Check filter",
            post_url="https://t.me/testchan/30",
            timestamp=int(time.time()),
            attachments=[
                DownloadedAttachment(30, "video.mkv", None, 999999, "video/x-matroska", "", "ekstensi tidak cocok")
            ],
        )
        res_skip = await dispatcher.dispatch_adhoc(5555, skip_payload, "meta", True)
        assert res_skip.ok is True
        assert any(f.name == "Media dilewati" for f in channel.sent[0]["embed"].fields)
    finally:
        await fs.stop()
        await db.close()


@dataclass
class _DummyPerms:
    administrator: bool = False


@dataclass
class _DummyRole:
    id: int


class _DummyMember(discord.Member):  # type: ignore[misc]
    pass


def test_bot_instantiation_and_admin_guard(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "downloads",
        admin_user_ids={42},
        admin_role_ids={99},
    )
    settings.ensure_directories()
    db = Database(settings.db_path)
    bot = TeleCordBot(settings=settings, db=db, file_server=None)
    assert bot.intents.members is True
    assert bot.intents.message_content is True

    class DummyUser:
        def __init__(self, uid: int) -> None:
            self.id = uid

    class DummyInteraction:
        def __init__(self, user: Any) -> None:
            self.user = user

    assert _check_admin(DummyInteraction(DummyUser(42)), settings) is True  # type: ignore[arg-type]
    assert _check_admin(DummyInteraction(DummyUser(100)), settings) is False  # type: ignore[arg-type]

    # Verify every slash command group & parameter annotation serializes cleanly in discord.py 2.x
    bot.tree.add_command(ChannelGroup(bot))
    bot.tree.add_command(DmGroup(bot))
    bot.tree.add_command(SyncGroup(bot))
    cmds = bot.tree.get_commands()
    names = {c.name for c in cmds}
    assert names == {"channel", "dm", "sync"}
    for cmd in cmds:
        payload = cmd.to_dict(bot.tree)
        assert payload["name"] in names
        assert len(payload["options"]) >= 4

    # Verify exact invite permission bitmask (536996864)
    perms = discord.Permissions(536996864)
    assert perms.view_channel is True
    assert perms.send_messages is True
    assert perms.manage_messages is True
    assert perms.embed_links is True
    assert perms.attach_files is True
    assert perms.read_message_history is True
    assert perms.manage_webhooks is True


@pytest.mark.asyncio
async def test_webhook_only_mode_validation_and_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Config allows webhook-only mode when TG credentials + webhook target are present
    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "downloads",
        discord_token="",
        discord_webhook_url="https://discord.com/api/webhooks/12345/fake_token",
        tg_api_id=123456,
        tg_api_hash="abcdef",
    )
    settings.ensure_directories()
    assert settings.validate_for_runtime() == []

    db = Database(settings.db_path)
    await db.connect()

    sent_calls: list[dict[str, Any]] = []

    class FakeWebhook:
        async def send(self, **kwargs: Any) -> FakeSentMessage:
            sent_calls.append(kwargs)
            return FakeSentMessage(8888)

    monkeypatch.setattr(discord.Webhook, "from_url", classmethod(lambda cls, url, session=None: FakeWebhook()))

    dispatcher = DiscordDispatcher(bot=None, db=db, settings=settings, file_server=None)
    try:
        route = await db.upsert_route(
            tg_peer_id=-1004444,
            tg_source="@hookchan",
            tg_title="Hook Source",
            tg_username="hookchan",
            discord_guild_id=1577803219688489030,
            discord_channel_id=1577803220292604019,
            use_webhook=True,
            webhook_url="https://discord.com/api/webhooks/12345/fake_token",
        )
        payload = SyncPayload(
            tg_peer_id=-1004444,
            tg_title="Hook Source",
            tg_username="hookchan",
            message_ids=[5],
            primary_message_id=5,
            sender_name="Hook Source",
            text="Relayed via direct webhook!",
            post_url="https://t.me/hookchan/5",
            timestamp=int(time.time()),
            attachments=[],
        )
        res = await dispatcher.dispatch_for_route(route, payload)
        assert res.ok is True
        assert res.discord_message_id == 8888
        assert len(sent_calls) == 1
        assert sent_calls[0]["username"] == "Hook Source"
        assert sent_calls[0]["wait"] is True
    finally:
        await dispatcher.close()
        await db.close()
