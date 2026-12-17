"""Godot ``.pck`` packages (format 1 and 2), read-only.

    "GDPC" uint32 format, uint32 major, minor, patch, [format 2: uint32 flags, uint64 files base]
    16 x uint32 reserved, uint32 file count, then per file:
        uint32 path length, path (padded), uint64 offset, uint64 size, 16-byte md5, [format 2: uint32 flags]
Compiled translations (``.translation``) are binary resources; CSV/PO sources inside a pck can be read.
"""
from __future__ import annotations

import struct

from .base import Archive, ArchiveError, Member, norm


class GodotPack(Archive):
    kind = "godot_pck"
    label = "Godot package"

    def __init__(self, path, *, _file=None):
        super().__init__(path)
        if _file is not None:
            _file.seek(0)
            self._read_index(_file)
        else:
            with open(self.path, "rb") as f:
                self._read_index(f)

    def _read_index(self, f) -> None:
        data = f.read(4)
        start = 0
        if data != b"GDPC":            # an executable with the pck appended: footer "GDPC" + offset
            f.seek(-12, 2)
            tail = f.read(12)
            if tail[-4:] != b"GDPC":
                raise ArchiveError(f"{self.path.name}: not a Godot package")
            size = struct.unpack("<Q", tail[:8])[0]
            f.seek(-12 - size, 2)
            start = f.tell()
            if f.read(4) != b"GDPC":
                raise ArchiveError(f"{self.path.name}: embedded package not found")
        fmt, _, _, _ = struct.unpack("<4I", f.read(16))
        base = start
        flags = 0
        if fmt >= 2:
            flags, files_base = struct.unpack("<IQ", f.read(12))
            base = start + files_base
            if flags & 1:
                raise ArchiveError(f"{self.path.name}: encrypted package")
        f.read(64)
        (count,) = struct.unpack("<I", f.read(4))
        self.files = {}
        for _ in range(count):
            (n,) = struct.unpack("<I", f.read(4))
            name = f.read(n).rstrip(b"\0").decode("utf-8", "replace")
            off, size = struct.unpack("<QQ", f.read(16))
            f.read(16)
            fflags = struct.unpack("<I", f.read(4))[0] if fmt >= 2 else 0
            self.files[norm(name.replace("res://", ""))] = (base + off if fmt >= 2 else off, size, fflags)

    def members(self) -> list[Member]:
        return [Member(n, s, s, not (fl & 1), "encrypted" if fl & 1 else "") for n, (_, s, fl) in self.files.items()]

    def read(self, name: str) -> bytes:
        hit = self.files.get(norm(name))
        if hit is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        off, size, fl = hit
        if fl & 1:
            raise ArchiveError(f"{name} is encrypted")
        with open(self.path, "rb") as f:
            f.seek(off)
            return f.read(size)
