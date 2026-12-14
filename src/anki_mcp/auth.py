"""OAuth for one person: claude.ai registers itself, sends you to /login, and you type LOGIN_PASSWORD.

Built on FastMCP's in-memory provider (registration, PKCE, codes, refresh rotation), with three changes:
authorize() sends you to a password page instead of approving straight away; only redirect URIs on allowed hosts
(claude.ai by default) may register; and clients and tokens are kept in a file, so a restart doesn't sign claude.ai out.
"""

from __future__ import annotations

import asyncio
import hmac
import html
import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import urlparse

from fastmcp.server.auth.auth import ClientRegistrationOptions, RevocationOptions
from fastmcp.server.auth.providers.in_memory import InMemoryOAuthProvider
from mcp.server.auth.provider import AccessToken, AuthorizationParams, RefreshToken, RegistrationError
from mcp.shared.auth import OAuthClientInformationFull
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

PENDING_TTL = 600
MAX_CLIENTS = 50


class PasswordOAuthProvider(InMemoryOAuthProvider):
    def __init__(self, *, base_url: str, password: str, state_path: Path, redirect_hosts: tuple[str, ...]) -> None:
        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )
        self._password = password.encode()
        self._state_path = state_path
        self._redirect_hosts = redirect_hosts
        self._pending: dict[str, tuple[OAuthClientInformationFull, AuthorizationParams, float]] = {}
        self._failures = 0
        self._load()

    # ---- the flow -------------------------------------------------------------------------------------------------

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            host = urlparse(str(uri)).hostname or ""
            if not any(host == h or host.endswith("." + h) for h in self._redirect_hosts):
                raise RegistrationError(
                    "invalid_redirect_uri", f"redirect URI host {host!r} is not allowed (OAUTH_REDIRECT_HOSTS)"
                )
        await super().register_client(client_info)
        if len(self.clients) > MAX_CLIENTS:  # registration is open, so keep the file from growing without end
            used = {t.client_id for t in self.refresh_tokens.values()}
            for cid in [c for c in self.clients if c not in used][: len(self.clients) - MAX_CLIENTS]:
                del self.clients[cid]
        self._save()

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v[2] > now}
        request_id = secrets.token_urlsafe(24)
        self._pending[request_id] = (client, params, now + PENDING_TTL)
        return f"{str(self.base_url).rstrip('/')}/login?request={request_id}"

    async def login_page(self, request: Request) -> Response:
        request_id = request.query_params.get("request") or ""
        if request.method == "GET":
            return self._form(request_id)
        form = await request.form()
        request_id = str(form.get("request") or "")
        pending = self._pending.get(request_id)
        if not pending or pending[2] < time.time():
            return HTMLResponse(_page("This sign-in link has expired. Start again from Claude."), status_code=400)
        if not hmac.compare_digest(str(form.get("password") or "").encode(), self._password):
            self._failures += 1
            await asyncio.sleep(min(2**self._failures, 30))  # one person, a long password: slow guessing right down
            return self._form(request_id, error="Wrong password.", status=401)
        self._failures = 0
        client, params, _ = self._pending.pop(request_id)
        redirect = await super().authorize(client, params)
        return RedirectResponse(redirect, status_code=302)

    def _form(self, request_id: str, error: str = "", status: int = 200) -> Response:
        pending = self._pending.get(request_id)
        if not pending:
            return HTMLResponse(_page("This sign-in link has expired. Start again from Claude."), status_code=400)
        client, params, _ = pending
        who = html.escape(client.client_name or "An app")
        where = html.escape(urlparse(str(params.redirect_uri)).hostname or "")
        body = f"""<p><b>{who}</b> ({where}) wants to read and change your Anki collection.</p>
<form method="post" action="/login">
<input type="hidden" name="request" value="{html.escape(request_id)}">
<label>Password <input type="password" name="password" autofocus required autocomplete="current-password"></label>
<button>Allow</button></form>{f'<p class="err">{html.escape(error)}</p>' if error else ""}"""
        return HTMLResponse(_page(body), status_code=status, headers={"Cache-Control": "no-store"})

    # ---- persistence -----------------------------------------------------------------------------------------------

    async def exchange_authorization_code(self, client, authorization_code):
        token = await super().exchange_authorization_code(client, authorization_code)
        self._save()
        return token

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        token = await super().exchange_refresh_token(client, refresh_token, scopes)
        self._save()
        return token

    async def revoke_token(self, token) -> None:
        await super().revoke_token(token)
        self._save()

    def _save(self) -> None:
        now = time.time()
        data = {
            "clients": [c.model_dump(mode="json") for c in self.clients.values()],
            "access": [
                t.model_dump(mode="json") for t in self.access_tokens.values() if not t.expires_at or t.expires_at > now
            ],
            "refresh": [t.model_dump(mode="json") for t in self.refresh_tokens.values()],
            "pairs": self._access_to_refresh_map,
        }
        tmp = self._state_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        tmp.replace(self._state_path)

    def _load(self) -> None:
        if not self._state_path.exists():
            return
        data = json.loads(self._state_path.read_text())
        for c in data.get("clients", []):
            client = OAuthClientInformationFull.model_validate(c)
            self.clients[client.client_id] = client
        for t in data.get("access", []):
            token = AccessToken.model_validate(t)
            self.access_tokens[token.token] = token
        for t in data.get("refresh", []):
            token = RefreshToken.model_validate(t)
            self.refresh_tokens[token.token] = token
        for access, refresh in data.get("pairs", {}).items():
            if access in self.access_tokens and refresh in self.refresh_tokens:
                self._access_to_refresh_map[access] = refresh
                self._refresh_to_access_map[refresh] = access


def _page(body: str) -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta name="robots" content="noindex"><title>Anki MCP</title><style>
body{{font:16px/1.5 system-ui,sans-serif;max-width:26rem;margin:15vh auto;padding:0 1rem;color:#222}}
input{{display:block;width:100%;margin:.4rem 0 1rem;padding:.5rem;font:inherit;box-sizing:border-box}}
button{{padding:.5rem 1.2rem;font:inherit}}.err{{color:#b00}}
@media (prefers-color-scheme:dark){{body{{background:#111;color:#ddd}}}}</style></head>
<body><h1>Anki MCP</h1>{body}</body></html>"""
