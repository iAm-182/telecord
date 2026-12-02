from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

LargeFileMode = Literal["link", "split", "meta", "compress"]
TelegramMode = Literal["user", "bot"]

VIDEO_EXTENSIONS = ".mp4,.mov,.mkv,.webm,.avi,.m4v"


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


def _parse_int(value: str | None, default: int = 0) -> int:
    if value is None or value.strip() == "":
        return default
    return int(value.strip())


def _parse_float(value: str | None, default: float = 0.0) -> float:
    if value is None or value.strip() == "":
        return default
    return float(value.strip())


def _parse_int_set(value: str | None) -> set[int]:
    if not value:
        return set()
    result: set[int] = set()
    for part in value.replace(";", ",").split(","):
        cleaned = part.strip()
        if cleaned:
            result.add(int(cleaned))
    return result


def _parse_initial_routes(value: str | None) -> list[tuple[str, int]]:
    if not value:
        return []
    routes: list[tuple[str, int]] = []
    for item in value.split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        tg_src, dc_id = item.split("=", 1)
        tg_src = tg_src.strip()
        dc_id = dc_id.strip()
        if tg_src and dc_id:
            routes.append((tg_src, int(dc_id)))
    return routes


def _parse_webhook_routes(value: str | None) -> list[tuple[str, str]]:
    if not value:
        return []
    routes: list[tuple[str, str]] = []
    for item in value.split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        tg_src, hook_url = item.split("=", 1)
        tg_src = tg_src.strip()
        hook_url = hook_url.strip()
        if tg_src and hook_url.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
            routes.append((tg_src, hook_url))
    return routes


@dataclass(slots=True)
class Settings:
    # Discord
    discord_token: str = ""
    discord_guild_id: int | None = None
    discord_webhook_url: str = ""
    webhook_routes: list[tuple[str, str]] = field(default_factory=list)
    admin_user_ids: set[int] = field(default_factory=set)
    admin_role_ids: set[int] = field(default_factory=set)
    command_prefix: str = "!"
    discord_max_upload_mb: int = 0

    # Telegram
    tg_api_id: int = 0
    tg_api_hash: str = ""
    tg_mode: TelegramMode = "user"
    tg_phone: str = ""
    tg_bot_token: str = ""
    tg_string_session: str = ""
    tg_session_name: str = "telecord_tg"
    initial_routes: list[tuple[str, int]] = field(default_factory=list)

    # Storage & Sync
    data_dir: Path = Path("./data")
    download_dir: Path = Path("./downloads")
    max_concurrent_downloads: int = 3
    album_debounce_seconds: float = 1.8
    default_large_file_mode: LargeFileMode = "link"
    default_max_download_mb: int = 500
    default_keep_local: bool = True

    # Built-in File Server
    file_server_enabled: bool = True
    file_server_host: str = "0.0.0.0"
    file_server_port: int = 8765
    file_server_public_url: str = "http://127.0.0.1:8765"
    file_server_secret: str = ""
    file_server_link_ttl_hours: int = 168

    # Logging
    log_level: str = "INFO"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "telecord.db"

    @property
    def tg_session_path(self) -> Path:
        return self.data_dir / self.tg_session_name

    @property
    def has_discord_bot(self) -> bool:
        return bool(self.discord_token) and self.discord_token != "your_discord_bot_token_here"

    @property
    def has_webhook_target(self) -> bool:
        return bool(self.discord_webhook_url or self.webhook_routes)

    @property
    def telegram_configured(self) -> bool:
        if self.tg_api_id <= 0 or not self.tg_api_hash:
            return False
        if self.tg_mode == "bot":
            return bool(self.tg_bot_token)
        return True

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.download_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> Settings:
        if env_file is not None:
            load_dotenv(env_file, override=True)
        else:
            load_dotenv(override=False)

        guild_raw = os.getenv("DISCORD_GUILD_ID", "").strip()
        guild_id = int(guild_raw) if guild_raw else None

        tg_mode_raw = os.getenv("TG_MODE", "user").strip().lower()
        tg_mode: TelegramMode = "bot" if tg_mode_raw == "bot" else "user"

        lfm_raw = os.getenv("DEFAULT_LARGE_FILE_MODE", "link").strip().lower()
        large_file_mode: LargeFileMode = (
            lfm_raw if lfm_raw in {"link", "split", "meta", "compress"} else "link"  # type: ignore[assignment]
        )

        secret = os.getenv("FILE_SERVER_SECRET", "").strip()

        settings = cls(
            discord_token=os.getenv("DISCORD_TOKEN", "").strip(),
            discord_guild_id=guild_id,
            discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
            webhook_routes=_parse_webhook_routes(os.getenv("WEBHOOK_ROUTES")),
            admin_user_ids=_parse_int_set(os.getenv("ADMIN_USER_IDS")),
            admin_role_ids=_parse_int_set(os.getenv("ADMIN_ROLE_IDS")),
            command_prefix=os.getenv("COMMAND_PREFIX", "!").strip() or "!",
            discord_max_upload_mb=max(0, _parse_int(os.getenv("DISCORD_MAX_UPLOAD_MB"), 0)),
            tg_api_id=_parse_int(os.getenv("TG_API_ID"), 0),
            tg_api_hash=os.getenv("TG_API_HASH", "").strip(),
            tg_mode=tg_mode,
            tg_phone=os.getenv("TG_PHONE", "").strip(),
            tg_bot_token=os.getenv("TG_BOT_TOKEN", "").strip(),
            tg_string_session=os.getenv("TG_STRING_SESSION", "").strip(),
            tg_session_name=os.getenv("TG_SESSION_NAME", "telecord_tg").strip() or "telecord_tg",
            initial_routes=_parse_initial_routes(os.getenv("INITIAL_ROUTES")),
            data_dir=Path(os.getenv("DATA_DIR", "./data")).resolve(),
            download_dir=Path(os.getenv("DOWNLOAD_DIR", "./downloads")).resolve(),
            max_concurrent_downloads=max(1, _parse_int(os.getenv("MAX_CONCURRENT_DOWNLOADS"), 3)),
            album_debounce_seconds=max(0.3, _parse_float(os.getenv("ALBUM_DEBOUNCE_SECONDS"), 1.8)),
            default_large_file_mode=large_file_mode,
            default_max_download_mb=max(0, _parse_int(os.getenv("DEFAULT_MAX_DOWNLOAD_MB"), 500)),
            default_keep_local=_parse_bool(os.getenv("DEFAULT_KEEP_LOCAL"), True),
            file_server_enabled=_parse_bool(os.getenv("FILE_SERVER_ENABLED"), True),
            file_server_host=os.getenv("FILE_SERVER_HOST", "0.0.0.0").strip() or "0.0.0.0",
            file_server_port=_parse_int(os.getenv("FILE_SERVER_PORT"), 8765),
            file_server_public_url=os.getenv(
                "FILE_SERVER_PUBLIC_URL", "http://127.0.0.1:8765"
            ).strip().rstrip("/"),
            file_server_secret=secret,
            file_server_link_ttl_hours=max(0, _parse_int(os.getenv("FILE_SERVER_LINK_TTL_HOURS"), 168)),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        )
        settings.ensure_directories()
        return settings

    def validate_for_runtime(self) -> list[str]:
        errors: list[str] = []
        if not self.has_discord_bot and not self.has_webhook_target:
            errors.append(
                "Isi DISCORD_TOKEN (untuk mode full bot: /channel, /dm, /sync) "
                "atau minimal DISCORD_WEBHOOK_URL / WEBHOOK_ROUTES (untuk relay satu arah)."
            )
        if not self.has_discord_bot and self.has_webhook_target and not self.telegram_configured:
            errors.append(
                "Mode webhook-only membutuhkan TG_API_ID + TG_API_HASH agar Telegram sync bisa berjalan."
            )
        if self.tg_api_id and not self.tg_api_hash:
            errors.append("TG_API_HASH is required when TG_API_ID is set")
        if self.tg_api_hash and self.tg_api_id <= 0:
            errors.append("TG_API_ID must be a positive integer when TG_API_HASH is set")
        if self.tg_mode == "bot" and self.tg_api_id > 0 and not self.tg_bot_token:
            errors.append("TG_BOT_TOKEN is required when TG_MODE=bot")
        return errors
