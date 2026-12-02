from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telethon.tl.types import (
    Document,
    DocumentAttributeFilename,
    MessageMediaDocument,
    MessageMediaWebPage,
    WebPageEmpty,
)

from telecord.config import Settings
from telecord.db import Database
from telecord.models import DispatchResult, SyncPayload
from telecord.telegram_bridge import TelegramBridge


class _FakeDownloadClient:
    async def download_media(self, message: Any, file: str) -> str:
        target = Path(file)
        target.write_bytes(f"payload-msg-{message.id}".encode("utf-8"))
        return str(target)


def _make_doc_message(
    msg_id: int,
    filename: str,
    size: int = 128,
    text: str = "",
    grouped_id: int | None = None,
) -> Any:
    doc = Document(
        id=msg_id,
        access_hash=1,
        file_reference=b"ref",
        date=dt.datetime.now(dt.timezone.utc),
        mime_type="application/pdf" if filename.endswith(".pdf") else "application/zip",
        size=size,
        dc_id=1,
        attributes=[DocumentAttributeFilename(file_name=filename)],
    )
    media = MessageMediaDocument(document=doc)
    return SimpleNamespace(
        id=msg_id,
        message=text,
        media=media,
        document=doc,
        file=SimpleNamespace(size=size),
        date=dt.datetime.now(dt.timezone.utc),
        post_author="Uploader",
        grouped_id=grouped_id,
    )


@pytest.mark.asyncio
async def test_telegram_bridge_album_batch_filter_and_dedup(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "downloads",
        album_debounce_seconds=0.1,
        max_concurrent_downloads=2,
    )
    settings.ensure_directories()

    db = Database(settings.db_path)
    await db.connect()

    dispatched: list[tuple[int, SyncPayload]] = []

    async def fake_route_dispatch(route: Any, payload: SyncPayload) -> DispatchResult:
        dispatched.append((route.id, payload))
        return DispatchResult(ok=True, discord_message_id=4242, files_uploaded=len(payload.attachments))

    async def fake_adhoc_dispatch(
        channel_id: int, payload: SyncPayload, mode: str, keep: bool
    ) -> DispatchResult:
        return DispatchResult(ok=True, discord_message_id=4343)

    bridge = TelegramBridge(
        settings=settings,
        db=db,
        on_route_payload=fake_route_dispatch,
        on_adhoc_payload=fake_adhoc_dispatch,
    )
    bridge.client = _FakeDownloadClient()  # type: ignore[assignment]
    bridge.status = "connected"

    try:
        # WebPage preview must NOT be treated as downloadable media
        web_msg = SimpleNamespace(media=MessageMediaWebPage(webpage=WebPageEmpty(id=1)))
        assert TelegramBridge._is_downloadable_media(web_msg) is False  # type: ignore[arg-type]

        route = await db.upsert_route(
            tg_peer_id=-1005000,
            tg_source="@releases",
            tg_title="Releases Hub",
            tg_username="releases",
            discord_guild_id=11,
            discord_channel_id=22,
            allowed_exts=".pdf",
            max_download_mb=10,
        )
        assert await bridge.reload_routes() == 1

        chat = SimpleNamespace(title="Releases Hub", username="releases")
        m1 = _make_doc_message(101, "guide.pdf", size=100, text="Release Pack", grouped_id=999)
        m2 = _make_doc_message(102, "ignored.zip", size=100, text="", grouped_id=999)

        # Simulate two separate NewMessage events for the same grouped_id album
        for m in (m1, m2):
            ev = SimpleNamespace(
                chat_id=-1005000,
                message=m,
                get_chat=lambda c=chat: asyncio.sleep(0, result=c),
            )
            await bridge._handle_new_message(ev)  # type: ignore[arg-type]

        # Wait for debounce flush + dispatch
        await asyncio.sleep(0.35)

        assert len(dispatched) == 1
        rid, payload = dispatched[0]
        assert rid == route.id
        assert payload.message_ids == [101, 102]
        assert payload.text == "Release Pack"
        assert len(payload.attachments) == 2

        # guide.pdf downloaded; ignored.zip filtered by allowed_exts='.pdf'
        pdf_att = payload.attachments[0]
        zip_att = payload.attachments[1]
        assert pdf_att.filename == "guide.pdf"
        assert pdf_att.local_path is not None and pdf_att.local_path.is_file()
        assert len(pdf_att.sha256) == 64

        assert zip_att.filename == "ignored.zip"
        assert zip_att.local_path is None
        assert "filter" in zip_att.skipped_reason

        # Re-sending same messages must be deduplicated completely
        await bridge._process_bundle_for_routes(-1005000, chat, [m1, m2], [route])
        assert len(dispatched) == 1
    finally:
        await db.close()
