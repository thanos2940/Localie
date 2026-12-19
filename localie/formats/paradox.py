"""Paradox (Clausewitz / Jomini) localisation: ``localisation/<language>/*_l_<language>.yml``.

    l_english:
     GAME_TITLE:0 "Hearts of Iron IV"
     # comment
     tooltip_key: "§YYellow§! text with $VARIABLE$ and [Root.GetName]\\n"

Not real YAML: the value runs from the first quote after the key to the last quote on the line, and
inner quotes are not escaped. Files must keep their UTF-8 BOM (the games require it).
"""
from __future__ import annotations

import re

from . import language
from .base import Entry, Format, FormatError, decode, encode, informative_key, splice, unique_keys

_HEADER = re.compile(r"^﻿?\s*(l_[A-Za-z_]+)\s*:\s*(?:#.*)?$", re.M)
_ENTRY = re.compile(
    r'^([ \t]*)([^\s#:"][^:\s]*):(\d*)[ \t]*"([^\r\n]*?)"[ \t]*(?:#[^"\r\n]*(?:"[^"\r\n]*"[^"\r\n]*)*)?\r?$',
    re.M,
)


class ParadoxFormat(Format):
    id = "paradox_yml"
    name = "Paradox localisation (.yml)"
    extensions = (".yml", ".yaml")
    placeholders = (
        r"\$[A-Za-z0-9_|.:@-]+\$",          # $VARIABLE$  $VAL|Y$
        r"§[A-Za-z!0-9]",                    # §Y ... §!
        r"£[A-Za-z0-9_|]+£?",                # £icon£  £gold|2
        r"\[[A-Za-z_][\w.|' ()@-]*\]",       # [Root.GetName]  [GetDateText]
        r"#[A-Za-z_]+[;\s]?|#!",             # #bold ... #!  (CK3 / Imperator text formatting)
        r"@[A-Za-z0-9_]+!",                  # @icon!
        r"\\n",                              # line break escape
    )
    markup_help = ("Keep every code exactly as written: $VARIABLES$, colour codes like §Y … §!, icons like £gold£ or "
                   "@icon!, scripted text in square brackets like [Root.GetName], formatting like #bold … #!, and \\n "
                   "line breaks. Translate only the words around them.")

    def sniff(self, name: str, head: bytes) -> float:
        if not name.lower().endswith((".yml", ".yaml")):
            return 0.0
        text = decode(head, lenient=True).text
        if _HEADER.search(text[:2000]):
            return 0.95
        return 0.0

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        text = decode(data).text
        m = _HEADER.search(text[:4000])
        if not m:
            raise FormatError("no l_<language>: header")
        code = language.from_token(m.group(1))
        return {"language": code, "languages": [code] if code else [], "header": m.group(1)}

    def _items(self, text: str):
        return [(m.group(2), m) for m in _ENTRY.finditer(text)]

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        text = decode(data).text
        items = self._items(text)
        keys = unique_keys([k for k, _ in items])
        out = []
        for key, (_, m) in zip(keys, items):
            value = m.group(4)
            if not value.strip():
                continue
            out.append(Entry(key=key, text=value, note=informative_key(key)))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        doc = decode(data)
        items = self._items(doc.text)
        keys = unique_keys([k for k, _ in items])
        edits = []
        for key, (_, m) in zip(keys, items):
            if key in texts:
                new = texts[key].replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")  # one line per entry
                if new != m.group(4):
                    edits.append((m.start(4), m.end(4), new))
        return encode(doc, splice(doc.text, edits))[0]
