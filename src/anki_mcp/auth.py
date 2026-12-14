"""OAuth for the allowed users: claude.ai registers itself, sends the user to /login, and they sign in with their
AnkiWeb email and password (checked by AnkiWeb through users.Users.sign_in).

Every code and token carries the user as its subject, which is how a tool call finds that user's collection. A token
is only good while its user is still on ALLOWED_USERS, and all of a user's tokens are revoked when AnkiWeb stops
accepting their sync key, so claude.ai asks them to sign in again. Clients and tokens are kept in a file, so a restart
signs nobody out. Only redirect URIs on allowed hosts (claude.ai by default) may register.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import secrets
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse

from fastmcp.server.auth.auth import AccessToken, ClientRegistrationOptions, OAuthProvider, RevocationOptions
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .users import SignInFailed, Users

log = logging.getLogger("anki_mcp.auth")

PENDING_TTL = 600
CODE_TTL = 300
ACCESS_TTL = 3600
MAX_CLIENTS = 50
FAIL_WINDOW = 900  # failed sign-ins are counted over this many seconds
FAIL_LIMIT = 5  # per username in that window, then that username is locked until the window passes
GLOBAL_FAIL_LIMIT = 30  # all usernames together
FAIL_DELAY = 1.0  # seconds added to every failed sign-in


class AnkiWebOAuthProvider(OAuthProvider):
    def __init__(self, *, base_url: str, users: Users, state_path: Path, redirect_hosts: tuple[str, ...]) -> None:
        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )
        self.users = users
        users.on_login_lost = self.revoke_user
        self._state_path = state_path
        self._redirect_hosts = redirect_hosts
        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.access: dict[str, AccessToken] = {}
        self.refresh: dict[str, RefreshToken] = {}
        self._pair: dict[str, str] = {}  # refresh token -> its access token
        self._pending: dict[str, tuple[OAuthClientInformationFull, AuthorizationParams, float]] = {}
        self._failures: dict[str, list[float]] = defaultdict(list)
        self._load()

    # ---- registration and the sign-in page -----------------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            host = urlparse(str(uri)).hostname or ""
            if not any(host == h or host.endswith("." + h) for h in self._redirect_hosts):
                raise RegistrationError("invalid_redirect_uri", f"redirect URI host {host!r} is not allowed")
        assert client_info.client_id
        self.clients[client_info.client_id] = client_info
        if len(self.clients) > MAX_CLIENTS:  # registration is open, so keep the file from growing without end
            used = {t.client_id for t in self.refresh.values()}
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
        if request.method == "GET":
            return self._form(request.query_params.get("request") or "")
        form = await request.form()
        request_id = str(form.get("request") or "")
        username = str(form.get("username") or "").strip().lower()
        password = str(form.get("password") or "")
        pending = self._pending.get(request_id)
        if not pending or pending[2] < time.time():
            return _expired()
        if self._locked(username):
            return self._form(request_id, username, "Too many failed attempts. Try again in 15 minutes.", 429)
        try:
            user = await self.users.sign_in(username, password)
        except SignInFailed:
            self._failures[username].append(time.time())
            self._failures["*"].append(time.time())
            await asyncio.sleep(FAIL_DELAY)
            return self._form(request_id, username, "Wrong email or password, or this account isn't allowed here.", 401)
        except Exception:
            log.exception("AnkiWeb sign-in failed")
            return self._form(request_id, username, "Couldn't reach AnkiWeb. Try again in a minute.", 502)
        client, params, _ = self._pending.pop(request_id)
        code = AuthorizationCode(
            code=secrets.token_urlsafe(32),
            client_id=client.client_id or "",
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            scopes=params.scopes or [],
            expires_at=time.time() + CODE_TTL,
            code_challenge=params.code_challenge,
            resource=params.resource,
            subject=user,
        )
        self.codes[code.code] = code
        return RedirectResponse(
            construct_redirect_uri(str(params.redirect_uri), code=code.code, state=params.state), 302
        )

    def _locked(self, username: str) -> bool:
        cutoff = time.time() - FAIL_WINDOW
        for key in (username, "*"):
            self._failures[key] = [t for t in self._failures[key] if t > cutoff]
        return len(self._failures[username]) >= FAIL_LIMIT or len(self._failures["*"]) >= GLOBAL_FAIL_LIMIT

    def _form(self, request_id: str, username: str = "", error: str = "", status: int = 200) -> Response:
        pending = self._pending.get(request_id)
        if not pending:
            return _expired()
        client, params, _ = pending
        who = html.escape(client.client_name or "An app")
        where = html.escape(urlparse(str(params.redirect_uri)).hostname or "")
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        body = f"""<p><b>{who}</b> ({where}) wants to read and change your Anki collection.</p>
<p>Sign in with your AnkiWeb account. Your password goes to AnkiWeb once to check it and is not stored here.</p>
{err}<form method="post" action="/login">
<input type="hidden" name="request" value="{html.escape(request_id)}">
<label>AnkiWeb email <input type="email" name="username" value="{html.escape(username)}" required
 autocomplete="username" {"" if username else "autofocus"}></label>
<label>Password <input type="password" name="password" required autocomplete="current-password"
 {"autofocus" if username else ""}></label>
<button>Allow</button></form>"""
        return HTMLResponse(_page(body), status_code=status, headers={"Cache-Control": "no-store"})

    # ---- codes and tokens ------------------------------------------------------------------------------------------

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        code = self.codes.get(authorization_code)
        if not code or code.client_id != client.client_id or code.expires_at < time.time():
            return None
        return code

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(
            client.client_id, authorization_code.scopes, authorization_code.subject, authorization_code.resource
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        token = self.refresh.get(refresh_token)
        if not token or token.client_id != client.client_id or not self.users.allowed(token.subject):
            return None
        return token

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        if not set(scopes) <= set(refresh_token.scopes):
            raise TokenError("invalid_scope", "scopes exceed the original grant")
        self._drop(refresh_token.token)  # rotation: the old pair goes
        return self._issue(
            client.client_id, scopes or refresh_token.scopes, refresh_token.subject, refresh_token.resource
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        found = self.access.get(token)
        if not found:
            return None
        if (found.expires_at and found.expires_at < time.time()) or not self.users.allowed(found.subject):
            return None
        return found

    async def verify_token(self, token: str) -> AccessToken | None:
        return await self.load_access_token(token)

    async def revoke_token(self, token) -> None:
        if isinstance(token, RefreshToken):
            self._drop(token.token)
        else:
            self.access.pop(token.token, None)
            for r, a in list(self._pair.items()):
                if a == token.token:
                    self._drop(r)
        self._save()

    async def revoke_user(self, user: str) -> None:
        """Sign a user out of every client: their next request gets a 401 and claude.ai asks them to reconnect."""
        for r in [r for r, t in self.refresh.items() if t.subject == user]:
            self._drop(r)
        for a in [a for a, t in self.access.items() if t.subject == user]:
            del self.access[a]
        self._save()
        log.warning("signed out everywhere: %s", user)

    def _issue(self, client_id: str | None, scopes: list[str], user: str | None, resource: str | None) -> OAuthToken:
        if not self.users.allowed(user):
            raise TokenError("invalid_grant", "this account is not allowed on this server")
        assert client_id and user
        access = AccessToken(
            token=secrets.token_urlsafe(32),
            client_id=client_id,
            scopes=scopes,
            expires_at=int(time.time()) + ACCESS_TTL,
            resource=resource,
            subject=user,
            claims={"sub": user},
        )
        refresh = RefreshToken(
            token=secrets.token_urlsafe(32), client_id=client_id, scopes=scopes, resource=resource, subject=user
        )
        self.access[access.token] = access
        self.refresh[refresh.token] = refresh
        self._pair[refresh.token] = access.token
        self._save()
        return OAuthToken(
            access_token=access.token,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            refresh_token=refresh.token,
            scope=" ".join(scopes),
        )

    def _drop(self, refresh_token: str) -> None:
        self.refresh.pop(refresh_token, None)
        self.access.pop(self._pair.pop(refresh_token, ""), None)

    # ---- persistence -----------------------------------------------------------------------------------------------

    def _save(self) -> None:
        now = time.time()
        data = {
            "clients": [c.model_dump(mode="json") for c in self.clients.values()],
            "access": [t.model_dump(mode="json") for t in self.access.values() if (t.expires_at or now + 1) > now],
            "refresh": [t.model_dump(mode="json") for t in self.refresh.values()],
            "pairs": self._pair,
        }
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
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
            self.clients[client.client_id or ""] = client
        for t in data.get("access", []):
            token = AccessToken.model_validate(t)
            self.access[token.token] = token
        for t in data.get("refresh", []):
            token = RefreshToken.model_validate(t)
            self.refresh[token.token] = token
        self._pair = {r: a for r, a in data.get("pairs", {}).items() if r in self.refresh}


def _expired() -> Response:
    return HTMLResponse(_page("<p>This sign-in link has expired. Start again from Claude.</p>"), status_code=400)


def _page(body: str) -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta name="robots" content="noindex"><title>Anki MCP</title><style>
body{{font:16px/1.5 system-ui,sans-serif;max-width:26rem;margin:15vh auto;padding:0 1rem;color:#222}}
label{{display:block}}input{{display:block;width:100%;margin:.4rem 0 1rem;padding:.5rem;font:inherit;
box-sizing:border-box}}button{{padding:.5rem 1.2rem;font:inherit}}.err{{color:#b00}}
@media (prefers-color-scheme:dark){{body{{background:#111;color:#ddd}}}}</style></head>
<body><h1>Anki MCP</h1>{body}</body></html>"""
