#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PORT=8080
TUNNEL_LOG="data/logs/cloudflared-tunnel.log"
BOT_LOG="data/logs/run-bot-console.log"
PID_FILE="data/run-bot.pid"
TUNNEL_PID_FILE="data/cloudflared.pid"
mkdir -p data/logs

die() { echo "ERROR: $*" >&2; exit 1; }
tail_die() { echo "ERROR: $1" >&2; tail -"$2" "$3" >&2; exit 1; }
kill_pf() { [ -f "$1" ] || return 0; kill "$(cat "$1")" 2>/dev/null || true; rm -f "$1"; }
stop_instance() {
  kill_pf "$PID_FILE"; pkill -f "copytradeaster run-bot" 2>/dev/null || true
  if [ "${1:-0}" != "1" ]; then
    kill_pf "$TUNNEL_PID_FILE"
    pkill -f "[c]loudflared tunnel --url http://127.0.0.1:${PORT}" 2>/dev/null || true
  fi
  sleep 1
}

MODE="reuse"
case "${1:-}" in
  stop) stop_instance; echo "Stopped: bot + tunnel."; exit 0 ;;
  --rotate) MODE="rotate" ;;
  "") ;;
  *) echo "Usage: scripts/dev-up.sh [--rotate] | stop" >&2; exit 2 ;;
esac
[ -x .venv/bin/python ] || die ".venv not found — run: uv sync"

detect_cloudflared() {
  [ -n "${CLOUDFLARED_BIN:-}" ] && [ -x "$CLOUDFLARED_BIN" ] && { printf '%s\n' "$CLOUDFLARED_BIN"; return 0; }
  command -v cloudflared 2>/dev/null && return 0
  local c; for c in "${HOME}/.t3/tools/cloudflared"/*/linux-x64/cloudflared; do [ -x "$c" ] && { printf '%s\n' "$c"; return 0; }; done
  return 1
}
CLOUDFLARED_BIN="$(detect_cloudflared || true)"
[ -n "$CLOUDFLARED_BIN" ] || die "cloudflared not found (set CLOUDFLARED_BIN or add to PATH)"

current_public_url() { grep -E '^CT_MINIAPP_PUBLIC_URL=' .env 2>/dev/null | cut -d= -f2- || true; }
host_of() { printf '%s' "$1" | sed -E 's|^https?://([^/:]+).*|\1|'; }

doh_a_record() {
  # Query public DoH first so unpublished quick-tunnel names never poison local DNS.
  curl -sS --max-time 10 "https://1.1.1.1/dns-query?name=$1&type=A" -H 'accept: application/dns-json' 2>/dev/null \
    | grep -oE '"data":"[0-9]{1,3}(\.[0-9]{1,3}){3}"' | head -1 | cut -d'"' -f4 || true
}

edge_check() {
  local url="$1" body host ip
  body="$(curl -sS --max-time 10 "$url" 2>/dev/null || true)"
  printf '%s' "$body" | grep -q 'id="root"' && return 0
  host="$(host_of "$url")"; ip="$(doh_a_record "$host")"; [ -n "$ip" ] || return 1
  curl -sS --max-time 10 --resolve "${host}:443:${ip}" "$url" 2>/dev/null | grep -q 'id="root"'
}

update_env_public_url() {
  local url="$1" tmp
  [ -f .env ] || { echo "ERROR: .env not found in ${ROOT}" >&2; return 1; }
  tmp="$(umask 077 && mktemp "${ROOT}/.env.tmp.XXXXXX")"; chmod 600 "$tmp"
  if ! .venv/bin/python - "$url" .env "$tmp" <<'PY'; then
import pathlib, sys
url, src, dst = sys.argv[1], pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3])
lines = src.read_text(encoding="utf-8").splitlines(keepends=True)
out = [f"CT_MINIAPP_PUBLIC_URL={url}\n" if l.startswith("CT_MINIAPP_PUBLIC_URL=") else l for l in lines]
if not any(l.startswith("CT_MINIAPP_PUBLIC_URL=") for l in lines):
    out.append(f"{'' if not out or out[-1].endswith(chr(10)) else chr(10)}CT_MINIAPP_PUBLIC_URL={url}\n")
dst.write_text("".join(out), encoding="utf-8")
PY
    rm -f "$tmp"; return 1
  fi
  chmod 600 "$tmp" && mv -f "$tmp" .env && chmod 600 .env
}

system_resolves() {
  # Only call after doh_a_record answers: premature lookups trigger macOS 1800s SOA NXDOMAIN caching.
  .venv/bin/python -c "import socket, sys; socket.gethostbyname(sys.argv[1])" "$1" >/dev/null 2>&1
}

wait_tunnel_dns() {
  local host="$1" i
  for i in $(seq 1 30); do [ -n "$(doh_a_record "$host")" ] && break; [ "$i" -eq 30 ] && return 1; sleep 5; done
  for _ in $(seq 1 12); do system_resolves "$host" && return 0; sleep 5; done
  return 1
}

tunnel_process_alive() {
  local pid cmd
  if [ -f "$TUNNEL_PID_FILE" ] && kill -0 "$(cat "$TUNNEL_PID_FILE")" 2>/dev/null; then
    pid="$(cat "$TUNNEL_PID_FILE")"; cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    printf '%s' "$cmd" | grep -Fq "cloudflared tunnel --url http://127.0.0.1:${PORT}" && return 0
  fi
  # Bracket prevents pgrep from matching its own command line.
  pgrep -f "[c]loudflared tunnel --url http://127.0.0.1:${PORT}" >/dev/null 2>&1
}

wait_button() {
  # Telegram setChatMenuButton propagates with multi-minute lag; repair sparingly.
  local url="$1" i
  for i in $(seq 1 24); do
    .venv/bin/python scripts/verify_menu_button.py --expected-url "$url" && return 0
    if [ "$i" -eq 1 ] || [ "$i" -eq 12 ]; then
      echo "    repairing menu button via Bot API and waiting 30s"
      .venv/bin/python scripts/verify_menu_button.py --expected-url "$url" --fix || true
    else
      echo "    waiting 30s (propagation lag)"
    fi
    sleep 30
  done
  return 1
}

wait_public() {
  for _ in $(seq 1 24); do edge_check "${1}/miniapp/" && return 0; tunnel_process_alive || return 2; sleep 5; done
  return 1
}

stack_alive() {
  [ -n "$(current_public_url)" ] && [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null \
    && tunnel_process_alive && curl -fsS --max-time 5 "http://127.0.0.1:${PORT}/miniapp/" >/dev/null 2>&1
}

if [ "$MODE" = "reuse" ] && stack_alive; then
  CURRENT_URL="$(current_public_url)"
  echo "==> Reusing live stack on ${CURRENT_URL}/miniapp/"
  wait_public "$CURRENT_URL" || die "existing tunnel not serving after ~120s. Retry without --rotate."
  system_resolves "$(host_of "$CURRENT_URL")" || die "local DNS cannot resolve $(host_of "$CURRENT_URL"); run --rotate"
  wait_button "$CURRENT_URL" || die "menu button did not converge in ~12 minutes."
  echo "READY — live stack already converged. Stop: scripts/dev-up.sh stop | rotate: scripts/dev-up.sh --rotate"
  exit 0
fi

CURRENT_URL="$(current_public_url)"; KEEP_TUNNEL=0
if [ "$MODE" = "reuse" ] && [ -n "$CURRENT_URL" ] && tunnel_process_alive; then
  KEEP_TUNNEL=1; echo "==> Restarting bot while keeping live tunnel ${CURRENT_URL}"; stop_instance 1
else
  echo "==> Stopping previous instance (if any)"; stop_instance
fi

if [ ! -f miniapp/dist/index.html ] || [ -n "$(find miniapp/src miniapp/index.html miniapp/vite.config.ts \
    miniapp/tsconfig.app.json miniapp/package.json -newer miniapp/dist/index.html -print -quit 2>/dev/null)" ]; then
  echo "==> Building Mini App bundle"; (cd miniapp && pnpm build)
fi

if [ "$KEEP_TUNNEL" = "1" ]; then
  TUNNEL_URL="$CURRENT_URL"
else
  echo "==> Starting cloudflared quick tunnel (port ${PORT})"
  # Truncate log so we never parse a dead hostname from an earlier quick-tunnel run.
  : > "$TUNNEL_LOG"
  .venv/bin/python scripts/detach_process.py --pid-file "$TUNNEL_PID_FILE" --log-file "$TUNNEL_LOG" \
    -- "$CLOUDFLARED_BIN" tunnel --url "http://127.0.0.1:${PORT}"
  TUNNEL_URL=""
  for _ in $(seq 1 30); do
    TUNNEL_URL="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$TUNNEL_LOG" | tail -1 || true)"
    [ -n "$TUNNEL_URL" ] && break; sleep 1
  done
  [ -n "$TUNNEL_URL" ] || tail_die "tunnel URL not received — tail of ${TUNNEL_LOG}:" 20 "$TUNNEL_LOG"
  echo "    public URL: ${TUNNEL_URL}"; wait_tunnel_dns "$(host_of "$TUNNEL_URL")" || die "DNS failed for $(host_of "$TUNNEL_URL")"
  update_env_public_url "$TUNNEL_URL" && grep -q "^CT_MINIAPP_PUBLIC_URL=${TUNNEL_URL}$" .env || die "failed to update .env"
fi

echo "==> Starting run-bot"
BOT_PID="$(.venv/bin/python scripts/detach_process.py --pid-file "$PID_FILE" --log-file "$BOT_LOG" \
  -- .venv/bin/python -m copytradeaster run-bot)"

for _ in $(seq 1 90); do
  kill -0 "$BOT_PID" 2>/dev/null || tail_die "run-bot exited — tail of ${BOT_LOG}:" 40 "$BOT_LOG"
  curl -fsS --max-time 5 "http://127.0.0.1:${PORT}/miniapp/" >/dev/null 2>&1 && break; sleep 1
done
curl -fsS --max-time 5 "http://127.0.0.1:${PORT}/miniapp/" >/dev/null 2>&1 || tail_die "miniapp did not come up:" 40 "$BOT_LOG"

PUBLIC_RC=0; wait_public "$TUNNEL_URL" || PUBLIC_RC=$?
[ "$PUBLIC_RC" -eq 2 ] && tail_die "cloudflared died while waiting:" 20 "$TUNNEL_LOG"
[ "$PUBLIC_RC" -ne 0 ] && tail_die "public tunnel URL not serving after ~120s: ${TUNNEL_URL}/miniapp/" 20 "$TUNNEL_LOG"

wait_button "$TUNNEL_URL" || die "menu button does not point at ${TUNNEL_URL}/miniapp/ after ~12 minutes."
echo -e "\nREADY — ${TUNNEL_URL}/miniapp/ | Local: http://127.0.0.1:${PORT}/miniapp/ | Stop: scripts/dev-up.sh stop"
