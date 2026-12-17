"""Read and write Larian LSPK packages, version 18 (Baldur's Gate 3).

Layout: a 40-byte header, the file payloads, then the file list at the end
(entry count, compressed size, LZ4-block-compressed array of 272-byte entries).
Verified against BG3's Localization paks and LSLib's Divine.exe.
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

import lz4.block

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
            f.seek(list_offset)
            count, compressed = struct.unpack("<II", f.read(8))
            raw = lz4.block.decompress(f.read(compressed), uncompressed_size=count * ENTRY.size)
        self.flags = flags
        self.priority = priority
        self.entries: list[PakEntry] = []
        for i in range(count):
            name, off1, off2, part, eflags, disk, size = ENTRY.unpack_from(raw, i * ENTRY.size)
            self.entries.append(PakEntry(
                name=name.split(b"\0", 1)[0].decode("utf-8"),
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
            f.seek(e.offset)
            data = f.read(e.size_on_disk)
        if e.method == METHOD_NONE:
            return data
        if e.method == METHOD_LZ4:
            return lz4.block.decompress(data, uncompressed_size=e.size)
        if e.method == METHOD_ZLIB:
            return zlib.decompress(data)
        raise PakError(f"{name}: compression method {e.method} (zstd) is not supported here; extract it with LSLib")


def write_pak(path: str | Path, files: list[tuple[str, bytes]], priority: int = 0, fast: bool = False) -> None:
    """Write files into a new single-part v18 package, LZ4-compressed (``fast``: quicker, larger)."""
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    entries = []
    with open(tmp, "wb") as f:
        f.write(b"\0" * HEADER.size)
        for name, data in files:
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
        f.write(HEADER.pack(MAGIC, VERSION, list_offset, list_size, 0, priority, b"\0" * 16, 1))
    tmp.replace(path)
