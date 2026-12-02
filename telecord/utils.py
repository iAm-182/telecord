from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

_INVALID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


@dataclass(frozen=True, slots=True)
class ParsedTelegramLink:
    chat_ref: str | int
    message_id: int
    is_private: bool
    raw_url: str


def sanitize_filename(name: str, fallback: str = "file.bin", max_len: int = 120) -> str:
    cleaned = _INVALID_CHARS_RE.sub("_", (name or "").strip())
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback

    p = Path(cleaned)
    stem = p.stem.strip(" .") or "file"
    suffix = p.suffix[:20]

    if stem.upper() in _WINDOWS_RESERVED:
        stem = f"_{stem}"

    max_stem = max(8, max_len - len(suffix))
    if len(stem) > max_stem:
        stem = stem[:max_stem].rstrip(" .")

    result = f"{stem}{suffix}"
    return result or fallback


def sanitize_dirname(name: str, fallback: str = "channel") -> str:
    cleaned = _INVALID_CHARS_RE.sub("_", (name or "").strip())
    cleaned = re.sub(r"[^\w\-. ]+", "_", cleaned)
    cleaned = _WHITESPACE_RE.sub("_", cleaned).strip(" ._")
    if not cleaned or cleaned.upper() in _WINDOWS_RESERVED:
        return fallback
    return cleaned[:64]


def format_bytes(num_bytes: int) -> str:
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{int(num_bytes)} B"


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def split_file_chunks(
    source: Path,
    max_chunk_bytes: int,
    out_dir: Path | None = None,
) -> list[Path]:
    if max_chunk_bytes <= 0:
        raise ValueError("max_chunk_bytes must be > 0")
    target_dir = out_dir or source.parent
    target_dir.mkdir(parents=True, exist_ok=True)

    parts: list[Path] = []
    index = 1
    with source.open("rb") as src:
        while True:
            data = src.read(max_chunk_bytes)
            if not data:
                break
            part_path = target_dir / f"{source.name}.part{index:03d}"
            with part_path.open("wb") as dst:
                dst.write(data)
            parts.append(part_path)
            index += 1
    return parts


def parse_telegram_link(link: str) -> ParsedTelegramLink | None:
    raw = (link or "").strip()
    if not raw:
        return None
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw.lstrip("/")

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host not in {"t.me", "telegram.me", "telegram.dog"}:
        return None

    segments = [seg for seg in parsed.path.split("/") if seg]
    if len(segments) < 2:
        return None

    # Private channel/supergroup links:
    #   https://t.me/c/<internal_id>/<msg_id>
    #   https://t.me/c/<internal_id>/<topic_id>/<msg_id>
    if segments[0] == "c":
        if len(segments) < 3:
            return None
        if not segments[1].isdigit() or not segments[-1].isdigit():
            return None
        peer_id = int(f"-100{segments[1]}")
        msg_id = int(segments[-1])
        return ParsedTelegramLink(
            chat_ref=peer_id,
            message_id=msg_id,
            is_private=True,
            raw_url=raw,
        )

    # Public channel/group links:
    #   https://t.me/<username>/<msg_id>
    #   https://t.me/<username>/<topic_id>/<msg_id>
    if segments[0].startswith("+") or segments[0] == "joinchat":
        return None
    if not segments[-1].isdigit():
        return None

    username = segments[0].lstrip("@")
    msg_id = int(segments[-1])
    return ParsedTelegramLink(
        chat_ref=username,
        message_id=msg_id,
        is_private=False,
        raw_url=raw,
    )


def build_telegram_post_url(
    username: str | None,
    peer_id: int,
    message_id: int,
) -> str:
    if username:
        return f"https://t.me/{username.lstrip('@')}/{message_id}"
    peer_str = str(peer_id)
    if peer_str.startswith("-100"):
        internal_id = peer_str[4:]
        return f"https://t.me/c/{internal_id}/{message_id}"
    return f"https://t.me/c/{abs(peer_id)}/{message_id}"


def split_discord_text(text: str, limit: int = 1950) -> list[str]:
    content = (text or "").strip()
    if not content:
        return []
    if len(content) <= limit:
        return [content]

    chunks: list[str] = []
    remaining = content
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < int(limit * 0.4):
            cut = remaining.rfind(" ", 0, limit)
        if cut < int(limit * 0.2):
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def normalize_allowed_exts(raw: str | None) -> str:
    if not raw:
        return "*"
    cleaned = raw.strip()
    if not cleaned or cleaned == "*":
        return "*"
    exts: list[str] = []
    seen: set[str] = set()
    for token in cleaned.replace(";", ",").replace(" ", ",").split(","):
        tok = token.strip().lower()
        if not tok:
            continue
        if tok == "*":
            return "*"
        if not tok.startswith("."):
            tok = "." + tok
        if tok not in seen:
            seen.add(tok)
            exts.append(tok)
    return ",".join(exts) if exts else "*"


def extension_allowed(filename: str, allowed_exts: str) -> bool:
    normalized = normalize_allowed_exts(allowed_exts)
    if normalized == "*":
        return True
    allowed = set(normalized.split(","))
    suffix = Path(filename).suffix.lower()
    return suffix in allowed
