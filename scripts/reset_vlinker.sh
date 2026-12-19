#!/usr/bin/env bash
#
# reset_vlinker.sh — full soft-reset of the vLinker MS Bluetooth/OBD stack on macOS.
#
# Tears everything down to a clean slate so a fresh connection can be made:
#   1. Kills any running aiobd2 MCP server processes (they hold/poll the serial port).
#   2. Kills any other process holding the /dev serial nodes.
#   3. Disconnects and unpairs the vLinker over Bluetooth (releases the SPP link).
#   4. Reports the resulting state.
#
# This does NOT reboot. If the macOS serial stack is wedged (link connects then
# drops after ~2s, ATZ returns nothing) a soft reset is not enough — only a full
# OS reboot reliably clears that state. See docs/bluetooth-macos.md.
#
# Usage:
#   ./scripts/reset_vlinker.sh                 # reset (disconnect + unpair)
#   ./scripts/reset_vlinker.sh --keep-paired   # reset but only disconnect, keep the bond
#   ./scripts/reset_vlinker.sh --power-cycle   # also toggle the Mac's Bluetooth radio off/on
#
# Required env:
#   VLINKER_MAC   Bluetooth address, e.g. aa-bb-cc-dd-ee-ff
#   VLINKER_PORT  serial device, e.g. /dev/cu.vLinkerMS00000

set -uo pipefail


KEEP_PAIRED=0
POWER_CYCLE=0
for arg in "$@"; do
  case "$arg" in
    --keep-paired) KEEP_PAIRED=1 ;;
    --power-cycle) POWER_CYCLE=1 ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown arg: $arg" >&2; exit 64 ;;
  esac
done

MAC="${VLINKER_MAC:?set VLINKER_MAC to the adapter Bluetooth address}"
PORT="${VLINKER_PORT:?set VLINKER_PORT to the serial device}"
TTY_PORT="${PORT/cu./tty.}"

log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
ok()  { printf '    \033[32m✓\033[0m %s\n' "$*"; }
warn(){ printf '    \033[33m!\033[0m %s\n' "$*"; }

command -v blueutil >/dev/null 2>&1 || { echo "blueutil not found (brew install blueutil)"; exit 69; }

# ── 1. Kill aiobd2 MCP server processes ──────────────────────────────────────
# Match only the server's own command lines ("uv ... run aiobd2" and
# ".venv/bin/aiobd2"), never an editor or shell that has the repo path open.
SERVER_RE='(^|/)uv .*run aiobd2$|(^|/)[Pp]ython[0-9.]* [^ ]*/bin/aiobd2$'
log "Killing aiobd2 MCP processes"
PIDS=$(pgrep -f "$SERVER_RE" || true)
if [[ -n "$PIDS" ]]; then
  echo "$PIDS" | xargs -n1 echo "    killing PID"
  echo "$PIDS" | xargs kill 2>/dev/null || true
  sleep 1
  # force any survivors
  PIDS=$(pgrep -f "$SERVER_RE" || true)
  [[ -n "$PIDS" ]] && echo "$PIDS" | xargs kill -9 2>/dev/null || true
  ok "aiobd2 processes terminated"
else
  ok "no aiobd2 processes running"
fi

# ── 2. Kill anything holding the serial port ─────────────────────────────────
log "Releasing serial port ($PORT / $TTY_PORT)"
HOLDERS=$(lsof -t "$PORT" "$TTY_PORT" 2>/dev/null || true)
if [[ -n "$HOLDERS" ]]; then
  echo "$HOLDERS" | xargs -n1 echo "    killing holder PID"
  echo "$HOLDERS" | xargs kill -9 2>/dev/null || true
  ok "port holders killed"
else
  ok "no process holding the serial port"
fi

# ── 3. Disconnect + unpair over Bluetooth ────────────────────────────────────
log "Tearing down the Bluetooth link"
blueutil --disconnect "$MAC" >/dev/null 2>&1 && ok "disconnected" || warn "disconnect returned nonzero (may already be down)"
sleep 1

if [[ "$KEEP_PAIRED" -eq 1 ]]; then
  warn "keeping pairing (--keep-paired); bond left intact"
else
  blueutil --unpair "$MAC" >/dev/null 2>&1 && ok "unpaired" || warn "unpair returned nonzero"
  sleep 1
fi

# ── 3b. Optional radio power cycle ───────────────────────────────────────────
if [[ "$POWER_CYCLE" -eq 1 ]]; then
  log "Power-cycling the Mac's Bluetooth radio"
  blueutil -p 0 >/dev/null 2>&1; sleep 3
  blueutil -p 1 >/dev/null 2>&1; sleep 4
  ok "radio toggled off/on (power=$(blueutil -p 2>/dev/null))"
fi

# ── 4. Report clean state ────────────────────────────────────────────────────
log "State after reset"
printf "    BT power      : %s\n" "$(blueutil -p 2>/dev/null)"
printf "    is-connected  : %s\n" "$(blueutil --is-connected "$MAC" 2>/dev/null)"
if blueutil --paired 2>/dev/null | grep -qi "$MAC"; then
  printf "    paired        : yes\n"
else
  printf "    paired        : no\n"
fi
if [[ -e "$PORT" ]]; then
  printf "    serial node   : present (%s)\n" "$PORT"
else
  printf "    serial node   : absent (clean)\n"
fi
printf "    aiobd2 procs  : %s\n" "$(pgrep -f "$SERVER_RE" | wc -l | tr -d ' ')"

echo
if [[ "$KEEP_PAIRED" -eq 0 ]]; then
  log "Reset complete. To reconnect:"
  echo "    1. Press the vLinker's side button (LED flashes = discoverable)."
  echo "    2. System Settings > Bluetooth > Connect, confirm the numeric popup."
  echo "    3. Reconnect the aiobd2 MCP server (restart your Claude Code session)."
else
  log "Reset complete (bond kept). Reconnect the aiobd2 MCP server to retry."
fi
