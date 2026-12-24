"""Read and write Larian LSPK packages, version 18 (Baldur's Gate 3).

Layout: a 40-byte header, the file payloads, then the file list at the end
(entry count, compressed size, LZ4-block-compressed array of 272-byte entries).
Verified against BG3's Localization paks and LSLib's Divine.exe.
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from pathlib import Path

import lz4.block

from ...archives.base import (
    ArchiveCorruptError,
    ArchiveMissingCodecError,
    DEFAULT_MAX_DECOMPRESSED_BYTES,
    DEFAULT_MAX_INDEX_BYTES,
    bounded_expected_size,
    inflate,
    lz4_block_decompress,
)
from ...core.atomic import staged_file

MAGIC = b"LSPK"
VERSION = 18
HEADER = struct.Struct("<4sIQIBB16sH")
ENTRY = struct.Struct("<256sIHBBII")

METHOD_MASK = 0x0F
METHOD_NONE, METHOD_ZLIB, METHOD_LZ4, METHOD_ZSTD = 0, 1, 2, 3
LEVEL_DEFAULT = 0x20


class PakError(Exception):
    pass


@dataclass
class PakEntry:
    name: str
    offset: int
    part: int
    flags: int
    size_on_disk: int
    size: int

    @property
    def method(self) -> int:
        return self.flags & METHOD_MASK


class PakReader:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        with open(self.path, "rb") as f:
            file_size = os.fstat(f.fileno()).st_size
            head = f.read(HEADER.size)
            if len(head) < HEADER.size:
                raise PakError(f"{self.path.name} is too small to be a pak")
            magic, version, list_offset, _list_size, flags, priority, _md5, parts = HEADER.unpack(head)
            if magic != MAGIC:
                raise PakError(f"{self.path.name} is not an LSPK package")
            if version != VERSION:
                raise PakError(f"{self.path.name}: pak version {version} is not supported (expected {VERSION})")
            if parts != 1:
                raise PakError(f"{self.path.name}: multi-part paks are not supported")
            if list_offset < HEADER.size or list_offset + 8 > file_size:
                raise PakError(f"{self.path.name}: invalid file list offset {list_offset}")
            f.seek(list_offset)
            list_head = f.read(8)
            if len(list_head) < 8:
                raise PakError(f"{self.path.name}: truncated file list header")
            count, compressed = struct.unpack("<II", list_head)
            if list_offset + 8 + compressed > file_size:
                raise PakError(f"{self.path.name}: truncated file list")
            comp_table = f.read(compressed)
            if len(comp_table) < compressed:
                raise PakError(f"{self.path.name}: truncated file list")
            expected_size = count * ENTRY.size
            try:
                bounded_expected_size(
                    expected_size,
                    DEFAULT_MAX_INDEX_BYTES,
                    what=f"{self.path.name}: file list",
                )
                raw = lz4_block_decompress(
                    comp_table,
                    uncompressed_size=expected_size,
                    max_size=DEFAULT_MAX_INDEX_BYTES,
                )
            except (ArchiveCorruptError, ArchiveMissingCodecError) as exc:
                raise PakError(f"{self.path.name}: corrupt file list: {exc}") from exc
            if len(raw) != expected_size:
                raise PakError(
                    f"{self.path.name}: file list size mismatch (got {len(raw)}, expected {expected_size})"
                )
        self.flags = flags
        self.priority = priority
        self.entries: list[PakEntry] = []
        for i in range(count):
            name, off1, off2, part, eflags, disk, size = ENTRY.unpack_from(raw, i * ENTRY.size)
            try:
                entry_name = name.split(b"\0", 1)[0].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PakError(f"{self.path.name}: invalid UTF-8 entry name at index {i}") from exc
            self.entries.append(PakEntry(
                name=entry_name,
                offset=off1 | (off2 << 32), part=part, flags=eflags,
                size_on_disk=disk, size=size,
            ))

    def names(self) -> list[str]:
        return [e.name for e in self.entries]

    def entry(self, name: str) -> PakEntry:
        for e in self.entries:
            if e.name == name:
                return e
        raise KeyError(name)

    def read(self, name: str) -> bytes:
        e = self.entry(name)
        with open(self.path, "rb") as f:
            file_size = os.fstat(f.fileno()).st_size
            if e.offset < HEADER.size or e.offset > file_size:
                raise PakError(f"{name}: entry offset {e.offset} is out of bounds (file size {file_size})")
            if e.size_on_disk < 0 or e.offset + e.size_on_disk > file_size:
                raise PakError(
                    f"{name}: short read (entry offset {e.offset} + size {e.size_on_disk} exceeds file size {file_size})"
                )
            if e.method == METHOD_NONE:
                try:
                    bounded_expected_size(e.size, DEFAULT_MAX_DECOMPRESSED_BYTES, what=name)
                    bounded_expected_size(e.size_on_disk, DEFAULT_MAX_DECOMPRESSED_BYTES, what=name)
                except ArchiveCorruptError as exc:
                    raise PakError(str(exc)) from exc
            f.seek(e.offset)
            data = f.read(e.size_on_disk)
        if len(data) != e.size_on_disk:
            raise PakError(f"{name}: short read (got {len(data)} bytes, expected {e.size_on_disk})")
        if e.method == METHOD_NONE:
            if len(data) != e.size:
                raise PakError(f"{name}: uncompressed size mismatch (got {len(data)}, expected {e.size})")
            return data
        if e.method == METHOD_LZ4:
            try:
                out = lz4_block_decompress(
                    data,
                    uncompressed_size=e.size,
                    max_size=DEFAULT_MAX_DECOMPRESSED_BYTES,
                )
            except (ArchiveCorruptError, ArchiveMissingCodecError) as exc:
                raise PakError(f"{name}: {exc}") from exc
            if len(out) != e.size:
                raise PakError(f"{name}: decompressed size mismatch (got {len(out)}, expected {e.size})")
            return out
        if e.method == METHOD_ZLIB:
            try:
                bounded_expected_size(e.size, DEFAULT_MAX_DECOMPRESSED_BYTES, what=name)
                out = inflate(data, max_size=e.size)
            except (ArchiveCorruptError, ArchiveMissingCodecError) as exc:
                raise PakError(f"{name}: {exc}") from exc
            if len(out) != e.size:
                raise PakError(f"{name}: decompressed size mismatch (got {len(out)}, expected {e.size})")
            return out
        if e.method == METHOD_ZSTD:
            raise PakError(f"{name}: compression method {e.method} (zstd) is not supported here; extract it with LSLib")
        raise PakError(f"{name}: unsupported compression method {e.method}")


def write_pak(
    path: str | Path,
    files: list[tuple[str, bytes]],
    priority: int = 0,
    fast: bool = False,
    flags: int = 0,
) -> None:
    """Write files into a new single-part v18 package, LZ4-compressed (``fast``: quicker, larger)."""
    path = Path(path)
    if not isinstance(flags, int) or isinstance(flags, bool) or not (0 <= flags <= 0xFF):
        raise PakError(f"invalid pak header flags: {flags}")
    if not isinstance(priority, int) or isinstance(priority, bool) or not (0 <= priority <= 0xFF):
        raise PakError(f"invalid pak header priority: {priority}")
    entries = []
    with staged_file(path, replace=True) as tmp:
        with open(tmp, "wb") as f:
            f.write(b"\0" * HEADER.size)
            for name, data in files:
                if "\0" in name:
                    raise PakError(f"path contains NUL byte: {name!r}")
                encoded = name.encode("utf-8")
                if len(encoded) >= 256:
                    raise PakError(f"path too long for a pak entry: {name}")
                payload = lz4.block.compress(data, mode="default" if fast else "high_compression", store_size=False)
                offset = f.tell()
                f.write(payload)
                entries.append(ENTRY.pack(
                    encoded.ljust(256, b"\0"), offset & 0xFFFFFFFF, offset >> 32, 0,
                    METHOD_LZ4 | LEVEL_DEFAULT, len(payload), len(data),
                ))
            list_offset = f.tell()
            table = lz4.block.compress(b"".join(entries), store_size=False)
            f.write(struct.pack("<II", len(entries), len(table)))
            f.write(table)
            list_size = f.tell() - list_offset
            f.seek(0)
            f.write(HEADER.pack(MAGIC, VERSION, list_offset, list_size, flags, priority, b"\0" * 16, 1))
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
