"""Godot ``.pck`` packages (format 1 and 2), read-only.

    "GDPC" uint32 format, uint32 major, minor, patch, [format 2: uint32 flags, uint64 files base]
    16 x uint32 reserved, uint32 file count, then per file:
        uint32 path length, path (padded), uint64 offset, uint64 size, 16-byte md5, [format 2: uint32 flags]
Compiled translations (``.translation``) are binary resources; CSV/PO sources inside a pck can be read.
"""
from __future__ import annotations

import struct

from .base import (Archive, ArchiveCorruptError, ArchiveError, ArchiveUnsupportedVersionError,
                   BoundedReader, Member, norm)


class GodotPack(Archive):
    kind = "godot_pck"
    label = "Godot package"

    def __init__(self, path):
        super().__init__(path)
        with BoundedReader.open(self.path) as r:
            if r.size < 4:
                raise ArchiveCorruptError(f"{self.path.name}: not a Godot package")
            data = r.read_exact(4, "magic")
            start = 0
            if data != b"GDPC":            # an executable with the pck appended: footer "GDPC" + offset
                if r.size < 12:
                    raise ArchiveCorruptError(f"{self.path.name}: not a Godot package")
                tail = r.read_at(r.size - 12, 12, "embedded footer")
                if tail[-4:] != b"GDPC":
                    raise ArchiveCorruptError(f"{self.path.name}: not a Godot package")
                pck_size = struct.unpack("<Q", tail[:8])[0]
                if pck_size > r.size - 12:
                    raise ArchiveCorruptError(f"{self.path.name}: embedded package size out of bounds")
                start = r.seek(r.size - 12 - pck_size)
                if r.read_exact(4, "embedded magic") != b"GDPC":
                    raise ArchiveCorruptError(f"{self.path.name}: embedded package not found")
            fmt, _, _, _ = r.unpack("<4I", "header")
            if fmt not in (1, 2):
                raise ArchiveUnsupportedVersionError(
                    f"{self.path.name}: Godot package format {fmt} is not supported"
                )
            base = start
            if fmt == 2:
                flags, files_base = r.unpack("<IQ", "format 2 header")
                base = start + files_base if (flags & 2) else files_base
                if flags & 1:
                    raise ArchiveError(f"{self.path.name}: encrypted package")
            r.skip(64, "reserved header")
            (count,) = r.unpack("<I", "file count")
            self.files = {}
            for _ in range(count):
                (n,) = r.unpack("<I", "path length")
                name = r.read_exact(n, "path").rstrip(b"\0").decode("utf-8", "replace")
                off, size = r.unpack("<QQ", "entry offset/size")
                r.skip(16, "entry md5")
                fflags = r.unpack("<I", "entry flags")[0] if fmt == 2 else 0
                key = norm(name.replace("res://", ""))
                if fflags & 2:
                    self.files.pop(key, None)
                    continue
                self.files[key] = (base + off, size, fflags)

    def members(self) -> list[Member]:
        return [Member(n, s, s, not (fl & 1), "encrypted" if fl & 1 else "") for n, (_, s, fl) in self.files.items()]

    def read(self, name: str) -> bytes:
        hit = self.files.get(norm(name))
        if hit is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        off, size, fl = hit
        if fl & 1:
            raise ArchiveError(f"{name} is encrypted")
        with BoundedReader.open(self.path) as r:
            return r.read_at(off, size, f"member {name}")
