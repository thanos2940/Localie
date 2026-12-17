"""Bethesda archives, read-only: ``.bsa`` (Oblivion 103, Skyrim 104, Skyrim SE 105) and ``.ba2``
(Fallout 4 / 76 / Starfield, general archives). Loose files in ``Data/`` override archived ones, so
translated string tables are installed loose (``Data/Strings/``).
"""
from __future__ import annotations

import struct

from .base import Archive, ArchiveError, Member, inflate, lz4_frame_decompress, norm


class BsaArchive(Archive):
    kind = "bsa"
    label = "Bethesda BSA"
    install = "loose"

    def __init__(self, path, *, _file=None):
        super().__init__(path)
        def _read_index(f):
            head = f.read(36)
            if head[:4] != b"BSA\0":
                raise ArchiveError(f"{self.path.name}: not a BSA archive")
            (self.version, folder_off, self.aflags, folders, files, fn_len, names_len, _) = struct.unpack_from("<8I", head, 4)
            if self.version not in (103, 104, 105):
                raise ArchiveError(f"{self.path.name}: BSA version {self.version} is not supported")
            rec = 24 if self.version == 105 else 16
            f.seek(folder_off)
            counts = [struct.unpack_from("<Q I", f.read(rec))[1] for _ in range(folders)]
            entries = []
            for count in counts:
                folder = ""
                if self.aflags & 0x1:
                    n = f.read(1)[0]
                    folder = f.read(n).rstrip(b"\0").decode("cp1252", "replace")
                for _ in range(count):
                    _, size, off = struct.unpack("<QII", f.read(16))
                    entries.append([folder, size, off])
            names = f.read(names_len).split(b"\0") if self.aflags & 0x2 else []
            return entries, names

        if _file is not None:
            _file.seek(0)
            entries, names = _read_index(_file)
        else:
            with open(self.path, "rb") as f:
                entries, names = _read_index(f)
        self.files = {}
        for i, (folder, size, off) in enumerate(entries):
            fname = names[i].decode("cp1252", "replace") if i < len(names) else f"file{i}"
            self.files[norm(f"{folder}\\{fname}").lower()] = (size, off)

    def members(self) -> list[Member]:
        return [Member(n, s & 0x3FFFFFFF, s & 0x3FFFFFFF) for n, (s, _) in self.files.items()]

    def read(self, name: str) -> bytes:
        hit = self.files.get(norm(name).lower())
        if hit is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        size, off = hit
        compressed = bool(self.aflags & 0x4) != bool(size & 0x40000000)
        size &= 0x3FFFFFFF
        with open(self.path, "rb") as f:
            f.seek(off)
            data = f.read(size)
        if self.version >= 104 and self.aflags & 0x100:      # file name embedded before the data
            n = data[0]
            data = data[1 + n:]
        if not compressed:
            return data
        usize = struct.unpack_from("<I", data)[0]
        body = data[4:]
        return lz4_frame_decompress(body) if self.version == 105 else inflate(body)[:usize]


class Ba2Archive(Archive):
    kind = "ba2"
    label = "Bethesda BA2"
    install = "loose"

    def __init__(self, path, *, _file=None):
        super().__init__(path)
        def _read_index(f):
            head = f.read(24)
            if head[:4] != b"BTDX":
                raise ArchiveError(f"{self.path.name}: not a BA2 archive")
            version, kind, count, names_off = struct.unpack_from("<I4sIQ", head, 4)
            if kind != b"GNRL":
                raise ArchiveError(f"{self.path.name}: texture archive (no text)")
            if version in (2, 3):
                f.read(8 if version == 2 else 12)
            recs = [struct.unpack("<I4sIIQIII", f.read(36)) for _ in range(count)]
            f.seek(names_off)
            names = []
            for _ in range(count):
                (n,) = struct.unpack("<H", f.read(2))
                names.append(f.read(n).decode("utf-8", "replace"))
            return names, recs

        if _file is not None:
            _file.seek(0)
            names, recs = _read_index(_file)
        else:
            with open(self.path, "rb") as f:
                names, recs = _read_index(f)
        self.files = {norm(n).lower(): (r[4], r[5], r[6]) for n, r in zip(names, recs)}

    def members(self) -> list[Member]:
        return [Member(n, u, p or u) for n, (_, p, u) in self.files.items()]

    def read(self, name: str) -> bytes:
        hit = self.files.get(norm(name).lower())
        if hit is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        off, packed, size = hit
        with open(self.path, "rb") as f:
            f.seek(off)
            data = f.read(packed or size)
        return inflate(data)[:size] if packed else data
