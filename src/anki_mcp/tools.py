"""The MCP tools. Each one runs a small function against the collection through AnkiStore.read or .write."""

from __future__ import annotations

import re
import time
from typing import Annotated, Any, Literal

from anki.cards import Card
from anki.collection import AddNoteRequest, Collection
from anki.errors import NotFoundError
from anki.notes import Note
from anki.scheduler_pb2 import CardAnswer
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from pydantic import BaseModel, Field

from .store import LoginLost, SyncProblem, SyncReport
from .users import Users

READ = {"readOnlyHint": True, "openWorldHint": False}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False}

QUEUES = {
    -3: "buried",
    -2: "buried",
    -1: "suspended",
    0: "new",
    1: "learning",
    2: "review",
    3: "learning",
    4: "preview",
}
RATINGS = {"again": CardAnswer.AGAIN, "hard": CardAnswer.HARD, "good": CardAnswer.GOOD, "easy": CardAnswer.EASY}
STYLE = re.compile(r"<style\b.*?</style>", re.DOTALL | re.IGNORECASE)
TAG = re.compile(r"<[^>]+>")
PREVIEW_CHARS = 80


class NewNote(BaseModel):
    fields: dict[str, str] = Field(description="Field name to HTML content, e.g. {'Front': 'hola', 'Back': 'hello'}")
    tags: list[str] = Field(default_factory=list)


class NoteUpdate(BaseModel):
    note_id: int
    fields: dict[str, str] | None = Field(None, description="Only the fields to change; others are kept")
    tags: list[str] | None = Field(None, description="Replaces all of the note's tags when given")


# ---- helpers (worker thread) ----------------------------------------------------------------------------------------


def _deck_id(col: Collection, name: str, *, create: bool = False) -> int:
    did = col.decks.id_for_name(name)
    if did is None:
        if not create:
            raise ToolError(f"no deck named {name!r}; list_decks shows the names")
        did = col.decks.id(name, create=True)
    return int(did)


def _notetype(col: Collection, name: str) -> dict:
    nt = col.models.by_name(name)
    if nt is None:
        names = ", ".join(n.name for n in col.models.all_names_and_ids())
        raise ToolError(f"no note type named {name!r}; there are: {names}")
    return nt


def _card_info(col: Collection, card: Card) -> dict[str, Any]:
    info: dict[str, Any] = {
        "card_id": card.id,
        "deck": col.decks.name(card.current_deck_id()),
        "template": card.template()["name"],
        "state": QUEUES.get(card.queue, str(card.queue)),
        "interval_days": card.ivl,
        "reviews": card.reps,
        "lapses": card.lapses,
    }
    if card.queue in (2, 3):
        info["due_in_days"] = card.due - col.sched.today
    if card.flags:
        info["flag"] = card.user_flag()
    return info


def _note_info(col: Collection, note: Note, *, with_cards: bool = True) -> dict[str, Any]:
    info: dict[str, Any] = {
        "note_id": note.id,
        "note_type": note.note_type()["name"],
        "fields": dict(note.items()),
        "tags": note.tags,
    }
    if with_cards:
        info["cards"] = [_card_info(col, c) for c in note.cards()]
    return info


def _preview(html: str) -> str:
    text = " ".join(TAG.sub(" ", STYLE.sub("", html)).replace("&nbsp;", " ").split())
    return text if len(text) <= PREVIEW_CHARS else text[: PREVIEW_CHARS - 1] + "…"


def _note_preview(col: Collection, note: Note) -> dict[str, Any]:
    return {
        "note_id": note.id,
        "note_type": note.note_type()["name"],
        "preview": _preview(note.fields[0]),
        "tags": note.tags,
    }


def _render(card: Card, *, answer: bool) -> str:
    html = card.answer() if answer else card.question()
    return STYLE.sub("", html).strip()


def _due_cards(col: Collection, deck: str | None, limit: int, *, include_answer: bool) -> dict[str, Any]:
    """The next cards Anki would show for a deck (all decks when None), leaving the selected deck as it was."""
    before = col.decks.get_current_id()
    if deck:
        col.decks.select(_deck_id(col, deck))
    try:
        queued = col.sched.get_queued_cards(fetch_limit=limit)
        cards = []
        for qc in queued.cards:
            card = col.get_card(qc.card.id)
            labels = col.sched.describe_next_states(qc.states)
            item = {
                "card_id": card.id,
                "note_id": card.nid,
                "deck": col.decks.name(card.current_deck_id()),
                "state": QUEUES.get(card.queue, str(card.queue)),
                "question": _render(card, answer=False),
                "next_intervals": dict(zip(RATINGS, labels)),
            }
            if include_answer:
                item["answer"] = _render(card, answer=True)
            cards.append(item)
        remaining = {"new": queued.new_count, "learning": queued.learning_count, "review": queued.review_count}
        return {"remaining": remaining, "cards": cards}
    finally:
        if deck and col.decks.get_current_id() != before:
            col.decks.select(before)


def _cards_of_notes(col: Collection, note_ids: list[int]) -> list[int]:
    return [int(c) for nid in note_ids for c in col.card_ids_of_note(nid)]


def _sync_note(report: SyncReport) -> dict[str, Any]:
    out: dict[str, Any] = {"synced": report.ok}
    if not report.ok:
        out["sync_problem"] = f"saved on the server but not yet on AnkiWeb ({report.detail}); it will retry"
    if report.action == "full download":
        out["sync_note"] = report.detail
    if report.server_message:
        out["ankiweb_message"] = report.server_message
    return out


def _stale_note(report: SyncReport) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not report.ok:
        out["stale"] = f"could not sync with AnkiWeb, showing the last synced copy ({report.detail})"
    if report.action == "full download":
        out["sync_note"] = report.detail
    return out


# ---- tools ----------------------------------------------------------------------------------------------------------


def current_user() -> str:
    """The signed-in user of this request, from the access token."""
    token = get_access_token()
    if token is None or not token.subject:
        raise ToolError("not signed in")
    return token.subject


RECONNECT = "Disconnect and reconnect the Anki connector in Claude's settings to sign in again."


def register(mcp: FastMCP, users: Users) -> None:
    async def run(op):
        try:
            return await users.run(current_user(), op)
        except LoginLost as e:
            raise ToolError(f"{e}. {RECONNECT}") from e
        except SyncProblem as e:
            raise ToolError(str(e)) from e

    async def read(fn):
        result, report = await run(lambda store: store.read(fn))
        return result | _stale_note(report) if isinstance(result, dict) else result

    async def write(fn):
        result, report = await run(lambda store: store.write(fn))
        return result | _sync_note(report)

    @mcp.tool(annotations=READ)
    async def sync() -> dict:
        """Sync with AnkiWeb now and report the result. Other tools already sync on their own; use this after
        changing cards on another device, or to check the connection."""
        user = current_user()
        report = await run(lambda store: store.sync())
        if report.login_lost:
            raise ToolError(f"{report.detail}. {RECONNECT}")
        return {
            "ok": report.ok,
            "action": report.action,
            "detail": report.detail or None,
            "ankiweb_message": report.server_message or None,
        } | users.store(user).status()

    @mcp.tool(annotations=READ)
    async def list_decks() -> dict:
        """All decks with their card totals and what is due today (new, learning, review: the counts Anki's deck list
        shows, after daily limits)."""

        def fn(col: Collection) -> dict:
            due: dict[int, tuple[int, int, int]] = {}

            def walk(node) -> None:
                due[node.deck_id] = (node.new_count, node.learn_count, node.review_count)
                for child in node.children:
                    walk(child)

            walk(col.sched.deck_due_tree())
            decks = []
            for d in col.decks.all_names_and_ids():
                new, learn, review = due.get(d.id, (0, 0, 0))
                decks.append(
                    {
                        "name": d.name,
                        "deck_id": d.id,
                        "cards": col.decks.card_count(d.id, include_subdecks=True),
                        "due_new": new,
                        "due_learning": learn,
                        "due_review": review,
                    }
                )
            return {"decks": decks}

        return await read(fn)

    @mcp.tool(annotations=READ)
    async def list_note_types() -> dict:
        """Note types with their field names and card templates. Check this before adding notes."""

        def fn(col: Collection) -> dict:
            out = []
            for entry in col.models.all_names_and_ids():
                nt = col.models.get(entry.id)
                out.append(
                    {
                        "name": nt["name"],
                        "fields": col.models.field_names(nt),
                        "templates": [t["name"] for t in nt["tmpls"]],
                        "cloze": nt["type"] == 1,
                        "notes": col.models.use_count(nt),
                    }
                )
            return {"note_types": out}

        return await read(fn)

    @mcp.tool(annotations=READ)
    async def list_tags() -> dict:
        """Every tag in the collection."""
        return await read(lambda col: {"tags": col.tags.all()})

    @mcp.tool(annotations=READ)
    async def search_notes(
        query: Annotated[
            str,
            Field(
                description="Anki search syntax, e.g. 'deck:Spanish tag:verbs', 'is:due', "
                "'added:7', 'front:*hola*', '\"exact phrase\"'. Empty matches all."
            ),
        ] = "",
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
        detail: Annotated[
            bool, Field(description="Return every field's full HTML and each card's state, not just a preview")
        ] = False,
    ) -> dict:
        """Find notes with Anki's search syntax. Returns each note's id, type, tags and a short plain-text preview of
        its first field; get_notes (or detail=true) gives the full fields and cards."""

        def fn(col: Collection) -> dict:
            try:
                ids = list(col.find_notes(query))
            except Exception as e:
                raise ToolError(f"bad search: {e}") from e
            page = [col.get_note(n) for n in ids[offset : offset + limit]]
            notes = [_note_info(col, n) if detail else _note_preview(col, n) for n in page]
            return {"total": len(ids), "offset": offset, "notes": notes}

        return await read(fn)

    @mcp.tool(annotations=READ)
    async def get_notes(note_ids: list[int]) -> dict:
        """Full details of notes by id, with every card's deck and scheduling state."""

        def fn(col: Collection) -> dict:
            notes, missing = [], []
            for nid in note_ids:
                try:
                    notes.append(_note_info(col, col.get_note(nid)))
                except NotFoundError:
                    missing.append(nid)
            return {"notes": notes} | ({"not_found": missing} if missing else {})

        return await read(fn)

    @mcp.tool(annotations=READ)
    async def collection_stats() -> dict:
        """Totals for the collection, what was studied today, and the sync status."""
        user = current_user()

        def fn(col: Collection) -> dict:
            tree = col.sched.deck_due_tree()
            return {
                "notes": col.note_count(),
                "cards": col.card_count(),
                "due_today": {"new": tree.new_count, "learning": tree.learn_count, "review": tree.review_count},
                "suspended": len(col.find_cards("is:suspended")),
                "studied_today": re.sub(r"<[^>]+>", " ", col.studied_today()).strip(),
            }

        return await read(fn) | users.store(user).status()

    @mcp.tool(annotations=READ)
    async def get_due_cards(
        deck: Annotated[
            str | None, Field(description="Deck name; its subdecks are included. Omit for all decks.")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=50)] = 5,
        include_answer: Annotated[
            bool, Field(description="Include the back. Leave off while quizzing so the answer isn't revealed early.")
        ] = False,
    ) -> dict:
        """The next cards to study, in Anki's own order and within the deck's daily limits, rendered as HTML. For
        quizzing: show the question, let the user answer, then call answer_card with how it went (it returns the next
        card, so this is only needed to start)."""

        return await read(lambda col: _due_cards(col, deck, limit, include_answer=include_answer))

    @mcp.tool(annotations=READ)
    async def show_answer(card_id: int) -> dict:
        """The back of a card, rendered as HTML."""

        def fn(col: Collection) -> dict:
            card = col.get_card(card_id)
            return {"card_id": card_id, "answer": _render(card, answer=True)}

        return await read(fn)

    @mcp.tool(annotations=WRITE)
    async def answer_card(
        card_id: int,
        rating: Literal["again", "hard", "good", "easy"],
        seconds_taken: Annotated[float, Field(ge=0, le=600, description="Time the user spent, for Anki's stats")] = 10,
        deck: Annotated[
            str | None,
            Field(
                description="Deck to take the next card from, as given to get_due_cards. Defaults to this card's deck."
            ),
        ] = None,
    ) -> dict:
        """Record a review, exactly as pressing that button in Anki would, and schedule the card's next review.
        Also returns the next card due in the deck (question only), or next=null when the deck is done for today."""

        def fn(col: Collection) -> dict:
            card = col.get_card(card_id)
            if card.queue < 0:
                raise ToolError(f"card {card_id} is {QUEUES[card.queue]}; unsuspend or unbury it first")
            card.timer_started = time.time() - seconds_taken
            states = col._backend.get_scheduling_states(card_id)
            col.sched.answer_card(col.sched.build_answer(card=card, states=states, rating=RATINGS[rating]))
            card.load()
            upcoming = _due_cards(col, deck or col.decks.name(card.current_deck_id()), 1, include_answer=False)
            return {
                "card_id": card_id,
                "rated": rating,
                "card": _card_info(col, card),
                "next": upcoming["cards"][0] if upcoming["cards"] else None,
                "remaining": upcoming["remaining"],
            }

        return await write(fn)

    @mcp.tool(annotations=WRITE)
    async def add_notes(
        deck: Annotated[str, Field(description="Deck name; 'Parent::Child' for a subdeck. Created if missing.")],
        note_type: Annotated[str, Field(description="e.g. 'Basic', 'Basic (and reversed card)', 'Cloze'")],
        notes: Annotated[list[NewNote], Field(min_length=1, max_length=200)],
        allow_duplicates: bool = False,
    ) -> dict:
        """Add notes to a deck. Field values are HTML (use <br> for line breaks; cloze deletions as {{c1::text}}).
        Notes whose first field duplicates an existing note of the same type are skipped unless allow_duplicates."""

        def fn(col: Collection) -> dict:
            nt = _notetype(col, note_type)
            names = col.models.field_names(nt)
            did = _deck_id(col, deck, create=True)
            requests, skipped = [], []
            for i, spec in enumerate(notes):
                unknown = set(spec.fields) - set(names)
                if unknown:
                    skipped.append({"index": i, "reason": f"unknown fields {sorted(unknown)}; {note_type} has {names}"})
                    continue
                note = col.new_note(nt)
                for k, v in spec.fields.items():
                    note[k] = v
                note.tags = [t.replace(" ", "_") for t in spec.tags]
                check = note.fields_check()
                if check == 1:  # EMPTY
                    skipped.append({"index": i, "reason": "first field is empty"})
                    continue
                if check == 2 and not allow_duplicates:  # DUPLICATE
                    skipped.append({"index": i, "reason": "duplicate of an existing note"})
                    continue
                if check in (3, 4):  # MISSING_CLOZE, NOTETYPE_NOT_CLOZE
                    skipped.append(
                        {
                            "index": i,
                            "reason": "cloze note without {{c1::...}}"
                            if check == 3
                            else "cloze markers in a non-cloze note type",
                        }
                    )
                    continue
                requests.append((i, AddNoteRequest(note=note, deck_id=did)))
            if requests:
                col.add_notes([r for _, r in requests])
            added = [{"index": i, "note_id": r.note.id} for i, r in requests]
            return {"deck": deck, "added": added, "skipped": skipped}

        return await write(fn)

    @mcp.tool(annotations=WRITE)
    async def update_notes(updates: Annotated[list[NoteUpdate], Field(min_length=1, max_length=200)]) -> dict:
        """Change fields and/or replace tags of existing notes. Unmentioned fields stay as they are."""

        def fn(col: Collection) -> dict:
            changed, errors = [], []
            to_save = []
            for u in updates:
                try:
                    note = col.get_note(u.note_id)
                except NotFoundError:
                    errors.append({"note_id": u.note_id, "error": "not found"})
                    continue
                unknown = set(u.fields or {}) - set(note.keys())
                if unknown:
                    errors.append(
                        {"note_id": u.note_id, "error": f"unknown fields {sorted(unknown)}; has {note.keys()}"}
                    )
                    continue
                for k, v in (u.fields or {}).items():
                    note[k] = v
                if u.tags is not None:
                    note.tags = [t.replace(" ", "_") for t in u.tags]
                to_save.append(note)
                changed.append(u.note_id)
            if to_save:
                col.update_notes(to_save)
            return {"updated": changed} | ({"errors": errors} if errors else {})

        return await write(fn)

    @mcp.tool(annotations=WRITE)
    async def change_tags(
        note_ids: list[int],
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> dict:
        """Add and/or remove tags on notes, keeping their other tags."""

        def fn(col: Collection) -> dict:
            if add:
                col.tags.bulk_add(note_ids, " ".join(t.replace(" ", "_") for t in add))
            if remove:
                col.tags.bulk_remove(note_ids, " ".join(t.replace(" ", "_") for t in remove))
            return {"note_ids": note_ids, "added": add or [], "removed": remove or []}

        return await write(fn)

    @mcp.tool(annotations=WRITE)
    async def create_deck(name: Annotated[str, Field(description="'Parent::Child' for a subdeck")]) -> dict:
        """Create a deck (and its missing parents). Does nothing if it already exists."""

        def fn(col: Collection) -> dict:
            existed = col.decks.id_for_name(name) is not None
            return {"deck": name, "deck_id": _deck_id(col, name, create=True), "created": not existed}

        return await write(fn)

    @mcp.tool(annotations=WRITE)
    async def rename_deck(old_name: str, new_name: str) -> dict:
        """Rename a deck; 'A::B' moves it under A."""

        def fn(col: Collection) -> dict:
            col.decks.rename(_deck_id(col, old_name), new_name)
            return {"renamed": old_name, "to": new_name}

        return await write(fn)

    @mcp.tool(annotations=WRITE)
    async def move_notes(note_ids: list[int], deck: Annotated[str, Field(description="Created if missing")]) -> dict:
        """Move all cards of these notes to a deck."""

        def fn(col: Collection) -> dict:
            cids = _cards_of_notes(col, note_ids)
            col.set_deck(cids, _deck_id(col, deck, create=True))
            return {"moved_cards": len(cids), "deck": deck}

        return await write(fn)

    @mcp.tool(annotations=WRITE)
    async def set_suspended(card_ids: list[int], suspended: bool) -> dict:
        """Suspend cards (skipped in reviews) or unsuspend them."""

        def fn(col: Collection) -> dict:
            if suspended:
                col.sched.suspend_cards(card_ids)
            else:
                col.sched.unsuspend_cards(card_ids)
            return {"card_ids": card_ids, "suspended": suspended}

        return await write(fn)

    @mcp.tool(annotations=WRITE)
    async def set_due_date(
        card_ids: list[int],
        days: Annotated[
            str,
            Field(
                description="'0' today, '1' tomorrow, '3-7' a random day in that range; "
                "add '!' (e.g. '5!') to also set the interval to that many days"
            ),
        ],
    ) -> dict:
        """Reschedule cards without recording a review (keeps their history, unlike rating them)."""

        def fn(col: Collection) -> dict:
            if not re.fullmatch(r"\d+(-\d+)?!?", days):
                raise ToolError("days looks like '0', '3', '3-7' or '5!'")
            col.sched.set_due_date(card_ids, days)
            return {"card_ids": card_ids, "due": days}

        return await write(fn)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def forget_cards(card_ids: list[int], confirm: Annotated[bool, Field(description="Must be true")]) -> dict:
        """Reset cards to new, discarding their scheduling progress (review history is kept)."""
        if not confirm:
            raise ToolError("set confirm=true after the user has agreed to reset these cards")

        def fn(col: Collection) -> dict:
            col.sched.schedule_cards_as_new(card_ids, restore_position=True, reset_counts=False)
            return {"reset_to_new": card_ids}

        return await write(fn)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def delete_notes(note_ids: list[int], confirm: Annotated[bool, Field(description="Must be true")]) -> dict:
        """Delete notes and all their cards, on every device after the sync. Ask the user first."""
        if not confirm:
            raise ToolError("set confirm=true after the user has agreed to delete these notes")

        def fn(col: Collection) -> dict:
            out = col.remove_notes(note_ids)
            return {"deleted_notes": len(note_ids), "deleted_cards": out.count}

        return await write(fn)
