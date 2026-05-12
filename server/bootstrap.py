"""Download/extract the client and archive bundles if they're missing.

The repo ships with two URL files at the project root:

  client-download.url   (required)  - zip with everything under client/
  archive-download.url  (optional)  - zip with everything under archive/

This module reads those URLs and, if the matching folder is missing,
downloads + extracts the zip. It also caches the remote ETag/
Last-Modified so subsequent startups can detect when an updated bundle
is available without re-downloading anything.
"""

from __future__ import annotations

import io
import json
import sys
import urllib.request
import urllib.error
import zipfile
from pathlib import Path

YELLOW = '\033[93m'
RED = '\033[91m'
RESET = '\033[0m'

META_FILENAME = '.download-meta.json'


def _read_url_file(path: Path) -> str | None:
	"""Return the first non-comment, non-blank line of a URL file, or None."""
	if not path.exists():
		return None
	for raw in path.read_text(encoding='utf-8').splitlines():
		line = raw.strip()
		if not line or line.startswith('#'):
			continue
		return line
	return None


def _meta_path(target_dir: Path) -> Path:
	return target_dir.with_name(target_dir.name + META_FILENAME)


def _load_meta(target_dir: Path) -> dict:
	path = _meta_path(target_dir)
	if not path.exists():
		return {}
	try:
		return json.loads(path.read_text(encoding='utf-8'))
	except Exception:
		return {}


def _save_meta(target_dir: Path, data: dict) -> None:
	try:
		_meta_path(target_dir).write_text(json.dumps(data, indent=2), encoding='utf-8')
	except OSError:
		pass


def _head(url: str) -> dict:
	"""Return ETag / Last-Modified for url, or {} on failure."""
	req = urllib.request.Request(url, method='HEAD')
	try:
		with urllib.request.urlopen(req, timeout=10) as resp:
			return {
				'url': url,
				'etag': resp.headers.get('ETag'),
				'last_modified': resp.headers.get('Last-Modified'),
			}
	except (urllib.error.URLError, TimeoutError, ConnectionError):
		return {}


def _download_and_extract(url: str, target_dir: Path, label: str, replace: bool = False) -> None:
	action = 'Updating' if replace else 'Downloading'
	print(f"{YELLOW}{action} {label} from {url} ...{RESET}")
	req = urllib.request.Request(url)
	try:
		with urllib.request.urlopen(req, timeout=60) as resp:
			data = resp.read()
			headers = {
				'url': url,
				'etag': resp.headers.get('ETag'),
				'last_modified': resp.headers.get('Last-Modified'),
			}
	except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
		raise RuntimeError(f"Failed to download {label}: {exc}") from exc

	try:
		zf = zipfile.ZipFile(io.BytesIO(data))
	except zipfile.BadZipFile as exc:
		raise RuntimeError(
			f"{label} download is not a valid zip file (got {len(data)} bytes from {url})."
		) from exc

	if replace and target_dir.exists():
		# Wipe the previous extraction so removed files don't linger.
		# Bundles are meant to be pristine; user data lives in data/.
		import shutil
		shutil.rmtree(target_dir)

	target_dir.mkdir(parents=True, exist_ok=True)
	# If the zip wraps everything in a single top-level folder, strip it
	# so extraction matches the expected layout.
	names = [n for n in zf.namelist() if not n.endswith('/')]
	top_levels = {n.split('/', 1)[0] for n in names if '/' in n}
	strip_prefix = ''
	if len(top_levels) == 1 and not any('/' not in n for n in names):
		strip_prefix = top_levels.pop() + '/'

	for info in zf.infolist():
		name = info.filename
		if strip_prefix and name.startswith(strip_prefix):
			name = name[len(strip_prefix):]
		if not name:
			continue
		out_path = target_dir / name
		if info.is_dir():
			out_path.mkdir(parents=True, exist_ok=True)
			continue
		out_path.parent.mkdir(parents=True, exist_ok=True)
		with zf.open(info) as src, open(out_path, 'wb') as dst:
			dst.write(src.read())

	_save_meta(target_dir, headers)
	print(f"  Extracted to {target_dir}")


def _remote_matches_cache(remote: dict, meta: dict) -> bool:
	"""True when remote headers indicate the same bundle as the cached meta."""
	same_etag = meta.get('etag') and remote.get('etag') == meta.get('etag')
	same_lm = meta.get('last_modified') and remote.get('last_modified') == meta.get('last_modified')
	return bool(same_etag or same_lm)


def _sync_existing(url: str, target_dir: Path, label: str) -> None:
	"""For an already-populated folder: re-download if the remote differs,
	or record a baseline if we've never cached headers for it."""
	remote = _head(url)
	if not remote:
		# No network / unreachable host. Trust local files and move on.
		return

	meta = _load_meta(target_dir)
	if not meta:
		# Folder was populated manually before we tracked metadata.
		# Record the current remote headers as the baseline; we have no
		# way to know whether the local copy matches, so we trust it.
		print(f"  Recorded {label} version baseline from {url}.")
		_save_meta(target_dir, remote)
		return

	if _remote_matches_cache(remote, meta):
		return

	print(f"{YELLOW}{label.capitalize()} bundle has changed remotely; updating ...{RESET}")
	try:
		_download_and_extract(url, target_dir, label, replace=True)
	except RuntimeError as exc:
		print(f"{YELLOW}WARNING: {exc}{RESET}")
		print(f"  Continuing with the existing {label} files.")


def bootstrap_bundle(
	url_file: Path,
	target_dir: Path,
	label: str,
	required: bool,
) -> None:
	"""Ensure target_dir exists, downloading from url_file's URL if needed."""
	url = _read_url_file(url_file)
	placeholder = url is None

	if target_dir.exists() and any(target_dir.iterdir()):
		# Already populated. Sync against the remote if we have a URL,
		# otherwise leave it alone.
		if url:
			try:
				_sync_existing(url, target_dir, label)
			except Exception:
				pass
		return

	if placeholder:
		msg = (
			f"{label} files are missing and {url_file.name} has no URL set.\n"
			f"Edit {url_file} and paste the download URL on a non-comment line."
		)
		if required:
			print(f"{RED}ERROR: {msg}{RESET}")
			sys.exit(1)
		print(f"{YELLOW}NOTE: {msg}{RESET}")
		print(f"  Continuing without {label}; it is optional.")
		return

	try:
		_download_and_extract(url, target_dir, label)
	except RuntimeError as exc:
		if required:
			print(f"{RED}ERROR: {exc}{RESET}")
			sys.exit(1)
		print(f"{YELLOW}WARNING: {exc}{RESET}")
		print(f"  Continuing without {label}; it is optional.")
