"""A real Anki sync server (bundled with the anki package) stands in for AnkiWeb, with several accounts; extra
collections stand in for the users' phones; and tools are called over HTTP with tokens from the real sign-in flow."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from anki.collection import Collection
from anki.errors import SyncError
from anki.sync_pb2 import SyncCollectionResponse
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from anki_mcp.config import Settings
from anki_mcp.server import build

# On the sync server. Alice and Bob are allowed on the MCP server; Carol has an account but isn't allowed.
ACCOUNTS = {"alice@example.com": "alice-pw", "bob@example.com": "bob-pw", "carol@example.com": "carol-pw"}
ALLOWED = frozenset({"alice@example.com", "bob@example.com"})
BASE = "https://anki.test"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
Changes = SyncCollectionResponse.ChangesRequired


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def sync_server(tmp_path: Path):
    port = _free_port()
    env = os.environ | {
        "SYNC_BASE": str(tmp_path / "syncserver"),
        "SYNC_HOST": "127.0.0.1",
        "SYNC_PORT": str(port),
        "RUST_LOG": "warn",
    }
    for i, (user, pw) in enumerate(ACCOUNTS.items(), 1):
        env[f"SYNC_USER{i}"] = f"{user}:{pw}"
    proc = subprocess.Popen([sys.executable, "-m", "anki.syncserver"], env=env)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            time.sleep(0.05)
    else:
        proc.kill()
        raise RuntimeError("sync server did not start")
    yield f"http://127.0.0.1:{port}/"
    proc.terminate()
    proc.wait(5)


class Phone:
    """Another Anki client syncing to the same account."""

    def __init__(self, path: Path, endpoint: str, user: str, password: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.col = Collection(str(path))
        self.auth = self.col.sync_login(user, password, endpoint)
        if not self.auth.endpoint:
            self.auth.endpoint = endpoint

    def sync(self, *, upload_if_full: bool = False) -> int:
        for attempt in range(20):  # like a real phone, wait out the server's own sync of this account
            try:
                out = self.col.sync_collection(self.auth, sync_media=False)
                break
            except SyncError:
                if attempt == 19:
                    raise
                time.sleep(0.25)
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


def _phone(tmp_path: Path, endpoint: str, user: str, deck: str, cards: list[tuple[str, str]]) -> Phone:
    p = Phone(tmp_path / "phones" / user / "collection.anki2", endpoint, user, ACCOUNTS[user])
    for front, back in cards:
        p.add(deck, front, back)
    assert p.sync() == Changes.FULL_UPLOAD  # first device uploads, as a real first sync would
    return p


@pytest.fixture
def phone(tmp_path: Path, sync_server: str):
    p = _phone(tmp_path, sync_server, "alice@example.com", "Spanish", [("hola", "hello"), ("adiós", "goodbye")])
    yield p
    p.col.close()


@pytest.fixture
def bob_phone(tmp_path: Path, sync_server: str):
    p = _phone(tmp_path, sync_server, "bob@example.com", "French", [("bonjour", "hello")])
    yield p
    p.col.close()


@pytest.fixture
def settings(tmp_path: Path, sync_server: str) -> Settings:
    return Settings(
        data_dir=tmp_path / "server",
        public_url=BASE,
        allowed_users=ALLOWED,
        sync_endpoint=sync_server,
        read_max_age=0,  # always sync before reads, so the tests see the phone's changes at once
        write_max_age=0,
    )


class Server:
    """The app in-process: plain HTTP for the OAuth pages, and MCP clients signed in as a given user."""

    def __init__(self, settings: Settings) -> None:
        self.mcp, self.users, self.auth = build(settings)
        self.app = self.mcp.http_app(path="/mcp")
        self.http = httpx2.AsyncClient(transport=httpx2.ASGITransport(self.app), base_url=BASE)

    async def sign_in(self, user: str, password: str | None = None) -> httpx2.Response:
        """Register, authorize and post the login form; returns the login response with .client_id/.verifier."""
        reg = await self.http.post(
            "/register",
            json={"redirect_uris": [CALLBACK], "client_name": "Claude", "token_endpoint_auth_method": "none"},
        )
        assert reg.status_code == 201, reg.text
        client_id = reg.json()["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
        }
        auth = await self.http.get("/authorize", params=params)
        assert auth.status_code == 302, auth.text
        login = urlparse(auth.headers["location"])
        assert login.path == "/login"
        request_id = parse_qs(login.query)["request"][0]
        page = await self.http.get("/login", params={"request": request_id})
        assert "AnkiWeb" in page.text
        pw = ACCOUNTS.get(user, "x") if password is None else password
        done = await self.http.post("/login", data={"request": request_id, "username": user, "password": pw})
        done.client_id, done.verifier = client_id, verifier  # type: ignore[attr-defined]
        return done

    async def tokens(self, user: str) -> dict:
        done = await self.sign_in(user)
        assert done.status_code == 302, done.text
        code = parse_qs(urlparse(done.headers["location"]).query)["code"][0]
        tok = await self.http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": CALLBACK,
                "client_id": done.client_id,
                "code_verifier": done.verifier,
            },
        )
        assert tok.status_code == 200, tok.text
        return tok.json() | {"client_id": done.client_id}

    def client(self, access_token: str) -> Client:
        def factory(headers=None, timeout=None, auth=None, **kwargs):
            return httpx2.AsyncClient(
                transport=httpx2.ASGITransport(self.app),
                base_url=BASE,
                headers=headers,
                timeout=timeout,
                auth=auth,
                **kwargs,
            )

        transport = StreamableHttpTransport(
            f"{BASE}/mcp", headers={"Authorization": f"Bearer {access_token}"}, httpx_client_factory=factory
        )
        return Client(transport)

    @contextlib.asynccontextmanager
    async def as_user(self, user: str):
        tokens = await self.tokens(user)
        async with self.client(tokens["access_token"]) as c:
            yield c


@contextlib.asynccontextmanager
async def serving(settings: Settings):
    server = Server(settings)
    async with server.app.router.lifespan_context(server.app), server.http:
        yield server


async def call(client: Client, tool: str, **args):
    return (await client.call_tool(tool, args)).data
