"""The OAuth flow claude.ai goes through: register, authorize, password page, token, MCP call."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

import httpx

from anki_mcp.auth import PasswordOAuthProvider
from anki_mcp.server import build

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@contextlib.asynccontextmanager
async def serving(settings):
    mcp, _ = build(settings)
    app = mcp.http_app(path="/mcp")
    transport = httpx.ASGITransport(app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="https://anki.test") as c,
    ):
        yield c


async def sign_in(http: httpx.AsyncClient, password: str) -> httpx.Response:
    reg = await http.post(
        "/register", json={"redirect_uris": [CALLBACK], "client_name": "Claude", "token_endpoint_auth_method": "none"}
    )
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    auth = await http.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
        },
    )
    assert auth.status_code == 302
    login_url = urlparse(auth.headers["location"])
    assert login_url.path == "/login"
    request_id = parse_qs(login_url.query)["request"][0]
    page = await http.get("/login", params={"request": request_id})
    assert "Claude" in page.text and "claude.ai" in page.text
    done = await http.post("/login", data={"request": request_id, "password": password})
    done.client_id, done.verifier = client_id, verifier  # type: ignore[attr-defined]
    return done


async def test_full_flow(settings, phone):
    async with serving(settings) as http:
        done = await sign_in(http, settings.login_password)
        assert done.status_code == 302
        back = urlparse(done.headers["location"])
        assert back.hostname == "claude.ai"
        q = parse_qs(back.query)
        assert q["state"] == ["xyz"]
        tok = await http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": q["code"][0],
                "redirect_uri": CALLBACK,
                "client_id": done.client_id,
                "code_verifier": done.verifier,
            },
        )
        assert tok.status_code == 200, tok.text
        access = tok.json()["access_token"]

        assert (await http.post("/mcp", json=INIT, headers=MCP_HEADERS)).status_code == 401
        ok = await http.post("/mcp", json=INIT, headers=MCP_HEADERS | {"Authorization": f"Bearer {access}"})
        assert ok.status_code == 200, ok.text

        # Tokens survive a restart.
        again = PasswordOAuthProvider(
            base_url="https://anki.test",
            password="x" * 16,
            state_path=settings.data_dir / "oauth.json",
            redirect_hosts=("claude.ai",),
        )
        assert await again.verify_token(access) is not None


async def test_wrong_password(settings, phone, monkeypatch):
    async with serving(settings) as http:
        monkeypatch.setattr("anki_mcp.auth.asyncio.sleep", _no_sleep)
        done = await sign_in(http, "wrong password!!")
        assert done.status_code == 401
        assert "Wrong password" in done.text


async def test_foreign_redirect_refused(settings, phone):
    async with serving(settings) as http:
        reg = await http.post(
            "/register", json={"redirect_uris": ["https://evil.example/cb"], "token_endpoint_auth_method": "none"}
        )
        assert reg.status_code == 400


async def test_healthz_is_open(settings, phone):
    async with serving(settings) as http:
        assert (await http.get("/healthz")).json() == {"ok": True}


async def _no_sleep(_s):
    return None
