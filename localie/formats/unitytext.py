"""Text taken out of Unity objects: the ``.unitytext`` documents made by ``archives/unity.py``.

A document is JSON: ``{"unity": 1, "type": "i2" | "stringtable" | "mono", "class": ..., "rows": [...]}``
with one row per string: ``o`` the object's id in the asset file, ``p`` the field path or term,
``v`` the text, ``l`` the language when the field exists once per language, ``n`` the object's name.

Which rows are text for the player is decided once, by ``detect`` on the original document, and kept
in the options: the language to read (``language``) and, for script objects, the field patterns that hold
prose (``fields``, e.g. ``Messages.*.English``). Reading never looks at the text again, so a translated
file reads back under the same keys. The translation is written over the source-language text (the
game is then played in its source language, like every other in-place format).
"""
from __future__ import annotations

import json
import re

from . import base as fbase
from . import language
from .base import Entry, Format, FormatError, parse_json_object, require_field, validate_schema

_IDENT = re.compile(r"^[A-Za-z0-9_./\\:#@$\-\[\]]+$")
_TEXT_FIELD = re.compile(r"text|message|dialog|subtitle|caption|descri|title|tooltip|label|sentence|story|lore|hint"
                         r"|content|speech|line|note|question|answer|choice|prompt|header|body", re.I)


def _dumps(doc: dict) -> bytes:
    return json.dumps(doc, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def pattern(path: str) -> str:
    """``Messages.12.English`` -> ``Messages.*.English``."""
    return ".".join("*" if part.isdigit() else part for part in path.split("."))


def _strength(text: str) -> int:
    """2: clearly prose; 1: a word that may be a label; 0: an identifier, a path, a number."""
    t = text.strip()
    if not re.search(r"[^\W\d_]", t):
        return 0
    if re.search(r"\s", t) and not re.fullmatch(r"[\w./\\:\- ]*[/\\][\w./\\:\- ]*", t):
        return 2
    if re.search(r"[^\x00-\x7f]", t) or t[-1] in ".!?…":
        return 2
    if _IDENT.match(t) and (re.search(r"[_./\\:#@$\d\[\]]", t) or re.search(r"[a-z][A-Z]", t) or t.isupper() and len(t) > 12):
        return 0
    return 1


class UnityTextFormat(Format):
    id = "unitytext"
    name = "Unity text (I2 Localization, string tables, script objects)"
    extensions = (".unitytext",)
    placeholders = (fbase.PH_BRACES, fbase.PH_TAGS, fbase.PH_PRINTF, fbase.PH_ESCAPES, r"\[[A-Za-z_][A-Za-z0-9_]{0,30}\]")
    markup_help = ("Keep rich-text tags (<color=…>, <b>, <size=…>, <sprite …>), placeholders ({0}, {name}, [NAME]) "
                   "and \\n exactly as written.")
    install = "archive"

    def sniff(self, name: str, head: bytes) -> float:
        return 1.0 if head[:11] == b'{"unity":1,' else 0.0

    @staticmethod
    def _load(data: bytes) -> dict:
        doc = parse_json_object(data, "unitytext")
        if require_field(doc, "unity", int, "unitytext") != 1:
            raise FormatError("unitytext: unsupported document version")
        validate_schema(doc, {"type": str, "rows": list}, "unitytext",
                        optional={"lang": str, "languages": list})
        for idx, lang_item in enumerate(doc.get("languages", [])):
            validate_schema(lang_item, {}, "unitytext", optional={"code": str, "name": str},
                            context=f"languages[{idx}]")
        for idx, row in enumerate(doc["rows"]):
            validate_schema(row, {"o": int, "p": str, "v": str}, "unitytext",
                            optional={"l": str, "n": str}, context=f"rows[{idx}]")
        return doc

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        doc = self._load(data)
        rows = doc["rows"]
        opts: dict = {}
        langs = sorted({r["l"] for r in rows if r.get("l") and not r["l"].startswith("?")})
        if doc.get("lang"):
            opts["language"] = doc["lang"]
        elif langs:
            opts["languages"] = langs
            if source_lang in langs:
                opts["language"] = source_lang
            else:
                listed = [l.get("code") for l in doc.get("languages", []) if l.get("code") in langs]
                opts["language"] = (listed or langs)[0]
        if doc["type"] == "mono":
            stats: dict[str, list[int]] = {}
            for r in rows:
                if r.get("l") and r["l"] != opts.get("language"):
                    continue
                s = stats.setdefault(pattern(r["p"]), [0, 0, 0])
                s[_strength(r["v"])] += 1
            fields = []
            for pat, (none, weak, strong) in stats.items():
                total = none + weak + strong
                named = bool(_TEXT_FIELD.search(pat.rsplit(".", 1)[-1])) or any(
                    r.get("l") for r in rows[:2000] if pattern(r["p"]) == pat)
                if strong and strong / total >= 0.3:
                    fields.append(pat)
                elif named and (weak + strong) / total >= 0.8 and total >= 2:
                    fields.append(pat)
            opts["fields"] = sorted(fields)
        return opts

    def _selected(self, doc: dict, opts: dict):
        """(row, key) for the rows that are entries, in document order."""
        lang = opts.get("language")
        fields = set(opts["fields"]) if doc["type"] == "mono" and "fields" in opts else None
        keys = []
        chosen = []
        for r in doc["rows"]:
            if r.get("l") and lang and r["l"] != lang:
                continue
            if fields is not None and pattern(r["p"]) not in fields:
                continue
            chosen.append(r)
            keys.append(f"{r['f']}:{r['o']}:{r['p']}" if "f" in r else f"{r['o']}:{r['p']}")
        return list(zip(chosen, fbase.unique_keys(keys)))

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        opts = opts or {}
        doc = self._load(data)
        out = []
        selected = self._selected(doc, opts)
        per_object: dict[tuple, int] = {}
        for r, _ in selected:
            oid = (r.get("f"), r["o"])
            per_object[oid] = per_object.get(oid, 0) + 1
        counters: dict[tuple, int] = {}
        for r, key in selected:
            oid = (r.get("f"), r["o"])
            note = ""
            group = ""
            order = None
            if doc["type"] == "mono":
                field = r["p"].rsplit(".", 1)[-1]
                note = " · ".join(x for x in (r.get("n", ""), "" if r.get("l") else field) if x)
                if per_object[oid] > 1:      # an object with several lines: keep them together, in order
                    group = f"{r['f']}:{r['o']}" if "f" in r else str(r["o"])
                    order = counters[oid] = counters.get(oid, 0) + 1
            elif doc["type"] == "i2":
                note = fbase.informative_key(r["p"]) or (r["p"] if "/" in r["p"] and len(r["p"]) <= 80 else "")
            out.append(Entry(key, r["v"].replace("\r\n", "\n"), note, "", group, order))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        opts = opts or {}
        doc = self._load(data)
        changed = False
        for r, key in self._selected(doc, opts):
            new = texts.get(key)
            if new is not None:
                new = fbase.with_newlines(new, fbase.newline_of(r["v"]))
                if new != r["v"]:
                    r["v"] = new
                    changed = True
        return _dumps(doc) if changed else data
