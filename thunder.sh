#!/usr/bin/env bash
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]:-$0}")" && pwd)" || exit 1

for candidate in "$HERE/.venv/bin/python" "$HERE/.venv/Scripts/python.exe" \
                 "$HERE/venv/bin/python" "$HERE/venv/Scripts/python.exe"; do
    if [ -x "$candidate" ]; then
        PYTHON="$candidate"
        break
    fi
done

if [ -z "${PYTHON:-}" ] && command -v python3 >/dev/null 2>&1 \
        && python3 -c "" >/dev/null 2>&1; then
    PYTHON="python3"
fi

if [ -z "${PYTHON:-}" ]; then
    echo "No working python interpreter found (looked for a venv, then python3)" >&2
    exit 1
fi

cd "$HERE" || exit 1
export PYTHONUNBUFFERED=1

# CI-only flag-forwarding seam.
if [ -n "${THUNDER_DRY_ARGS:-}" ]; then
    printf '%s\n' "$@"
    exit 0
fi

update_enabled="${SELF_UPDATE_ENABLED:-1}"
update_enabled="${update_enabled#"${update_enabled%%[![:space:]]*}"}"
update_enabled="${update_enabled%"${update_enabled##*[![:space:]]}"}"
if [ -z "$update_enabled" ]; then
    update_enabled="1"
else
    if { [[ "$update_enabled" == \"*\" ]] || [[ "$update_enabled" == \'*\' ]]; } && [ "${#update_enabled}" -ge 2 ]; then
        update_enabled="${update_enabled:1:${#update_enabled}-2}"
    fi
    update_enabled="${update_enabled#"${update_enabled%%[![:space:]]*}"}"
    update_enabled="${update_enabled%"${update_enabled##*[![:space:]]}"}"
fi
case "$update_enabled" in
    1|[Tt]|[Tt][Rr][Uu][Ee]|[Yy]|[Yy][Ee][Ss]|[Oo][Nn]|[Ee][Nn][Aa][Bb][Ll][Ee][Dd]) ;;
    *) update_enabled=0 ;;
esac
# update.py handles a missing checkout itself (it bootstraps from UPSTREAM_REPO).
if [ -z "${DYNO:-}" ] && [ "$update_enabled" != "0" ]; then
    "$PYTHON" update.py --if-changed
    update_status=$?
    if [ "$update_status" -eq 2 ]; then
        echo "update aborted after dependency changes; repair the environment before restarting" >&2
        exit "$update_status"
    fi
    if [ "$update_status" -eq 3 ]; then
        echo "another update is running; not starting the bot" >&2
        exit "$update_status"
    fi
    if [ "$update_status" -ne 0 ]; then
        echo "update skipped or failed; starting with current code"
    fi
fi
exec "$PYTHON" -m Thunder "$@"
