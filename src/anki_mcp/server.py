"""Entry point: python -m anki_mcp.server (or the anki-mcp script)."""

from __future__ import annotations

import asyncio
import contextlib
import logging

import uvicorn
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

from .auth import AnkiWebOAuthProvider
from .config import Settings
from .tools import register
from .users import Users

INSTRUCTIONS = """Reads and changes the signed-in user's Anki collection, which syncs with AnkiWeb (and so with their
phone and desktop) around every change. Field contents are HTML.
- Adding: check list_note_types for field names and list_decks for deck names first.
- Finding: search_notes takes Anki search syntax and returns short previews; get_notes gives full fields and cards.
- Quizzing: get_due_cards (question only), show the question, wait for the user's answer, show_answer, then
  answer_card with the rating they choose (or you judge, if they ask you to). answer_card returns the next card, so
  carry on from it until next is null.
- Media: images and audio are not synced here, so <img> and [sound:...] in fields name files you cannot open. Describe
  them by file name; don't add notes that rely on new media.
- Ask the user before delete_notes or forget_cards."""


def build(settings: Settings) -> tuple[FastMCP, Users, AnkiWebOAuthProvider]:
    users = Users(settings)
    auth = AnkiWebOAuthProvider(
        base_url=settings.public_url,
        users=users,
        state_path=settings.data_dir / "oauth.json",
        redirect_hosts=settings.redirect_hosts,
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async def housekeeping():
            while True:
                await asyncio.sleep(settings.retry_interval)
                try:
                    await users.housekeeping()
                except Exception:
                    logging.getLogger("anki_mcp").exception("housekeeping failed")

        task = asyncio.create_task(housekeeping())
        logging.getLogger("anki_mcp").info("allowed users: %d", len(settings.allowed_users))
        try:
            yield
        finally:
            task.cancel()
            await users.close()

    mcp = FastMCP("Anki", instructions=INSTRUCTIONS, auth=auth, lifespan=lifespan)
    register(mcp, users)

    @mcp.custom_route("/login", methods=["GET", "POST"])
    async def login(request: Request):
        return await auth.login_page(request)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request):
        return JSONResponse({"ok": True})

    return mcp, users, auth


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    mcp, _, _ = build(settings)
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
