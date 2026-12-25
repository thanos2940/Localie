"""Electron ``.asar`` archives (HTML5 / Electron / NW.js games).

Format:
    Chromium pickle 1: uint32 payload_size (4), uint32 header_size
    Chromium pickle 2: uint32 payload_size (header_size - 4), uint32 json_length,
                       UTF-8 JSON tree padded with zero bytes to a multiple of 4.
    File data starts at offset 8 + header_size.

The JSON tree has format:
    {"files": {"name": {"files": {...}}}} for directories
    {"size": 123, "offset": "0", "executable": false, "integrity": {...}} for files
    {"unpacked": true, "size": 123} for files stored outside the archive in <name>.asar.unpacked/
    {"link": "target"} for symlinks (ignored)
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import struct
import tempfile
from pathlib import Path
from typing import Any

from .base import Archive, ArchiveError, Member, norm

MAGIC_HEAD = b"\x04\x00\x00\x00"


def looks_like_asar(head: bytes, size: int) -> bool:
    """True when the first uint32 is 4, sizes are consistent, and the header fits in the file."""
    if len(head) < 16 or size < 16:
        return False
    p1, header_size, payload_size, json_length = struct.unpack("<4I", head[:16])
    return (
        p1 == 4
        and payload_size == header_size - 4
        and json_length <= payload_size
        and 8 + header_size <= size
    )


def write_asar(out_path: str | Path, files: dict[str, bytes]) -> None:
    """Build a fresh .asar archive with nested directories from '/' in names."""
    out_path = Path(out_path)
    tree: dict[str, Any] = {"files": {}}
    current_offset = 0

    norm_files: dict[str, bytes] = {}
    for raw_name, data in files.items():
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError(f"file content for {raw_name} must be bytes, got {type(data).__name__}")
        n_name = norm(raw_name)
        if [p for p in n_name.split("/") if p]:
            norm_files[n_name] = bytes(data)

    for n_name, data in norm_files.items():
        parts = [p for p in n_name.split("/") if p]
        cur = tree["files"]
        for part in parts[:-1]:
            if part not in cur or not isinstance(cur[part], dict):
                cur[part] = {"files": {}}
            elif "files" not in cur[part]:
                cur[part]["files"] = {}
            cur = cur[part]["files"]
        cur[parts[-1]] = {
            "size": len(data),
            "offset": str(current_offset),
        }
        current_offset += len(data)

    json_bytes = json.dumps(tree, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    pad = (4 - (len(json_bytes) % 4)) % 4
    padded_json = json_bytes + b"\0" * pad
    payload_size = 4 + len(padded_json)
    header_size = payload_size + 4
    header = struct.pack("<4I", 4, header_size, payload_size, len(json_bytes)) + padded_json

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(header)
        for data in norm_files.values():
            f.write(data)


class _AsarEntry:
    __slots__ = ("tree_path", "raw_path", "norm_path", "entry")

    def __init__(self, tree_path: tuple[str, ...], raw_path: str, norm_path: str, entry: dict[str, Any]):
        self.tree_path = tree_path
        self.raw_path = raw_path
        self.norm_path = norm_path
        self.entry = entry


class AsarArchive(Archive):
    kind = "asar"
    label = "Electron asar"
    install = "archive"

    def __init__(self, path: str | Path):
        super().__init__(path)
        self._load()

    def _load(self) -> None:
        try:
            self._file_size = self.path.stat().st_size
        except OSError as exc:
            raise ArchiveError(f"{self.path.name}: {exc}") from None

        if self._file_size < 16:
            raise ArchiveError(f"{self.path.name}: file is too small to be an asar archive")

        try:
            with open(self.path, "rb") as f:
                head = f.read(16)
                if len(head) < 16:
                    raise ArchiveError(f"{self.path.name}: truncated header")
                p1, header_size, payload_size, json_length = struct.unpack("<4I", head)
                if (
                    p1 != 4
                    or payload_size != header_size - 4
                    or json_length > payload_size
                    or 8 + header_size > self._file_size
                ):
                    raise ArchiveError(f"{self.path.name}: not an asar archive or header sizes inconsistent")

                if payload_size < 4 or json_length > payload_size - 4:
                    raise ArchiveError(f"{self.path.name}: invalid JSON length in header")

                json_bytes = f.read(json_length)
                if len(json_bytes) < json_length:
                    raise ArchiveError(f"{self.path.name}: truncated JSON header")
        except ArchiveError:
            raise
        except OSError as exc:
            raise ArchiveError(f"{self.path.name}: {exc}") from None

        try:
            json_text = json_bytes.decode("utf-8")
            self._header_json = json.loads(json_text)
        except Exception as exc:
            raise ArchiveError(f"{self.path.name}: corrupted asar header JSON ({exc})") from None

        if (
            not isinstance(self._header_json, dict)
            or "files" not in self._header_json
            or not isinstance(self._header_json["files"], dict)
        ):
            raise ArchiveError(f"{self.path.name}: invalid asar header JSON (missing 'files' mapping)")

        self._base_offset = 8 + header_size
        self._entries: list[_AsarEntry] = []
        self._by_raw: dict[str, _AsarEntry] = {}
        self._by_norm: dict[str, _AsarEntry] = {}
        self._files: dict[str, dict[str, Any]] = {}
        self._parse_tree(self._header_json)

        for item in self._entries:
            name = item.raw_path
            entry = item.entry
            if entry.get("unpacked"):
                raw_size = entry.get("size")
                if raw_size is not None and (
                    isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 0
                ):
                    raise ArchiveError(f"{self.path.name}: invalid size for {name}")
            else:
                try:
                    raw_sz = entry["size"]
                    if isinstance(raw_sz, bool):
                        raise ValueError("boolean not allowed")
                    sz = int(raw_sz)
                    if "offset" in entry:
                        raw_off = entry["offset"]
                        if isinstance(raw_off, bool):
                            raise ValueError("boolean not allowed")
                        off = int(raw_off)
                    elif sz == 0:
                        off = 0
                    else:
                        raise KeyError("offset")
                except (KeyError, TypeError, ValueError):
                    raise ArchiveError(f"{self.path.name}: invalid offset or size for {name}") from None
                if off < 0 or sz < 0 or self._base_offset + off + sz > self._file_size:
                    raise ArchiveError(f"{self.path.name}: archive truncated (file {name} extends beyond file size)")

    def _parse_tree(self, node: dict[str, Any], prefix: str = "", key_prefix: tuple[str, ...] = ()) -> None:
        files = node.get("files")
        if not isinstance(files, dict):
            return
        for name, entry in files.items():
            if not isinstance(entry, dict):
                continue
            path = f"{prefix}{name}" if prefix else name
            tree_path = (*key_prefix, name)
            if "files" in entry:
                self._parse_tree(entry, f"{path}/", tree_path)
            elif "link" in entry:
                continue
            else:
                norm_path = norm(path)
                item = _AsarEntry(tree_path, path, norm_path, entry)
                self._entries.append(item)
                self._by_raw[path] = item
                existing = self._by_norm.get(norm_path)
                if existing is None or path == norm_path or existing.raw_path != norm_path:
                    self._by_norm[norm_path] = item
                    self._files[norm_path] = entry

    def _resolve(self, name: str) -> _AsarEntry | None:
        norm_name = norm(name)
        return self._by_raw.get(name) or self._by_raw.get(norm_name) or self._by_norm.get(norm_name)

    def _resolve_unpacked(self, norm_name: str) -> Path:
        try:
            unpacked_root = Path(f"{self.path}.unpacked").resolve()
            target = (unpacked_root / norm_name).resolve()
        except (OSError, RuntimeError) as exc:
            raise ArchiveError(f"{norm_name}: invalid unpacked path ({exc})") from None
        if target == unpacked_root or not target.is_relative_to(unpacked_root):
            raise ArchiveError(f"{norm_name}: unpacked path escapes {self.path.name}.unpacked")
        return target

    def members(self) -> list[Member]:
        out: list[Member] = []
        for name, entry in self._files.items():
            raw_size = entry.get("size")
            if raw_size is None:
                size = 0
            elif isinstance(raw_size, bool) or (entry.get("unpacked") and not isinstance(raw_size, int)):
                raise ArchiveError(f"{self.path.name}: invalid size for {name}")
            else:
                try:
                    size = int(raw_size)
                except (TypeError, ValueError):
                    raise ArchiveError(f"{self.path.name}: invalid size for {name}") from None
                if size < 0:
                    raise ArchiveError(f"{self.path.name}: invalid size for {name}")
            if entry.get("unpacked"):
                try:
                    unpacked_path = self._resolve_unpacked(name)
                except ArchiveError as exc:
                    out.append(Member(name, size, size, False, str(exc)))
                    continue
                if unpacked_path.is_file():
                    actual_size = size or unpacked_path.stat().st_size
                    out.append(Member(name, actual_size, actual_size, True, ""))
                else:
                    out.append(Member(
                        name,
                        size,
                        size,
                        False,
                        "stored outside the archive (…asar.unpacked) and not found",
                    ))
            else:
                out.append(Member(name, size, size, True, ""))
        return out

    def read(self, name: str) -> bytes:
        norm_name = norm(name)
        item = self._resolve(name)
        entry = item.entry if item is not None else self._files.get(norm_name)
        if entry is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")

        if entry.get("unpacked"):
            unpacked_path = self._resolve_unpacked(norm_name)
            if not unpacked_path.is_file():
                raise ArchiveError(f"{name}: stored outside the archive (…asar.unpacked) and not found")
            try:
                return unpacked_path.read_bytes()
            except OSError as exc:
                raise ArchiveError(f"{name}: failed to read unpacked file ({exc})") from None

        offset = int(entry.get("offset", 0))
        size = int(entry.get("size", 0))
        if self._base_offset + offset + size > self._file_size:
            raise ArchiveError(f"{self.path.name}: file {name} truncated in archive")

        try:
            with open(self.path, "rb") as f:
                f.seek(self._base_offset + offset)
                data = f.read(size)
                if len(data) < size:
                    raise ArchiveError(f"{self.path.name}: file {name} truncated in archive")
                return data
        except OSError as exc:
            raise ArchiveError(f"{self.path.name}: {exc}") from None

    def rebuild(self, out_path: str | Path, replace: dict[str, bytes]) -> dict[str, Any]:
        out_path = Path(out_path)
        replacements_by_path: dict[tuple[str, ...], bytes] = {}
        missing: list[str] = []
        for k, v in replace.items():
            if not isinstance(v, (bytes, bytearray)):
                raise TypeError(f"replacement for {k} must be bytes, got {type(v).__name__}")
            target = self._resolve(k)
            if target is None:
                missing.append(norm(k))
            else:
                if target.entry.get("unpacked"):
                    raise ArchiveError(f"cannot rewrite unpacked file {target.norm_path} in {self.path.name}")
                replacements_by_path[target.tree_path] = bytes(v)

        if missing:
            raise ArchiveError(f"not in {self.path.name}: {', '.join(missing[:3])}")

        new_tree = copy.deepcopy(self._header_json)
        new_entries: dict[tuple[str, ...], dict[str, Any]] = {}

        def _collect(node: dict[str, Any], key_prefix: tuple[str, ...] = ()) -> None:
            files = node.get("files")
            if not isinstance(files, dict):
                return
            for name, entry in files.items():
                if not isinstance(entry, dict):
                    continue
                tree_path = (*key_prefix, name)
                if "files" in entry:
                    _collect(entry, tree_path)
                elif "link" in entry:
                    continue
                else:
                    new_entries[tree_path] = entry

        _collect(new_tree)

        packed_entries = [item for item in self._entries if not item.entry.get("unpacked")]
        packed_entries.sort(key=lambda item: int(item.entry.get("offset", 0)))

        current_offset = 0
        for item in packed_entries:
            entry = new_entries[item.tree_path]
            entry["offset"] = str(current_offset)
            if item.tree_path in replacements_by_path:
                new_data = replacements_by_path[item.tree_path]
                entry["size"] = len(new_data)
                current_offset += len(new_data)
                if "integrity" in entry and isinstance(entry["integrity"], dict):
                    entry["integrity"] = self._recompute_integrity(new_data, entry["integrity"])
            else:
                current_offset += int(entry["size"])

        new_json_bytes = json.dumps(new_tree, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        pad = (4 - (len(new_json_bytes) % 4)) % 4
        padded_new_json = new_json_bytes + b"\0" * pad
        payload_size = 4 + len(padded_new_json)
        header_size = payload_size + 4
        header = struct.pack("<4I", 4, header_size, payload_size, len(new_json_bytes)) + padded_new_json

        same_file = False
        try:
            if out_path.resolve() == self.path.resolve():
                same_file = True
        except OSError:
            pass

        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=out_path.parent, prefix=f".{out_path.name}.", suffix=".tmp", delete=False
        ) as tf:
            tmp_path = Path(tf.name)

        try:
            with open(tmp_path, "wb") as dst:
                dst.write(header)
                with open(self.path, "rb") as src:
                    for item in packed_entries:
                        if item.tree_path in replacements_by_path:
                            dst.write(replacements_by_path[item.tree_path])
                        else:
                            old_entry = item.entry
                            old_offset = int(old_entry.get("offset", 0))
                            old_size = int(old_entry["size"])
                            src.seek(self._base_offset + old_offset)
                            remaining = old_size
                            while remaining > 0:
                                chunk = src.read(min(remaining, 1024 * 1024))
                                if not chunk:
                                    raise ArchiveError(f"{self.path.name}: truncated while reading {item.raw_path}")
                                dst.write(chunk)
                                remaining -= len(chunk)
            os.replace(tmp_path, out_path)
            if same_file:
                self._load()
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        return {"path": str(out_path), "replaced": len(replacements_by_path), "files": len(self._files)}

    @staticmethod
    def _recompute_integrity(data: bytes, old_integrity: dict[str, Any]) -> dict[str, Any]:
        algo = old_integrity.get("algorithm", "SHA256")
        if not isinstance(algo, str) or not algo.strip():
            raise ArchiveError(f"invalid integrity algorithm: {algo!r}")
        raw_block_size = old_integrity.get("blockSize", 4194304)
        if isinstance(raw_block_size, bool) or not isinstance(raw_block_size, int) or raw_block_size <= 0:
            raise ArchiveError(f"invalid integrity blockSize: {raw_block_size!r}")
        block_size = raw_block_size

        algo_name = algo.lower()
        try:
            h = hashlib.new(algo_name)
            h.update(data)
            file_hash = h.hexdigest()
        except (ValueError, TypeError):
            raise ArchiveError(f"unsupported integrity algorithm: {algo!r}") from None

        blocks: list[str] = []
        if len(data) > 0:
            for boff in range(0, len(data), block_size):
                chunk = data[boff : boff + block_size]
                bh = hashlib.new(algo_name)
                bh.update(chunk)
                blocks.append(bh.hexdigest())

        out = dict(old_integrity)
        out["algorithm"] = algo
        out["hash"] = file_hash
        out["blockSize"] = block_size
        out["blocks"] = blocks
        return out
