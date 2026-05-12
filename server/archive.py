"""Filesystem-backed archive reader/writer for the MyGameBuilder backend.

On-disk layout:

	<root>/{user}/{project}/{piecetype}/{name}        # raw object bytes
	<root>/{user}/{project}/{piecetype}/{name}.meta.json
	<root>/{user}/{project}/{piecetype}/{name}.map.json    # only if collisions

Per-folder ``.map.json`` files disambiguate S3 keys that collide on
Windows (case-only differences, trailing spaces/dots, forbidden chars,
etc.). Every member of a colliding family is listed there, including
the file that kept its natural leaf, so resolution is symmetric:

	1. Compute the natural local path by running ``safe_path_segment``
	   over each key segment.
	2. If ``<natural>.map.json`` exists and has an entry whose
	   ``s3_key`` matches the requested key, serve the file at
	   ``<dir>/<entry.local_leaf>``.
	3. Otherwise, serve the natural path directly.

This module is the *only* place those rules live — both the SOAP
handlers and the login/browse code import from here.

OVERLAY MODE
============

The backend composes two ``Archive`` instances through ``OverlayArchive``:

	archive/   — read-only snapshot (never modified)
	data/      — writable overlay; all backend writes land here

Read priority: data/ first, then archive/. Writes always go to data/.
Deletes that target an entry which lives only in archive/ leave the
archive untouched but drop a tombstone in data/ so reads see the
deletion:

	data/.../<leaf>.deleted.json  =  {"key": "<original s3 key>"}

Tombstones are tied to the specific S3 key (not just the leaf), so
deleting one half of a Windows-colliding pair only hides that key.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

# ===== Constants (must mirror the Flash client) =====

BUCKET = "JGI_test1"
MAP_SUFFIX = ".map.json"
META_SUFFIX = ".meta.json"

# Filenames inside the archive root that are not user content.
_INTERNAL_FILES = {
	"_users_index.json",
	"_name_aliases.json",  # legacy, ignored
	"_manifest.json",
}


# ===== Path sanitization =====
#
# Any external tool that writes into the archive root must apply the
# exact same byte-for-byte transformation in ``safe_path_segment``,
# otherwise keys will resolve to different files on different writers.


_FORBIDDEN = '<>:"|?*'


def safe_path_segment(segment: str) -> str:
	"""Sanitize a single path segment so it can't escape the archive
	root and is storable on Windows."""
	if not segment:
		return "_"
	cleaned = segment.replace("\\", "_").replace("\0", "_")
	for ch in _FORBIDDEN:
		cleaned = cleaned.replace(ch, "_")
	while cleaned.startswith(("/", ".")):
		cleaned = "_" + cleaned[1:]
	stripped = cleaned.rstrip(" .")
	if stripped != cleaned:
		cleaned = stripped + "_" * (len(cleaned) - len(stripped))
	if cleaned in ("", ".", ".."):
		cleaned = "_"
	return cleaned


def key_to_natural_path(root: Path, key: str) -> Path:
	"""Map an S3 key to its natural on-disk path (pre-disambiguation)."""
	parts = [safe_path_segment(p) for p in key.split("/")]
	return root.joinpath(*parts)


def _hash_suffix(key: str, length: int) -> str:
	return "~" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:length]


def _disambiguate_path(target: Path, key: str, taken_fold: dict[str, str]) -> Path:
	"""Pick a deterministic hashed name for ``key`` that doesn't
	collide with anything in ``taken_fold`` (casefolded full path ->
	owning S3 key)."""
	for length in (8, 12, 16, 24, 32, 40):
		candidate = target.with_name(target.name + _hash_suffix(key, length))
		owner = taken_fold.get(str(candidate).casefold())
		if owner is None or owner == key:
			return candidate
	full = hashlib.sha1(key.encode("utf-8")).hexdigest()
	return target.with_name(target.name + "~" + full)


# ===== Map file I/O =====


def _map_path_for(natural: Path) -> Path:
	return natural.with_name(natural.name + MAP_SUFFIX)


def _load_map(map_path: Path) -> dict:
	if not map_path.exists():
		return {"version": 1, "original_leaf": "", "entries": []}
	try:
		data = json.loads(map_path.read_text(encoding="utf-8"))
		if isinstance(data, dict) and isinstance(data.get("entries"), list):
			data.setdefault("version", 1)
			data.setdefault("original_leaf", "")
			return data
	except Exception:
		pass
	return {"version": 1, "original_leaf": "", "entries": []}


def _save_map(map_path: Path, data: dict) -> None:
	map_path.parent.mkdir(parents=True, exist_ok=True)
	map_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _record_map_entries(natural: Path, original_leaf: str,
						entries: list[tuple[str, str]]) -> None:
	if not entries:
		return
	map_path = _map_path_for(natural)
	data = _load_map(map_path)
	data["original_leaf"] = original_leaf
	by_key = {e.get("s3_key"): e for e in data["entries"] if isinstance(e, dict)}
	for s3_key, local_leaf in entries:
		existing = by_key.get(s3_key)
		if existing is None:
			data["entries"].append({"s3_key": s3_key, "local_leaf": local_leaf})
			by_key[s3_key] = data["entries"][-1]
		else:
			existing["local_leaf"] = local_leaf
	_save_map(map_path, data)


# ===== Archive object =====


@dataclass
class ArchiveObject:
	key: str
	path: Path  # on-disk path to the body
	sidecar: Path  # on-disk path to the .meta.json
	size: int
	last_modified: str  # ISO8601 (UTC)
	content_type: str | None
	amz_meta: dict[str, str]
	etag: str

	def read_bytes(self) -> bytes:
		return self.path.read_bytes()

	def read_base64(self) -> str:
		return base64.b64encode(self.read_bytes()).decode("ascii")


# ===== Archive store =====


class Archive:
	"""Filesystem-backed S3 emulation."""

	def __init__(self, root: Path | str) -> None:
		self.root = Path(root).resolve()

	# ----- low-level path helpers -----

	def _resolve_for_key(self, key: str) -> Path:
		"""Return the on-disk path for this key (honoring per-folder
		.map.json renames). Does not check whether the file exists."""
		natural = key_to_natural_path(self.root, key)
		map_path = _map_path_for(natural)
		if map_path.exists():
			data = _load_map(map_path)
			for e in data.get("entries", []):
				if isinstance(e, dict) and e.get("s3_key") == key:
					leaf = e.get("local_leaf")
					if leaf:
						return natural.with_name(leaf)
		return natural

	def _sidecar_for(self, body_path: Path) -> Path:
		return body_path.with_name(body_path.name + META_SUFFIX)

	def _is_under_root(self, p: Path) -> bool:
		try:
			p.resolve().relative_to(self.root)
			return True
		except Exception:
			return False

	# ----- public read API -----

	def get(self, key: str) -> ArchiveObject | None:
		body = self._resolve_for_key(key)
		if not body.exists() or not body.is_file():
			return None
		if not self._is_under_root(body):
			return None
		sidecar = self._sidecar_for(body)
		meta: dict = {}
		if sidecar.exists():
			try:
				meta = json.loads(sidecar.read_text(encoding="utf-8")) or {}
			except Exception:
				meta = {}
		try:
			st = body.stat()
			size = st.st_size
			lm = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(st.st_mtime))
		except Exception:
			size = int(meta.get("size") or 0)
			lm = meta.get("last_modified") or _now_iso()
		return ArchiveObject(
			key=key,
			path=body,
			sidecar=sidecar,
			size=size,
			last_modified=lm,
			content_type=meta.get("content_type"),
			amz_meta=dict(meta.get("amz_meta") or {}),
			etag=str(meta.get("etag") or ""),
		)

	def exists(self, key: str) -> bool:
		body = self._resolve_for_key(key)
		return body.exists() and body.is_file() and self._is_under_root(body)

	# ----- listing -----

	def iter_keys_with_prefix(self, prefix: str) -> Iterator[ArchiveObject]:
		"""Yield ArchiveObject for every archived key whose S3 key starts
		with ``prefix``. Walks sidecars (each carries its real S3 key) so
		renamed-on-disk files are returned with their original keys."""
		# Constrain the directory walk to the relevant subtree when the
		# prefix points into one. We always *also* check the per-file key
		# against the prefix, because path sanitization can rewrite the
		# leaf and we want exact prefix semantics.
		walk_root = self._walk_root_for_prefix(prefix)
		if not walk_root.exists():
			return
		for sidecar in walk_root.rglob("*" + META_SUFFIX):
			try:
				meta = json.loads(sidecar.read_text(encoding="utf-8"))
			except Exception:
				continue
			if not isinstance(meta, dict):
				continue
			key = meta.get("key")
			if not key or not key.startswith(prefix):
				continue
			body = sidecar.with_name(sidecar.name[: -len(META_SUFFIX)])
			if not body.exists():
				continue
			obj = self.get(key)
			if obj is not None:
				yield obj

	def _walk_root_for_prefix(self, prefix: str) -> Path:
		"""Return the deepest existing archive directory that contains
		every key matching ``prefix``. We walk only complete path
		segments (everything up to the last '/'). The remainder might be
		a partial leaf name and a partial path segment, neither of which
		can be safely turned into a directory name."""
		if not prefix:
			return self.root
		# Find the rightmost slash; everything before it is whole segments.
		idx = prefix.rfind("/")
		if idx < 0:
			return self.root
		segments = prefix[:idx].split("/")
		safe = [safe_path_segment(s) for s in segments if s]
		path = self.root.joinpath(*safe) if safe else self.root
		return path if path.exists() else self.root

	def list_users(self) -> list[str]:
		"""Return every top-level user directory in the archive."""
		if not self.root.exists():
			return []
		users = []
		for child in self.root.iterdir():
			if not child.is_dir():
				continue
			if child.name.startswith("."):
				continue
			users.append(child.name)
		users.sort()
		return users

	def user_exists(self, username: str) -> bool:
		safe = safe_path_segment(username)
		path = self.root / safe
		return path.exists() and path.is_dir()

	def user_size_bytes(self, username: str) -> int:
		safe = safe_path_segment(username)
		path = self.root / safe
		if not path.exists():
			return 0
		total = 0
		for f in path.rglob("*"):
			if not f.is_file():
				continue
			name = f.name
			if name.endswith(META_SUFFIX) or name.endswith(MAP_SUFFIX):
				continue
			try:
				total += f.stat().st_size
			except Exception:
				pass
		return total

	# ----- write API -----

	def put(self, key: str, body: bytes, content_type: str | None,
			amz_meta: dict[str, str] | None) -> ArchiveObject:
		"""Store an object. If a different key already occupies the
		natural path, disambiguates with a hashed suffix and updates the
		per-folder .map.json so both keys remain resolvable."""
		natural = key_to_natural_path(self.root, key)
		target = self._resolve_for_key(key)
		# If target == natural and the slot is taken by a *different*
		# key, we need to rename ourselves and update the map.
		if target == natural and natural.exists():
			sidecar = self._sidecar_for(natural)
			occupant_key = None
			if sidecar.exists():
				try:
					m = json.loads(sidecar.read_text(encoding="utf-8")) or {}
					occupant_key = m.get("key")
				except Exception:
					occupant_key = None
			if occupant_key and occupant_key != key:
				taken_fold = {str(natural).casefold(): occupant_key}
				alt = _disambiguate_path(natural, key, taken_fold)
				_record_map_entries(
					natural,
					natural.name,
					[(occupant_key, natural.name), (key, alt.name)],
				)
				target = alt
		# Write body + sidecar.
		target.parent.mkdir(parents=True, exist_ok=True)
		target.write_bytes(body)
		etag = hashlib.md5(body).hexdigest()
		meta = {
			"key": key,
			"size": len(body),
			"content_type": content_type,
			"etag": etag,
			"last_modified": _now_iso(),
			"amz_meta": dict(amz_meta or {}),
		}
		sidecar = self._sidecar_for(target)
		sidecar.write_text(json.dumps(meta, indent=2), encoding="utf-8")
		# If the target itself is a renamed leaf, ensure the map records
		# our final on-disk leaf (in case the .map.json was missing).
		if target != natural:
			_record_map_entries(natural, natural.name, [(key, target.name)])
		return ArchiveObject(
			key=key, path=target, sidecar=sidecar,
			size=len(body), last_modified=meta["last_modified"],
			content_type=content_type, amz_meta=dict(amz_meta or {}),
			etag=etag,
		)

	def delete(self, key: str) -> bool:
		body = self._resolve_for_key(key)
		if not body.exists() or not self._is_under_root(body):
			return False
		sidecar = self._sidecar_for(body)
		try:
			body.unlink()
		except Exception:
			return False
		try:
			if sidecar.exists():
				sidecar.unlink()
		except Exception:
			pass
		# Drop our entry from the per-folder map (if any). If the map
		# becomes <2 entries it stops being meaningful, but we leave it
		# for symmetry — refresh-metadata will normalize on the next run.
		natural = key_to_natural_path(self.root, key)
		map_path = _map_path_for(natural)
		if map_path.exists():
			data = _load_map(map_path)
			data["entries"] = [
				e for e in data.get("entries", [])
				if not (isinstance(e, dict) and e.get("s3_key") == key)
			]
			if data["entries"]:
				_save_map(map_path, data)
			else:
				try:
					map_path.unlink()
				except Exception:
					pass
		return True


def _now_iso() -> str:
	return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())


# ===== Overlay (read-only archive + writable data) =====

TOMBSTONE_SUFFIX = ".deleted.json"


def _tombstone_path_for(natural: Path) -> Path:
	return natural.with_name(natural.name + TOMBSTONE_SUFFIX)


class OverlayArchive:
	"""Two-layer archive: a read-only ``base`` (typically the
	``archive/`` directory holding the snapshot) and a writable
	``overlay`` (typically ``data/``).

	- Reads check ``overlay`` first, fall through to ``base``.
	- Writes always go to ``overlay``; ``base`` is never modified.
	- Deletes:
		* If the key only exists in ``overlay``, remove it normally.
		* If the key exists in ``base``, drop a tombstone in
		  ``overlay`` so future reads/lists treat it as gone.
	- ``put`` of a key that was previously tombstoned clears the tombstone.

	Tombstones are tied to the S3 ``key``, so deleting one member of a
	Windows-colliding pair (e.g. ``Foo`` vs ``foo``) hides only that key.
	"""

	def __init__(self, base: Path | str, overlay: Path | str) -> None:
		self.base = Archive(base)
		self.overlay = Archive(overlay)

	# ----- tombstone helpers (live in the overlay layer) -----

	def _is_tombstoned(self, key: str) -> bool:
		natural = key_to_natural_path(self.overlay.root, key)
		tomb = _tombstone_path_for(natural)
		if not tomb.exists():
			return False
		try:
			data = json.loads(tomb.read_text(encoding="utf-8"))
			return isinstance(data, dict) and data.get("key") == key
		except Exception:
			# Malformed tombstone — treat as present to be safe.
			return True

	def _write_tombstone(self, key: str) -> None:
		natural = key_to_natural_path(self.overlay.root, key)
		tomb = _tombstone_path_for(natural)
		tomb.parent.mkdir(parents=True, exist_ok=True)
		tomb.write_text(
			json.dumps({"key": key, "deleted_at": _now_iso()}, indent=2),
			encoding="utf-8",
		)

	def _clear_tombstone(self, key: str) -> None:
		natural = key_to_natural_path(self.overlay.root, key)
		tomb = _tombstone_path_for(natural)
		if tomb.exists():
			try:
				data = json.loads(tomb.read_text(encoding="utf-8"))
			except Exception:
				data = None
			# Only remove if it actually points at this key (otherwise it
			# belongs to a Windows-colliding sibling).
			if isinstance(data, dict) and data.get("key") == key:
				try:
					tomb.unlink()
				except Exception:
					pass
			elif data is None:
				try:
					tomb.unlink()
				except Exception:
					pass

	def _iter_tombstoned_keys_with_prefix(self, prefix: str) -> Iterator[str]:
		root = self.overlay.root
		if not root.exists():
			return
		# Mirror Archive._walk_root_for_prefix: only descend into the
		# subtree whose path is fully determined by ``prefix``.
		idx = prefix.rfind("/")
		if idx < 0:
			walk_root = root
		else:
			segments = [safe_path_segment(s) for s in prefix[:idx].split("/") if s]
			walk_root = root.joinpath(*segments) if segments else root
			if not walk_root.exists():
				walk_root = root
		for tomb in walk_root.rglob("*" + TOMBSTONE_SUFFIX):
			try:
				data = json.loads(tomb.read_text(encoding="utf-8"))
			except Exception:
				continue
			if not isinstance(data, dict):
				continue
			k = data.get("key")
			if isinstance(k, str) and k.startswith(prefix):
				yield k

	# ----- public API mirroring Archive -----

	def get(self, key: str) -> ArchiveObject | None:
		if self._is_tombstoned(key):
			return None
		obj = self.overlay.get(key)
		if obj is not None:
			return obj
		return self.base.get(key)

	def exists(self, key: str) -> bool:
		if self._is_tombstoned(key):
			return False
		return self.overlay.exists(key) or self.base.exists(key)

	def iter_keys_with_prefix(self, prefix: str) -> Iterator[ArchiveObject]:
		seen: set[str] = set()
		tombstoned = set(self._iter_tombstoned_keys_with_prefix(prefix))
		for obj in self.overlay.iter_keys_with_prefix(prefix):
			if obj.key in tombstoned:
				continue
			seen.add(obj.key)
			yield obj
		for obj in self.base.iter_keys_with_prefix(prefix):
			if obj.key in seen or obj.key in tombstoned:
				continue
			yield obj

	def list_users(self) -> list[str]:
		users = set(self.overlay.list_users()) | set(self.base.list_users())
		return sorted(users)

	def user_exists(self, username: str) -> bool:
		return self.overlay.user_exists(username) or self.base.user_exists(username)

	def user_size_bytes(self, username: str) -> int:
		# Rough union: base + overlay. Doesn't subtract tombstoned bytes
		# (good enough for a quota display).
		return self.base.user_size_bytes(username) + self.overlay.user_size_bytes(username)

	def put(self, key: str, body: bytes, content_type: str | None,
			amz_meta: dict[str, str] | None) -> ArchiveObject:
		self._clear_tombstone(key)
		return self.overlay.put(key, body, content_type=content_type, amz_meta=amz_meta)

	def delete(self, key: str) -> bool:
		removed = self.overlay.delete(key)
		if self.base.exists(key):
			# Either we just removed an overlay copy or the file only
			# lives in the read-only base. Either way, record the
			# deletion so reads/lists skip the base copy too.
			self._write_tombstone(key)
			return True
		return removed
