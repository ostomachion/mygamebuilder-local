#!/usr/bin/env bash
# macOS Finder double-click entry point.
# Finder runs .command files in Terminal.app with the script's directory
# as CWD, so delegate to start.sh next to it.
DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$DIR/start.sh"
