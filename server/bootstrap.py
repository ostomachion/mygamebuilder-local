"""Download/extract the client and archive bundles if they're missing.

The repo ships with two URL files at the project root:

  client-download.url   (required)  - zip/7z with everything under client/
  archive-download.url  (optional)  - zip/7z with everything under archive/

This module reads those URLs and, if the matching folder is missing,
downloads + extracts the bundle. Both .zip and .7z archives are
supported (7z requires the optional `py7zr` package). It also caches
the remote ETag/Last-Modified so subsequent startups can detect when
an updated bundle is available without re-downloading anything.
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


def _format_bytes(n: float) -> str:
	for unit in ('B', 'KB', 'MB', 'GB'):
		if n < 1024 or unit == 'GB':
			return f"{n:,.1f} {unit}" if unit != 'B' else f"{int(n)} B"
		n /= 1024
	return f"{n:,.1f} GB"


def _render_progress(downloaded: int, total: int, width: int = 30) -> str:
	if total > 0:
		frac = min(downloaded / total, 1.0)
		filled = int(frac * width)
		bar = '#' * filled + '-' * (width - filled)
		return f"  [{bar}] {frac * 100:5.1f}%  {_format_bytes(downloaded)} / {_format_bytes(total)}"
	# Unknown size: indeterminate spinner-style progress.
	spinner = '|/-\\'[(downloaded // 65536) % 4]
	return f"  [{spinner}] {_format_bytes(downloaded)} downloaded"


def _download_with_progress(url: str, label: str) -> tuple[bytes, dict]:
	req = urllib.request.Request(url)
	try:
		resp = urllib.request.urlopen(req, timeout=60)
	except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
		raise RuntimeError(f"Failed to download {label}: {exc}") from exc

	with resp:
		headers = {
			'url': url,
			'etag': resp.headers.get('ETag'),
			'last_modified': resp.headers.get('Last-Modified'),
		}
		try:
			total = int(resp.headers.get('Content-Length') or 0)
		except ValueError:
			total = 0

		if total >= 50 * 1024 * 1024:
			print(f"{YELLOW}  This is a large download (~{_format_bytes(total)}); it may take a while.{RESET}")
		elif total == 0:
			print(f"{YELLOW}  Download size unknown; this may take a while.{RESET}")

		chunks: list[bytes] = []
		downloaded = 0
		chunk_size = 64 * 1024
		is_tty = sys.stdout.isatty()
		last_render = -1
		import time
		last_time = time.monotonic()

		try:
			while True:
				chunk = resp.read(chunk_size)
				if not chunk:
					break
				chunks.append(chunk)
				downloaded += len(chunk)

				now = time.monotonic()
				if is_tty:
					# Throttle redraws to ~10/s to keep CPU/output sane.
					if now - last_time >= 0.1 or (total and downloaded >= total):
						sys.stdout.write('\r' + _render_progress(downloaded, total))
						sys.stdout.flush()
						last_time = now
				else:
					# Non-TTY (e.g. logged to a file): emit a line every 5 MB.
					mark = downloaded // (5 * 1024 * 1024)
					if mark != last_render:
						print(_render_progress(downloaded, total).strip())
						last_render = mark
		except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
			if is_tty:
				sys.stdout.write('\n')
				sys.stdout.flush()
			raise RuntimeError(f"Failed to download {label}: {exc}") from exc

		if is_tty:
			sys.stdout.write('\r' + _render_progress(downloaded, total) + '\n')
			sys.stdout.flush()

	return b''.join(chunks), headers


def _download_and_extract(url: str, target_dir: Path, label: str, replace: bool = False) -> None:
	action = 'Updating' if replace else 'Downloading'
	print(f"{YELLOW}{action} {label} from {url} ...{RESET}")
	if label == 'archive' and not replace:
		print(f"{YELLOW}  The archive is a large snapshot; this may take a while.{RESET}")
	data, headers = _download_with_progress(url, label)

	if replace and target_dir.exists():
		# Wipe the previous extraction so removed files don't linger.
		# Bundles are meant to be pristine; user data lives in data/.
		import shutil
		shutil.rmtree(target_dir)

	target_dir.mkdir(parents=True, exist_ok=True)

	print(f"  Extracting {_format_bytes(len(data))} ...")
	if _looks_like_7z(data):
		_extract_7z(data, target_dir, label, url)
	elif _looks_like_zip(data):
		_extract_zip(data, target_dir, label, url)
	else:
		raise RuntimeError(
			f"{label} download is not a recognized archive (got {len(data)} bytes "
			f"from {url}); expected a .zip or .7z file."
		)

	_save_meta(target_dir, headers)
	print(f"  Extracted to {target_dir}")


def _looks_like_zip(data: bytes) -> bool:
	return data[:4] == b'PK\x03\x04' or data[:4] == b'PK\x05\x06' or data[:4] == b'PK\x07\x08'


def _looks_like_7z(data: bytes) -> bool:
	return data[:6] == b'7z\xbc\xaf\x27\x1c'


def _strip_single_top_level(names: list[str]) -> str:
	"""If every entry shares one top-level folder, return that prefix (with /)."""
	files = [n for n in names if not n.endswith('/')]
	top_levels = {n.split('/', 1)[0] for n in files if '/' in n}
	if len(top_levels) == 1 and not any('/' not in n for n in files):
		return top_levels.pop() + '/'
	return ''


def _extract_zip(data: bytes, target_dir: Path, label: str, url: str) -> None:
	try:
		zf = zipfile.ZipFile(io.BytesIO(data))
	except zipfile.BadZipFile as exc:
		raise RuntimeError(
			f"{label} download is not a valid zip file (got {len(data)} bytes from {url})."
		) from exc

	strip_prefix = _strip_single_top_level(zf.namelist())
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


def _extract_7z(data: bytes, target_dir: Path, label: str, url: str) -> None:
	try:
		import py7zr  # type: ignore
		from py7zr.callbacks import ExtractCallback  # type: ignore
	except ImportError as exc:
		raise RuntimeError(
			f"{label} download from {url} is a .7z archive, but the optional "
			"`py7zr` package isn't installed. Run: pip install py7zr"
		) from exc

	import os
	import shutil
	import tempfile
	import time

	is_tty = sys.stdout.isatty()

	class _ProgressCallback(ExtractCallback):
		def __init__(self, total_bytes: int):
			self.total = max(total_bytes, 1)
			self.done = 0
			self.last_time = 0.0
			self.last_mark = -1

		def _render(self, force: bool = False) -> None:
			now = time.monotonic()
			if not force and now - self.last_time < 0.1:
				return
			self.last_time = now
			frac = min(self.done / self.total, 1.0)
			width = 30
			filled = int(frac * width)
			bar = '#' * filled + '-' * (width - filled)
			line = (
				f"  Extracting [{bar}] {frac * 100:5.1f}%  "
				f"{_format_bytes(self.done)} / {_format_bytes(self.total)}"
			)
			if is_tty:
				sys.stdout.write('\r' + line)
				sys.stdout.flush()
			else:
				mark = self.done // (5 * 1024 * 1024)
				if mark != self.last_mark:
					print(line.strip())
					self.last_mark = mark

		def report_start_preparation(self):
			pass

		def report_start(self, processing_file_path, processing_bytes):
			try:
				self.done += int(processing_bytes or 0)
			except (TypeError, ValueError):
				pass
			self._render()

		def report_update(self, decompressed_bytes):
			# Some py7zr versions call this with the size of the current file.
			try:
				self.done += int(decompressed_bytes or 0)
			except (TypeError, ValueError):
				pass
			self._render()

		def report_end(self, processing_file_path, wrote_bytes):
			self._render()

		def report_postprocess(self):
			self._render(force=True)
			if is_tty:
				sys.stdout.write('\n')
				sys.stdout.flush()

		def report_warning(self, message):
			pass

	# Extract into a sibling staging directory on the same volume so the
	# final move is an O(1) metadata rename rather than a copy.
	parent = target_dir.parent
	parent.mkdir(parents=True, exist_ok=True)
	staging = Path(tempfile.mkdtemp(prefix=f'.{target_dir.name}.tmp.', dir=str(parent)))

	try:
		try:
			archive = py7zr.SevenZipFile(io.BytesIO(data), mode='r')
		except Exception as exc:
			raise RuntimeError(
				f"{label} download is not a valid 7z file (got {len(data)} bytes from {url})."
			) from exc

		with archive:
			# Detect a single wrapper folder by inspecting file entries only.
			file_paths = [
				f.filename.replace('\\', '/')
				for f in archive.list()
				if not getattr(f, 'is_directory', False)
			]
			tops = {p.split('/', 1)[0] for p in file_paths if '/' in p}
			has_root_file = any('/' not in p for p in file_paths)
			strip_prefix = tops.pop() if (len(tops) == 1 and not has_root_file) else ''

			total_bytes = 0
			for f in archive.list():
				try:
					total_bytes += int(getattr(f, 'uncompressed', 0) or 0)
				except (TypeError, ValueError):
					pass

			try:
				archive.extractall(path=staging, callback=_ProgressCallback(total_bytes))
			except TypeError:
				# Older py7zr without callback support.
				print(f"  Extracting {_format_bytes(total_bytes)} (this can take a while) ...")
				archive.extractall(path=staging)

		source = staging / strip_prefix if strip_prefix else staging

		if target_dir.exists():
			if target_dir.is_dir():
				shutil.rmtree(target_dir)
			else:
				target_dir.unlink()

		os.replace(source, target_dir)
	finally:
		if staging.exists():
			shutil.rmtree(staging, ignore_errors=True)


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
