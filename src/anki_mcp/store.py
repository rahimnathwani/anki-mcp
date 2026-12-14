"""The collection on disk and its syncing with AnkiWeb.

Every touch of the collection runs on one worker thread, so the Rust backend never sees two callers at once and
reads, writes and syncs happen in the order they were asked for. A read syncs first when the last sync is older than
`read_max_age`; a write syncs first (younger limit) and always right after. A write whose sync afterwards fails is
kept locally and pushed again by `retry_pending`.

Full syncs: a fresh collection downloads from AnkiWeb. When AnkiWeb asks for a one-way full sync, AnkiWeb wins and
this copy is replaced: your own devices are the source of truth, and nothing here changes note types, so a full sync
only ever comes from elsewhere. A full upload (AnkiWeb empty, this copy not) is refused rather than overwriting.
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
from typing import TypeVar

from anki.collection import Collection
from anki.errors import SyncError, SyncErrorKind
from anki.sync_pb2 import SyncAuth, SyncCollectionResponse

from .config import Settings

log = logging.getLogger("anki_mcp.store")
T = TypeVar("T")
Changes = SyncCollectionResponse.ChangesRequired


class SyncProblem(Exception):
    """A sync that failed in a way the caller should hear about."""


@dataclass
class SyncReport:
    ok: bool
    action: str  # "skipped", "no changes", "merged", "full download", "failed"
    detail: str = ""
    server_message: str = ""


class AnkiStore:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.s.data_dir.mkdir(parents=True, exist_ok=True)
        self._path = self.s.data_dir / "collection.anki2"
        self._auth_path = self.s.data_dir / "sync.json"
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="anki")
        self._col: Collection | None = None
        self._last_sync = 0.0  # monotonic time of the last successful sync
        self._last_sync_wall = 0.0
        self.pending = False  # local changes not yet on AnkiWeb
        self.last_error = ""

    # ---- the worker thread -------------------------------------------------------------------------------------

    async def _call(self, fn: Callable[[], T]) -> T:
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
            result = fn(self._open())
            self.pending = True
            return result, self._sync_now()

        return await self._call(job)

    async def sync(self) -> SyncReport:
        return await self._call(self._sync_now)

    async def retry_pending(self) -> None:
        if self.pending:
            report = await self.sync()
            log.info("retried pending sync: %s %s", report.action, report.detail)

    async def close(self) -> None:
        def job() -> None:
            if self._col:
                if self.pending:
                    self._sync_now()
                self._col.close()
                self._col = None

        await self._call(job)
        self._pool.shutdown(wait=True)

    def status(self) -> dict:
        return {
            "last_sync": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._last_sync_wall))
            if self._last_sync_wall
            else None,
            "unsynced_local_changes": self.pending,
            "last_error": self.last_error or None,
        }

    # ---- inside the worker thread only ------------------------------------------------------------------------------

    def _open(self) -> Collection:
        if self._col is None:
            self._col = Collection(str(self._path))
        return self._col

    def _maybe_sync(self, max_age: float, *, required: bool) -> SyncReport:
        if not self.pending and time.monotonic() - self._last_sync < max_age:
            return SyncReport(ok=True, action="skipped", detail="synced recently")
        report = self._sync_now()
        if required and not report.ok:
            raise SyncProblem(f"sync with AnkiWeb failed, nothing was changed: {report.detail}")
        return report

    def _sync_now(self) -> SyncReport:
        try:
            report = self._sync_once(retry_login=True)
        except SyncProblem as e:
            report = SyncReport(ok=False, action="failed", detail=str(e))
        except Exception as e:  # network errors and the like come back as other backend errors
            log.exception("sync failed")
            report = SyncReport(ok=False, action="failed", detail=f"{type(e).__name__}: {e}")
        if report.ok:
            self._last_sync = time.monotonic()
            self._last_sync_wall = time.time()
            self.pending = False
            self.last_error = ""
        else:
            self.last_error = report.detail
        return report

    def _sync_once(self, *, retry_login: bool) -> SyncReport:
        col = self._open()
        auth = self._auth()
        try:
            out = col.sync_collection(auth, sync_media=False)
        except SyncError as e:
            if e.kind == SyncErrorKind.AUTH and retry_login and self.s.ankiweb_password:
                log.warning("sync key rejected; logging in again")
                self._auth_path.unlink(missing_ok=True)
                return self._sync_once(retry_login=False)
            raise SyncProblem(str(e)) from e

        if out.new_endpoint:
            auth.endpoint = out.new_endpoint
            self._save_auth(auth)
        message = out.server_message

        if out.required in (Changes.NO_CHANGES, Changes.NORMAL_SYNC):
            action = "no changes" if out.required == Changes.NO_CHANGES else "merged"
            return SyncReport(ok=True, action=action, server_message=message)

        if out.required in (Changes.FULL_DOWNLOAD, Changes.FULL_SYNC):
            lost = (
                " (unsynced local changes were discarded)" if self.pending and out.required == Changes.FULL_SYNC else ""
            )
            log.warning("full download from AnkiWeb (%s)%s", Changes.Name(out.required), lost)
            col.close_for_full_sync()
            col.full_upload_or_download(auth=auth, server_usn=None, upload=False)
            col.reopen(after_full_sync=True)
            return SyncReport(
                ok=True,
                action="full download",
                detail="replaced the local copy with AnkiWeb's" + lost,
                server_message=message,
            )

        # FULL_UPLOAD: AnkiWeb is empty but this copy is not.
        raise SyncProblem(
            "AnkiWeb asks for a full upload (its collection is empty). Refusing to overwrite it from the server: "
            "sync from your own Anki first."
        )

    def _auth(self) -> SyncAuth:
        if self._auth_path.exists():
            saved = json.loads(self._auth_path.read_text())
            if saved.get("username") == self.s.ankiweb_username:
                return SyncAuth(hkey=saved["hkey"], endpoint=saved.get("endpoint") or self.s.sync_endpoint or None)
        if not (self.s.ankiweb_username and self.s.ankiweb_password):
            raise SyncProblem("no AnkiWeb login: set ANKIWEB_USERNAME and ANKIWEB_PASSWORD in .env")
        try:
            auth = self._open().sync_login(self.s.ankiweb_username, self.s.ankiweb_password, self.s.sync_endpoint)
        except SyncError as e:
            raise SyncProblem(f"AnkiWeb login failed: {e}") from e
        if self.s.sync_endpoint and not auth.endpoint:
            auth.endpoint = self.s.sync_endpoint
        self._save_auth(auth)
        return auth

    def _save_auth(self, auth: SyncAuth) -> None:
        data = {"username": self.s.ankiweb_username, "hkey": auth.hkey, "endpoint": auth.endpoint}
        tmp = self._auth_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        tmp.replace(self._auth_path)
