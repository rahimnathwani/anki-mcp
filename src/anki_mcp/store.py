"""One user's collection on disk and its syncing with AnkiWeb.

Every touch of a collection runs on that user's one worker thread, so the Rust backend never sees two callers at once
and reads, writes and syncs happen in the order they were asked for. A read syncs first when the last sync is older
than `read_max_age`; a write syncs first (younger limit) and always right after. A write whose sync afterwards fails
is kept locally and pushed again by `retry_pending`.

Full syncs: a fresh collection downloads from AnkiWeb. When AnkiWeb asks for a one-way full sync, AnkiWeb wins and
this copy is replaced: the user's own devices are the source of truth, and nothing here changes note types, so a full
sync only ever comes from elsewhere. A full upload (AnkiWeb empty, this copy not) is refused rather than overwriting.

The sync key comes from the user's sign-in (users.py); no password is kept. When AnkiWeb rejects the key (the user
changed their password), it is deleted and LoginLost raised, so the user is sent to sign in again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from anki.collection import Collection
from anki.errors import BackendError, SyncError, SyncErrorKind
from anki.sync_pb2 import SyncAuth, SyncCollectionResponse

from .config import Settings

log = logging.getLogger("anki_mcp.store")
T = TypeVar("T")
Changes = SyncCollectionResponse.ChangesRequired
RETRY_DELAYS = (2.0, 5.0)  # seconds before the second and third tries of a failed sync


class SyncProblem(Exception):
    """A sync that failed in a way the caller should hear about."""


class Transient(SyncProblem):
    """AnkiWeb busy with another sync of the account, or the like: worth trying again shortly."""


class LoginLost(SyncProblem):
    """AnkiWeb no longer accepts this user's sync key, or there is none: they must sign in again."""


@dataclass
class SyncReport:
    ok: bool
    action: str  # "skipped", "no changes", "merged", "full download", "failed"
    detail: str = ""
    server_message: str = ""
    login_lost: bool = False


class AnkiStore:
    def __init__(self, settings: Settings, user: str, folder: Path) -> None:
        self.s = settings
        self.user = user
        folder.mkdir(parents=True, exist_ok=True)
        self._path = folder / "collection.anki2"
        self._auth_path = folder / "sync.json"
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"anki-{folder.name[:8]}")
        self._col: Collection | None = None
        self._last_sync = 0.0  # monotonic time of the last successful sync
        self._last_sync_wall = 0.0
        self.last_used = time.monotonic()
        self.pending = False  # local changes not yet on AnkiWeb
        self.last_error = ""

    # ---- called from the event loop -------------------------------------------------------------------------------

    async def _call(self, fn: Callable[[], T]) -> T:
        self.last_used = time.monotonic()
        return await asyncio.get_running_loop().run_in_executor(self._pool, fn)

    async def read(self, fn: Callable[[Collection], T]) -> tuple[T, SyncReport]:
        """Run fn on a fresh-enough collection. A failed sync still answers, from the local copy."""

        def job() -> tuple[T, SyncReport]:
            report = self._maybe_sync(self.s.read_max_age, required=False)
            return fn(self._open()), report

        return await self._call(job)

    async def write(self, fn: Callable[[Collection], T]) -> tuple[T, SyncReport]:
        """Sync, run fn, sync again. Refuses to write when the first sync fails."""

        def job() -> tuple[T, SyncReport]:
            self._maybe_sync(self.s.write_max_age, required=True)
            col = self._open()
            result = fn(col)
            # Sync decides "no changes" when the collection's modified time isn't past the last sync. A change made
            # in the same millisecond as the sync before it, or while AnkiWeb's clock is ahead of ours, would then
            # wait for some later change to be pushed. Make sure it counts as modified.
            col.db.execute("update col set mod = ls + 1 where mod <= ls")
            self.pending = True
            return result, self._sync_now()

        return await self._call(job)

    async def sync(self) -> SyncReport:
        return await self._call(self._sync_now)

    async def save_key(self, auth: SyncAuth) -> None:
        """Store the sync key from a fresh sign-in (replacing any old one)."""

        def job() -> None:
            if self.s.sync_endpoint and not auth.endpoint:
                auth.endpoint = self.s.sync_endpoint
            self._save_auth(auth)
            self.last_error = ""

        await self._call(job)

    async def retry_pending(self) -> SyncReport | None:
        return await self.sync() if self.pending and self._auth_path.exists() else None

    def idle(self, now: float) -> bool:
        return not self.pending and now - self.last_used > self.s.idle_close

    async def close(self) -> None:
        def job() -> None:
            if self._col:
                if self.pending and self._auth_path.exists():
                    self._sync_now()
                self._col.close()
                self._col = None

        await self._call(job)
        self._pool.shutdown(wait=True)

    def status(self) -> dict:
        last = self._last_sync_wall
        return {
            "user": self.user,
            "last_sync": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last)) if last else None,
            "unsynced_local_changes": self.pending,
            "last_error": self.last_error or None,
        }

    # ---- inside the worker thread only ----------------------------------------------------------------------------

    def _open(self) -> Collection:
        if self._col is None:
            self._col = Collection(str(self._path))
        return self._col

    def _maybe_sync(self, max_age: float, *, required: bool) -> SyncReport:
        if not self.pending and time.monotonic() - self._last_sync < max_age:
            return SyncReport(ok=True, action="skipped", detail="synced recently")
        report = self._sync_now()
        if report.login_lost:
            raise LoginLost(report.detail)
        if required and not report.ok:
            raise SyncProblem(f"sync with AnkiWeb failed, nothing was changed: {report.detail}")
        return report

    def _sync_now(self) -> SyncReport:
        # AnkiWeb lets one client sync an account at a time ("only one copy of Anki can sync..."), so a sync that
        # meets the user's phone mid-sync, or a network blip, is tried again shortly. Login and full-upload problems
        # are not.
        for delay in (*RETRY_DELAYS, None):
            try:
                report = self._sync_once()
                break
            except LoginLost as e:
                report = SyncReport(ok=False, action="failed", detail=str(e), login_lost=True)
                break
            except Transient as e:
                report = SyncReport(ok=False, action="failed", detail=str(e))
            except SyncProblem as e:
                report = SyncReport(ok=False, action="failed", detail=str(e))
                break
            except BackendError as e:  # network errors and the like
                log.warning("sync failed for %s: %s", self.user, e)
                report = SyncReport(ok=False, action="failed", detail=f"{type(e).__name__}: {e}")
            if delay is not None:
                time.sleep(delay)
        if report.ok:
            self._last_sync = time.monotonic()
            self._last_sync_wall = time.time()
            self.pending = False
            self.last_error = ""
        else:
            self.last_error = report.detail
        return report

    def _sync_once(self) -> SyncReport:
        col = self._open()
        auth = self._auth()
        try:
            out = col.sync_collection(auth, sync_media=False)
        except SyncError as e:
            if e.kind == SyncErrorKind.AUTH:
                log.warning("AnkiWeb rejected the sync key of %s", self.user)
                self._auth_path.unlink(missing_ok=True)
                raise LoginLost("AnkiWeb no longer accepts the saved login (password changed?)") from e
            raise Transient(str(e)) from e

        if out.new_endpoint:
            auth.endpoint = out.new_endpoint
            self._save_auth(auth)
        message = out.server_message

        if out.required in (Changes.NO_CHANGES, Changes.NORMAL_SYNC):
            action = "no changes" if out.required == Changes.NO_CHANGES else "merged"
            return SyncReport(ok=True, action=action, server_message=message)

        if out.required in (Changes.FULL_DOWNLOAD, Changes.FULL_SYNC):
            discarded = self.pending and out.required == Changes.FULL_SYNC
            lost = " (unsynced local changes were discarded)" if discarded else ""
            log.warning("full download for %s (%s)%s", self.user, Changes.Name(out.required), lost)
            col.close_for_full_sync()
            col.full_upload_or_download(auth=auth, server_usn=None, upload=False)
            col.reopen(after_full_sync=True)
            detail = "replaced the local copy with AnkiWeb's" + lost
            return SyncReport(ok=True, action="full download", detail=detail, server_message=message)

        # FULL_UPLOAD: AnkiWeb is empty but this copy is not.
        raise SyncProblem(
            "AnkiWeb asks for a full upload (its collection is empty). Refusing to overwrite it from the server: "
            "sync from your own Anki first."
        )

    def _auth(self) -> SyncAuth:
        if not self._auth_path.exists():
            raise LoginLost("no AnkiWeb login saved")
        saved = json.loads(self._auth_path.read_text())
        return SyncAuth(hkey=saved["hkey"], endpoint=saved.get("endpoint") or self.s.sync_endpoint or None)

    def _save_auth(self, auth: SyncAuth) -> None:
        data = {"user": self.user, "hkey": auth.hkey, "endpoint": auth.endpoint}
        tmp = self._auth_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        tmp.replace(self._auth_path)
