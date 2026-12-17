"""Bethesda string tables (Skyrim, Enderal, Fallout 4, Starfield): ``<Plugin>_<Language>.STRINGS``,
``.DLSTRINGS`` (descriptions, books) and ``.ILSTRINGS`` (dialogue).

    uint32 count, uint32 data size, count x (uint32 id, uint32 offset into the data), data
    .STRINGS data: zero-terminated strings; .DL/.ILSTRINGS: uint32 length (with the zero) + string + zero

English files are usually Windows-1252; a translation that does not fit is stored as UTF-8 (the
games need a font with the target script either way).
"""
from __future__ import annotations

import struct

from .base import PH_TAGS, Entry, Format, FormatError

KIND_BY_EXT = {"strings": "name", "dlstrings": "description", "ilstrings": "dialogue"}


def _ext(name: str) -> str:
    return name.lower().rsplit(".", 1)[-1] if "." in name else ""


class BethesdaStringsFormat(Format):
    id = "bethesda_strings"
    name = "Bethesda string table (.STRINGS)"
    extensions = (".strings", ".dlstrings", ".ilstrings")
    placeholders = (PH_TAGS, r"<[A-Za-z]+\.[A-Za-z.]+>", r"<Alias=[^>]+>", r"<Global=[^>]+>", r"\[PageBreak\]")
    markup_help = ("Keep every tag and placeholder exactly as written: <Alias=Player>, <Global=...>, <mag>, <dur>, "
                   "<font ...> </font>, <p align=...>, [PageBreak].")
    install = "loose"

    def sniff(self, name: str, head: bytes) -> float:
        if _ext(name) not in KIND_BY_EXT or len(head) < 8:
            return 0.0
        count, size = struct.unpack_from("<2I", head)
        return 0.95 if 0 < count < 2_000_000 and size < 1 << 31 else 0.0

    def _parse(self, data: bytes, name: str):
        if len(data) < 8:
            raise FormatError("too short for a strings file")
        count, size = struct.unpack_from("<2I", data)
        base = 8 + 8 * count
        if base + size > len(data) + 4:
            raise FormatError("damaged strings file (size mismatch)")
        lengthed = _ext(name) in ("dlstrings", "ilstrings")
        out = []
        for i in range(count):
            sid, off = struct.unpack_from("<2I", data, 8 + 8 * i)
            p = base + off
            if lengthed:
                (n,) = struct.unpack_from("<I", data, p)
                raw = data[p + 4:p + 4 + n].rstrip(b"\x00")
            else:
                end = data.find(b"\x00", p)
                raw = data[p:end if end >= 0 else len(data)]
            out.append((sid, raw))
        return out, lengthed

    @staticmethod
    def _encoding(raws) -> str:
        try:
            for _, raw in raws:
                raw.decode("utf-8")
            if any(b > 127 for _, raw in raws for b in raw[:200]):
                return "utf-8"
        except UnicodeDecodeError:
            pass
        return "cp1252"

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        raws, lengthed = self._parse(data, name)
        return {"encoding": self._encoding(raws), "variant": _ext(name)}

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        opts = opts or {}
        variant = opts.get("variant") or "strings"
        raws, _ = self._parse(data, "x." + variant)
        # a written file may have changed encoding (UTF-8 for Greek): judge it from its own bytes
        enc = (opts.get("encoding") if opts.get("view") != "written" else None) or self._encoding(raws)
        kind = KIND_BY_EXT.get(variant, "")
        out = []
        for sid, raw in raws:
            text = raw.decode(enc, "replace")
            if text.strip():
                out.append(Entry(key=f"{sid:08X}", text=text, kind=kind if kind != "name" or len(text) < 60 else ""))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        opts = opts or {}
        variant = opts.get("variant") or "strings"
        raws, lengthed = self._parse(data, "x." + variant)
        enc = opts.get("encoding") or self._encoding(raws)
        strings = [(sid, raw.decode(enc, "replace"), texts.get(f"{sid:08X}")) for sid, raw in raws]
        if not any(new is not None and new != old for _, old, new in strings):
            return data
        # one encoding for the whole file: the old one if every text fits, else UTF-8
        out_enc = opts.get("write_encoding") or enc
        try:
            for _, old, new in strings:
                (new if new is not None else old).encode(out_enc)
        except UnicodeEncodeError:
            out_enc = "utf-8"
        blobs: dict[bytes, int] = {}
        body = bytearray()
        directory = []
        for sid, old, new in strings:
            raw = (new if new is not None else old).encode(out_enc)
            if raw not in blobs:
                blobs[raw] = len(body)
                body += (struct.pack("<I", len(raw) + 1) if lengthed else b"") + raw + b"\x00"
            directory.append((sid, blobs[raw]))
        head = struct.pack("<2I", len(directory), len(body))
        return head + b"".join(struct.pack("<2I", s, o) for s, o in directory) + bytes(body)
