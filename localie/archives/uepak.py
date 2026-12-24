"""Unreal Engine ``.pak`` files, versions 3 to 11 (UE 4.13 - UE 5): list and extract files, plus a writer
for small patch paks (``<name>_P.pak``) with translated ``.locres`` files.

The footer at the end of the file names the version and where the index is. Up to version 9 the index
lists every file with its entry; from version 10 entries are bit-packed and file names live in a
separate "full directory index". Each file's data is preceded by a copy of its entry. Compressed data
is split in blocks (zlib, gzip, LZ4; Oodle through ``pyooz`` or a trusted DLL in ``tools/oodle/``
or ``LOCALIE_OODLE``).
"""
from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field
from pathlib import Path

from . import base as _base
from . import oodle, ueaes
from .base import (LZ4_INSTALL_HINT, Archive, ArchiveCorruptError, ArchiveError, BoundedReader,
                   Member, bounded_expected_size, gzip_decompress, has_lz4, inflate,
                   lz4_block_decompress, norm)

MAGIC = 0x5A6F12E1
# footer size -> versions it can hold
_FOOTERS = ((221, (8, 10, 11)), (222, (9,)), (189, (8,)), (61, (7,)), (45, (4, 5, 6)), (44, (1, 2, 3)))
_LEGACY_METHODS = {0: None, 1: "Zlib", 2: "Gzip", 4: "Oodle", 0x10: "Oodle"}


@dataclass
class PakEntry:
    offset: int
    size: int
    usize: int
    method: str | None
    blocks: list = field(default_factory=list)   # (start, end) relative to the entry (v5+) or absolute
    encrypted: bool = False
    block_size: int = 0
    header_size: int = 0


def _read_fstring(r: BoundedReader, what: str = "string") -> str:
    (n,) = r.unpack("<i", what)
    if n == 0:
        return ""
    if n < 0:
        return r.read_exact(-2 * n, what)[:-2].decode("utf-16-le", "replace")
    return r.read_exact(n, what)[:-1].decode("utf-8", "replace")


def _fstring(b: bytes, pos: int) -> tuple[str, int]:
    r = BoundedReader(b, name="pak index")
    r.seek(pos)
    s = _read_fstring(r)
    return s, r.tell()


def _pack_fstring(s: str) -> bytes:
    try:
        raw = s.encode("ascii")
        return struct.pack("<i", len(raw) + 1) + raw + b"\0"
    except UnicodeEncodeError:
        raw = s.encode("utf-16-le")
        return struct.pack("<i", -(len(raw) // 2 + 1)) + raw + b"\0\0"


def _serialized_size(version: int, uint8_method: bool, nblocks: int, compressed: bool) -> int:
    size = 24 + 20 + (1 if uint8_method else 4)
    if version < 2:
        size += 8
    if version >= 3:
        size += 1 + 4
        if compressed:
            size += 4 + 16 * nblocks
    return size


class UnrealPak(Archive):
    kind = "ue_pak"
    label = "Unreal pak"
    install = "patch-pak"

    def __init__(self, path, game_dir: str | Path | None = None, key: bytes | None = None):
        super().__init__(path)
        self.game_dir = Path(game_dir) if game_dir else None
        self.key = key or ueaes.known_key(self.game_dir, self.path)
        self.problems: list[str] = []
        self._asset_text: tuple[str, bytes] | None = None
        with BoundedReader.open(self.path) as r:
            tail_off = max(0, r.size - 400)
            tail = r.read_at(tail_off, r.size - tail_off, "pak footer")
            self._footer(tail)
            if self.index_offset < 0 or self.index_size < 0:
                raise ArchiveCorruptError(f"{self.path.name}: invalid index offset or size")
            if self.encrypted_index:
                first_block = r.read_at(self.index_offset, 16, "encrypted index header")
                use_key = self.key
                if use_key is None and self.game_dir is not None:
                    use_key = ueaes.find_key(self.game_dir, first_block)
                if not use_key or not ueaes.key_fits(use_key, first_block):
                    name = self.path.name
                    raise ArchiveError(
                        f"{name}: the pak index is encrypted (AES). Localie could not find the key "
                        f"in the game's program; put it in a file 'aes.key' next to the pak (0x + 64 hex digits)"
                    )
                self.key = use_key
                read_size = (self.index_size + 15) & ~15
                raw_index = r.read_at(self.index_offset, read_size, "encrypted index")
                index = ueaes.decrypt(raw_index, self.key)[:self.index_size]
            else:
                index = r.read_at(self.index_offset, self.index_size, "index")
            if self.version >= 10:
                self._index_v10(r, index)
            else:
                self._index_legacy(index)

    # ---- footer / index ------------------------------------------------------------------------------
    def _footer(self, tail: bytes) -> None:
        for fsize, versions in _FOOTERS:
            if len(tail) < fsize:
                continue
            off = len(tail) - fsize
            enc, m = 0, off
            if fsize >= 61:
                enc, m = tail[off + 16], off + 17
            elif fsize == 45:
                enc, m = tail[off], off + 1
            magic, version, ioff, isize = struct.unpack_from("<IIqq", tail, m)
            if magic != MAGIC or version not in versions:
                continue
            self.version, self.encrypted_index = version, bool(enc)
            self.index_offset, self.index_size = ioff, isize
            self.uint8_method = fsize == 189
            names = []
            if fsize >= 189:
                start = m + 44 + (1 if version == 9 else 0)
                count = 4 if fsize == 189 else 5
                names = [tail[start + 32 * i:start + 32 * (i + 1)].split(b"\0")[0].decode("ascii", "replace") for i in range(count)]
            self.methods = [n for n in names]
            self.footer_size = fsize
            return
        raise ArchiveError(f"{self.path.name}: not an Unreal pak (or an unknown version)")

    def _method_name(self, value: int) -> str | None:
        if self.version < 8:
            return _LEGACY_METHODS.get(value, f"method {value}")
        if value == 0:
            return None
        return self.methods[value - 1] if 0 < value <= len(self.methods) and self.methods[value - 1] else f"method {value}"

    def _read_entry_reader(self, r: BoundedReader) -> PakEntry:
        offset, size, usize = r.unpack("<qqq", "entry header")
        if offset < 0 or size < 0 or usize < 0:
            raise ArchiveCorruptError(f"{self.path.name}: negative entry offset or size")
        if self.version >= 8 and self.uint8_method:
            raw_method = r.read_exact(1, "entry method")[0]
        else:
            (raw_method,) = r.unpack("<I", "entry method")
        if self.version < 2:
            r.skip(8, "entry timestamp")
        r.skip(20, "entry hash")
        method = self._method_name(raw_method)
        blocks, enc, block_size = [], False, 0
        if self.version >= 3:
            if method:
                (n,) = r.unpack("<i", "compression block count")
                if n < 0:
                    raise ArchiveCorruptError(f"{self.path.name}: negative compression block count")
                for _ in range(n):
                    b_start, b_end = r.unpack("<qq", "compression block")
                    if b_start < 0 or b_end < b_start:
                        raise ArchiveCorruptError(f"{self.path.name}: invalid compression block range")
                    blocks.append((b_start, b_end))
            enc = bool(r.read_exact(1, "entry flags")[0] & 1)
            (block_size,) = r.unpack("<I", "compression block size")
        e = PakEntry(offset, size, usize, method, blocks, enc, block_size)
        e.header_size = _serialized_size(self.version, self.uint8_method, len(blocks), bool(method))
        return e

    def _read_entry(self, b: bytes, pos: int) -> tuple[PakEntry, int]:
        r = BoundedReader(b, name=f"{self.path.name} index")
        r.seek(pos)
        e = self._read_entry_reader(r)
        return e, r.tell()

    def _index_legacy(self, idx: bytes) -> None:
        ir = BoundedReader(idx, name=f"{self.path.name} index")
        self.mount = _read_fstring(ir, "mount point")
        (count,) = ir.unpack("<i", "entry count")
        if count < 0:
            raise ArchiveCorruptError(f"{self.path.name}: negative entry count ({count})")
        self.entries: dict[str, PakEntry] = {}
        for _ in range(count):
            name = _read_fstring(ir, "entry path")
            e = self._read_entry_reader(ir)
            self.entries[norm(name)] = e

    def _index_v10(self, fr: BoundedReader, idx: bytes) -> None:
        ir = BoundedReader(idx, name=f"{self.path.name} index")
        self.mount = _read_fstring(ir, "mount point")
        count, _seed = ir.unpack("<iQ", "v10 index header")
        (has_phi,) = ir.unpack("<i", "path hash index flag")
        if has_phi:
            ir.skip(16 + 20, "path hash index metadata")
        (has_fdi,) = ir.unpack("<i", "full directory index flag")
        fdi_off = fdi_size = 0
        if has_fdi:
            fdi_off, fdi_size = ir.unpack("<qq", "full directory index location")
            ir.skip(20, "full directory index hash")
        (enc_size,) = ir.unpack("<i", "encoded entries size")
        encoded = ir.read_exact(enc_size, "encoded entries")
        (n_plain,) = ir.unpack("<i", "plain entry count")
        if n_plain < 0:
            raise ArchiveCorruptError(f"{self.path.name}: negative plain entry count ({n_plain})")
        plain = [self._read_entry_reader(ir) for _ in range(n_plain)]
        if not has_fdi:
            raise ArchiveError(f"{self.path.name}: the pak has no directory index (file names are not stored)")
        if fdi_off < 0 or fdi_size < 0:
            raise ArchiveCorruptError(f"{self.path.name}: invalid directory index offset or size")
        if self.encrypted_index:
            read_size = (fdi_size + 15) & ~15
            raw_fdi = fr.read_at(fdi_off, read_size, "encrypted directory index")
            fdi = ueaes.decrypt(raw_fdi, self.key)[:fdi_size]
        else:
            fdi = fr.read_at(fdi_off, fdi_size, "directory index")
        dr = BoundedReader(fdi, name=f"{self.path.name} directory index")
        self.entries = {}
        (ndirs,) = dr.unpack("<i", "directory count")
        if ndirs < 0:
            raise ArchiveCorruptError(f"{self.path.name}: negative directory count ({ndirs})")
        for _ in range(ndirs):
            dname = _read_fstring(dr, "directory name")
            (nfiles,) = dr.unpack("<i", "directory file count")
            if nfiles < 0:
                raise ArchiveCorruptError(f"{self.path.name}: negative file count ({nfiles})")
            for _ in range(nfiles):
                fname = _read_fstring(dr, "file name")
                (loc,) = dr.unpack("<i", "entry location")
                if loc >= 0:
                    e = self._decode(encoded, loc)
                else:
                    plain_idx = -loc - 1
                    if plain_idx < 0 or plain_idx >= len(plain):
                        raise ArchiveCorruptError(
                            f"{self.path.name}: plain entry index {plain_idx} out of bounds"
                        )
                    e = plain[plain_idx]
                self.entries[norm((dname if dname != "/" else "") + fname)] = e

    def _decode(self, b: bytes, pos: int) -> PakEntry:
        er = BoundedReader(b, name=f"{self.path.name} encoded entry")
        er.seek(pos)
        (v,) = er.unpack("<I", "encoded entry flags")
        method_index = (v >> 23) & 0x3F
        enc = bool(v & (1 << 22))
        nblocks = (v >> 6) & 0xFFFF
        bs = v & 0x3F
        if bs == 0x3F:
            (block_size,) = er.unpack("<I", "encoded block size")
        else:
            block_size = bs << 11

        def num(flag):
            return er.unpack("<I", "encoded value")[0] if (v & flag) else er.unpack("<Q", "encoded value")[0]

        offset = num(1 << 31)
        usize = num(1 << 30)
        size = num(1 << 29) if method_index else usize
        method = self._method_name(method_index)
        e = PakEntry(offset, size, usize, method, [], enc, block_size)
        e.header_size = _serialized_size(self.version, False, nblocks, bool(method))
        if nblocks:
            if nblocks == 1 and not enc:
                sizes = [size]
            else:
                sizes = list(er.unpack(f"<{nblocks}I", "encoded block sizes"))
            start = e.header_size
            for s in sizes:
                e.blocks.append((start, start + s))
                start += (s + 15) & ~15 if enc else s
        return e

    # ---- members ------------------------------------------------------------------------------------
    def _why(self, e: PakEntry) -> str:
        if e.encrypted and not self.key:
            return "encrypted (an AES key would be needed)"
        if e.method in (None, "Zlib", "Gzip"):
            return ""
        if e.method == "LZ4":
            return "" if has_lz4() else LZ4_INSTALL_HINT
        if e.method == "Oodle":
            return "" if oodle.available() else oodle.INSTALL_HINT
        return f"{e.method} compression is not supported"

    def members(self) -> list[Member]:
        out = []
        for name, e in self.entries.items():
            why = self._why(e)
            out.append(Member(name, e.usize, e.size, not why, why))
        return out

    def full_path(self, name: str) -> str:
        """The path the game sees: mount point + name (e.g. '../../../Game/Content/...')."""
        return self.mount + name

    def asset_text(self, culture: str = "en", progress=lambda m: None, over=lambda: False) -> tuple[str, bytes] | None:
        """For a game without string tables of its own: ``(member, document)`` — the name its new string
        table will have inside a patch pak, and the text collected from the pak's assets (see
        ``ueassettext``). ``None`` when the game has its own tables or no text was found. ``read(member)``
        returns the same document, so the text is handled like any other member."""
        from . import ueassettext

        if self._asset_text is None:
            names = [n for n, e in self.entries.items() if not self._why(e)]
            member = "" if ueassettext.has_own_tables(self.entries) else ueassettext.table_member(names, culture)
            doc = None
            utoc = self.path.with_suffix(".utoc")
            if member and utoc.is_file():           # UE5: the assets are in the container next to this pak
                doc = ueassettext.collect(
                    ueassettext.container_bodies(utoc, self.game_dir, progress, over, problems=self.problems), culture
                )
            elif member:
                doc = ueassettext.extract(self.read, names, culture, progress, over, problems=self.problems)
            self._asset_text = (member, doc) if doc else ("", b"")
        return self._asset_text if self._asset_text[0] else None

    def read(self, name: str) -> bytes:
        e = self.entries.get(norm(name))
        if e is None:
            if name.endswith(".locres") and "/Localization/" in name:
                found = self.asset_text(culture=name.split("/")[-2])
                if found and found[0] == name:
                    return found[1]
            raise ArchiveError(f"{name} is not in {self.path.name}")
        why = self._why(e)
        if why:
            raise ArchiveError(f"{name}: {why}")
        with BoundedReader.open(self.path) as r:
            if not e.method:
                if e.encrypted:
                    read_size = (e.size + 15) & ~15
                    raw = r.read_at(e.offset + e.header_size, read_size, f"member {name}")
                    return ueaes.decrypt(raw, self.key)[:e.size]
                return r.read_at(e.offset + e.header_size, e.size, f"member {name}")
            limit = _base.DEFAULT_MAX_DECOMPRESSED_BYTES
            bounded_expected_size(e.usize, limit, f"{self.path.name}: {name}")
            out = bytearray()
            left = e.usize
            for start, end in e.blocks:
                if end < start:
                    raise ArchiveCorruptError(f"{self.path.name}: invalid block range for {name}")
                if left <= 0:
                    raise ArchiveCorruptError(
                        f"{self.path.name}: extra compression block for {name} beyond expected {e.usize} bytes"
                    )
                base = e.offset if self.version >= 5 else 0
                block_len = end - start
                if e.encrypted:
                    read_len = (block_len + 15) & ~15
                    enc_raw = r.read_at(base + start, read_len, f"member {name} block")
                    raw = ueaes.decrypt(enc_raw, self.key)[:block_len]
                else:
                    raw = r.read_at(base + start, block_len, f"member {name} block")
                if left <= 0:
                    raise ArchiveCorruptError(f"{self.path.name}: {name} has unexpected extra compressed block")
                want = min(e.block_size or left, left)
                if want <= 0:
                    raise ArchiveCorruptError(
                        f"{self.path.name}: invalid expected block size ({want}) for {name}"
                    )
                if e.method == "Zlib":
                    chunk = inflate(raw, expected_size=want)
                elif e.method == "Gzip":
                    chunk = gzip_decompress(raw, expected_size=want)
                elif e.method == "LZ4":
                    chunk = lz4_block_decompress(raw, want, expected_size=want)
                else:
                    chunk = oodle.decompress(raw, want)
                    if len(chunk) != want:
                        raise ArchiveCorruptError(
                            f"{self.path.name}: {name} block decompressed to {len(chunk)} bytes, expected {want}"
                        )
                out += chunk
                left -= len(chunk)
            if len(out) != e.usize:
                raise ArchiveCorruptError(
                    f"{self.path.name}: {name} decompressed to {len(out)} bytes, expected {e.usize}"
                )
            return bytes(out)


def write_patch_pak(out_path: str | Path, files: dict[str, bytes], mount: str = "../../../", version: int = 8) -> dict:
    """A small uncompressed, unencrypted pak (legacy index, version 3-9) that the game mounts after its
    own paks when the name ends in '_P.pak'. ``files``: path relative to ``mount`` -> bytes."""
    if not 3 <= version <= 9:
        version = 8
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    body = bytearray()
    index_entries = []

    def entry(offset: int, data: bytes) -> bytes:
        e = struct.pack("<qqq", offset, len(data), len(data))
        e += struct.pack("<I", 0)                       # no compression (int32 flags / uint32 method index)
        e += hashlib.sha1(data).digest()
        e += b"\0" + struct.pack("<I", 0)               # flags, compression block size
        return e

    for name, data in files.items():
        offset = len(body)
        body += entry(0, data) + data                   # the copy before the data has offset 0
        index_entries.append((name, offset, data))
    index = bytearray(_pack_fstring(mount) + struct.pack("<i", len(index_entries)))
    for name, offset, data in index_entries:
        index += _pack_fstring(norm(name)) + entry(offset, data)
    index_offset = len(body)
    footer = b""
    if version >= 7:
        footer += b"\0" * 16
    if version >= 4:
        footer += b"\0"                                 # index not encrypted
    footer += struct.pack("<IIqq", MAGIC, version, index_offset, len(index)) + hashlib.sha1(index).digest()
    if version == 9:
        footer += b"\0"                                 # index not frozen
    if version >= 8:
        footer += b"\0" * (32 * 5)                      # compression method names (none used)
    out_path.write_bytes(bytes(body) + bytes(index) + footer)
    return {"path": str(out_path), "files": len(files), "version": version, "mount": mount}
