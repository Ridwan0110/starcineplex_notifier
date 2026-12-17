#!/bin/sh
set -eu

STATE_DIR="$(dirname "${STATE_FILE:-/app/data/notified_state.json}")"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$STATE_DIR"
    chown -R appuser:appuser "$STATE_DIR"
    exec setpriv --reuid="$(id -u appuser)" --regid="$(id -g appuser)" --init-groups \
        python /app/starcineplex_notifier.py "$@"
fi

exec python /app/starcineplex_notifier.py "$@"
