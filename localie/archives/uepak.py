"""Unreal Engine ``.pak`` files, versions 3 to 11 (UE 4.13 - UE 5): list and extract files, plus a writer
for small patch paks (``<name>_P.pak``) with translated ``.locres`` files.

The footer at the end of the file names the version and where the index is. Up to version 9 the index
lists every file with its entry; from version 10 entries are bit-packed and file names live in a
separate "full directory index". Each file's data is preceded by a copy of its entry. Compressed data
is split in blocks (zlib, gzip, LZ4; Oodle only through a DLL that is on this computer).
"""
from __future__ import annotations

import gzip
import hashlib
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from . import oodle, ueaes
from .base import Archive, ArchiveError, Member, norm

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


def _fstring(b: bytes, pos: int) -> tuple[str, int]:
    (n,) = struct.unpack_from("<i", b, pos)
    pos += 4
    if n == 0:
        return "", pos
    if n < 0:
        return b[pos:pos - 2 * n - 2].decode("utf-16-le", "replace"), pos - 2 * n
    return b[pos:pos + n - 1].decode("utf-8", "replace"), pos + n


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

    def __init__(self, path, game_dir: str | Path | None = None, key: bytes | None = None, *, budget=None, _file=None):
        super().__init__(path)
        self.game_dir = Path(game_dir) if game_dir else None
        self.key = key or ueaes.known_key(self.game_dir, self.path)
        self._asset_text: tuple[str, bytes] | None = None
        size = self.path.stat().st_size
        if _file is not None:
            self._init_from_file(_file, size, budget)
        else:
            with open(self.path, "rb") as f:
                self._init_from_file(f, size, budget)

    def _init_from_file(self, f, size: int, budget) -> None:
        f.seek(max(0, size - 400))
        tail = f.read()
        self._footer(tail)
        if self.encrypted_index:
            f.seek(self.index_offset)
            first_block = f.read(16)
            use_key = self.key
            if use_key is None and self.game_dir is not None:
                use_key = ueaes.find_key(self.game_dir, first_block, budget=budget)
            if not use_key or not ueaes.key_fits(use_key, first_block):
                name = self.path.name
                raise ArchiveError(
                    f"{name}: the pak index is encrypted (AES). Localie could not find the key "
                    f"in the game's program; put it in a file 'aes.key' next to the pak (0x + 64 hex digits)"
                )
            self.key = use_key
            read_size = (self.index_size + 15) & ~15
            f.seek(self.index_offset)
            index = ueaes.decrypt(f.read(read_size), self.key)[:self.index_size]
        else:
            f.seek(self.index_offset)
            index = f.read(self.index_size)
        if self.version >= 10:
            self._index_v10(f, index)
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

    def _read_entry(self, b: bytes, pos: int) -> tuple[PakEntry, int]:
        offset, size, usize = struct.unpack_from("<qqq", b, pos)
        pos += 24
        if self.version >= 8 and self.uint8_method:
            raw_method = b[pos]
            pos += 1
        else:
            (raw_method,) = struct.unpack_from("<I", b, pos)
            pos += 4
        if self.version < 2:
            pos += 8
        pos += 20
        method = self._method_name(raw_method)
        blocks, enc, block_size = [], False, 0
        if self.version >= 3:
            if method:
                (n,) = struct.unpack_from("<i", b, pos)
                pos += 4
                for _ in range(n):
                    blocks.append(struct.unpack_from("<qq", b, pos))
                    pos += 16
            enc = bool(b[pos] & 1)
            pos += 1
            (block_size,) = struct.unpack_from("<I", b, pos)
            pos += 4
        e = PakEntry(offset, size, usize, method, blocks, enc, block_size)
        e.header_size = _serialized_size(self.version, self.uint8_method, len(blocks), bool(method))
        return e, pos

    def _index_legacy(self, idx: bytes) -> None:
        self.mount, pos = _fstring(idx, 0)
        (count,) = struct.unpack_from("<i", idx, pos)
        pos += 4
        self.entries: dict[str, PakEntry] = {}
        for _ in range(count):
            name, pos = _fstring(idx, pos)
            e, pos = self._read_entry(idx, pos)
            self.entries[norm(name)] = e

    def _index_v10(self, f, idx: bytes) -> None:
        self.mount, pos = _fstring(idx, 0)
        count, _seed = struct.unpack_from("<iQ", idx, pos)
        pos += 12
        (has_phi,) = struct.unpack_from("<i", idx, pos)
        pos += 4
        if has_phi:
            pos += 16 + 20
        (has_fdi,) = struct.unpack_from("<i", idx, pos)
        pos += 4
        fdi_off = fdi_size = 0
        if has_fdi:
            fdi_off, fdi_size = struct.unpack_from("<qq", idx, pos)
            pos += 16 + 20
        (enc_size,) = struct.unpack_from("<i", idx, pos)
        pos += 4
        encoded = idx[pos:pos + enc_size]
        pos += enc_size
        (n_plain,) = struct.unpack_from("<i", idx, pos)
        pos += 4
        plain = []
        for _ in range(n_plain):
            e, pos = self._read_entry(idx, pos)
            plain.append(e)
        if not has_fdi:
            raise ArchiveError(f"{self.path.name}: the pak has no directory index (file names are not stored)")
        f.seek(fdi_off)
        if self.encrypted_index:
            read_size = (fdi_size + 15) & ~15
            fdi = ueaes.decrypt(f.read(read_size), self.key)[:fdi_size]
        else:
            fdi = f.read(fdi_size)
        self.entries = {}
        (ndirs,) = struct.unpack_from("<i", fdi, 0)
        p = 4
        for _ in range(ndirs):
            dname, p = _fstring(fdi, p)
            (nfiles,) = struct.unpack_from("<i", fdi, p)
            p += 4
            for _ in range(nfiles):
                fname, p = _fstring(fdi, p)
                (loc,) = struct.unpack_from("<i", fdi, p)
                p += 4
                e = self._decode(encoded, loc) if loc >= 0 else plain[-loc - 1]
                self.entries[norm((dname if dname != "/" else "") + fname)] = e

    def _decode(self, b: bytes, pos: int) -> PakEntry:
        (v,) = struct.unpack_from("<I", b, pos)
        pos += 4
        method_index = (v >> 23) & 0x3F
        enc = bool(v & (1 << 22))
        nblocks = (v >> 6) & 0xFFFF
        bs = v & 0x3F
        if bs == 0x3F:
            (block_size,) = struct.unpack_from("<I", b, pos)
            pos += 4
        else:
            block_size = bs << 11

        def num(flag):
            nonlocal pos
            if v & flag:
                (x,) = struct.unpack_from("<I", b, pos)
                pos += 4
            else:
                (x,) = struct.unpack_from("<Q", b, pos)
                pos += 8
            return x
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
                sizes = list(struct.unpack_from(f"<{nblocks}I", b, pos))
            start = e.header_size
            for s in sizes:
                e.blocks.append((start, start + s))
                start += (s + 15) & ~15 if enc else s
        return e

    # ---- members ------------------------------------------------------------------------------------
    def _why(self, e: PakEntry) -> str:
        if e.encrypted and not self.key:
            return "encrypted (an AES key would be needed)"
        if e.method in (None, "Zlib", "Gzip", "LZ4"):
            return ""
        if e.method == "Oodle":
            return "" if oodle.available([self.game_dir] if self.game_dir else None) else oodle.INSTALL_HINT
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

    def asset_text(self, culture: str = "en", progress=lambda m: None, over=lambda: False, *, iostore_io=None) -> tuple[str, bytes] | None:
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
            if member and (iostore_io is not None or utoc.is_file()):  # UE5: the assets are in the container next to this pak
                try:
                    doc = ueassettext.collect(
                        ueassettext.container_bodies(utoc, self.game_dir, progress, over, io=iostore_io),
                        culture,
                    )
                except ArchiveError:
                    doc = None
            elif member:
                doc = ueassettext.extract(self.read, names, culture, progress, over)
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
        with open(self.path, "rb") as f:
            if not e.method:
                f.seek(e.offset + e.header_size)
                if e.encrypted:
                    read_size = (e.size + 15) & ~15
                    return ueaes.decrypt(f.read(read_size), self.key)[:e.size]
                return f.read(e.size)
            out = bytearray()
            left = e.usize
            for start, end in e.blocks:
                base = e.offset if self.version >= 5 else 0
                f.seek(base + start)
                block_len = end - start
                if e.encrypted:
                    read_len = (block_len + 15) & ~15
                    raw = ueaes.decrypt(f.read(read_len), self.key)[:block_len]
                else:
                    raw = f.read(block_len)
                want = min(e.block_size or left, left)
                if e.method == "Zlib":
                    chunk = zlib.decompress(raw)
                elif e.method == "Gzip":
                    chunk = gzip.decompress(raw)
                elif e.method == "LZ4":
                    import lz4.block
                    chunk = lz4.block.decompress(raw, uncompressed_size=want)
                else:
                    chunk = oodle.decompress(raw, want, [self.game_dir] if self.game_dir else None)
                out += chunk
                left -= len(chunk)
            return bytes(out[:e.usize])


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
