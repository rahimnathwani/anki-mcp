"""Settings, all from the environment (the container gets them from .env)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def normalize_user(name: str) -> str:
    """AnkiWeb usernames are email addresses: compare them trimmed and lowercased."""
    return name.strip().lower()


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    public_url: str  # https://anki.example.com, what claude.ai reaches
    allowed_users: frozenset[str]  # AnkiWeb usernames that may sign in
    sync_endpoint: str | None = None  # None means AnkiWeb; set for a self-hosted or test sync server
    host: str = "127.0.0.1"
    port: int = 8840
    read_max_age: float = 300.0  # a read syncs first when the last sync is older than this
    write_max_age: float = 60.0  # likewise before a write; every write syncs right after too
    retry_interval: float = 120.0  # how often unsynced changes are pushed again and idle collections closed
    idle_close: float = 900.0  # a user's collection is closed after this long unused (reopened on demand)
    redirect_hosts: tuple[str, ...] = field(default=("claude.ai", "claude.com", "localhost", "127.0.0.1"))

    @classmethod
    def from_env(cls) -> Settings:
        if not _env("PUBLIC_URL"):
            raise SystemExit("set PUBLIC_URL in .env")
        users = frozenset(normalize_user(u) for u in _env("ALLOWED_USERS").split(",") if u.strip())
        if not users:
            raise SystemExit("set ALLOWED_USERS in .env: AnkiWeb usernames (emails), comma-separated")
        return cls(
            data_dir=Path(_env("DATA_DIR", "/data")),
            public_url=_env("PUBLIC_URL").rstrip("/"),
            allowed_users=users,
            sync_endpoint=_env("ANKI_SYNC_ENDPOINT") or None,
            host=_env("HOST", "127.0.0.1"),
            port=int(_env("PORT", "8840")),
            read_max_age=float(_env("READ_SYNC_MAX_AGE", "300")),
            write_max_age=float(_env("WRITE_SYNC_MAX_AGE", "60")),
            idle_close=float(_env("IDLE_CLOSE_SECONDS", "900")),
            redirect_hosts=tuple(
                h.strip()
                for h in _env("OAUTH_REDIRECT_HOSTS", "claude.ai,claude.com,localhost,127.0.0.1").split(",")
                if h.strip()
            ),
        )
