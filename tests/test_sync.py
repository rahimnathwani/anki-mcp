"""The server as a headless Anki client: it downloads, merges both ways, and follows a full sync from elsewhere."""

from __future__ import annotations

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from anki_mcp.server import build


async def call(client: Client, tool: str, **args):
    return (await client.call_tool(tool, args)).data


@pytest.fixture
async def client(settings, phone):
    mcp, _store = build(settings)
    async with Client(mcp) as c:
        yield c


async def test_first_start_downloads_the_collection(client):
    decks = {d["name"]: d for d in (await call(client, "list_decks"))["decks"]}
    assert decks["Spanish"]["cards"] == 2
    assert decks["Spanish"]["due_new"] == 2


async def test_added_notes_reach_the_phone(client, phone):
    out = await call(
        client,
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


async def test_phone_changes_show_up_and_edits_merge(client, phone):
    nid = phone.add("Spanish", "gato", "cat")
    phone.sync()
    found = await call(client, "search_notes", query="front:gato")
    assert found["total"] == 1

    # Both sides edit different notes between syncs: a normal sync merges them.
    hola = phone.col.get_note(phone.col.find_notes("front:hola")[0])
    hola["Back"] = "hello (phone edit)"
    phone.col.update_note(hola)
    await call(client, "update_notes", updates=[{"note_id": nid, "fields": {"Back": "cat (claude edit)"}}])
    phone.sync()

    assert phone.col.get_note(nid)["Back"] == "cat (claude edit)"
    got = await call(client, "search_notes", query="front:hola")
    assert got["notes"][0]["fields"]["Back"] == "hello (phone edit)"


async def test_review_is_recorded(client, phone):
    due = await call(client, "get_due_cards", deck="Spanish", limit=1)
    card = due["cards"][0]
    assert "answer" not in card
    assert set(card["next_intervals"]) == {"again", "hard", "good", "easy"}

    out = await call(client, "answer_card", card_id=card["card_id"], rating="good")
    assert out["card"]["state"] in ("learning", "review")
    phone.sync()
    assert phone.col.db.scalar("select count() from revlog where cid = ?", card["card_id"]) == 1


async def test_full_sync_from_another_device_wins(client, phone):
    basic = phone.col.models.by_name("Basic")
    phone.col.models.add_field(basic, phone.col.models.new_field("Example"))
    phone.col.models.update_dict(basic)
    phone.sync(upload_if_full=True)

    types = {t["name"]: t for t in (await call(client, "list_note_types"))["note_types"]}
    assert types["Basic"]["fields"] == ["Front", "Back", "Example"]


async def test_delete_needs_confirmation(client, phone):
    nid = (await call(client, "search_notes", query="front:adiós"))["notes"][0]["note_id"]
    with pytest.raises(ToolError, match="confirm"):
        await call(client, "delete_notes", note_ids=[nid], confirm=False)
    await call(client, "delete_notes", note_ids=[nid], confirm=True)
    phone.sync()
    assert phone.col.find_notes("front:adiós") == []


async def test_write_refused_when_sync_fails(settings, phone, sync_server):
    from dataclasses import replace

    mcp, _store = build(replace(settings, sync_endpoint="http://127.0.0.1:9/"))
    async with Client(mcp) as c:
        with pytest.raises(ToolError, match="nothing was changed"):
            await call(c, "create_deck", name="Never")
        stats = await call(c, "collection_stats")
        assert stats["last_error"]
