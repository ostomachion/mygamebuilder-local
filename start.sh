#!/usr/bin/env bash
# ============================================================
#  MyGameBuilder Local - macOS / Linux launcher
#  Run from a fresh checkout to:
#    1. Locate a working Python 3 (>= 3.10)
#    2. Create / reuse a virtual environment in .venv/
#    3. Install backend requirements
#    4. Launch the backend (browser opens at /play)
#
#  The backend itself checks whether port 3000 is in use and
#  offers to stop the conflicting process before starting.
# ============================================================

set -u

# Resolve script directory (works for symlinks too).
SCRIPT_SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SCRIPT_SOURCE" ]; do
	SCRIPT_DIR="$(cd -P "$(dirname "$SCRIPT_SOURCE")" && pwd)"
	SCRIPT_SOURCE="$(readlink "$SCRIPT_SOURCE")"
	[[ "$SCRIPT_SOURCE" != /* ]] && SCRIPT_SOURCE="$SCRIPT_DIR/$SCRIPT_SOURCE"
done
SCRIPT_DIR="$(cd -P "$(dirname "$SCRIPT_SOURCE")" && pwd)"
cd "$SCRIPT_DIR"

PORT=3000
VENV_DIR="$SCRIPT_DIR/.venv"
REQ_FILE="$SCRIPT_DIR/server/requirements.txt"
SERVER_SCRIPT="$SCRIPT_DIR/server/mgb_local_server.py"
URL="http://127.0.0.1:${PORT}/play"

# On macOS double-click via .command the script runs without a TTY-friendly
# pause. Keep the window open on error so users can read the message.
INTERACTIVE=0
if [ -t 0 ] && [ -t 1 ]; then
	INTERACTIVE=1
fi

pause_on_exit() {
	if [ "$INTERACTIVE" -eq 0 ]; then
		echo
		echo "Press Return to close this window."
		# shellcheck disable=SC2034
		read -r _ || true
	fi
}

fail() {
	echo
	echo "ERROR: $*" >&2
	pause_on_exit
	exit 1
}

echo
echo "=== MyGameBuilder Local launcher ==="
echo "Project root: $SCRIPT_DIR"
echo

# ---- 1. Find a Python 3 interpreter ---------------------------------
PY_CMD=""
for candidate in python3 python; do
	if command -v "$candidate" >/dev/null 2>&1; then
		if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
			PY_CMD="$candidate"
			break
		fi
	fi
done

if [ -z "$PY_CMD" ]; then
	echo "Python 3.10+ was not found on PATH."
	case "$(uname -s)" in
		Darwin) echo "Install with: brew install python   (or from https://www.python.org/downloads/)";;
		Linux)  echo "Install with your package manager, e.g.: sudo apt install python3 python3-venv";;
	esac
	fail "Python 3.10+ is required."
fi
PY_VER=$("$PY_CMD" -c 'import sys;print(sys.version.split()[0])')
echo "Found Python ${PY_VER} (${PY_CMD})"

# ---- 2. Virtual environment ----------------------------------------
if [ ! -x "$VENV_DIR/bin/python" ]; then
	echo "Creating virtual environment in .venv ..."
	if ! "$PY_CMD" -m venv "$VENV_DIR"; then
		if [ "$(uname -s)" = "Linux" ]; then
			echo "Hint: on Debian/Ubuntu install python3-venv: sudo apt install python3-venv"
		fi
		fail "Failed to create virtual environment."
	fi
else
	echo "Reusing existing virtual environment in .venv"
fi
VENV_PY="$VENV_DIR/bin/python"

# ---- 3. Install / update dependencies ------------------------------
echo "Ensuring pip is up to date ..."
"$VENV_PY" -m pip install --quiet --disable-pip-version-check --upgrade pip || \
	echo "WARNING: pip self-upgrade failed; continuing with bundled pip."

[ -f "$REQ_FILE" ] || fail "Missing $REQ_FILE"

echo "Installing backend requirements ..."
"$VENV_PY" -m pip install --disable-pip-version-check -r "$REQ_FILE" \
	|| fail "Failed to install dependencies from $REQ_FILE."

# ---- 4. Check for self-update --------------------------------------
"$VENV_PY" "$SCRIPT_DIR/server/updater.py"
UPDATER_RC=$?
if [ "$UPDATER_RC" -eq 75 ]; then
	echo
	echo "Restarting launcher to pick up the update ..."
	sleep 1
	exec "$SCRIPT_DIR/start.sh" "$@"
fi

# ---- 5. Launch backend + open browser ------------------------------
[ -f "$SERVER_SCRIPT" ] || fail "Missing $SERVER_SCRIPT"

open_browser() {
	case "$(uname -s)" in
		Darwin) open "$URL" >/dev/null 2>&1 || true ;;
		Linux)
			if command -v xdg-open >/dev/null 2>&1; then
				xdg-open "$URL" >/dev/null 2>&1 || true
			fi
			;;
	esac
}

# Generate a per-run token so the poller can tell THIS backend apart
# from any stale server that might still be answering on the same port.
MGB_LAUNCH_TOKEN="$("$VENV_PY" -c 'import secrets;print(secrets.token_hex(16))')"
export MGB_LAUNCH_TOKEN
HEALTH_URL="http://127.0.0.1:${PORT}/healthz"

# Poll /healthz until it returns this run's token, then open the browser.
# This prevents launching a tab when the backend is still starting, when
# a stale server is on the port, or when startup fails entirely.
wait_then_open_browser() {
	local deadline=$(( $(date +%s) + 60 ))
	while [ "$(date +%s)" -lt "$deadline" ]; do
		local body=""
		if command -v curl >/dev/null 2>&1; then
			body=$(curl -fsS --max-time 2 "$HEALTH_URL" 2>/dev/null || true)
		elif command -v wget >/dev/null 2>&1; then
			body=$(wget -q --tries=1 --timeout=2 -O - "$HEALTH_URL" 2>/dev/null || true)
		else
			sleep 3
			open_browser
			return 0
		fi
		if [ "${body:-}" = "$MGB_LAUNCH_TOKEN" ]; then
			echo
			echo "Browser opening at ${URL}"
			echo "Press Ctrl+C to stop the server."
			open_browser
			return 0
		fi
		sleep 0.5
	done
	echo "WARNING: backend did not respond within 60s; skipping browser launch."
}

echo
echo "Starting backend ..."
echo

wait_then_open_browser &
BROWSER_PID=$!

trap 'kill "$BROWSER_PID" 2>/dev/null || true' EXIT

"$VENV_PY" "$SERVER_SCRIPT"
EXITCODE=$?

echo
echo "Backend exited with code ${EXITCODE}."
pause_on_exit
exit "$EXITCODE"
