# anki-mcp

Remote MCP server for Anki collections, for claude.ai (or any MCP client). It needs no Anki desktop: it is itself a
headless Anki client, built on the official `anki` package, that keeps a copy of each user's collection and syncs it
with AnkiWeb like their phone does. Several people can use one server: each signs in with their own AnkiWeb account.

```mermaid
graph TB
  subgraph Clients
    C[claude.ai connector]
    P[Phone and desktop Anki]
  end
  subgraph Server
    X[Caddy or nginx on 443]
    M[anki-mcp on 127.0.0.1:8840]
    D[data: a collection and sync key per user, OAuth tokens]
  end
  W[AnkiWeb]
  C --> X --> M --> D
  M --> W
  P --> W
```

## How syncing works

| When | What happens |
|---|---|
| **First start** | Downloads the whole collection from AnkiWeb (full download, no media) |
| **Read tool** | Syncs first if the last sync is over 5 minutes old; if AnkiWeb is unreachable, answers from the local copy and says so |
| **Write tool** | Syncs first (if over 60 s old), makes the change, always syncs again. Refuses to write if the first sync fails |
| **Sync after a write fails** | Change kept locally, retried every 2 minutes and on shutdown |
| **Both sides changed** | Normal Anki merge, per note and card (last edit wins on the same note) |
| **AnkiWeb asks for a full sync** (you changed a note type elsewhere) | AnkiWeb wins: the local copy is replaced. Unsynced local changes would be lost, which needs a failed push *and* a note-type change elsewhere |
| **AnkiWeb asks for a full upload** (AnkiWeb empty) | Refused; sync from your own Anki first |

AnkiWeb lets one client sync an account at a time, so a sync that meets the user's phone mid-sync is retried after 2
and 5 seconds. Each user's collection has its own worker thread, so one user's tool calls never overlap, and users
don't wait on each other. A collection unused for 15 minutes is closed and reopened on the next call. Nothing here changes note types or fields, so
the server never forces a full sync on your devices. Media isn't synced: cards referring to images still work
everywhere else, but this server can't add images.

## Tools

| Group | Tools |
|---|---|
| **Browse** | `list_decks`, `list_note_types`, `list_tags`, `search_notes` (Anki search syntax), `get_notes`, `collection_stats` |
| **Edit** | `add_notes` (batch, skips duplicates), `update_notes`, `change_tags`, `create_deck`, `rename_deck`, `move_notes` |
| **Study** | `get_due_cards`, `show_answer`, `answer_card` (a real review: goes into Anki's history and scheduling) |
| **Schedule** | `set_suspended`, `set_due_date`, `forget_cards` (needs `confirm`) |
| **Delete** | `delete_notes` (needs `confirm`) |
| **Sync** | `sync` (forces one, shows status) |

## Users and sign-in

| Piece | How |
|---|---|
| **Who may use it** | `ALLOWED_USERS` in `.env`: AnkiWeb emails, comma-separated |
| **Sign-in** | claude.ai's connector uses OAuth: it opens `/login`, the user enters their AnkiWeb email and password |
| **Check** | Allowlist first (nobody else's password is ever sent to AnkiWeb), then AnkiWeb itself |
| **Success** | AnkiWeb's sync key replaces the user's saved one; their collection starts downloading in the background |
| **Failure** | Nothing changes: an existing sync key and existing connections keep working |
| **Password** | Sent to AnkiWeb once, never stored or logged |
| **Lockout** | 5 failed sign-ins per email (30 overall) in 15 minutes locks sign-in for that window |
| **Removed from `ALLOWED_USERS`** | Their tokens stop working at once (after a restart with the new `.env`); their data stays in `data/users/` until deleted |
| **AnkiWeb rejects the sync key** (password changed) | Key deleted, all their tokens revoked: claude.ai asks them to reconnect. Their collection and unsynced changes stay |
| **Redirects** | Only hosts in `OAUTH_REDIRECT_HOSTS` (claude.ai by default) may register as clients |

Data per user lives in `data/users/<hash of email>/`. Tokens survive restarts (`data/oauth.json`); deleting that file
with the container stopped signs everyone out.

## Deploy

1. **DNS**: an A (and AAAA) record for your host, pointing at the server.
2. **Config**: `cp .env.example .env`, then fill in `PUBLIC_URL` and `ALLOWED_USERS`. No passwords go in `.env`.
3. **Push**: `ANKI_VPS=hermitator deploy/push.sh`. It copies the repo to `/srv/anki-mcp/app` (data in
   `/srv/anki-mcp/data`, uid 10001), installs `/etc/caddy/conf.d/anki-mcp.caddy` if the host's Caddy uses `conf.d`
   (validated, then reloaded, never restarted), and runs `podman compose` or `docker compose` with
   `deploy/compose.yml`. On an nginx host, use `deploy/nginx.conf.example` instead.
4. **Check**: `curl https://<host>/healthz`.
5. **Connect** (each user): claude.ai → Settings → Connectors → Add custom connector → `https://<host>/mcp` →
   Connect → AnkiWeb email and password. The log shows `signed in` and then `full download` for that user.

Changing `ALLOWED_USERS`: edit `.env` and run `deploy/push.sh` again.

**Backups**: each `data/users/*/collection.anki2` is a full copy of that user's collection; AnkiWeb and their devices
hold it too.

## Develop

```zsh
uv sync
uv run pytest      # runs Anki's own sync server locally with several accounts; extra collections play the phones
uv run ruff check src tests
```

The `anki` version is pinned (`26.11`). Bump it together with your desktop Anki: the sync protocol changes between
major versions.
