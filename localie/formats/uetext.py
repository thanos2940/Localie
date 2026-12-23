"""Text found inside an Unreal game's asset files, and the string table that carries its translation.

Some Unreal games have no ``.locres`` string table of their own: the displayed text sits inside the game's
assets (data tables, widgets, blueprints), often with one column per language. Every such text still has a
key, and the engine looks a text up by its key in the string tables it loads before showing it. So the text
is *read* from the assets (``archives/ueassettext.py`` collects it into the JSON document this format reads)
and *written* as a new ``.locres`` that holds the translation under the same keys; no asset is changed.

``read`` therefore accepts both: the JSON document (the original) and a ``.locres`` this format wrote (so an
export can be read back and checked)."""
from __future__ import annotations

import json
import struct
import zlib

from .base import Entry, Format, FormatError, parse_json_object, validate_schema
from .locres import MAGIC, LocresFormat, entry_key
from .uefstring import pack_fstring

MARK = b'{"localie": "uetext"'


def source_hash(text: str) -> int:
    """Unreal's hash of a source string (``FCrc::StrCrc32``): CRC-32 over every UTF-16 unit widened to four
    bytes. The engine uses a table entry only when this matches the text stored in the asset."""
    units = text.encode("utf-16-le")
    wide = b"".join(units[i:i + 2] + b"\0\0" for i in range(0, len(units), 2))
    return zlib.crc32(wide) & 0xFFFFFFFF


def dump(texts: list[dict], culture: str = "en") -> bytes:
    """The JSON document: ``texts`` are ``{"ns", "key", "text", "file"}`` in reading order."""
    return (MARK.decode() + f', "culture": {json.dumps(culture)}, "texts": '
            + json.dumps(texts, ensure_ascii=False, separators=(",", ":")) + "}").encode("utf-8")


def build_locres(rows: list[tuple[str, str, str, str]]) -> bytes:
    """A string table (compact layout, read by every engine since 4.15) from ``(namespace, key, source,
    shown text)`` rows."""
    by_ns: dict[str, list[tuple[str, int, int]]] = {}
    strings: list[str] = []
    index: dict[str, int] = {}
    for ns, key, source, shown in rows:
        if shown not in index:
            index[shown] = len(strings)
            strings.append(shown)
        by_ns.setdefault(ns, []).append((key, source_hash(source), index[shown]))
    body = bytearray(struct.pack("<I", len(by_ns)))
    for ns, keys in by_ns.items():
        body += pack_fstring(ns, fmt_name="uetext") + struct.pack("<I", len(keys))
        for key, crc, i in keys:
            body += pack_fstring(key, fmt_name="uetext") + struct.pack("<Ii", crc, i)
    head = MAGIC + bytes([1])
    table = bytearray(struct.pack("<i", len(strings)))
    for s in strings:
        table += pack_fstring(s, fmt_name="uetext")
    return bytes(head + struct.pack("<q", len(head) + 8 + len(body)) + body + table)


class UnrealAssetTextFormat(Format):
    id = "uetext"
    name = "Unreal text inside assets"
    extensions = ()
    placeholders = (*LocresFormat.placeholders, r"/\*[A-Za-z0-9_]*\*/")   # /*N*/ /*C*/ /**/: a game's own field marks
    markup_help = (LocresFormat.markup_help + " Marks like /*N*/, /*C*/ and /**/ separate the parts of one text "
                   "(a name, a comment, a page): keep each of them exactly where it is.")
    install = "patch-pak"
    validate_markup = LocresFormat.validate_markup
    extract_translatable = LocresFormat.extract_translatable

    def sniff(self, name: str, head: bytes) -> float:
        return 0.99 if head.startswith(MARK) else 0.0

    @staticmethod
    def _doc(data: bytes) -> dict:
        doc = parse_json_object(data, "uetext")
        if doc.get("localie") != "uetext":
            raise FormatError("uetext: not a text document made by Localie")
        validate_schema(doc, {"texts": list}, "uetext", optional={"culture": str})
        for idx, item in enumerate(doc["texts"]):
            validate_schema(item, {"key": str, "text": str}, "uetext",
                            optional={"ns": str, "file": str}, context=f"texts[{idx}]")
        return doc

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        doc = self._doc(data)
        return {"language": doc.get("culture") or source_lang}

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        if data[:16] == MAGIC:                       # a table this format wrote: the translations, same keys
            return LocresFormat().read(data, opts)
        out, seen, place = [], set(), {}
        for t in self._doc(data)["texts"]:
            ns = t.get("ns", "")
            raw_key = t["key"]
            raw_id = (ns, raw_key)
            if raw_id in seen or not t["text"].strip():
                continue
            seen.add(raw_id)
            key = entry_key(ns, raw_key)
            group = t.get("file", "")
            place[group] = place.get(group, 0) + 1
            out.append(Entry(key=key, text=t["text"].replace("\r\n", "\n"), group=group, order=place[group]))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        if data[:16] == MAGIC:
            return LocresFormat().write(data, texts, opts)
        rows, seen = [], set()
        for t in self._doc(data)["texts"]:
            ns = t.get("ns", "")
            raw_key = t["key"]
            raw_id = (ns, raw_key)
            if raw_id in seen or not t["text"].strip():
                continue
            seen.add(raw_id)
            key = entry_key(ns, raw_key)
            shown = texts.get(key, t["text"])
            if "\r\n" in t["text"]:
                shown = shown.replace("\r\n", "\n").replace("\n", "\r\n")
            rows.append((ns, raw_key, t["text"], shown))
        return build_locres(rows)
