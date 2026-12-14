"""Settings, all from the environment (the container gets them from .env)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or default


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    public_url: str  # https://anki.example.com, what claude.ai reaches
    login_password: str  # the one password the OAuth login page accepts
    ankiweb_username: str | None
    ankiweb_password: str | None  # used to log in once; the sync key is kept in data_dir
    sync_endpoint: str | None  # None means AnkiWeb; set for a self-hosted or test sync server
    host: str = "127.0.0.1"
    port: int = 8840
    read_max_age: float = 60.0  # a read syncs first when the last sync is older than this
    write_max_age: float = 10.0  # likewise before a write; every write syncs right after too
    retry_interval: float = 120.0  # how often unsynced local changes are pushed again
    redirect_hosts: tuple[str, ...] = field(default=("claude.ai", "claude.com", "localhost", "127.0.0.1"))

    @classmethod
    def from_env(cls) -> Settings:
        missing = [n for n in ("PUBLIC_URL", "LOGIN_PASSWORD") if not _env(n)]
        if missing:
            raise SystemExit(f"set {', '.join(missing)} in .env")
        password = _env("LOGIN_PASSWORD") or ""
        if len(password) < 16:
            raise SystemExit("LOGIN_PASSWORD must be at least 16 characters")
        return cls(
            data_dir=Path(_env("DATA_DIR", "/data") or "/data"),
            public_url=(_env("PUBLIC_URL") or "").rstrip("/"),
            login_password=password,
            ankiweb_username=_env("ANKIWEB_USERNAME"),
            ankiweb_password=_env("ANKIWEB_PASSWORD"),
            sync_endpoint=_env("ANKI_SYNC_ENDPOINT"),
            host=_env("HOST", "127.0.0.1") or "127.0.0.1",
            port=int(_env("PORT", "8840") or 8840),
            read_max_age=float(_env("READ_SYNC_MAX_AGE", "60") or 60),
            write_max_age=float(_env("WRITE_SYNC_MAX_AGE", "10") or 10),
            redirect_hosts=tuple(
                h.strip()
                for h in (_env("OAUTH_REDIRECT_HOSTS", "claude.ai,claude.com,localhost,127.0.0.1") or "").split(",")
                if h.strip()
            ),
        )
