from __future__ import annotations

import time
from pathlib import Path

import aiohttp
import pytest

from telecord.db import Database
from telecord.file_server import SignedFileServer
from telecord.utils import sha256_file


@pytest.mark.asyncio
async def test_signed_file_server_end_to_end(tmp_path: Path) -> None:
    db = Database(tmp_path / "telecord.db")
    await db.connect()

    payload_file = tmp_path / "release_v1.bin"
    content = b"TELECORD-BINARY-PAYLOAD-" * 200
    payload_file.write_bytes(content)
    digest = sha256_file(payload_file)

    server = SignedFileServer(
        db=db,
        host="127.0.0.1",
        port=0,
        public_url="http://127.0.0.1",
        secret="unit-test-secret-key",
        default_ttl_hours=24,
    )
    await server.start()
    base = f"http://127.0.0.1:{server.bound_port}"
    server.public_url = base

    try:
        rec = await db.register_download(
            route_id=None,
            tg_peer_id=-100999,
            tg_message_id=7,
            discord_channel_id=12345,
            filename="release_v1.bin",
            local_path=str(payload_file),
            size_bytes=len(content),
            sha256=digest,
            ttl_hours=24,
        )

        async with aiohttp.ClientSession() as session:
            # 1. Health endpoint
            async with session.get(f"{base}/health") as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data["ok"] is True
                assert data["downloads_tracked"] == 1

            # 2. Valid signed download (attachment) + stream (inline)
            valid_url = server.build_url(rec.token, rec.filename, rec.expires_at)
            async with session.get(valid_url) as resp:
                assert resp.status == 200
                assert resp.headers.get("X-TeleCord-SHA256") == digest
                assert "attachment;" in (resp.headers.get("Content-Disposition") or "")
                body = await resp.read()
                assert body == content

            stream_url = server.build_stream_url(rec.token, rec.filename, rec.expires_at)
            async with session.get(stream_url) as resp:
                assert resp.status == 200
                assert "inline;" in (resp.headers.get("Content-Disposition") or "")
                assert await resp.read() == content

            # 3. HTTP Range resume check
            async with session.get(valid_url, headers={"Range": "bytes=0-7"}) as resp:
                assert resp.status == 206
                assert await resp.read() == content[:8]

            # 4. Tampered signature -> 403
            bad_url = valid_url[:-4] + "0000"
            async with session.get(bad_url) as resp:
                assert resp.status == 403

            # 5. Expired timestamp with valid signature -> 410
            past_exp = int(time.time()) - 60
            expired_url = server.build_url(rec.token, rec.filename, past_exp)
            async with session.get(expired_url) as resp:
                assert resp.status == 410

            # 6. Missing file on disk -> 404
            payload_file.unlink()
            async with session.get(valid_url) as resp:
                assert resp.status == 404

        updated = await db.get_download(rec.token)
        assert updated is not None and updated.download_count == 3
    finally:
        await server.stop()
        await db.close()
