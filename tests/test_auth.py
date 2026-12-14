"""Signing in with AnkiWeb accounts, the allowlist, and keeping users apart."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from fastmcp.exceptions import ToolError

from anki_mcp.auth import AnkiWebOAuthProvider

from .conftest import call, serving

ALICE, BOB, CAROL = "alice@example.com", "bob@example.com", "carol@example.com"
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr("anki_mcp.auth.FAIL_DELAY", 0)


async def test_sign_in_and_token(settings, phone):
    async with serving(settings) as server:
        done = await server.sign_in(ALICE)
        back = urlparse(done.headers["location"])
        assert back.hostname == "claude.ai" and parse_qs(back.query)["state"] == ["xyz"]
        tokens = await server.tokens(ALICE)
        access = tokens["access_token"]
        assert (await server.http.post("/mcp", json=INIT, headers=MCP_HEADERS)).status_code == 401
        auth = {"Authorization": f"Bearer {access}"}
        assert (await server.http.post("/mcp", json=INIT, headers=MCP_HEADERS | auth)).status_code == 200

        # Tokens survive a restart; the password was never written anywhere.
        again = AnkiWebOAuthProvider(
            base_url="https://anki.test",
            users=server.users,
            state_path=settings.data_dir / "oauth.json",
            redirect_hosts=("claude.ai",),
        )
        assert (await again.verify_token(access)).subject == ALICE
        for f in settings.data_dir.rglob("*"):
            if f.is_file() and f.suffix in (".json", ".tmp"):
                assert "alice-pw" not in f.read_text()


async def test_users_are_kept_apart(settings, phone, bob_phone):
    async with serving(settings) as server, server.as_user(ALICE) as alice, server.as_user(BOB) as bob:
        alice_decks = {d["name"] for d in (await call(alice, "list_decks"))["decks"]}
        bob_decks = {d["name"] for d in (await call(bob, "list_decks"))["decks"]}
        assert "Spanish" in alice_decks and "French" not in alice_decks
        assert "French" in bob_decks and "Spanish" not in bob_decks

        await call(bob, "add_notes", deck="French", note_type="Basic", notes=[{"fields": {"Front": "chat"}}])
        bob_phone.sync()
        phone.sync()
        assert len(bob_phone.col.find_notes("front:chat")) == 1
        assert phone.col.find_notes("front:chat") == []
        assert (await call(alice, "search_notes", query="front:chat"))["total"] == 0


async def test_wrong_password_keeps_the_old_login(settings, phone):
    async with serving(settings) as server, server.as_user(ALICE) as alice:
        await call(alice, "list_decks")
        key_file = server.users.folder(ALICE) / "sync.json"
        before = key_file.read_text()

        done = await server.sign_in(ALICE, password="wrong")
        assert done.status_code == 401 and "Wrong email or password" in done.text
        assert key_file.read_text() == before
        assert (await call(alice, "sync"))["ok"] is True  # the existing connection keeps working


async def test_not_allowed_never_reaches_ankiweb(settings, phone, monkeypatch):
    async with serving(settings) as server:
        calls = []
        monkeypatch.setattr(server.users, "_ankiweb_login", lambda *a: calls.append(a))
        done = await server.sign_in(CAROL)  # a real account with the right password, but not on the list
        assert done.status_code == 401
        assert calls == []
        users_dir = settings.data_dir / "users"
        assert not users_dir.exists() or not any(users_dir.iterdir())


async def test_lockout_after_repeated_failures(settings, phone):
    async with serving(settings) as server:
        for _ in range(5):
            assert (await server.sign_in(ALICE, password="wrong")).status_code == 401
        assert (await server.sign_in(ALICE)).status_code == 429  # even the right password, until the window passes


async def test_removed_user_is_cut_off(settings, phone):
    async with serving(settings) as server, server.as_user(ALICE) as alice:
        await call(alice, "list_decks")
        tokens = await server.tokens(ALICE)
        object.__setattr__(server.users.s, "allowed_users", frozenset({BOB}))
        assert await server.auth.verify_token(tokens["access_token"]) is None
        refresh = await server.http.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": tokens["client_id"],
            },
        )
        assert refresh.status_code in (400, 401)
        assert "access_token" not in refresh.json()


async def test_rejected_sync_key_signs_the_user_out(settings, phone):
    async with serving(settings) as server, server.as_user(ALICE) as alice:
        await call(alice, "list_decks")
        tokens = await server.tokens(ALICE)
        key_file = server.users.folder(ALICE) / "sync.json"
        key_file.write_text(key_file.read_text().replace('"hkey": "', '"hkey": "broken'))
        with pytest.raises(ToolError, match="reconnect"):
            await call(alice, "sync")
        assert not key_file.exists()
        assert await server.auth.verify_token(tokens["access_token"]) is None

        # Signing in again restores access, and the collection is still there.
        async with server.as_user(ALICE) as again:
            assert (await call(again, "search_notes", query="front:hola"))["total"] == 1


async def test_foreign_redirect_refused(settings, sync_server):
    async with serving(settings) as server:
        reg = await server.http.post(
            "/register", json={"redirect_uris": ["https://evil.example/cb"], "token_endpoint_auth_method": "none"}
        )
        assert reg.status_code == 400


async def test_healthz_is_open(settings, sync_server):
    async with serving(settings) as server:
        assert (await server.http.get("/healthz")).json() == {"ok": True}
