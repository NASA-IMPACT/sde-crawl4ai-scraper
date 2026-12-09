#!/usr/bin/env bash
# Watch jobs/incoming and run run.py. Safe under systemd (Restart=always).
# requires: inotify-tools
set -uo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
INCOMING="${ROOT}/jobs/incoming"
PY="${ROOT}/.venv/bin/python"
LOG="${ROOT}/logs/watch.log"

# shellcheck disable=SC1091
if [[ -f /etc/sde/env ]]; then
  set -a
  # shellcheck disable=SC1091
  source /etc/sde/env
  set +a
fi

mkdir -p "$INCOMING" "${ROOT}/logs"

if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3)"
fi

if ! command -v inotifywait >/dev/null 2>&1; then
  echo "inotifywait not found (install inotify-tools)" >&2
  exit 1
fi

WORKERS="${SDE_WORKERS:-3}"

log() {
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >>"$LOG"
}

run_inbox() {
  local n
  n="$(find "$INCOMING" -maxdepth 1 -type f -name '*.json' 2>/dev/null | wc -l | tr -d ' ')"
  if [[ "${n:-0}" -eq 0 ]]; then
    log "skip run.py (incoming empty)"
    return 0
  fi
  log "run.py --workers=${WORKERS} (incoming=${n})"
  # Do not let a SIGKILL'd child abort the watcher (|| true).
  flock "${ROOT}/logs/run.lock" "$PY" "${ROOT}/run.py" --workers "$WORKERS" >>"$LOG" 2>&1 || true
}

# Drain any backlog, then watch for new drops.
run_inbox

log "watching ${INCOMING}"
echo "watching ${INCOMING}"

# -m stays open; if inotifywait exits, outer systemd Restart=always brings us back.
# Debounce: coalesce bursts (e.g. many files dropped at once) into one run_inbox.
while true; do
  # Wait for at least one relevant event (or 5 min poll as a safety net for missed events).
  if ! inotifywait -qq -t 300 -e close_write,moved_to --format '%f' "$INCOMING"; then
    # timeout (exit 2) or error — still poll inbox
    :
  fi
  # Brief settle so a multi-file copy triggers one run, not N.
  sleep 2
  # Drain any further events that arrived during settle without blocking long.
  while inotifywait -qq -t 1 -e close_write,moved_to "$INCOMING" 2>/dev/null; do
    sleep 1
  done
  run_inbox
done
