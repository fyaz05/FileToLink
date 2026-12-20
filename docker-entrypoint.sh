#!/usr/bin/env bash
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]:-$0}")" && pwd)" || exit 1

# Restrict runtime artifacts (logs, SQLite sessions) to the container UID.
umask 0077

# Flags belong to thunder.sh; other arguments are replacement commands.
if [ "$#" -eq 0 ] || [[ "${1:-}" == -* ]]; then
    exec bash "$HERE/thunder.sh" "$@"
fi

exec "$@"
