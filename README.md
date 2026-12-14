# anki-mcp

Remote MCP server for an Anki collection, for claude.ai (or any MCP client). It needs no Anki desktop: it is itself
a headless Anki client, built on the official `anki` package, that keeps its own copy of the collection and syncs it
with AnkiWeb like your phone does.

```mermaid
graph TB
  subgraph Clients
    C[claude.ai connector]
    P[Phone and desktop Anki]
  end
  subgraph Server
    X[Caddy or nginx on 443]
    M[anki-mcp on 127.0.0.1:8840]
    D[data: collection, sync key, OAuth tokens]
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
| **Read tool** | Syncs first if the last sync is over 60 s old; if AnkiWeb is unreachable, answers from the local copy and says so |
| **Write tool** | Syncs first (over 10 s old), makes the change, syncs again. Refuses to write if the first sync fails |
| **Sync after a write fails** | Change kept locally, retried every 2 minutes and on shutdown |
| **Both sides changed** | Normal Anki merge, per note and card (last edit wins on the same note) |
| **AnkiWeb asks for a full sync** (you changed a note type elsewhere) | AnkiWeb wins: the local copy is replaced. Unsynced local changes would be lost, which needs a failed push *and* a note-type change elsewhere |
| **AnkiWeb asks for a full upload** (AnkiWeb empty) | Refused; sync from your own Anki first |

All collection access runs on one thread, so tool calls never overlap. Nothing here changes note types or fields, so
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

## Sign-in

claude.ai's connector uses OAuth. The server is its own single-user OAuth server: claude.ai registers, opens
`/login`, and you type `LOGIN_PASSWORD` once. Only redirect hosts in `OAUTH_REDIRECT_HOSTS` (claude.ai by default)
may register. Tokens survive restarts (`data/oauth.json`). To sign every client out, stop the container and delete
that file.

## Deploy

1. **DNS**: an A (and AAAA) record for your host, pointing at the server.
2. **Config**: `cp .env.example .env`, then fill in `PUBLIC_URL`, `LOGIN_PASSWORD` and the AnkiWeb login.
3. **Push**: `ANKI_VPS=hermitator deploy/push.sh`. It copies the repo to `/srv/anki-mcp/app` (data in
   `/srv/anki-mcp/data`, uid 10001), installs `/etc/caddy/conf.d/anki-mcp.caddy` if the host's Caddy uses `conf.d`
   (validated, then reloaded, never restarted), and runs `podman compose` or `docker compose` with
   `deploy/compose.yml`. On an nginx host, use `deploy/nginx.conf.example` instead.
4. **Check**: `curl https://<host>/healthz`; the container log shows `startup sync: full download`.
5. **Connect**: claude.ai → Settings → Connectors → Add custom connector → `https://<host>/mcp` → Connect → password.

After the first successful start, `ANKIWEB_PASSWORD` can be removed from `.env`: the sync key in `data/sync.json` is
enough. Put it back if AnkiWeb ever rejects the key.

**Backups**: `data/collection.anki2` is a full copy of your collection; AnkiWeb and your devices hold it too.

## Develop

```zsh
uv sync
uv run pytest      # runs Anki's own sync server locally, with a second collection as "the phone"
uv run ruff check src tests
```

The `anki` version is pinned (`26.11`). Bump it together with your desktop Anki: the sync protocol changes between
major versions.
