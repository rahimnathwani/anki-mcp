"""The server as a headless Anki client: it downloads, merges both ways, and follows a full sync from elsewhere."""

from __future__ import annotations

import contextlib
from dataclasses import replace

import pytest
from fastmcp.exceptions import ToolError

from .conftest import call, serving

ALICE = "alice@example.com"


@contextlib.asynccontextmanager
async def as_alice(settings):
    async with serving(settings) as server, server.as_user(ALICE) as c:
        yield c


async def test_first_use_downloads_the_collection(settings, phone):
    async with as_alice(settings) as alice:
        decks = {d["name"]: d for d in (await call(alice, "list_decks"))["decks"]}
        assert decks["Spanish"]["cards"] == 2
        assert decks["Spanish"]["due_new"] == 2


async def test_added_notes_reach_the_phone(settings, phone):
    async with as_alice(settings) as alice:
        out = await call(
            alice,
            "add_notes",
            deck="Spanish::Verbs",
            note_type="Basic",
            notes=[{"fields": {"Front": "comer", "Back": "to eat"}, "tags": ["verb"]}, {"fields": {"Front": "hola"}}],
        )
        assert out["synced"] is True
        assert len(out["added"]) == 1
        assert out["skipped"][0]["reason"] == "duplicate of an existing note"

        phone.sync()
        nids = phone.col.find_notes('"deck:Spanish::Verbs" front:comer')
        assert len(nids) == 1
        assert phone.col.get_note(nids[0]).tags == ["verb"]


async def test_phone_changes_show_up_and_edits_merge(settings, phone):
    async with as_alice(settings) as alice:
        nid = phone.add("Spanish", "gato", "cat")
        phone.sync()
        found = await call(alice, "search_notes", query="front:gato")
        assert found["total"] == 1

        # Both sides edit different notes between syncs: a normal sync merges them.
        hola = phone.col.get_note(phone.col.find_notes("front:hola")[0])
        hola["Back"] = "hello (phone edit)"
        phone.col.update_note(hola)
        await call(alice, "update_notes", updates=[{"note_id": nid, "fields": {"Back": "cat (claude edit)"}}])
        phone.sync()

        assert phone.col.get_note(nid)["Back"] == "cat (claude edit)"
        got = await call(alice, "search_notes", query="front:hola", detail=True)
        assert got["notes"][0]["fields"]["Back"] == "hello (phone edit)"


async def test_search_gives_previews(settings, phone):
    long = "<b>un</b>&nbsp;" + "muy " * 40 + "largo"
    phone.add("Spanish", long, "a very long one")
    phone.sync()
    async with as_alice(settings) as alice:
        found = await call(alice, "search_notes", query="back:*long*")
        note = found["notes"][0]
        assert "fields" not in note and "cards" not in note
        assert note["preview"].startswith("un muy muy")
        assert len(note["preview"]) == 80 and note["preview"].endswith("…")
        full = await call(alice, "get_notes", note_ids=[note["note_id"]])
        assert full["notes"][0]["fields"]["Front"] == long


async def test_review_is_recorded(settings, phone):
    async with as_alice(settings) as alice:
        due = await call(alice, "get_due_cards", deck="Spanish", limit=1)
        card = due["cards"][0]
        assert "answer" not in card
        assert set(card["next_intervals"]) == {"again", "hard", "good", "easy"}

        out = await call(alice, "answer_card", card_id=card["card_id"], rating="good", deck="Spanish")
        assert out["card"]["state"] in ("learning", "review")
        nxt = out["next"]
        assert nxt["card_id"] != card["card_id"] and "question" in nxt and "answer" not in nxt
        assert out["synced"] is True, out
        required = phone.sync()
        n = phone.col.db.scalar("select count() from revlog where cid = ?", card["card_id"])
        server_n = phone.col.db.scalar("select count() from revlog")
        assert n == 1, (required, server_n, out)


async def test_full_sync_from_another_device_wins(settings, phone):
    async with as_alice(settings) as alice:
        await call(alice, "list_decks")  # the server has its copy
        basic = phone.col.models.by_name("Basic")
        phone.col.models.add_field(basic, phone.col.models.new_field("Example"))
        phone.col.models.update_dict(basic)
        phone.sync(upload_if_full=True)

        types = {t["name"]: t for t in (await call(alice, "list_note_types"))["note_types"]}
        assert types["Basic"]["fields"] == ["Front", "Back", "Example"]


async def test_delete_needs_confirmation(settings, phone):
    async with as_alice(settings) as alice:
        nid = (await call(alice, "search_notes", query="front:adiós"))["notes"][0]["note_id"]
        with pytest.raises(ToolError, match="confirm"):
            await call(alice, "delete_notes", note_ids=[nid], confirm=False)
        await call(alice, "delete_notes", note_ids=[nid], confirm=True)
        phone.sync()
        assert phone.col.find_notes("front:adiós") == []


async def test_write_refused_when_sync_fails(settings, phone):
    async with serving(settings) as server, server.as_user(ALICE) as c:
        await call(c, "list_decks")
        # AnkiWeb goes away: point the saved key at a dead port.
        store = server.users.store(ALICE)
        object.__setattr__(store, "s", replace(store.s, sync_endpoint="http://127.0.0.1:9/"))
        (store._auth_path).write_text(
            store._auth_path.read_text().replace(settings.sync_endpoint, "http://127.0.0.1:9/")
        )
        with pytest.raises(ToolError, match="nothing was changed"):
            await call(c, "create_deck", name="Never")
        stats = await call(c, "collection_stats")
        assert stats["last_error"]
        assert "stale" in stats
