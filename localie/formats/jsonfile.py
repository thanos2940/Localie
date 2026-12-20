"""JSON localization files.

Handles the shapes games use:
- flat or nested ``key -> text`` objects (i18next, most engines' exports): key = dotted path;
- Chrome/WebExtension style ``{"key": {"message": "...", "description": "..."}}``;
- multi-language objects ``{"key": {"en": "...", "de": "..."}}`` or records ``[{"id": .., "en": .., "fr": ..}]``:
  the source-language field is read and written back;
- arrays of records ``[{"id": "x", "text": "..."}]``: the record's id names the string.
Values that are clearly not text (paths, URLs, colours, identifiers, numbers) are left out.
"""
from __future__ import annotations

import re
from collections import Counter

from . import jsonspan, language
from .base import (PH_BRACES, PH_ESCAPES, PH_PRINTF, PH_TAGS, Entry, Format, FormatError, decode, encode,
                   informative_key, splice)

ID_FIELDS = ("id", "key", "Key", "ID", "Id", "stringId", "string_id", "StringId", "term", "Term", "code", "tag",
             "uid", "name_id", "textId", "TextId", "keyName", "KeyName")
TEXT_FIELDS = ("text", "Text", "value", "Value", "message", "Message", "string", "String", "translation",
               "Translation", "localized", "Localized", "content", "Content", "str", "label", "Label")
NOTE_FIELDS = ("description", "Description", "comment", "Comment", "context", "Context", "note", "Note", "notes")

_ID_FIELD_SET = frozenset(ID_FIELDS)
_TEXT_FIELD_SET = frozenset(TEXT_FIELDS)
_NOTE_FIELD_SET = frozenset(NOTE_FIELDS)

_NOT_TEXT = re.compile(
    r"^(?:https?://|www\.)|"                          # URLs
    r"^#?[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?$|"         # colours
    r"^[\w./\\-]+\.(?:png|jpe?g|tga|dds|wav|ogg|mp3|wem|bank|prefab|asset|mat|json|xml|txt|csv|lua|js|cs|bin|bytes)$|"
    r"^[-+]?\d+(?:[.,]\d+)?%?$|"                      # numbers
    r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$",  # GUIDs
    re.I)


def texty(value: str) -> bool:
    """Could this string be shown to players?"""
    v = value.strip()
    if not v or not re.search(r"[^\W\d_]", v) or _NOT_TEXT.search(v):
        return False
    if " " not in v and re.fullmatch(r"[A-Za-z0-9]+(?:[_./:][A-Za-z0-9]+)+", v):  # ui.button.ok, Sword_01, a/b/c
        return False
    return True


class JsonFormat(Format):
    id = "json"
    name = "JSON"
    extensions = (".json", ".json5", ".jsonc", ".i18n", ".loc.json")
    placeholders = (PH_BRACES, PH_PRINTF, PH_TAGS, PH_ESCAPES)
    markup_help = ("Keep placeholders exactly as written: {0}, {name}, {{var}}, %s, %d, and tags such as "
                   "<b>, </b>, <color=#ff0000>, <br>.")

    def sniff(self, name: str, head: bytes) -> float:
        ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
        start = head.lstrip(b"\xef\xbb\xbf \t\r\n")[:1]
        score = 0.5 if ext in ("json", "json5", "jsonc") else 0.0
        if start in (b"{", b"["):
            score += 0.3
        return min(score, 0.9) if score >= 0.5 else 0.0

    # ---- structure detection --------------------------------------------------------------
    def _root(self, data: bytes):
        doc = decode(data)
        try:
            return doc, jsonspan.parse(doc.text)
        except FormatError:
            raise
        except RecursionError:
            raise FormatError("JSON nested too deeply") from None

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        doc, root = self._root(data)
        strings = list(jsonspan.walk_strings(root))
        opts: dict = {"ascii": jsonspan.uses_ascii_escapes(doc.text)}
        # multi-language: the last path element names a language
        langs = Counter()
        lang_key_for: dict[str, str] = {}
        for path, _ in strings:
            last = path[-1] if path and isinstance(path[-1], str) else None
            code = language.from_header(last) if last and len(last) <= 24 else None
            if code:
                langs[code] += 1
                lang_key_for.setdefault(code, last)
        # (two languages at least: one "no" key is a button, not Norwegian)
        if strings and len(langs) >= 2 and sum(langs.values()) >= 0.5 * len(strings):
            src = source_lang if source_lang in langs else ("en" if "en" in langs else langs.most_common(1)[0][0])
            opts.update(mode="langfield", lang_field=lang_key_for[src], languages=sorted(langs), language=src)
            return opts
        # records with an id field
        id_field = self._id_field(root)
        if id_field:
            opts.update(mode="records", id_field=id_field)
        return opts

    def _id_field(self, root) -> str | None:
        arrays = [v for _, v in _walk_containers(root) if v.kind == "array" and len(v.items) >= 2]
        best = Counter()
        for arr in arrays:
            objs = [o for o in arr.items if o.kind == "object"]
            if len(objs) < 0.8 * len(arr.items):
                continue
            for f in ID_FIELDS:
                ids = [o.get(f) for o in objs]
                if all(i is not None and i.kind in ("string", "number") for i in ids) and \
                        len({i.value for i in ids}) == len(ids):
                    best[f] += len(objs)
                    break
        return best.most_common(1)[0][0] if best else None

    # ---- read / write ------------------------------------------------------------------------
    def _items(self, root, opts: dict):
        """(key, string Value, note) for the strings to translate."""
        mode = opts.get("mode", "plain")
        lang_field = opts.get("lang_field")
        id_field = opts.get("id_field")
        langs = set(opts.get("languages") or [])
        note_cache: dict[int, str | None] = {}
        out = []
        for path, node, parent in _walk_strings_with_parent(root):
            if not path:
                continue
            last = path[-1]
            if mode == "langfield":
                if last != lang_field:
                    continue
                key_path = path[:-1]
            else:
                if isinstance(last, str) and (last in _ID_FIELD_SET or language.from_header(last) in langs and langs):
                    continue
                key_path = path
            if not texty(node.value):
                continue
            key = jsonspan.path_key(key_path) if key_path else str(last)
            note = ""
            if parent is not None and parent.kind == "object":
                pid = id(parent)
                if pid in note_cache:
                    cached_note = note_cache[pid]
                else:
                    if _is_message_wrapper(parent, mode, langs):
                        cached_note = ""
                        for f in NOTE_FIELDS:
                            nv = parent.get(f)
                            if nv is not None and nv.kind == "string" and nv.value.strip():
                                cached_note = nv.value.strip()
                                break
                    else:
                        cached_note = None
                    note_cache[pid] = cached_note
                if cached_note is not None:
                    if isinstance(last, str) and last in _NOTE_FIELD_SET:
                        continue  # a description of another field, not a text of its own
                    note = cached_note
                if id_field and mode == "records":
                    idv = parent.get(id_field)
                    if idv is not None and idv is not node and idv.kind in ("string", "number"):
                        rec_path = path[:-1]
                        arr_path = rec_path[:-1] if rec_path and isinstance(rec_path[-1], int) else rec_path
                        key = f"{jsonspan.path_key(arr_path)}[{idv.value}]" + (f".{last}" if isinstance(last, str) else "")
            out.append((key, node, note))
        return out

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        opts = opts or {}
        _, root = self._root(data)
        items = self._items(root, opts)
        keys = _unique([k for k, _, _ in items])
        return [Entry(key=k, text=node.value, note=note or informative_key(k)) for k, (_, node, note) in zip(keys, items)]

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        opts = opts or {}
        doc, root = self._root(data)
        items = self._items(root, opts)
        keys = _unique([k for k, _, _ in items])
        ascii_only = bool(opts.get("ascii"))
        edits = []
        for key, (_, node, _) in zip(keys, items):
            if key in texts and texts[key] != node.value:
                edits.append((node.start, node.end, jsonspan.quote(texts[key], ascii_only)))
        return encode(doc, splice(doc.text, edits))[0]


def _is_message_wrapper(parent: jsonspan.Value, mode: str, langs: set[str]) -> bool:
    """True when ``parent`` wraps a single translatable message with optional metadata."""
    if mode == "langfield":
        return True
    text_keys = 0
    for k, _, v in parent.items:
        if v.kind != "string":
            continue
        if k in _ID_FIELD_SET or k in _NOTE_FIELD_SET or (langs and language.from_header(k) in langs):
            continue
        if not texty(v.value):
            continue
        if k in _TEXT_FIELD_SET:
            text_keys += 1
            if text_keys > 1:
                return False
        else:
            return False
    return text_keys == 1


def _unique(keys: list[str]) -> list[str]:
    from .base import unique_keys
    return unique_keys(keys)


def _walk_containers(node, path=()):
    if node.kind in ("object", "array"):
        yield path, node
        children = node.items if node.kind == "array" else [v for _, _, v in node.items]
        for i, v in enumerate(children):
            yield from _walk_containers(v, path + (i,))


def _walk_strings_with_parent(node: jsonspan.Value, path: tuple = (), parent: jsonspan.Value | None = None):
    """Yield ``(path, Value, parent)`` for every string value."""
    if node.kind == "string":
        yield path, node, parent
    elif node.kind == "object":
        for k, _, v in node.items:
            yield from _walk_strings_with_parent(v, path + (k,), node)
    elif node.kind == "array":
        for idx, v in enumerate(node.items):
            yield from _walk_strings_with_parent(v, path + (idx,), node)
