"""Unreal Engine localization resources (``Content/Localization/<Target>/<culture>/<Target>.locres``).

Versions: legacy (no magic), 1 Compact (string table at the end), 2 Optimized (CRC32 key hashes),
3 Optimized CityHash64. Entries are (namespace, key) -> text; the source-string hash stored with each
entry stays the English one, so the game keeps accepting the text as current.

Writing keeps the namespace/key part byte for byte, rebuilds the string table and points every entry
at its new string, so hashes never need recomputing.
"""
from __future__ import annotations

import struct

from .base import PH_TAGS, Entry, Format, FormatError

MAGIC = bytes.fromhex("0E147475674A03FC4A15909DC3377F1B")


def _read_fstring(data: bytes, pos: int) -> tuple[str, int]:
    (n,) = struct.unpack_from("<i", data, pos)
    pos += 4
    if n == 0:
        return "", pos
    if n < 0:
        size = -n * 2
        return data[pos:pos + size - 2].decode("utf-16-le", "replace"), pos + size
    return data[pos:pos + n - 1].decode("latin-1"), pos + n


def _fstring(text: str) -> bytes:
    if not text:
        return struct.pack("<i", 0)
    try:
        raw = text.encode("ascii")
        return struct.pack("<i", len(raw) + 1) + raw + b"\x00"
    except UnicodeEncodeError:
        raw = text.encode("utf-16-le")
        return struct.pack("<i", -(len(raw) // 2 + 1)) + raw + b"\x00\x00"


class _Locres:
    def __init__(self, data: bytes):
        self.data = data
        self.version = 0
        pos = 0
        self.array_offset = None
        if data[:16] == MAGIC:
            self.version = data[16]
            pos = 17
            if self.version > 3:
                raise FormatError(f"locres version {self.version} is not supported")
            (self.array_offset,) = struct.unpack_from("<q", data, pos)
            pos += 8
            self.strings, self.refs = self._read_array(self.array_offset)
        else:
            self.strings, self.refs = [], []
        if self.version >= 2:
            pos += 4                                    # entries count
        (ns_count,) = struct.unpack_from("<I", data, pos)
        pos += 4
        self.entries = []   # (namespace, key, text, index position or None, index)
        for _ in range(ns_count):
            if self.version >= 2:
                pos += 4
            ns, pos = _read_fstring(data, pos)
            (key_count,) = struct.unpack_from("<I", data, pos)
            pos += 4
            for _ in range(key_count):
                if self.version >= 2:
                    pos += 4
                key, pos = _read_fstring(data, pos)
                pos += 4                                # source string hash
                if self.version >= 1:
                    (idx,) = struct.unpack_from("<i", data, pos)
                    text = self.strings[idx] if 0 <= idx < len(self.strings) else ""
                    self.entries.append((ns, key, text, pos, idx))
                    pos += 4
                else:
                    text, pos = _read_fstring(data, pos)
                    self.entries.append((ns, key, text, None, None))
        self.end = pos

    def _read_array(self, offset: int):
        data = self.data
        if not (0 < offset < len(data)):
            raise FormatError("damaged locres (bad string table offset)")
        (n,) = struct.unpack_from("<i", data, offset)
        pos = offset + 4
        strings, refs = [], []
        for _ in range(n):
            s, pos = _read_fstring(data, pos)
            strings.append(s)
            if self.version >= 2:
                (r,) = struct.unpack_from("<i", data, pos)
                refs.append(r)
                pos += 4
        self.array_end = pos
        return strings, refs


def entry_key(ns: str, key: str) -> str:
    return f"{ns}::{key}" if ns else key


class LocresFormat(Format):
    id = "locres"
    name = "Unreal localization (.locres)"
    extensions = (".locres",)
    placeholders = (r"\{[A-Za-z0-9_]+\}", r"<[A-Za-z0-9_.]+(?:\s+[^<>]*)?>", r"</>", r"\|plural\([^)]*\)", r"\|gender\([^)]*\)",
                    r"\{[A-Za-z0-9_]+\}\|[a-z]+\([^)]*\)")
    markup_help = ("Keep every argument and tag exactly as written: {Name}, {0}, rich-text tags like <Bold> … </>, "
                   "<img id=\"…\"/>, and plural/gender forms like {Count}|plural(one=…,other=…) (translate only the words "
                   "inside them).")
    install = "patch-pak"

    def sniff(self, name: str, head: bytes) -> float:
        if head[:16] == MAGIC:
            return 0.99
        return 0.5 if name.lower().endswith(".locres") else 0.0

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        return {"version": _Locres(data).version}

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        loc = _Locres(data)
        out, seen = [], set()
        for ns, key, text, _, _ in loc.entries:
            k = entry_key(ns, key)
            if k in seen or not text.strip():
                continue
            seen.add(k)
            out.append(Entry(key=k, text=text, note=f"{ns}: {key}" if ns and len(key) < 60 and not key.isalnum() else ""))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        loc = _Locres(data)
        if not any(texts.get(entry_key(ns, key), text) != text for ns, key, text, _, _ in loc.entries):
            return data
        if loc.version == 0:
            return self._write_legacy(loc, texts)
        if loc.array_offset < loc.end or loc.array_end != len(data):
            raise FormatError("unusual locres layout (string table not at the end)")
        head = bytearray(data[:loc.array_offset])
        strings: list[str] = []
        index: dict[str, int] = {}
        refs: list[int] = []
        for ns, key, text, pos, _ in loc.entries:
            new = texts.get(entry_key(ns, key), text)
            if new not in index:
                index[new] = len(strings)
                strings.append(new)
                refs.append(0)
            i = index[new]
            refs[i] += 1
            struct.pack_into("<i", head, pos, i)
        table = bytearray(struct.pack("<i", len(strings)))
        for s, r in zip(strings, refs):
            table += _fstring(s)
            if loc.version >= 2:
                table += struct.pack("<i", r)
        return bytes(head + table)

    @staticmethod
    def _write_legacy(loc: _Locres, texts: dict[str, str]) -> bytes:
        groups: dict[str, list] = {}
        for ns, key, text, _, _ in loc.entries:
            groups.setdefault(ns, []).append((key, texts.get(entry_key(ns, key), text)))
        # the source hashes are needed: re-read them in order
        data, pos = loc.data, 0
        (ns_count,) = struct.unpack_from("<I", data, 0)
        pos = 4
        out = bytearray(struct.pack("<I", ns_count))
        for _ in range(ns_count):
            ns, p2 = _read_fstring(data, pos)
            out += data[pos:p2]
            pos = p2
            (kc,) = struct.unpack_from("<I", data, pos)
            out += data[pos:pos + 4]
            pos += 4
            for _ in range(kc):
                key, p2 = _read_fstring(data, pos)
                out += data[pos:p2 + 4]                 # key + source hash, unchanged
                pos = p2 + 4
                text, p3 = _read_fstring(data, pos)
                out += _fstring(texts.get(entry_key(ns, key), text))
                pos = p3
        return bytes(out + data[pos:])
