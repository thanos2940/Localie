"""Key = value files: ``.ini``, Unreal Engine 3 ``.int`` (Localization/INT), ``.lang``, ``.cfg``, Java
``.properties``.

    [Section]
    Key=Plain value
    Quoted="A value in quotes"
    Tip=(Text="Struct fields are strings too",Icon=3)

UE3 files are UTF-16 with a BOM; ``.properties`` files escape non-ASCII as \\uXXXX. Values that are
clearly settings (numbers, booleans, paths) are left out of plain ``.ini``/``.cfg`` files.
"""
from __future__ import annotations

import re

from .base import (PH_BRACES, PH_ESCAPES, PH_PRINTF, PH_TAGS, Entry, Format, decode, encode, informative_key,
                   splice, unique_keys)
from .jsonfile import texty

_SECTION = re.compile(r"^[ \t]*\[([^\]\r\n]+)\][ \t]*$")
_COMMENT = re.compile(r"^[ \t]*(?:[;#!]|//)")
_ENTRY = re.compile(r"^([ \t]*[+\-.!]?)([^=:\s\[][^=\r\n]*?|[^=:\s][^=\r\n]*?\[\d*\])[ \t]*([=:])[ \t]*(.*?)[ \t]*$")
_STRUCT_FIELD = re.compile(r'([A-Za-z_][\w]*)\s*=\s*"((?:[^"\\]|\\.)*)"')
_SETTINGS = re.compile(r"^(?:true|false|yes|no|on|off|none|null|-?\d+(?:\.\d+)?[a-z%]*|0x[0-9a-f]+)$", re.I)


def _prop_unescape(raw: str) -> str:
    out, i = [], 0
    while i < len(raw):
        c = raw[i]
        if c == "\\" and i + 1 < len(raw):
            e = raw[i + 1]
            if e == "u" and re.fullmatch(r"[0-9a-fA-F]{4}", raw[i + 2:i + 6] or ""):
                code = int(raw[i + 2:i + 6], 16)
                if (0xD800 <= code <= 0xDBFF
                        and raw[i + 6:i + 8] == "\\u"
                        and re.fullmatch(r"[0-9a-fA-F]{4}", raw[i + 8:i + 12] or "")):
                    low = int(raw[i + 8:i + 12], 16)
                    if 0xDC00 <= low <= 0xDFFF:
                        out.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
                        i += 12
                        continue
                out.append(chr(code))
                i += 6
                continue
            out.append({"n": "\n", "t": "\t", "r": "\r", "f": "\f"}.get(e, e))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _prop_escape(text: str, ascii_only: bool) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for i, c in enumerate(text):
        if c == "\\":
            out.append("\\\\")
        elif c == "\n":
            out.append("\\n")
        elif c == "\t":
            out.append("\\t")
        elif c in "=:#!" and i == 0:
            out.append("\\" + c)
        elif ascii_only and ord(c) > 126:
            cp = ord(c)
            if cp > 0xFFFF:
                cp -= 0x10000
                out.append(f"\\u{0xD800 + (cp >> 10):04x}\\u{0xDC00 + (cp & 0x3FF):04x}")
            else:
                out.append(f"\\u{cp:04x}")
        else:
            out.append(c)
    if out and out[0] == " ":
        out[0] = "\\ "
    return "".join(out)


def _ini_unescape(raw: str) -> str:
    return re.sub(r'\\(["\\])', r"\1", raw)


def _ini_escape_quoted(text: str) -> str:
    text = re.sub(r'\\(?=["\\]|$)', r"\\\\", text)
    return text.replace('"', '\\"')


class IniFormat(Format):
    id = "ini"
    name = "INI / key=value (.ini, .int, .lang, .properties)"
    extensions = (".ini", ".int", ".lang", ".cfg", ".properties", ".lng", ".loc")
    placeholders = (PH_BRACES, PH_PRINTF, PH_TAGS, PH_ESCAPES, r"`[A-Za-z0-9_]+`")
    markup_help = ("Keep placeholders exactly as written: {0}, {name}, %s, %d, `Variable`, tags such as <b>, and "
                   "escape sequences such as \\n.")

    def sniff(self, name: str, head: bytes) -> float:
        low = name.lower()
        ext = low.rsplit(".", 1)[-1] if "." in low else ""
        if ext not in ("ini", "int", "lang", "cfg", "properties", "lng", "loc"):
            return 0.0
        text = decode(head, lenient=True).text
        lines = [l for l in text.splitlines()[:60] if l.strip() and not _COMMENT.match(l)]
        if not lines:
            return 0.1
        kv = sum(1 for l in lines if _ENTRY.match(l) or _SECTION.match(l))
        ratio = kv / len(lines)
        base = {"int": 0.6, "lang": 0.55, "properties": 0.6, "ini": 0.35, "cfg": 0.25, "lng": 0.5, "loc": 0.3}[ext]
        return min(0.9, base + 0.3 * ratio) if ratio > 0.6 else 0.05

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        low = name.lower()
        ext = low.rsplit(".", 1)[-1] if "." in low else ""
        text = decode(data).text
        opts = {"style": "properties" if ext == "properties" else "ue3" if ext == "int" else "ini",
                "all_values": ext in ("int", "lang", "properties", "lng", "loc")}
        if ext == "properties":
            opts["ascii"] = bool(re.search(r"\\u[0-9a-fA-F]{4}", text)) and not re.search(r"[^\x00-\x7f]", text)
        return opts

    def _items(self, text: str, opts: dict):
        """(key, start, end, value, quoted) for each translatable value."""
        style = opts.get("style", "ini")
        all_values = opts.get("all_values", False)
        out = []
        section = ""
        lines = text.splitlines(keepends=True)
        pos = 0
        i = 0
        while i < len(lines):
            raw = lines[i]
            line = raw.rstrip("\r\n")
            start_of_line = pos
            pos += len(raw)
            i += 1
            if not line.strip() or _COMMENT.match(line):
                continue
            ms = _SECTION.match(line)
            if ms:
                section = ms.group(1).strip()
                continue
            m = _ENTRY.match(line)
            if not m:
                continue
            key = m.group(2).strip()
            full_key = f"{section}/{key}" if section else key
            vstart, vend = start_of_line + m.start(4), start_of_line + m.end(4)
            value = m.group(4)
            if style == "properties":
                while value.endswith("\\") and not value.endswith("\\\\") and i < len(lines):
                    nxt = lines[i]
                    pos += len(nxt)
                    i += 1
                    stripped = nxt.rstrip("\r\n")
                    vend = pos - (len(nxt) - len(stripped))
                    value = value[:-1] + stripped.lstrip()
                text_value = _prop_unescape(value)
                if text_value.strip() and (all_values or texty(text_value)):
                    out.append((full_key, vstart, vend, text_value, "prop"))
                continue
            if value.startswith("(") and value.endswith(")") and _STRUCT_FIELD.search(value):
                for f in _STRUCT_FIELD.finditer(value):
                    field_val = _ini_unescape(f.group(2))
                    if texty(field_val):
                        out.append((f"{full_key}.{f.group(1)}", vstart + f.start(2), vstart + f.end(2), field_val, "struct"))
                continue
            quoted = len(value) >= 2 and value[0] == '"' and value[-1] == '"'
            if quoted:
                vstart, vend, value = vstart + 1, vend - 1, _ini_unescape(value[1:-1])
            if not value.strip() or _SETTINGS.match(value.strip()):
                continue
            if all_values or texty(value):
                out.append((full_key, vstart, vend, value, "quoted" if quoted else "plain"))
        return out

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        opts = opts or {}
        text = decode(data, opts.get("encoding")).text
        items = self._items(text, opts)
        keys = unique_keys([k for k, *_ in items])
        return [Entry(key=k, text=value, note=informative_key(k.split("/")[-1]))
                for k, (_, _, _, value, _) in zip(keys, items)]

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        opts = opts or {}
        doc = decode(data, opts.get("encoding"))
        items = self._items(doc.text, opts)
        keys = unique_keys([k for k, *_ in items])
        edits = []
        for key, (_, start, end, value, how) in zip(keys, items):
            if key not in texts or texts[key] == value:
                continue
            new = texts[key]
            if how == "prop":
                new = _prop_escape(new, bool(opts.get("ascii")))
            else:
                new = new.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")
                if how in ("struct", "quoted"):
                    new = _ini_escape_quoted(new)
                elif how == "plain" and len(new) >= 2 and new[0] == '"' and new[-1] == '"':
                    new = '"' + _ini_escape_quoted(new) + '"'
            edits.append((start, end, new))
        return encode(doc, splice(doc.text, edits))[0]
