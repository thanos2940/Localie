"""Valve language files (KeyValues / VDF): ``resource/<game>_<language>.txt``.

    "lang"
    {
        "Language" "English"
        "Tokens"
        {
            "Valve_Listen_MapName"   "Map"          // a comment
            "GameUI_Quit"            "Quit \"now\"\nreally"
            "[english]GameUI_Quit"   "Quit"
        }
    }

Files are typically UTF-16 LE with a byte-order mark (BOM) or UTF-8. Only tokens inside the
"Tokens" block (or depth >= 1 if no Tokens block exists) are translated. Tokens whose names start
with [english] are developer copies and are skipped.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import language
from .base import Entry, Format, PH_PRINTF, decode, encode, informative_key, splice, unique_keys

_COND_RE = re.compile(r"\[\!?\$[^\]\r\n]*\]")


def _vdf_unescape(raw: str) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        c = raw[i]
        if c == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
            elif nxt == "t":
                out.append("\t")
                i += 2
            elif nxt == '"':
                out.append('"')
                i += 2
            elif nxt == "\\":
                out.append("\\")
                i += 2
            else:
                out.append("\\" + nxt)
                i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _vdf_escape(text: str) -> str:
    text = text.replace("\r\n", "\n")
    out: list[str] = []
    for c in text:
        if c == "\\":
            out.append("\\\\")
        elif c == '"':
            out.append('\\"')
        elif c == "\n":
            out.append("\\n")
        elif c == "\t":
            out.append("\\t")
        elif c == "\r":
            continue
        else:
            out.append(c)
    return "".join(out)


def _needs_vdf_quotes(text: str) -> bool:
    if not text:
        return True
    if any(c.isspace() or c in '"{}\\' for c in text):
        return True
    if "//" in text or "/*" in text:
        return True
    return bool(_COND_RE.search(text))


@dataclass
class _Token:
    kind: str  # "str", "{", "}", "cond"
    value: str
    start: int
    end: int
    val_start: int
    val_end: int
    quoted: bool


@dataclass
class _VdfItem:
    key: str
    raw_key: str
    text: str
    vstart: int
    vend: int
    quoted: bool
    inside_tokens: bool
    depth: int


def _tokenize(text: str) -> list[_Token]:
    tokens: list[_Token] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            idx = text.find("*/", i + 2)
            i = idx + 2 if idx != -1 else n
            continue
        if c == "{":
            tokens.append(_Token("{", "{", i, i + 1, i, i + 1, False))
            i += 1
            continue
        if c == "}":
            tokens.append(_Token("}", "}", i, i + 1, i, i + 1, False))
            i += 1
            continue
        if c == "[":
            m = _COND_RE.match(text, i)
            if m:
                tokens.append(_Token("cond", m.group(0), i, m.end(), i, m.end(), False))
                i = m.end()
                continue
        if c == '"':
            start = i
            i += 1
            val_start = i
            while i < n:
                if text[i] == "\\":
                    i += 2
                elif text[i] == '"':
                    break
                else:
                    i += 1
            val_end = i
            if i < n and text[i] == '"':
                i += 1
            end = i
            raw_val = text[val_start:val_end]
            unescaped = _vdf_unescape(raw_val)
            tokens.append(_Token("str", unescaped, start, end, val_start, val_end, True))
            continue
        # Bare word (unquoted)
        start = i
        while i < n and text[i] not in " \t\r\n{}" and text[i] != '"':
            if text[i] == "/" and i + 1 < n and (text[i + 1] == "/" or text[i + 1] == "*"):
                break
            if text[i] == "[" and _COND_RE.match(text, i):
                break
            i += 1
        end = i
        raw_val = text[start:end]
        tokens.append(_Token("str", raw_val, start, end, start, end, False))
    return tokens


def _parse_items(text: str) -> list[_VdfItem]:
    tokens = _tokenize(text)
    items: list[_VdfItem] = []
    idx = 0
    depth = 0
    block_stack: list[str] = []
    num_tokens = len(tokens)

    while idx < num_tokens:
        tok = tokens[idx]
        if tok.kind == "{":
            depth += 1
            block_stack.append("")
            idx += 1
            continue
        if tok.kind == "}":
            if depth > 0:
                depth -= 1
                if block_stack:
                    block_stack.pop()
            idx += 1
            continue
        if tok.kind == "cond":
            idx += 1
            continue
        if tok.kind == "str":
            key_tok = tok
            idx += 1
            if idx < num_tokens and tokens[idx].kind == "cond":
                idx += 1
            if idx < num_tokens and tokens[idx].kind == "{":
                block_stack.append(key_tok.value)
                depth += 1
                idx += 1
                continue
            if idx < num_tokens and tokens[idx].kind == "str":
                val_tok = tokens[idx]
                idx += 1
                if idx < num_tokens and tokens[idx].kind == "cond":
                    idx += 1
                inside_tokens = any(b.lower() == "tokens" for b in block_stack)
                items.append(_VdfItem(
                    key=key_tok.value,
                    raw_key=key_tok.value,
                    text=val_tok.value,
                    vstart=val_tok.val_start,
                    vend=val_tok.val_end,
                    quoted=val_tok.quoted,
                    inside_tokens=inside_tokens,
                    depth=depth,
                ))
                continue
    return items


class VdfFormat(Format):
    id = "vdf"
    name = "Valve language file"
    extensions = (".txt", ".vdf")
    placeholders = (
        r"%s\d+",
        r"%[A-Za-z0-9_]+%",
        r"</?[A-Za-z_][A-Za-z0-9_]*(?::[^>\n]*)?>",
        PH_PRINTF,
    )
    markup_help = (
        "Keep placeholders like %s1, %name%, printf codes (%s, %d), and closed-caption tags like "
        "<clr:...>, <len:...>, <I>, <B> exactly as written."
    )

    def sniff(self, name: str, head: bytes) -> float:
        if not head:
            return 0.0
        try:
            text = decode(head, lenient=True).text
        except Exception:
            return 0.0

        low = text.lower()
        if "lang" in low and "tokens" in low:
            return 0.9

        low_name = name.lower()
        if low_name.endswith(".txt") and "_" in low_name[:-4]:
            stem = low_name[:-4]
            lang_part = stem.rsplit("_", 1)[-1]
            if language.from_token(lang_part, short_ok=False) is not None or lang_part in language.LONG_TOKENS:
                s = text.lstrip("\ufeff \t\r\n")
                while s.startswith("//") or s.startswith("/*"):
                    if s.startswith("//"):
                        idx = s.find("\n")
                        if idx == -1:
                            s = ""
                            break
                        s = s[idx + 1:].lstrip(" \t\r\n")
                    elif s.startswith("/*"):
                        idx = s.find("*/")
                        if idx == -1:
                            s = ""
                            break
                        s = s[idx + 2:].lstrip(" \t\r\n")
                if re.match(r'^"[^"\r\n]*"\s*\{', s):
                    return 0.6
        return 0.0

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        text = decode(data).text
        m = re.search(r'"?Language"?\s+"?([A-Za-z0-9_-]+)"?', text, re.I)
        if m:
            val = m.group(1).strip()
            code = language.from_token(val, short_ok=False) or language.from_token(val, short_ok=True)
            if code:
                return {"language": code, "languages": [code]}
        return {}

    def _get_valid_items(self, text: str) -> tuple[list[_VdfItem], list[str]]:
        all_items = _parse_items(text)
        has_tokens_block = any(it.inside_tokens for it in all_items)
        if has_tokens_block:
            candidates = [it for it in all_items if it.inside_tokens]
        else:
            candidates = [it for it in all_items if it.depth >= 1]
        valid_items = [it for it in candidates if not it.key.lower().startswith("[english]")]
        keys = unique_keys([it.key for it in valid_items])
        return valid_items, keys

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        opts = opts or {}
        text = decode(data, opts.get("encoding")).text
        valid_items, keys = self._get_valid_items(text)
        out: list[Entry] = []
        for key, item in zip(keys, valid_items):
            out.append(Entry(
                key=key,
                text=item.text,
                note=informative_key(key),
            ))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        opts = opts or {}
        doc = decode(data, opts.get("encoding"))
        valid_items, keys = self._get_valid_items(doc.text)

        edits: list[tuple[int, int, str]] = []
        for key, item in zip(keys, valid_items):
            if key in texts and texts[key] != item.text:
                new_text = texts[key]
                new_escaped = _vdf_escape(new_text)
                if not item.quoted and (not new_escaped or _needs_vdf_quotes(new_text)):
                    new_escaped = f'"{new_escaped}"'
                edits.append((item.vstart, item.vend, new_escaped))

        if not edits:
            return data
        return encode(doc, splice(doc.text, edits))[0]
