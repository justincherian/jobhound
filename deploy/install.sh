#!/usr/bin/env bash
# JobHound installer (SPEC §15 D3). Run as root INSIDE the JobHound CT (CT 110), after the release
# tarball is unpacked to /opt/jobhound and the D3 apt packages are installed. Idempotent: safe to re-run
# for updates (unpack the new tarball over /opt/jobhound, then run this again).
#
#   bash /opt/jobhound/deploy/install.sh [--no-start]
#
# It never touches the env file's secrets: /etc/jobhound/jobhound.env is created from the example only
# if missing (root:root 600); LLM_API_KEY is entered by Justin with `read -rs`.
set -euo pipefail

APP=/opt/jobhound
ETC=/etc/jobhound
ENV_FILE=$ETC/jobhound.env
UNIT=/etc/systemd/system/jobhound.service
WRAPPER=/usr/local/bin/jobhound
UV=/usr/local/bin/uv
UV_VERSION=0.13.12
UV_SHA256=0bc2e0afabc7791518b20545e54bc5dec8c401b4063ce4b5060133a73210f8ee
START=1

for arg in "$@"; do
  case "$arg" in
    --no-start) START=0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

say() { printf '[install] %s\n' "$*"; }
die() { printf '[install] ERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root (inside the CT)"
if [ ! -f "$APP/pyproject.toml" ] || [ ! -f "$APP/uv.lock" ]; then
  die "$APP is not an unpacked JobHound release"
fi
[ -f "$APP/VERSION" ] || say "warning: $APP/VERSION missing (record the commit hash there)"

# --- system packages (installed in D3; checked here, never installed silently) ---
missing=()
for bin in python3 curl soffice pdftoppm; do
  command -v "$bin" >/dev/null 2>&1 || missing+=("$bin")
done
[ -f /usr/share/dict/words ] || missing+=("wamerican (/usr/share/dict/words)")
if [ "${#missing[@]}" -gt 0 ]; then
  die "missing: ${missing[*]} -> apt-get install --no-install-recommends python3 python3-venv git ca-certificates curl libreoffice-writer-nogui poppler-utils fonts-liberation fonts-dejavu-core wamerican"
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || die "python3 >= 3.11 required"

# --- uv (pinned, sha256-checked) ---
if [ ! -x "$UV" ] || ! "$UV" --version 2>/dev/null | grep -q "^uv $UV_VERSION "; then
  say "installing uv $UV_VERSION"
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  curl -fsSL -o "$tmp/uv.tar.gz" \
    "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz"
  echo "$UV_SHA256  $tmp/uv.tar.gz" | sha256sum -c - >/dev/null || die "uv sha256 mismatch"
  tar -xzf "$tmp/uv.tar.gz" -C "$tmp"
  install -m 0755 "$tmp/uv-x86_64-unknown-linux-gnu/uv" "$UV"
  install -m 0755 "$tmp/uv-x86_64-unknown-linux-gnu/uvx" /usr/local/bin/uvx
fi

# --- Python environment (locked, no dev deps) ---
say "syncing the virtualenv from uv.lock"
(
  cd "$APP"
  UV_PROJECT_ENVIRONMENT="$APP/.venv" UV_PYTHON=/usr/bin/python3 UV_PYTHON_DOWNLOADS=never \
    UV_CACHE_DIR=/var/cache/jobhound-uv "$UV" sync --frozen --no-dev --quiet
)
chmod -R a+rX "$APP"

# --- config ---
install -d -m 0700 -o root -g root "$ETC"
if [ ! -f "$ENV_FILE" ]; then
  install -m 0600 -o root -g root "$APP/deploy/jobhound.env.example" "$ENV_FILE"
  say "created $ENV_FILE from the example: fill in CONTACT_EMAIL, CURRENT_EMPLOYER and LLM_API_KEY"
else
  chmod 0600 "$ENV_FILE"
  chown root:root "$ENV_FILE"
fi

# --- systemd unit + CLI wrapper ---
install -m 0644 "$APP/deploy/jobhound.service" "$UNIT"
install -m 0755 "$APP/deploy/jobhound-cli" "$WRAPPER"
systemctl daemon-reload
systemctl enable jobhound.service >/dev/null
if [ "$START" -eq 1 ]; then
  systemctl restart jobhound.service
  for _ in $(seq 1 30); do
    if curl -fsS -o /dev/null http://127.0.0.1:8085/health 2>/dev/null; then break; fi
    sleep 1
  done
  curl -fsS http://127.0.0.1:8085/health >/dev/null || die "service did not come up: journalctl -u jobhound -n 50"
  say "jobhound.service is running (http://127.0.0.1:8085/health OK)"
fi
say "done. Next: jobhound check --summary-json"
