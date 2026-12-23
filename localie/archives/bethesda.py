"""Bethesda archives, read-only: ``.bsa`` (Oblivion 103, Skyrim 104, Skyrim SE 105) and ``.ba2``
(Fallout 4 / 76 / Starfield, general archives). Loose files in ``Data/`` override archived ones, so
translated string tables are installed loose (``Data/Strings/``).
"""
from __future__ import annotations

import struct

from . import base as _base
from .base import (LZ4_INSTALL_HINT, Archive, ArchiveCorruptError, ArchiveError,
                   ArchiveUnsupportedVersionError, BoundedReader, Member, bounded_expected_size,
                   has_lz4, inflate, lz4_frame_decompress, norm)


class BsaArchive(Archive):
    kind = "bsa"
    label = "Bethesda BSA"
    install = "loose"

    def __init__(self, path):
        super().__init__(path)
        with BoundedReader.open(self.path) as r:
            head = r.read_exact(36, "BSA header")
            if head[:4] != b"BSA\0":
                raise ArchiveCorruptError(f"{self.path.name}: not a BSA archive")
            (self.version, folder_off, self.aflags, folders, files, fn_len, names_len, _) = struct.unpack_from("<8I", head, 4)
            if self.version not in (103, 104, 105):
                raise ArchiveUnsupportedVersionError(
                    f"{self.path.name}: BSA version {self.version} is not supported"
                )
            rec = 24 if self.version == 105 else 16
            r.seek(folder_off)
            counts = [struct.unpack_from("<QI", r.read_exact(rec, "folder record"))[1] for _ in range(folders)]
            entries = []
            for count in counts:
                folder = ""
                if self.aflags & 0x1:
                    n = r.read_exact(1, "folder name length")[0]
                    folder = r.read_exact(n, "folder name").rstrip(b"\0").decode("cp1252", "replace")
                for _ in range(count):
                    _, size, off = r.unpack("<QII", "file record")
                    entries.append([folder, size, off])
            names: list[str] = []
            if self.aflags & 0x2:
                names_reader = BoundedReader(r.read_exact(names_len, "file names"), name=self.path.name)
                for _ in range(len(entries)):
                    raw_name = names_reader.read_cstr("file name")
                    if not raw_name:
                        raise ArchiveCorruptError(f"{self.path.name}: empty file name in BSA name table")
                    names.append(raw_name.decode("cp1252", "replace"))
        self.files = {}
        for i, (folder, size, off) in enumerate(entries):
            fname = names[i] if self.aflags & 0x2 else f"file{i}"
            self.files[norm(f"{folder}\\{fname}").lower()] = (size, off)

    def members(self) -> list[Member]:
        lz4_ok = has_lz4()
        out = []
        for n, (s, _) in self.files.items():
            compressed = bool(self.aflags & 0x4) != bool(s & 0x40000000)
            raw_size = s & 0x3FFFFFFF
            if self.version == 105 and compressed and not lz4_ok:
                out.append(Member(n, raw_size, raw_size, False, LZ4_INSTALL_HINT))
            else:
                out.append(Member(n, raw_size, raw_size, True, ""))
        return out

    def read(self, name: str) -> bytes:
        hit = self.files.get(norm(name).lower())
        if hit is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        size, off = hit
        compressed = bool(self.aflags & 0x4) != bool(size & 0x40000000)
        size &= 0x3FFFFFFF
        with BoundedReader.open(self.path) as r:
            data = r.read_at(off, size, f"member {name}")
        if self.version >= 104 and self.aflags & 0x100:      # file name embedded before the data
            if not data:
                raise ArchiveCorruptError(f"{self.path.name}: {name} is missing embedded filename")
            n = data[0]
            if 1 + n > len(data):
                raise ArchiveCorruptError(f"{self.path.name}: {name} embedded filename is truncated")
            data = data[1 + n:]
        if not compressed:
            return data
        if len(data) < 4:
            raise ArchiveCorruptError(f"{self.path.name}: {name} compressed payload is truncated")
        usize = struct.unpack_from("<I", data)[0]
        limit = _base.DEFAULT_MAX_DECOMPRESSED_BYTES
        bounded_expected_size(usize, limit, f"{self.path.name}: {name}")
        body = data[4:]
        out = lz4_frame_decompress(body, max_size=limit) if self.version == 105 else inflate(body, max_size=limit)
        if len(out) < usize:
            raise ArchiveCorruptError(
                f"{self.path.name}: {name} decompressed to {len(out)} bytes (expected {usize})"
            )
        return out[:usize]


class Ba2Archive(Archive):
    kind = "ba2"
    label = "Bethesda BA2"
    install = "loose"

    def __init__(self, path):
        super().__init__(path)
        with BoundedReader.open(self.path) as r:
            head = r.read_exact(24, "BA2 header")
            if head[:4] != b"BTDX":
                raise ArchiveCorruptError(f"{self.path.name}: not a BA2 archive")
            version, kind, count, names_off = struct.unpack_from("<I4sIQ", head, 4)
            if version not in (1, 2, 3, 7, 8):
                raise ArchiveUnsupportedVersionError(
                    f"{self.path.name}: BA2 version {version} is not supported"
                )
            if kind != b"GNRL":
                raise ArchiveError(f"{self.path.name}: texture archive (no text)")
            self.version = version
            self.compression = "zlib"
            if version == 2:
                r.skip(8, "BA2 v2 header")
            elif version == 3:
                _, _, comp_method = r.unpack("<III", "BA2 v3 header")
                if comp_method == 3:
                    self.compression = "lz4"
                elif comp_method not in (0, 1):
                    raise ArchiveUnsupportedVersionError(
                        f"{self.path.name}: unsupported BA2 v3 compression method {comp_method}"
                    )
            recs = [r.unpack("<I4sIIQIII", "BA2 file record") for _ in range(count)]
            names = []
            if count > 0:
                if names_off == 0 or names_off < r.tell() or names_off >= r.size:
                    raise ArchiveCorruptError(
                        f"{self.path.name}: invalid or missing BA2 name table (names_off={names_off})"
                    )
                r.seek(names_off)
                for _ in range(count):
                    (n,) = r.unpack("<H", "BA2 name length")
                    names.append(r.read_exact(n, "BA2 name").decode("utf-8", "replace"))
        self.files = {norm(n).lower(): (r[4], r[5], r[6]) for n, r in zip(names, recs)}

    def members(self) -> list[Member]:
        lz4_ok = has_lz4()
        out = []
        for n, (_, p, u) in self.files.items():
            if self.compression == "lz4" and p and not lz4_ok:
                out.append(Member(n, u, p or u, False, LZ4_INSTALL_HINT))
            else:
                out.append(Member(n, u, p or u, True, ""))
        return out

    def read(self, name: str) -> bytes:
        hit = self.files.get(norm(name).lower())
        if hit is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        off, packed, size = hit
        with BoundedReader.open(self.path) as r:
            data = r.read_at(off, packed or size, f"member {name}")
        if not packed:
            return data
        limit = _base.DEFAULT_MAX_DECOMPRESSED_BYTES
        bounded_expected_size(size, limit, f"{self.path.name}: {name}")
        if self.compression == "lz4" or data[:4] == b"\x04\x22\x4d\x18":
            out = lz4_frame_decompress(data, max_size=limit)
        else:
            out = inflate(data, max_size=limit)
        if len(out) < size:
            raise ArchiveCorruptError(
                f"{self.path.name}: {name} decompressed to {len(out)} bytes (expected {size})"
            )
        return out[:size]
