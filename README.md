# anki-mcp

A remote MCP server for Anki that syncs with AnkiWeb, so you can use your flashcards from claude.ai (or any MCP
client) without Anki running on your computer.

Existing Anki MCP servers talk to the Anki desktop app through AnkiConnect, so the app has to be open on a machine
that's on. This one instead *is* an Anki client: it's built on the official `anki` Python package (the same Rust sync
engine the desktop app uses), keeps its own copy of each user's collection on your server, and syncs it with AnkiWeb
before and after changes, the way your phone does. Ask Claude to "make 20 cards from this article" or "quiz me on
what's due in Spanish", and the cards and reviews show up on your phone after its next sync.

Unofficial: not affiliated with Anki or AnkiWeb.

```mermaid
graph TB
  subgraph Clients
    C[claude.ai connector]
    P[Phone and desktop Anki]
  end
  subgraph Your server
    X[Caddy or nginx on 443]
    M[anki-mcp on 127.0.0.1 port 8840]
    D[One collection and sync key per user plus OAuth tokens]
  end
  W[AnkiWeb]
  C --> X --> M --> D
  M --> W
  P --> W
```

## Tools

| Group | Tools |
|---|---|
| **Browse** | `list_decks`, `list_note_types`, `list_tags`, `search_notes` (Anki search syntax, short previews), `get_notes` (full fields), `collection_stats` |
| **Edit** | `add_notes` (batch, skips duplicates), `update_notes`, `change_tags`, `create_deck`, `rename_deck`, `move_notes` |
| **Study** | `get_due_cards`, `show_answer`, `answer_card` (a real review: goes into Anki's history and scheduling; returns the next card) |
| **Schedule** | `set_suspended`, `set_due_date`, `forget_cards` (needs `confirm`) |
| **Delete** | `delete_notes` (needs `confirm`) |
| **Sync** | `sync` (forces one, shows status) |

No tool changes note types or fields, so the server never forces a one-way full sync on your devices.

## How syncing works

| When | What happens |
|---|---|
| **First use** | Downloads the user's whole collection from AnkiWeb (no media) |
| **Read tool** | Syncs first if the last sync is over 5 minutes old; if AnkiWeb is unreachable, answers from the local copy and says so |
| **Write tool** | Syncs first (if over 60 s old), makes the change, always syncs again. Refuses to write if the first sync fails |
| **Sync after a write fails** | Change kept locally, retried every 2 minutes and on shutdown |
| **Phone syncing at the same moment** | AnkiWeb allows one sync per account at a time; retried after 2 and 5 seconds |
| **Both sides changed** | Normal Anki merge, per note and card (last edit wins on the same note) |
| **AnkiWeb asks for a full sync** (note type changed elsewhere) | AnkiWeb wins: the local copy is replaced. Your devices are the source of truth |
| **AnkiWeb asks for a full upload** (AnkiWeb empty) | Refused; sync from your own Anki first |

Each user's collection has its own worker thread, so one user's calls never overlap and users don't wait on each
other. Collections unused for 15 minutes are closed and reopened on demand. Media isn't synced: cards with images
still work on your devices, but this server can't add images.

## Users and sign-in

Several people can share one server. Each signs in with their own AnkiWeb account and gets their own collection.

| Piece | How |
|---|---|
| **Who may use it** | `ALLOWED_USERS` in `.env`: AnkiWeb emails, comma-separated |
| **Sign-in** | The connector uses OAuth: it opens `/login`, where the user enters their AnkiWeb email and password |
| **Check** | Allowlist first (so nobody else's password is ever sent to AnkiWeb), then AnkiWeb itself |
| **Success** | AnkiWeb's sync key replaces the user's saved one; their collection starts downloading in the background |
| **Failure** | Nothing changes: an existing sync key and existing connections keep working |
| **Password** | Sent to AnkiWeb once, never stored or logged. Only the sync key is kept |
| **Lockout** | 5 failed sign-ins per email (30 overall) in 15 minutes locks sign-in for that window |
| **Removed from `ALLOWED_USERS`** | Their tokens stop working after the next restart; their data stays in `data/users/` until deleted |
| **AnkiWeb rejects the sync key** (password changed) | Key deleted and all their tokens revoked, so Claude asks them to reconnect. Their collection and unsynced changes stay |
| **Redirects** | Only hosts in `OAUTH_REDIRECT_HOSTS` (claude.ai by default) may register as OAuth clients |

**Trust:** users type their AnkiWeb password into your server's page, and the server holds a full copy of their
collection and a working sync key. Run it for yourself and people who trust you.

## Run it

You need a server with Docker or Podman, a domain name, and a reverse proxy with HTTPS (Caddy or nginx).

1. **DNS**: point an A (and AAAA) record for your host at the server.
2. **Config**: `cp .env.example .env`, then set `PUBLIC_URL` (e.g. `https://anki.example.com`) and `ALLOWED_USERS`.
   No passwords go in `.env`.
3. **Start**, either way:
   - **By hand on the server**: `mkdir -p data && sudo chown 10001:10001 data`, then
     `ANKI_MCP_DATA=$PWD/data docker compose -f deploy/compose.yml --env-file .env up -d --build`, and point your
     proxy at `127.0.0.1:8840` (`deploy/anki.caddy` with the domain and port filled in, or
     `deploy/nginx.conf.example`).
   - **From your machine**: `ANKI_VPS=root@your-server deploy/push.sh`. It copies the repo to `/srv/anki-mcp/app`
     (data in `/srv/anki-mcp/data`), installs a Caddy site into `/etc/caddy/conf.d/` if the host's Caddy imports that
     folder (validated, then reloaded), and starts the container with `podman compose` or `docker compose`.
4. **Check**: `curl https://<host>/healthz` returns `{"ok":true}`.
5. **Connect** (each user): in claude.ai, Settings → Connectors → Add custom connector → `https://<host>/mcp` →
   Connect, then sign in with AnkiWeb.

The server listens on 127.0.0.1 only, with host networking; only the proxy faces the internet. To change who may sign
in, edit `ALLOWED_USERS` and restart.

**Settings** (all optional, in `.env`): `READ_SYNC_MAX_AGE` (300), `WRITE_SYNC_MAX_AGE` (60), `IDLE_CLOSE_SECONDS`
(900), `OAUTH_REDIRECT_HOSTS`, `PORT` (8840), and `ANKI_SYNC_ENDPOINT` to use a
[self-hosted Anki sync server](https://docs.ankiweb.net/sync-server.html) instead of AnkiWeb.

**Backups**: each `data/users/*/collection.anki2` is a full copy of that user's collection; AnkiWeb and their devices
hold it too.

## Caveats

- **AnkiWeb is built for Anki's own apps.** This uses Anki's official sync code and syncs only when tools are used, not
  on a timer, but it is a third-party client. For a small group that's light traffic; if that worries you, point it
  and your devices at a self-hosted sync server.
- **Version pinning**: the `anki` package is pinned (`26.11`). Bump it along with your desktop Anki; the sync protocol
  changes between major versions.
- **Tested with** claude.ai's custom connectors and AnkiWeb. Other MCP clients with OAuth support should work but
  haven't been tried.

## Develop

```zsh
uv sync
uv run pytest      # starts Anki's own sync server locally with several accounts; extra collections play the phones
uv run ruff check src tests
```

The tests run real syncs, not mocks: first download, merges in both directions, reviews, a full sync started on
another device, sync collisions, and the whole OAuth sign-in with allowlist, lockout and per-user isolation.

## License

AGPL-3.0-or-later, the same as the `anki` package it builds on.
