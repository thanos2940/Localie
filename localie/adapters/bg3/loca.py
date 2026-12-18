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
    if len(data) < HEAD.size:
        raise LocaError("truncated .loca header")
    magic, count, texts_offset = HEAD.unpack_from(data, 0)
    if magic != MAGIC:
        raise LocaError("not a .loca file")
    records_end = HEAD.size + count * RECORD.size
    if records_end > len(data):
        raise LocaError("truncated .loca record table")
    if texts_offset < records_end or texts_offset > len(data):
        raise LocaError(f"invalid .loca texts offset: {texts_offset}")
    out: list[LocaEntry] = []
    pos, tpos = HEAD.size, texts_offset
    for i in range(count):
        key, version, length = RECORD.unpack_from(data, pos)
        pos += RECORD.size
        try:
            uid = key.split(b"\0", 1)[0].decode("ascii")
        except UnicodeDecodeError as exc:
            raise LocaError(f"entry {i}: invalid ASCII handle") from exc
        if tpos + length > len(data):
            raise LocaError(f"entry {i} ({uid}): truncated text payload")
        if length == 0:
            text = ""
        else:
            raw_text = data[tpos:tpos + length]
            if not raw_text.endswith(b"\0"):
                raise LocaError(f"entry {i} ({uid}): text missing NUL terminator")
            payload = raw_text[:-1]
            if b"\0" in payload:
                raise LocaError(f"entry {i} ({uid}): text contains embedded NUL byte")
            try:
                text = payload.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise LocaError(f"entry {i} ({uid}): invalid UTF-8 text") from exc
        tpos += length
        out.append(LocaEntry(uid, version, text))
    return out


def write_loca(entries: list[LocaEntry]) -> bytes:
    texts: list[bytes] = []
    parts = [HEAD.pack(MAGIC, len(entries), HEAD.size + RECORD.size * len(entries))]
    for e in entries:
        if "\0" in e.uid:
            raise LocaError(f"handle contains NUL byte: {e.uid!r}")
        try:
            key = e.uid.encode("ascii")
        except UnicodeEncodeError as exc:
            raise LocaError(f"handle is not ASCII: {e.uid!r}") from exc
        if len(key) >= 64:
            raise LocaError(f"handle too long: {e.uid}")
        if not isinstance(e.version, int) or isinstance(e.version, bool) or not (0 <= e.version <= 0xFFFF):
            raise LocaError(f"version out of range for {e.uid}: {e.version}")
        if "\0" in e.text:
            raise LocaError(f"text contains NUL byte for {e.uid}")
        try:
            encoded_text = e.text.encode("utf-8") + b"\0"
        except UnicodeEncodeError as exc:
            raise LocaError(f"text is not valid UTF-8 for {e.uid}") from exc
        parts.append(RECORD.pack(key.ljust(64, b"\0"), e.version, len(encoded_text)))
        texts.append(encoded_text)
    parts.extend(texts)
    return b"".join(parts)


def to_xml(entries: list[LocaEntry]) -> str:
    """LSLib-compatible XML (the format Divine/Modder's Multitool convert to .loca)."""
    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<contentList>"]
    for e in entries:
        lines.append(f'\t<content contentuid="{e.uid}" version="{e.version}">{escape(e.text)}</content>')
    lines.append("</contentList>")
    return "\n".join(lines) + "\n"
