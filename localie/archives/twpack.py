"""Total War ``.pack`` archives (PFH4 / PFH5: Warhammer I-III, Three Kingdoms, Troy, Rome II).

    "PFH5"  uint32 flags  uint32 pack-file count  uint32 pack-file index size  uint32 file count
            uint32 file index size  uint32 timestamp  [20 more bytes with flag 0x100]
    pack-file index (names of packs this one depends on), then the file index:
        uint32 size  [uint32 timestamp with flag 0x40]  [uint8 compressed, PFH5]  zero-terminated path
    then the file data, in index order.
Compressed entries start with the uncompressed size (uint32), then a Zstandard, LZ4 or LZMA stream.
Rebuilt packs keep every other file's bytes as they are; replaced files are stored uncompressed.
"""
from __future__ import annotations

import lzma
import os
import struct
import tempfile
from pathlib import Path

from . import base as _base
from .base import (LZ4_INSTALL_HINT, ZSTD_INSTALL_HINT, Archive, ArchiveCorruptError, ArchiveError,
                   ArchiveUnsupportedVersionError, BoundedReader, Member, bounded_expected_size, has_lz4,
                   has_zstd, lz4_frame_decompress, lzma1_decompress, norm, zstd_decompress)

F_TIMESTAMPS, F_ENC_INDEX, F_ENC_DATA, F_BIG_HEADER = 0x40, 0x80, 0x10, 0x100
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_LZ4_MAGIC = b"\x04\x22\x4d\x18"


class _Entry:
    __slots__ = ("name", "raw_name", "size", "timestamp", "compressed", "offset")


class TotalWarPack(Archive):
    kind = "tw_pack"
    label = "Total War pack"
    install = "archive"

    def __init__(self, path):
        super().__init__(path)
        self._load()

    def _load(self) -> None:
        with BoundedReader.open(self.path) as r:
            self.magic = r.read_exact(4, "pack magic")
            if self.magic not in (b"PFH4", b"PFH5"):
                raise ArchiveUnsupportedVersionError(
                    f"{self.path.name}: unsupported pack version {self.magic!r}"
                )
            (self.flags, pf_count, pf_size, count, index_size, self.timestamp) = r.unpack("<6I", "pack header")
            if self.flags & (F_ENC_INDEX | F_ENC_DATA):
                raise ArchiveError(f"{self.path.name} is encrypted")
            self.header_size = 28 + (20 if self.flags & F_BIG_HEADER else 0)
            self.header = r.read_at(0, self.header_size, "pack header")
            self.pack_index = r.read_exact(pf_size, "pack dependency index")
            index = r.read_exact(index_size, "file index")
        ir = BoundedReader(index, name=f"{self.path.name} file index")
        self.entries: list[_Entry] = []
        offset = self.header_size + pf_size + index_size
        for _ in range(count):
            e = _Entry()
            (e.size,) = ir.unpack("<I", "entry size")
            e.timestamp = None
            if self.flags & F_TIMESTAMPS:
                (e.timestamp,) = ir.unpack("<I", "entry timestamp")
            e.compressed = 0
            if self.magic == b"PFH5":
                e.compressed = ir.read_exact(1, "compression flag")[0]
            e.raw_name = ir.read_cstr("entry path")
            e.name = norm(e.raw_name.decode("utf-8", "replace"))
            e.offset = offset
            offset += e.size
            self.entries.append(e)
        self._by_exact = {e.name: e for e in self.entries}
        self._by = {e.name.lower(): e for e in self.entries}

    def _resolve(self, name: str) -> _Entry | None:
        n = norm(name)
        return self._by_exact.get(n) or self._by.get(n.lower())

    def members(self) -> list[Member]:
        zstd_ok = has_zstd()
        lz4_ok = has_lz4()
        need_probe = not (zstd_ok and lz4_ok) and any(e.compressed for e in self.entries)
        out = []
        if need_probe:
            with BoundedReader.open(self.path) as r:
                for e in self.entries:
                    ok, why = True, ""
                    if e.compressed and e.size >= 8 and e.offset + 8 <= r.size:
                        magic = r.read_at(e.offset + 4, 4, f"member {e.name} codec magic")
                        if magic == _ZSTD_MAGIC and not zstd_ok:
                            ok, why = False, ZSTD_INSTALL_HINT
                        elif magic == _LZ4_MAGIC and not lz4_ok:
                            ok, why = False, LZ4_INSTALL_HINT
                    out.append(Member(e.name, 0 if e.compressed else e.size, e.size, ok, why))
        else:
            for e in self.entries:
                out.append(Member(e.name, 0 if e.compressed else e.size, e.size, True, ""))
        return out

    def read(self, name: str) -> bytes:
        e = self._resolve(name)
        if e is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        with BoundedReader.open(self.path) as r:
            data = r.read_at(e.offset, e.size, f"member {name}")
        if not e.compressed:
            return data
        if len(data) < 4:
            raise ArchiveCorruptError(f"{self.path.name}: {name} compressed payload is truncated")
        try:
            (usize,) = struct.unpack_from("<I", data)
            limit = _base.DEFAULT_MAX_DECOMPRESSED_BYTES
            bounded_expected_size(usize, limit, f"{self.path.name}: {name}")
            cap = min(usize, limit) if usize > 0 else limit
            body = data[4:]
            if body[:4] == _ZSTD_MAGIC:
                return zstd_decompress(body, usize, expected_size=usize, max_size=cap)
            if body[:4] == _LZ4_MAGIC:
                return lz4_frame_decompress(body, expected_size=usize, max_size=cap)
            return lzma1_decompress(body, usize, expected_size=usize, max_size=cap)
        except ArchiveError:
            raise
        except (struct.error, ValueError, IndexError, ModuleNotFoundError, OSError, lzma.LZMAError) as exc:
            raise ArchiveCorruptError(f"{self.path.name}: {name}: {exc}") from None

    def rebuild(self, out_path, replace: dict[str, bytes]) -> dict:
        repl_by_id: dict[int, bytes] = {}
        missing: list[str] = []
        for k, v in replace.items():
            target = self._resolve(k)
            if target is None:
                missing.append(norm(k))
            else:
                repl_by_id[id(target)] = v
        if missing:
            raise ArchiveError(f"not in {self.path.name}: {', '.join(missing[:3])}")
        index = bytearray()
        for e in self.entries:
            new = repl_by_id.get(id(e))
            size = len(new) if new is not None else e.size
            index += struct.pack("<I", size)
            if self.flags & F_TIMESTAMPS:
                index += struct.pack("<I", e.timestamp or 0)
            if self.magic == b"PFH5":
                index += bytes([0 if new is not None else e.compressed])
            index += e.raw_name + b"\0"
        header = bytearray(self.header)
        struct.pack_into("<I", header, 20, len(index))
        out_path = Path(out_path)
        same_file = False
        try:
            same_file = out_path.resolve() == self.path.resolve()
        except OSError:
            pass
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=out_path.parent, prefix=f".{out_path.name}.", suffix=".tmp", delete=False
        ) as tf:
            tmp_path = Path(tf.name)
        try:
            with open(self.path, "rb") as src, open(tmp_path, "wb") as dst:
                dst.write(header)
                dst.write(self.pack_index)
                dst.write(index)
                for e in self.entries:
                    new = repl_by_id.get(id(e))
                    if new is not None:
                        dst.write(new)
                        continue
                    src.seek(e.offset)
                    left = e.size
                    while left:
                        chunk = src.read(min(left, 1 << 20))
                        if not chunk:
                            raise ArchiveError("the pack ended early")
                        dst.write(chunk)
                        left -= len(chunk)
            os.replace(tmp_path, out_path)
            if same_file:
                self._load()
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return {"members": len(self.entries), "replaced": len(repl_by_id)}
