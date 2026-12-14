"""Entry point: python -m anki_mcp.server (or the anki-mcp script)."""

from __future__ import annotations

import asyncio
import contextlib
import logging

import uvicorn
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

from .auth import PasswordOAuthProvider
from .config import Settings
from .store import AnkiStore
from .tools import register

INSTRUCTIONS = """Reads and changes the user's Anki collection, which syncs with AnkiWeb (and so with their phone and
desktop) before and after every change. Field contents are HTML. Check list_note_types before adding notes, and
list_decks for deck names. Use Anki search syntax in search_notes. To quiz the user: get_due_cards, show the question,
wait for their answer, show_answer, then answer_card with the rating they choose (or you judge, if they ask you to).
Ask before delete_notes or forget_cards."""


def build(settings: Settings) -> tuple[FastMCP, AnkiStore]:
    store = AnkiStore(settings)
    auth = PasswordOAuthProvider(
        base_url=settings.public_url,
        password=settings.login_password,
        state_path=settings.data_dir / "oauth.json",
        redirect_hosts=settings.redirect_hosts,
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async def retry_loop():
            while True:
                await asyncio.sleep(settings.retry_interval)
                with contextlib.suppress(Exception):
                    await store.retry_pending()

        task = asyncio.create_task(retry_loop())
        first = await store.sync()  # opens the collection; downloads it on the very first run
        logging.getLogger("anki_mcp").info("startup sync: %s %s", first.action, first.detail)
        try:
            yield
        finally:
            task.cancel()
            await store.close()

    mcp = FastMCP("Anki", instructions=INSTRUCTIONS, auth=auth, lifespan=lifespan)
    register(mcp, store)

    @mcp.custom_route("/login", methods=["GET", "POST"])
    async def login(request: Request):
        return await auth.login_page(request)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request):
        return JSONResponse({"ok": True})

    return mcp, store


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    mcp, _ = build(settings)
    app = mcp.http_app(path="/mcp")
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        log_level="info",
    )


if __name__ == "__main__":
    main()
