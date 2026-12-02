from __future__ import annotations

from pathlib import Path

from telecord.utils import (
    build_telegram_post_url,
    extension_allowed,
    format_bytes,
    normalize_allowed_exts,
    parse_telegram_link,
    sanitize_filename,
    sha256_file,
    split_discord_text,
    split_file_chunks,
)


def test_sanitize_filename_windows_safe() -> None:
    assert sanitize_filename('bad<>:"/\\|?*name.pdf') == "bad_________name.pdf"
    assert sanitize_filename("CON.txt") == "_CON.txt"
    long_name = "a" * 200 + ".tar.gz"
    cleaned = sanitize_filename(long_name, max_len=64)
    assert len(cleaned) <= 64
    assert cleaned.endswith(".gz")


def test_parse_telegram_links() -> None:
    pub = parse_telegram_link("https://t.me/my_channel/456?single")
    assert pub is not None
    assert pub.chat_ref == "my_channel"
    assert pub.message_id == 456
    assert pub.is_private is False

    priv = parse_telegram_link("https://t.me/c/1987654321/99")
    assert priv is not None
    assert priv.chat_ref == -1001987654321
    assert priv.message_id == 99
    assert priv.is_private is True

    topic = parse_telegram_link("t.me/c/1987654321/12/345")
    assert topic is not None
    assert topic.chat_ref == -1001987654321
    assert topic.message_id == 345

    assert parse_telegram_link("https://t.me/+invitehash123") is None
    assert parse_telegram_link("https://example.com/foo/123") is None


def test_build_telegram_post_url() -> None:
    assert build_telegram_post_url("chan", -100123456, 77) == "https://t.me/chan/77"
    assert build_telegram_post_url("", -100123456, 77) == "https://t.me/c/123456/77"


def test_split_discord_text_respects_limit() -> None:
    text = ("line of text with words\n" * 120).strip()
    chunks = split_discord_text(text, limit=500)
    assert len(chunks) >= 5
    assert all(len(c) <= 500 for c in chunks)
    assert "line of text" in chunks[0]


def test_split_file_chunks_and_reassemble(tmp_path: Path) -> None:
    src = tmp_path / "archive.bin"
    raw = bytes((i * 31) % 256 for i in range(250_000))
    src.write_bytes(raw)
    original_hash = sha256_file(src)

    out_dir = tmp_path / "parts"
    parts = split_file_chunks(src, max_chunk_bytes=90_000, out_dir=out_dir)
    assert len(parts) == 3
    assert [p.name for p in parts] == [
        "archive.bin.part001",
        "archive.bin.part002",
        "archive.bin.part003",
    ]
    assert all(p.stat().st_size <= 90_000 for p in parts)

    rebuilt = tmp_path / "rebuilt.bin"
    rebuilt.write_bytes(b"".join(p.read_bytes() for p in parts))
    assert sha256_file(rebuilt) == original_hash


def test_extension_filtering() -> None:
    assert normalize_allowed_exts("pdf, .ZIP; mp4") == ".pdf,.zip,.mp4"
    assert extension_allowed("report.PDF", "pdf,zip") is True
    assert extension_allowed("movie.mkv", "pdf,zip") is False
    assert extension_allowed("anything.exe", "*") is True
    assert format_bytes(1536) == "1.50 KB"
