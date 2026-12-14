#!/bin/zsh
# Deploy from this Mac: copy the repo and .env to the server, install the Caddy site if the host uses conf.d, then
# build and (re)start the container there.
#   ANKI_VPS=root@your-server deploy/push.sh
# Uses podman compose when the server has Podman, docker compose otherwise.
set -euo pipefail
cd "${0:A:h}/.."
: "${ANKI_VPS:?set ANKI_VPS, e.g. root@203.0.113.7 or an ssh alias}"
[[ -f .env ]] || { echo "no .env: copy .env.example and fill it in"; exit 1; }
for v in PUBLIC_URL ALLOWED_USERS; do
  grep -q "^$v=.\+" .env || { echo "set $v in .env"; exit 1; }
done
domain=$(grep '^PUBLIC_URL=' .env | cut -d= -f2- | sed -E 's|^https?://||; s|/.*$||')
port=$(grep '^PORT=' .env | cut -d= -f2- || true); port=${port:-8840}
APP=/srv/anki-mcp

ssh "$ANKI_VPS" "mkdir -p $APP/app $APP/data"
rsync -az --delete --exclude .git --exclude .venv --exclude '__pycache__' --exclude .pytest_cache \
  --exclude .ruff_cache --exclude '.env' --exclude /data ./ "$ANKI_VPS:$APP/app/"
ssh "$ANKI_VPS" "umask 077 && cat > $APP/app/.env" < .env  # owner-only (macOS rsync has no --chmod)
ssh "$ANKI_VPS" "mkdir -p $APP/data && chown 10001:10001 $APP/data && chmod 700 $APP/data"

# The site for a host Caddy that imports /etc/caddy/conf.d/*.caddy: installed only if changed, validated, reloaded
# (never restarted); a file that doesn't validate is taken back out. Other proxies: see deploy/nginx.conf.example.
sed "s|__DOMAIN__|$domain|; s|__PORT__|$port|" deploy/anki.caddy | ssh "$ANKI_VPS" 'cat > /tmp/anki-mcp.caddy &&
  if [ ! -d /etc/caddy/conf.d ]; then echo "no /etc/caddy/conf.d: set up the reverse proxy yourself"; exit 0; fi
  if ! cmp -s /tmp/anki-mcp.caddy /etc/caddy/conf.d/anki-mcp.caddy; then
    [ -f /etc/caddy/conf.d/anki-mcp.caddy ] && cp /etc/caddy/conf.d/anki-mcp.caddy /tmp/anki-mcp.caddy.old
    install -m 644 /tmp/anki-mcp.caddy /etc/caddy/conf.d/anki-mcp.caddy
    if caddy validate --config /etc/caddy/Caddyfile >/dev/null 2>&1; then systemctl reload caddy && echo "caddy: reloaded"
    else
      echo "caddy: anki-mcp.caddy does not validate; put back" >&2
      if [ -f /tmp/anki-mcp.caddy.old ]; then mv /tmp/anki-mcp.caddy.old /etc/caddy/conf.d/anki-mcp.caddy; else rm /etc/caddy/conf.d/anki-mcp.caddy; fi
      exit 1
    fi
  fi'

ssh "$ANKI_VPS" "cd $APP/app && if command -v podman >/dev/null; then c='podman compose'; else c='docker compose'; fi &&
  \$c -f deploy/compose.yml --env-file .env up -d --build --remove-orphans && \$c -f deploy/compose.yml ps"
