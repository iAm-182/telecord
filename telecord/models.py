from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(slots=True)
class TelegramChannelInfo:
    peer_id: int
    title: str
    username: str
    entity_type: str


@dataclass(slots=True)
class DownloadedAttachment:
    message_id: int
    filename: str
    local_path: Path | None
    size_bytes: int
    mime_type: str = "application/octet-stream"
    sha256: str = ""
    skipped_reason: str = ""


@dataclass(slots=True)
class SyncPayload:
    tg_peer_id: int
    tg_title: str
    tg_username: str
    message_ids: list[int]
    primary_message_id: int
    sender_name: str
    text: str
    post_url: str
    timestamp: int
    attachments: list[DownloadedAttachment] = field(default_factory=list)


@dataclass(slots=True)
class DispatchResult:
    ok: bool
    discord_message_id: int = 0
    files_uploaded: int = 0
    files_linked: int = 0
    files_split: int = 0
    error: str = ""
