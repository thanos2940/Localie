"""A JSON reader that remembers where every string value is, so a writer can replace just those
characters and leave the rest of the file (spacing, key order, number formats) exactly as it was.

Tolerates what game files contain in practice: a BOM, // and /* */ comments, trailing commas.
"""
from __future__ import annotations

import json
import re

from .base import FormatError

_WS = re.compile(r"(?:\s+|//[^\n]*|/\*.*?\*/)*", re.S)
_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?|NaN|-?Infinity")
_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]|\\.)*"', re.S)
_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_HEX4 = re.compile(r"[0-9a-fA-F]{4}")


class Value:
    """A parsed JSON value with its position in the text."""
    __slots__ = ("kind", "start", "end", "value", "items", "_index")

    def __init__(self, kind: str, start: int, end: int, value=None, items=None):
        self.kind = kind        # object, array, string, number, literal
        self.start = start      # index of the first character (the quote for strings)
        self.end = end          # index after the last character
        self.value = value      # python value for scalars
        self.items = items      # object: list[(key, keystart, Value)]; array: list[Value]
        self._index = None      # lazy dict[str, Value] for object lookups (first-key-wins)

    def get(self, key, default=None):
        if self.kind == "object":
            idx = self._index
            if idx is None:
                idx = {}
                for k, _, v in self.items:
                    idx.setdefault(k, v)
                self._index = idx
            return idx.get(key, default)
        return default

    def py(self):
        """The plain Python value (dicts/lists)."""
        if self.kind == "object":
            return {k: v.py() for k, _, v in self.items}
        if self.kind == "array":
            return [v.py() for v in self.items]
        return self.value


def unquote(raw: str) -> str:
    """The value of a JSON string literal (with its quotes)."""
    body = raw[1:-1]
    if "\\" not in body:
        return body
    out, i, n = [], 0, len(body)
    while i < n:
        c = body[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        if i + 1 >= n:
            raise FormatError("incomplete escape sequence in JSON string")
        e = body[i + 1]
        if e == "u":
            hex_digits = body[i + 2:i + 6]
            if not _HEX4.fullmatch(hex_digits):
                raise FormatError(f"invalid \\u escape {body[i:i + 6]!r} in JSON string")
            code = int(hex_digits, 16)
            i += 6
            if 0xD800 <= code < 0xDC00:   # high surrogate: must be followed by a low surrogate
                if body[i:i + 2] != "\\u":
                    raise FormatError(f"unpaired high surrogate \\u{code:04x} in JSON string")
                low_hex = body[i + 2:i + 6]
                if not _HEX4.fullmatch(low_hex):
                    raise FormatError(f"invalid \\u escape {body[i:i + 6]!r} in JSON string")
                low = int(low_hex, 16)
                if not (0xDC00 <= low < 0xE000):
                    raise FormatError(f"invalid surrogate pair \\u{code:04x}\\u{low:04x} in JSON string")
                code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                i += 6
            elif 0xDC00 <= code < 0xE000:
                raise FormatError(f"unpaired low surrogate \\u{code:04x} in JSON string")
            out.append(chr(code))
            continue
        out.append(_ESCAPES.get(e, e))
        i += 2
    return "".join(out)


def quote(text: str, ascii_only: bool = False) -> str:
    return json.dumps(text, ensure_ascii=ascii_only)


class _Parser:
    def __init__(self, text: str):
        self.s = text
        self.n = len(text)

    def ws(self, i: int) -> int:
        return _WS.match(self.s, i).end()

    def fail(self, i: int, what: str):
        line = self.s.count("\n", 0, i) + 1
        raise FormatError(f"not valid JSON (line {line}): {what}")

    def value(self, i: int) -> Value:
        i = self.ws(i)
        if i >= self.n:
            self.fail(i, "unexpected end")
        c = self.s[i]
        if c == "{":
            return self.obj(i)
        if c == "[":
            return self.arr(i)
        if c == '"':
            m = _STRING.match(self.s, i)
            if not m:
                self.fail(i, "broken string")
            return Value("string", i, m.end(), unquote(m.group()))
        m = _NUMBER.match(self.s, i)
        if m:
            raw = m.group()
            try:
                v = int(raw)
            except ValueError:
                v = float(raw)
            return Value("number", i, m.end(), v)
        for word, v in (("true", True), ("false", False), ("null", None)):
            if self.s.startswith(word, i):
                return Value("literal", i, i + len(word), v)
        self.fail(i, f"unexpected character {c!r}")

    def obj(self, start: int) -> Value:
        items = []
        i = self.ws(start + 1)
        while True:
            if i < self.n and self.s[i] == "}":
                return Value("object", start, i + 1, items=items)
            if i >= self.n or self.s[i] != '"':
                self.fail(i, "expected a key")
            m = _STRING.match(self.s, i)
            if not m:
                self.fail(i, "broken key")
            key = unquote(m.group())
            i = self.ws(m.end())
            if i >= self.n or self.s[i] != ":":
                self.fail(i, "expected ':'")
            v = self.value(i + 1)
            items.append((key, m.start(), v))
            i = self.ws(v.end)
            if i < self.n and self.s[i] == ",":
                i = self.ws(i + 1)
            elif i < self.n and self.s[i] == "}":
                continue
            else:
                self.fail(i, "expected ',' or '}'")

    def arr(self, start: int) -> Value:
        items = []
        i = self.ws(start + 1)
        while True:
            if i < self.n and self.s[i] == "]":
                return Value("array", start, i + 1, items=items)
            v = self.value(i)
            items.append(v)
            i = self.ws(v.end)
            if i < self.n and self.s[i] == ",":
                i = self.ws(i + 1)
            elif i < self.n and self.s[i] == "]":
                continue
            else:
                self.fail(i, "expected ',' or ']'")


def parse(text: str) -> Value:
    p = _Parser(text)
    root = p.value(0)
    if p.ws(root.end) != len(text):
        p.fail(p.ws(root.end), "extra content after the end")
    return root


def walk_strings(node: Value, path: tuple = ()):
    """Yield ``(path, Value)`` for every string value (object keys are not values)."""
    if node.kind == "string":
        yield path, node
    elif node.kind == "object":
        for k, _, v in node.items:
            yield from walk_strings(v, path + (k,))
    elif node.kind == "array":
        for idx, v in enumerate(node.items):
            yield from walk_strings(v, path + (idx,))


def path_key(path: tuple) -> str:
    out = ""
    for p in path:
        if isinstance(p, int):
            out += f"[{p}]"
        else:
            p = str(p)
            safe = p if re.fullmatch(r"[^.\[\]]+", p) else json.dumps(p, ensure_ascii=False)
            out += ("." if out else "") + safe
    return out


def uses_ascii_escapes(text: str) -> bool:
    """True when the file writes non-ASCII characters as \\uXXXX and has none raw."""
    return bool(re.search(r"\\u00[8-9a-fA-F][0-9a-fA-F]|\\u0[1-9a-fA-F][0-9a-fA-F]{2}|\\u[1-9a-fA-F][0-9a-fA-F]{3}", text)) \
        and not re.search(r"[^\x00-\x7f]", text)
