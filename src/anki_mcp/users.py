"""The allowed users, each with their own collection, and signing in with an AnkiWeb login.

Sign-in: the username must be on ALLOWED_USERS before anything is sent to AnkiWeb (so the server can't be used to test
AnkiWeb passwords for anyone else). Then AnkiWeb checks the password; on success its sync key replaces the user's
saved one and their collection starts syncing in the background. On failure nothing is changed. The password is
never stored.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

from anki._backend import RustBackend
from anki.errors import SyncError, SyncErrorKind
from anki.sync_pb2 import SyncAuth, SyncLoginRequest

from .config import Settings, normalize_user
from .store import AnkiStore, LoginLost, SyncReport

log = logging.getLogger("anki_mcp.users")
T = TypeVar("T")


class SignInFailed(Exception):
    """Not allowed, or AnkiWeb refused the password: the user gets one message for both."""


class Users:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self._stores: dict[str, AnkiStore] = {}
        self._background: set[asyncio.Task] = set()
        self.on_login_lost: Callable[[str], Awaitable[None]] | None = None  # set by the OAuth provider

    def allowed(self, user: str | None) -> bool:
        return bool(user) and normalize_user(user) in self.s.allowed_users

    def folder(self, user: str):
        # A hash, so no username can steer a path, and the folder names don't list who uses the server.
        return self.s.data_dir / "users" / hashlib.sha256(normalize_user(user).encode()).hexdigest()[:32]

    def store(self, user: str) -> AnkiStore:
        user = normalize_user(user)
        if not self.allowed(user):
            raise LoginLost("this account is no longer allowed on this server")
        if user not in self._stores:
            self._stores[user] = AnkiStore(self.s, user, self.folder(user))
        return self._stores[user]

    async def sign_in(self, username: str, password: str) -> str:
        user = normalize_user(username)
        if not self.allowed(user):
            log.info("sign-in refused: not on the allowlist")
            raise SignInFailed
        try:
            auth = await asyncio.to_thread(self._ankiweb_login, user, password)
        except SyncError as e:
            if e.kind == SyncErrorKind.AUTH:
                log.info("sign-in refused by AnkiWeb for %s", user)
                raise SignInFailed from e
            raise  # AnkiWeb unreachable and the like: not the user's fault, shown differently
        store = self.store(user)
        await store.save_key(auth)
        task = asyncio.create_task(store.sync())  # the first sync of a big collection can take a while
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        log.info("signed in: %s", user)
        return user

    def _ankiweb_login(self, user: str, password: str) -> SyncAuth:
        return RustBackend().sync_login(
            SyncLoginRequest(username=user, password=password, endpoint=self.s.sync_endpoint)
        )

    async def run(self, user: str, op: Callable[[AnkiStore], Awaitable[T]]) -> T:
        """Run op on the user's store; a lost AnkiWeb login signs the user out everywhere, then re-raises."""
        try:
            result = await op(self.store(user))
        except LoginLost:
            await self._lost(user)
            raise
        report = result[1] if isinstance(result, tuple) and len(result) == 2 else result
        if isinstance(report, SyncReport) and report.login_lost:
            await self._lost(user)
        return result

    async def _lost(self, user: str) -> None:
        if self.on_login_lost:
            await self.on_login_lost(normalize_user(user))

    async def housekeeping(self) -> None:
        """Push unsynced changes again and close collections nobody has used for a while."""
        now = time.monotonic()
        for user, store in list(self._stores.items()):
            report = await store.retry_pending()
            if report and report.login_lost:
                await self._lost(user)
            if store.idle(now):
                del self._stores[user]
                await store.close()

    async def close(self) -> None:
        for task in list(self._background):
            task.cancel()
        for store in self._stores.values():
            await store.close()
        self._stores.clear()
