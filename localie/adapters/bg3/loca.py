"""Read and write BG3 .loca string tables.

Layout: "LOCA", entry count, offset of the text block; then one 70-byte record per
entry (64-byte handle, u16 version, u32 byte length incl. NUL); then the UTF-8
texts back to back, each NUL-terminated.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from xml.sax.saxutils import escape

MAGIC = b"LOCA"
HEAD = struct.Struct("<4sII")
RECORD = struct.Struct("<64sHI")


class LocaError(Exception):
    pass


@dataclass
class LocaEntry:
    uid: str
    version: int
    text: str


def read_loca(data: bytes) -> list[LocaEntry]:
    magic, count, texts_offset = HEAD.unpack_from(data, 0)
    if magic != MAGIC:
        raise LocaError("not a .loca file")
    out: list[LocaEntry] = []
    pos, tpos = HEAD.size, texts_offset
    for _ in range(count):
        key, version, length = RECORD.unpack_from(data, pos)
        pos += RECORD.size
        text = data[tpos:tpos + length - 1].decode("utf-8") if length else ""
        tpos += length
        out.append(LocaEntry(key.split(b"\0", 1)[0].decode("ascii"), version, text))
    return out


def write_loca(entries: list[LocaEntry]) -> bytes:
    texts = [e.text.encode("utf-8") + b"\0" for e in entries]
    parts = [HEAD.pack(MAGIC, len(entries), HEAD.size + RECORD.size * len(entries))]
    for e, t in zip(entries, texts):
        key = e.uid.encode("ascii")
        if len(key) >= 64:
            raise LocaError(f"handle too long: {e.uid}")
        parts.append(RECORD.pack(key.ljust(64, b"\0"), e.version, len(t)))
    parts.extend(texts)
    return b"".join(parts)


def to_xml(entries: list[LocaEntry]) -> str:
    """LSLib-compatible XML (the format Divine/Modder's Multitool convert to .loca)."""
    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<contentList>"]
    for e in entries:
        lines.append(f'\t<content contentuid="{e.uid}" version="{e.version}">{escape(e.text)}</content>')
    lines.append("</contentList>")
    return "\n".join(lines) + "\n"
