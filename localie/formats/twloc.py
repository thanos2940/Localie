"""Total War localisation tables (``text/db/*.loc`` inside ``data/local_<lang>.pack``).

    FF FE  "LOC" 00  uint32 version (1)  uint32 count
    count x (uint16 length + UTF-16LE key, uint16 length + UTF-16LE text, uint8 tooltip flag)
"""
from __future__ import annotations

import struct

from .base import PH_TAGS, BinaryReader, Entry, Format, FormatError, informative_key

HEADER = b"\xff\xfeLOC\x00"


def _pack(text: str) -> bytes:
    raw = text.encode("utf-16-le")
    if len(raw) // 2 > 0xFFFF:
        raise FormatError("text too long for a .loc entry")
    return struct.pack("<H", len(raw) // 2) + raw


class TotalWarLocFormat(Format):
    id = "tw_loc"
    name = "Total War localisation (.loc)"
    extensions = (".loc",)
    placeholders = (r"\[\[[^\]]*\]\]", r"\{\{[^}]*\}\}", r"%[sdn0-9]", r"\\\\n|\\n", r"\[\[/[^\]]*\]\]", r"\|\|")
    markup_help = ("Keep every code exactly as written: [[col:yellow]] … [[/col]], [[img:…]][[/img]], {{tr:…}}, "
                   "{{CcoUiEntity…}}, %s, %n and \\\\n line breaks.")
    install = "archive"

    def sniff(self, name: str, head: bytes) -> float:
        return 0.99 if head.startswith(HEADER) else 0.0

    def _parse(self, data: bytes):
        r = BinaryReader(data, "tw_loc")
        if r.size < len(HEADER) or r.read_bytes(len(HEADER), "header") != HEADER:
            raise FormatError("not a Total War .loc file")
        version, count = r.unpack("<2I", "header")
        if version != 1:
            r.fail(f"unsupported .loc version {version}", offset=6)
        out = []
        for _ in range(count):
            key = r.read_len_str("<H", "utf-16-le", unit_size=2, what="key")
            text = r.read_len_str("<H", "utf-16-le", unit_size=2, what="text")
            tooltip = r.read_u8("tooltip flag")
            out.append((key, text, tooltip))
        return version, out

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        _, rows = self._parse(data)
        return [Entry(key=k, text=t, note=informative_key(k)) for k, t, _ in rows if t.strip()]

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        version, rows = self._parse(data)
        out = bytearray(HEADER + struct.pack("<2I", version, len(rows)))
        for key, text, tooltip in rows:
            out += _pack(key) + _pack(texts.get(key, text)) + bytes([tooltip])
        return bytes(out)
