"""A real Anki sync server (bundled with the anki package) stands in for AnkiWeb, and a second collection for the
user's phone, so the tests exercise real syncs end to end."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from anki.collection import Collection
from anki.sync_pb2 import SyncCollectionResponse

from anki_mcp.config import Settings

USER, PASSWORD = "tester", "sync-password"
Changes = SyncCollectionResponse.ChangesRequired


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def sync_server(tmp_path: Path):
    port = _free_port()
    env = os.environ | {
        "SYNC_USER1": f"{USER}:{PASSWORD}",
        "SYNC_BASE": str(tmp_path / "syncserver"),
        "SYNC_HOST": "127.0.0.1",
        "SYNC_PORT": str(port),
    }
    proc = subprocess.Popen([sys.executable, "-m", "anki.syncserver"], env=env, stderr=subprocess.PIPE)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            time.sleep(0.05)
    else:
        proc.kill()
        raise RuntimeError(proc.stderr.read().decode() if proc.stderr else "sync server did not start")
    yield f"http://127.0.0.1:{port}/"
    proc.terminate()
    proc.wait(5)


class Phone:
    """Another Anki client syncing to the same account."""

    def __init__(self, path: Path, endpoint: str) -> None:
        self.col = Collection(str(path))
        self.auth = self.col.sync_login(USER, PASSWORD, endpoint)
        if not self.auth.endpoint:
            self.auth.endpoint = endpoint

    def sync(self, *, upload_if_full: bool = False) -> int:
        out = self.col.sync_collection(self.auth, sync_media=False)
        if out.required in (Changes.FULL_UPLOAD, Changes.FULL_DOWNLOAD, Changes.FULL_SYNC):
            upload = out.required == Changes.FULL_UPLOAD or (upload_if_full and out.required == Changes.FULL_SYNC)
            self.col.close_for_full_sync()
            self.col.full_upload_or_download(auth=self.auth, server_usn=None, upload=upload)
            self.col.reopen(after_full_sync=True)
        return out.required

    def add(self, deck: str, front: str, back: str) -> int:
        note = self.col.new_note(self.col.models.by_name("Basic"))
        note["Front"], note["Back"] = front, back
        self.col.add_note(note, self.col.decks.id(deck, create=True))
        return note.id


@pytest.fixture
def phone(tmp_path: Path, sync_server: str):
    (tmp_path / "phone").mkdir()
    p = Phone(tmp_path / "phone" / "collection.anki2", sync_server)
    p.add("Spanish", "hola", "hello")
    p.add("Spanish", "adiós", "goodbye")
    assert p.sync() == Changes.FULL_UPLOAD  # first device uploads, as a real first sync would
    yield p
    p.col.close()


@pytest.fixture
def settings(tmp_path: Path, sync_server: str) -> Settings:
    return Settings(
        data_dir=tmp_path / "server",
        public_url="https://anki.test",
        login_password="correct horse battery staple",
        ankiweb_username=USER,
        ankiweb_password=PASSWORD,
        sync_endpoint=sync_server,
        read_max_age=0,  # always sync before reads, so the tests see the phone's changes at once
        write_max_age=0,
    )
