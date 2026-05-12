"""Self-update from the upstream GitHub repo, no git required.

On startup the launcher invokes this module. It checks the latest
commit SHA on the configured branch and, if it differs from the
locally cached one, prompts the user to apply the update.

Updates are applied in place: every file in the new tree is written
on top of the existing checkout, except for an explicit protected
list (user data, downloaded bundles, URL config files, cached
metadata). The previous version of each replaced file is copied to
.backup/ so the most recent version is always one folder away.

Exit codes:
	0  - nothing to do, or user declined, or no network.
	1  - update failed (e.g. download/extract error).
	75 - update successfully applied. The launcher should restart.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import urllib.request
import urllib.error
import zipfile
from pathlib import Path

# --- Configuration -----------------------------------------------------

OWNER = 'ostomachion'
REPO = 'mygamebuilder-local'
BRANCH = 'main'

# Paths (relative to repo root) that the updater must never touch. Any
# path whose first segment matches one of these, or that exactly
# matches one of these, is left alone.
PROTECTED = {
	'.venv',
	'.git',
	'.vs',
	'.idea',
	'.backup',
	'client',
	'archive',
	'data',
	'server/mgb_local.db',
	'client-download.url',
	'archive-download.url',
	'.repo-version',
}

# Suffixes that are always protected, anywhere in the tree.
PROTECTED_SUFFIXES = ('.download-meta.json',)

# --- ANSI helpers ------------------------------------------------------

YELLOW = '\033[93m'
RED = '\033[91m'
RESET = '\033[0m'


def _enable_windows_ansi() -> None:
	if os.name != 'nt':
		return
	try:
		import ctypes
		kernel32 = ctypes.windll.kernel32
		handle = kernel32.GetStdHandle(-11)
		mode = ctypes.c_uint32()
		if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
			kernel32.SetConsoleMode(handle, mode.value | 0x0004)
	except Exception:
		pass


# --- Paths -------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / '.repo-version'
BACKUP_DIR = ROOT / '.backup'

# Exit code that signals "update applied; please restart me".
EXIT_RESTART = 75


# --- Protected-path check ---------------------------------------------

def _is_protected(rel: str) -> bool:
	rel = rel.replace('\\', '/')
	if rel in PROTECTED:
		return True
	first = rel.split('/', 1)[0]
	if first in PROTECTED:
		return True
	for suffix in PROTECTED_SUFFIXES:
		if rel.endswith(suffix):
			return True
	return False


# --- HTTP helpers ------------------------------------------------------

def _http_json(url: str) -> dict | None:
	req = urllib.request.Request(
		url,
		headers={
			'Accept': 'application/vnd.github+json',
			'User-Agent': f'{REPO}-updater',
		},
	)
	try:
		with urllib.request.urlopen(req, timeout=10) as resp:
			return json.loads(resp.read())
	except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError):
		return None


def _http_bytes(url: str) -> bytes | None:
	req = urllib.request.Request(url, headers={'User-Agent': f'{REPO}-updater'})
	try:
		with urllib.request.urlopen(req, timeout=120) as resp:
			return resp.read()
	except (urllib.error.URLError, TimeoutError, ConnectionError):
		return None


# --- Version detection -------------------------------------------------

def get_remote_sha() -> str | None:
	data = _http_json(f'https://api.github.com/repos/{OWNER}/{REPO}/commits/{BRANCH}')
	if not isinstance(data, dict):
		return None
	sha = data.get('sha')
	return sha if isinstance(sha, str) else None


def get_local_sha() -> str | None:
	if not VERSION_FILE.exists():
		return None
	text = VERSION_FILE.read_text(encoding='utf-8').strip()
	return text or None


# --- Update application -----------------------------------------------

def _prompt_yes(question: str) -> bool:
	try:
		answer = input(f"{YELLOW}{question} [y/N]: {RESET}").strip().lower()
	except EOFError:
		return False
	return answer in ('y', 'yes')


def apply_update(remote_sha: str) -> bool:
	print(f"{YELLOW}Downloading update {remote_sha[:8]} ...{RESET}")
	data = _http_bytes(f'https://github.com/{OWNER}/{REPO}/archive/{remote_sha}.zip')
	if data is None:
		print(f"{RED}ERROR: Failed to download update archive.{RESET}")
		return False

	try:
		zf = zipfile.ZipFile(io.BytesIO(data))
	except zipfile.BadZipFile:
		print(f"{RED}ERROR: Downloaded file is not a valid zip.{RESET}")
		return False

	# GitHub wraps everything in {repo}-{sha}/.
	names = [n for n in zf.namelist() if not n.endswith('/')]
	if not names:
		print(f"{RED}ERROR: Update archive is empty.{RESET}")
		return False
	top_levels = {n.split('/', 1)[0] for n in names}
	if len(top_levels) != 1:
		print(f"{RED}ERROR: Unexpected archive layout.{RESET}")
		return False
	prefix = top_levels.pop() + '/'

	# Always keep exactly one previous version.
	if BACKUP_DIR.exists():
		shutil.rmtree(BACKUP_DIR, ignore_errors=True)
	BACKUP_DIR.mkdir(parents=True, exist_ok=True)

	changed = 0
	skipped_protected = 0
	for info in zf.infolist():
		name = info.filename
		if info.is_dir() or not name.startswith(prefix):
			continue
		rel = name[len(prefix):]
		if not rel:
			continue
		if _is_protected(rel):
			skipped_protected += 1
			continue
		out_path = ROOT / rel
		new_bytes = zf.read(info)
		if out_path.exists():
			try:
				if out_path.read_bytes() == new_bytes:
					continue
			except OSError:
				pass
			backup_path = BACKUP_DIR / rel
			backup_path.parent.mkdir(parents=True, exist_ok=True)
			try:
				shutil.copy2(out_path, backup_path)
			except OSError:
				pass
		out_path.parent.mkdir(parents=True, exist_ok=True)
		with open(out_path, 'wb') as f:
			f.write(new_bytes)
		changed += 1

	VERSION_FILE.write_text(remote_sha, encoding='utf-8')
	print(f"  Updated {changed} files. Previous versions saved to {BACKUP_DIR}.")
	if skipped_protected:
		print(f"  Left {skipped_protected} protected files alone (user data and config).")
	return True


# --- Entry point -------------------------------------------------------

def main() -> int:
	_enable_windows_ansi()

	remote = get_remote_sha()
	if not remote:
		# Offline, rate limited, or GitHub is down. Don't block startup.
		return 0

	local = get_local_sha()
	if local == remote:
		return 0

	if local is None:
		# First run with the updater enabled. Adopt the current state
		# as the baseline; do not pester the user retroactively.
		VERSION_FILE.write_text(remote, encoding='utf-8')
		return 0

	print()
	print(f"{YELLOW}A newer version of {REPO} is available.{RESET}")
	print(f"  Installed:  {local[:8]}")
	print(f"  Available:  {remote[:8]}")
	print(f"  Changes:    https://github.com/{OWNER}/{REPO}/compare/{local}...{remote}")
	print()
	print("  Your downloads, saves, and config files will not be touched.")
	print("  A backup of every replaced file will be saved to .backup/.")
	print()
	if not _prompt_yes("Download and apply this update now?"):
		print("Skipped. The launcher will keep running the current version.")
		return 0

	if not apply_update(remote):
		return 1

	print(f"{YELLOW}Update applied. Restarting launcher ...{RESET}")
	return EXIT_RESTART


if __name__ == '__main__':
	sys.exit(main())
