"""Generic YAML localization files.

Reads text from nested YAML mappings and sequences (such as Rails/i18n, Godot, and Unity localization
files). Replaces only the text scalar spans when writing translations back, preserving comments, blank
lines, order, quotes, indentation, and formatting.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import language
from .base import (
    PH_BRACES,
    PH_PRINTF,
    PH_TAGS,
    Entry,
    Format,
    FormatError,
    decode,
    encode,
    informative_key,
    newline_of,
    splice,
    unique_keys,
)

_UNSAFE_PLAIN_START = set("!&*-?|>\\'\"%@`#{}[],")
_YAML_KEYWORDS = {"true", "false", "yes", "no", "null", "~", "on", "off"}
_YAML_11_BOOL_OR_TAG = {"y", "n", "=", "<<"}
_YAML_11_DATE_RE = re.compile(
    r"^\d{4}-\d{1,2}-\d{1,2}"
    r"(?:(?:[Tt]|[ \t]+)\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:[ \t]*(?:[Zz]|[-+]\d{1,2}(?::\d{2})?))?)?$"
)
_YAML_11_NUM_RE = re.compile(
    r"^[-+]?(?:"
    r"0[bB][01_]+"
    r"|0[oO][0-7_]+"
    r"|0[xX][0-9a-fA-F_]+"
    r"|0[0-7_]+"
    r"|[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?"
    r"|(?:[0-9][0-9_]*\.[0-9_]*|\.[0-9][0-9_]*)(?:[eE][-+]?[0-9]+)?"
    r"|(?:0|[1-9][0-9_]*)(?:[eE][-+]?[0-9]+)?"
    r")$"
)


def _is_yaml_11_implicit_non_string(s: str) -> bool:
    if s.lower() in _YAML_11_BOOL_OR_TAG:
        return True
    if _YAML_11_DATE_RE.fullmatch(s):
        return True
    if _YAML_11_NUM_RE.fullmatch(s):
        return True
    return False


def _is_number(s: str) -> bool:
    s_lower = s.lower()
    if s_lower in {"nan", ".nan", "+.nan", "-.nan", "inf", ".inf", "+inf", "-inf", "+.inf", "-.inf"}:
        return True
    if re.fullmatch(r"[-+]?0[xX][0-9a-fA-F]+", s):
        return True
    if re.fullmatch(r"[-+]?0[oO][0-7]+", s):
        return True
    if re.fullmatch(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", s):
        return True
    return False


def _is_yaml_keyword_or_number(s: str) -> bool:
    return s.lower() in _YAML_KEYWORDS or _is_number(s)


def _is_safe_plain(text: str) -> bool:
    if not text or text != text.strip():
        return False
    if text[0] in _UNSAFE_PLAIN_START:
        return False
    if ": " in text or ":\t" in text or text.endswith(":"):
        return False
    if " #" in text or "\t#" in text:
        return False
    if "\n" in text or "\r" in text or "\t" in text:
        return False
    if _has_control_chars(text):
        return False
    if _is_yaml_keyword_or_number(text) or _is_yaml_11_implicit_non_string(text):
        return False
    return True


def _unescape_double_quoted(raw: str) -> str:
    body = raw[1:-1]
    if "\\" not in body:
        return body
    out = []
    i = 0
    n = len(body)
    while i < n:
        c = body[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        i += 1
        if i >= n:
            out.append("\\")
            break
        e = body[i]
        i += 1
        if e == "n":
            out.append("\n")
        elif e == "t":
            out.append("\t")
        elif e == "r":
            out.append("\r")
        elif e == '"':
            out.append('"')
        elif e == "\\":
            out.append("\\")
        elif e == "/":
            out.append("/")
        elif e == "b":
            out.append("\b")
        elif e == "f":
            out.append("\f")
        elif e == "0":
            out.append("\0")
        elif e == "x" and i + 2 <= n:
            hex_str = body[i : i + 2]
            try:
                out.append(chr(int(hex_str, 16)))
                i += 2
            except ValueError:
                out.append("\\x")
        elif e == "u" and i + 4 <= n:
            hex_str = body[i : i + 4]
            try:
                code = int(hex_str, 16)
                i += 4
                if 0xD800 <= code < 0xDC00 and body[i : i + 2] == "\\u" and i + 6 <= n:
                    low = int(body[i + 2 : i + 6], 16)
                    if 0xDC00 <= low < 0xE000:
                        code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                        i += 6
                out.append(chr(code))
            except ValueError:
                out.append("\\u")
        else:
            out.append(e)
    return "".join(out)


def _has_control_chars(text: str) -> bool:
    for c in text:
        o = ord(c)
        if (o < 0x20 and c not in ("\n", "\t")) or o == 0x7F or 0x80 <= o <= 0x9F:
            return True
    return False


def _quote_double(text: str) -> str:
    clean = text.replace("\r\n", "\n").replace("\r", "\n")
    escaped = (
        clean.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )
    if _has_control_chars(escaped):
        out: list[str] = []
        for c in escaped:
            o = ord(c)
            if o < 0x20 or o == 0x7F or 0x80 <= o <= 0x9F:
                out.append(f"\\x{o:02x}")
            else:
                out.append(c)
        escaped = "".join(out)
    return f'"{escaped}"'


def _fold_block(lines: list[str]) -> str:
    out = []
    for line in lines:
        if not line:
            out.append("\n")
        else:
            if out and not out[-1].endswith("\n"):
                out.append(" ")
            out.append(line)
    return "".join(out)


def _format_block_scalar(item: _YamlItem, clean_text: str, nl: str) -> str:
    if not clean_text or _has_control_chars(clean_text):
        return _quote_double(clean_text)

    indicator = item.indicator
    is_folded = indicator.startswith(">")

    if "-" in indicator:
        if clean_text.endswith("\n") or "\n" not in clean_text:
            return _quote_double(clean_text)
        content_body = clean_text
        trailing_blanks = 0
    elif "+" in indicator:
        if not clean_text.endswith("\n"):
            return _quote_double(clean_text)
        stripped = clean_text.rstrip("\n")
        if not stripped:
            return _quote_double(clean_text)
        content_body = stripped
        trailing_blanks = len(clean_text) - len(stripped) - 1
    else:
        if not clean_text.endswith("\n") or clean_text.endswith("\n\n"):
            return _quote_double(clean_text)
        content_body = clean_text[:-1]
        if not content_body:
            return _quote_double(clean_text)
        trailing_blanks = 0

    lines = content_body.split("\n")
    if any(line and not line.strip() for line in lines):
        return _quote_double(clean_text)

    if is_folded:
        if content_body.startswith("\n"):
            return _quote_double(clean_text)
        if any(line.startswith((" ", "\t")) for line in lines if line):
            return _quote_double(clean_text)
        parts: list[str] = []
        for seg in re.split(r"(\n+)", content_body):
            if not seg:
                continue
            if seg[0] == "\n":
                parts.append(nl * (len(seg) + 1))
            else:
                parts.append(item.block_indent + seg)
        body = "".join(parts)
    else:
        first_non_empty = next((line for line in lines if line), "")
        if first_non_empty.startswith(" "):
            if not re.search(r"[1-9]", indicator):
                rel_indent = len(item.block_indent) - item.parent_indent
                if 1 <= rel_indent <= 9:
                    indicator = f"{indicator}{rel_indent}"
                else:
                    return _quote_double(clean_text)
        body = nl.join((item.block_indent + line if line else "") for line in lines)

    if trailing_blanks:
        body += nl * trailing_blanks
    return f"{indicator}{nl}{body}"


@dataclass
class _YamlItem:
    key: str
    text: str
    span_start: int
    span_end: int
    style: str              # "plain", "single", "double", "block"
    indicator: str = ""     # "|", ">", etc.
    block_indent: str = ""  # "    "
    parent_indent: int = 0


@dataclass
class _StackFrame:
    indent: int
    kind: str               # "map", "seq", "seq_map"
    key: str = ""           # key segment for map
    index: int = 0          # index for seq
    has_children: bool = False


def _current_path(stack: list[_StackFrame]) -> list[str]:
    path: list[str] = []
    for f in stack:
        if f.kind == "map":
            if f.key:
                path.append(f.key)
        elif f.kind == "seq":
            path.append(str(f.index))
        elif f.kind == "seq_map":
            if f.key:
                path.append(f.key)
    return path


def _parse_mapping_key(content: str) -> tuple[str, str, int] | None:
    """Returns (key, val_part, val_col_in_content) or None."""
    if content.startswith('"'):
        i = 1
        escaped = False
        closing = -1
        while i < len(content):
            c = content[i]
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                closing = i
                break
            i += 1
        if closing != -1:
            key_raw = content[1:closing]
            key = _unescape_double_quoted('"' + key_raw + '"')
            rest = content[closing + 1 :]
            m = re.match(r"^\s*:(?:\s+(.*)|\s*(#.*)?)$", rest)
            if m:
                val_part = m.group(1) or ""
                if m.group(1) is not None:
                    val_col = closing + 1 + m.start(1)
                else:
                    val_col = closing + 1 + rest.index(":") + 1
                return key, val_part, val_col
        return None

    if content.startswith("'"):
        i = 1
        closing = -1
        while i < len(content):
            c = content[i]
            if c == "'":
                if i + 1 < len(content) and content[i + 1] == "'":
                    i += 2
                    continue
                closing = i
                break
            i += 1
        if closing != -1:
            key_raw = content[1:closing]
            key = key_raw.replace("''", "'")
            rest = content[closing + 1 :]
            m = re.match(r"^\s*:(?:\s+(.*)|\s*(#.*)?)$", rest)
            if m:
                val_part = m.group(1) or ""
                if m.group(1) is not None:
                    val_col = closing + 1 + m.start(1)
                else:
                    val_col = closing + 1 + rest.index(":") + 1
                return key, val_part, val_col
        return None

    m = re.match(r"^([^:#\t\r\n]+?)\s*:(?:\s+(.*)|\s*(#.*)?)$", content)
    if m:
        key = m.group(1).strip()
        val_part = m.group(2) or ""
        if m.group(2) is not None:
            val_col = m.start(2)
        else:
            val_col = content.index(":") + 1
        return key, val_part, val_col

    return None


def _parse_scalar(
    val_str: str,
    line_start: int,
    col_offset: int,
    lines_info: list[tuple[int, str, bool]],
    line_idx: int,
    parent_indent: int,
) -> tuple[_YamlItem | None, int]:
    """Parse scalar from val_str. Returns (_YamlItem or None, new_line_idx)."""
    val_stripped = val_str.lstrip(" ")
    col = col_offset + (len(val_str) - len(val_stripped))

    if not val_stripped or val_stripped.startswith("#"):
        return None, line_idx

    # Block scalar
    m_block = re.match(r"^([|>](?:[+-]?[1-9]?|[1-9][+-]))(?:\s*(?:#.*)?)?$", val_stripped)
    if m_block:
        indicator = m_block.group(1)
        indicator_start = line_start + col
        explicit_indent_m = re.search(r"[1-9]", indicator)
        explicit_indent = int(explicit_indent_m.group(0)) if explicit_indent_m else None

        # Scan subsequent lines for block body
        first_non_blank_idx = None
        first_non_blank_indent = None
        next_idx = line_idx + 1
        while next_idx < len(lines_info):
            l_start, l_text, _ = lines_info[next_idx]
            if l_text.strip():
                first_non_blank_idx = next_idx
                first_non_blank_indent = len(l_text) - len(l_text.lstrip(" "))
                break
            next_idx += 1

        if explicit_indent is not None:
            block_indent_len = parent_indent + explicit_indent
            if first_non_blank_idx is None or first_non_blank_indent is None or first_non_blank_indent < block_indent_len:
                return None, line_idx
        else:
            block_indent_len = first_non_blank_indent
            if first_non_blank_idx is None or block_indent_len is None or block_indent_len <= parent_indent:
                return None, line_idx

        block_indent_str = " " * block_indent_len
        body_lines: list[str] = []
        last_body_line_end = indicator_start + len(indicator)
        last_body_has_nl = False
        trailing_blank_ends: list[tuple[int, bool]] = []
        curr_idx = line_idx + 1
        while curr_idx < len(lines_info):
            l_start, l_text, l_has_nl = lines_info[curr_idx]
            l_stripped = l_text.strip()
            if not l_stripped:
                body_lines.append("")
                trailing_blank_ends.append((l_start + len(l_text), l_has_nl))
                curr_idx += 1
                continue
            indent = len(l_text) - len(l_text.lstrip(" "))
            if indent < block_indent_len:
                break
            body_lines.append(l_text[block_indent_len:])
            last_body_line_end = l_start + len(l_text)
            last_body_has_nl = l_has_nl
            trailing_blank_ends.clear()
            curr_idx += 1

        trailing_blanks = 0
        while body_lines and not body_lines[-1]:
            body_lines.pop()
            trailing_blanks += 1

        if indicator.startswith(">"):
            text_val = _fold_block(body_lines)
        else:
            text_val = "\n".join(body_lines)

        span_end = last_body_line_end
        if "-" in indicator:
            pass
        elif "+" in indicator:
            if trailing_blank_ends:
                span_end = trailing_blank_ends[-1][0]
            if last_body_has_nl:
                text_val += "\n" * (1 + trailing_blanks)
            elif trailing_blanks:
                text_val += "\n" * trailing_blanks
        else:
            if body_lines and last_body_has_nl:
                text_val += "\n"

        item = _YamlItem(
            key="",
            text=text_val,
            span_start=indicator_start,
            span_end=span_end,
            style="block",
            indicator=indicator,
            block_indent=block_indent_str,
            parent_indent=parent_indent,
        )
        return item, curr_idx - 1

    # Double-quoted scalar
    if val_stripped.startswith('"'):
        closing = -1
        escaped = False
        for i in range(1, len(val_stripped)):
            c = val_stripped[i]
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                closing = i
                break
        if closing == -1:
            return None, line_idx
        rest = val_stripped[closing + 1 :].strip()
        if rest and not rest.startswith("#"):
            return None, line_idx
        quoted_lit = val_stripped[: closing + 1]
        text_val = _unescape_double_quoted(quoted_lit)
        span_start = line_start + col
        span_end = span_start + closing + 1
        item = _YamlItem(
            key="",
            text=text_val,
            span_start=span_start,
            span_end=span_end,
            style="double",
        )
        return item, line_idx

    # Single-quoted scalar
    if val_stripped.startswith("'"):
        closing = -1
        i = 1
        while i < len(val_stripped):
            c = val_stripped[i]
            if c == "'":
                if i + 1 < len(val_stripped) and val_stripped[i + 1] == "'":
                    i += 2
                    continue
                closing = i
                break
            i += 1
        if closing == -1:
            return None, line_idx
        rest = val_stripped[closing + 1 :].strip()
        if rest and not rest.startswith("#"):
            return None, line_idx
        text_val = val_stripped[1:closing].replace("''", "'")
        span_start = line_start + col
        span_end = span_start + closing + 1
        item = _YamlItem(
            key="",
            text=text_val,
            span_start=span_start,
            span_end=span_end,
            style="single",
        )
        return item, line_idx

    # Plain scalar
    comment_m = re.search(r"[ \t]#", val_stripped)
    plain_part = val_stripped[: comment_m.start()] if comment_m else val_stripped
    val_text = plain_part.rstrip()
    if not val_text:
        return None, line_idx
    if _is_yaml_keyword_or_number(val_text):
        return None, line_idx
    if val_text[0] in ("&", "*", "!", "[", "{"):
        return None, line_idx

    span_start = line_start + col
    span_end = span_start + len(val_text)
    item = _YamlItem(
        key="",
        text=val_text,
        span_start=span_start,
        span_end=span_end,
        style="plain",
    )
    return item, line_idx


def _scan(text: str) -> tuple[list[_YamlItem], list[str]]:
    lines_raw = text.splitlines(keepends=True)
    for line_no, line in enumerate(lines_raw, start=1):
        leading = line[: len(line) - len(line.lstrip(" \t"))]
        if "\t" in leading:
            raise FormatError(f"tabs used for indentation (line {line_no})")

    lines_info: list[tuple[int, str, bool]] = []
    curr_pos = 0
    for line in lines_raw:
        no_nl = line.rstrip("\r\n")
        has_nl = len(no_nl) < len(line)
        lines_info.append((curr_pos, no_nl, has_nl))
        curr_pos += len(line)

    items: list[_YamlItem] = []
    top_level_keys: list[str] = []
    stack: list[_StackFrame] = []

    line_idx = 0
    n_lines = len(lines_info)

    while line_idx < n_lines:
        line_start, line_text, _ = lines_info[line_idx]
        stripped = line_text.strip()
        if not stripped or stripped.startswith("#"):
            line_idx += 1
            continue

        if stripped.startswith("---") or stripped.startswith("..."):
            stack.clear()
            line_idx += 1
            continue

        line_indent = len(line_text) - len(line_text.lstrip(" "))
        content = line_text[line_indent:]
        is_dash = content == "-" or content.startswith(("- ", "-\t"))

        # Pop finished scopes
        while stack:
            top = stack[-1]
            if top.kind == "seq":
                if is_dash and line_indent == top.indent:
                    break
                if line_indent < top.indent:
                    stack.pop()
                    continue
                if line_indent == top.indent and not is_dash:
                    stack.pop()
                    continue
                break
            else:
                if is_dash and line_indent == top.indent and not top.has_children:
                    break
                if line_indent <= top.indent:
                    stack.pop()
                    continue
                break

        if stack:
            stack[-1].has_children = True

        if is_dash:
            if stack and stack[-1].kind == "seq" and stack[-1].indent == line_indent:
                stack[-1].index += 1
            else:
                stack.append(_StackFrame(indent=line_indent, kind="seq", index=0))

            after_dash = content[1:].lstrip(" ")
            spaces_after_dash = len(content[1:]) - len(after_dash)
            col_after_dash = line_indent + 1 + spaces_after_dash

            map_res = _parse_mapping_key(after_dash)
            if map_res:
                map_key, val_part, val_col = map_res
                stack.append(_StackFrame(indent=col_after_dash, kind="seq_map"))
                key_path = ".".join(_current_path(stack) + [map_key])
                item, next_idx = _parse_scalar(
                    val_part,
                    line_start,
                    col_after_dash + val_col,
                    lines_info,
                    line_idx,
                    col_after_dash,
                )
                if item:
                    item.key = key_path
                    items.append(item)
                elif not val_part.strip() or val_part.strip().startswith("#"):
                    stack.append(_StackFrame(indent=col_after_dash, kind="map", key=map_key))
                line_idx = next_idx + 1
                continue
            else:
                key_path = ".".join(_current_path(stack))
                item, next_idx = _parse_scalar(
                    after_dash,
                    line_start,
                    col_after_dash,
                    lines_info,
                    line_idx,
                    line_indent,
                )
                if item:
                    item.key = key_path
                    items.append(item)
                line_idx = next_idx + 1
                continue

        # Mapping key
        map_res = _parse_mapping_key(content)
        if map_res:
            key, val_part, val_col = map_res
            if line_indent == 0 and not stack:
                top_level_keys.append(key)

            key_path = ".".join(_current_path(stack) + [key])
            item, next_idx = _parse_scalar(
                val_part,
                line_start,
                line_indent + val_col,
                lines_info,
                line_idx,
                line_indent,
            )
            if item:
                item.key = key_path
                items.append(item)
            else:
                if not val_part.strip() or val_part.strip().startswith("#"):
                    stack.append(_StackFrame(indent=line_indent, kind="map", key=key))
            line_idx = next_idx + 1
            continue

        line_idx += 1

    return items, top_level_keys


class YamlFormat(Format):
    id = "yaml"
    name = "YAML strings"
    extensions = (".yml", ".yaml")
    placeholders = (PH_BRACES, PH_PRINTF, PH_TAGS, r"%\{[A-Za-z0-9_]+\}")
    markup_help = "Keep placeholders like {name}, %s, %{var}, and tags like <b> exactly as written."

    def sniff(self, name: str, head: bytes) -> float:
        if not name.lower().endswith((".yml", ".yaml")):
            return 0.0
        text = decode(head, lenient=True).text
        if re.search(r"^\s*l_[a-zA-Z_]+:\s*(?:#.*)?$", text[:4000], re.M):
            return 0.0
        if re.search(r'^\s*[^\s#:"][^:\s]*:\d+\s*"[^\r\n]*"', text[:4000], re.M):   # Paradox: KEY:0 "text"
            return 0.0

        letter_count = 0
        for line in text[:4000].splitlines():
            line_str = line.strip()
            if not line_str or line_str.startswith("#") or line_str.startswith("---"):
                continue
            m = re.match(r'^(?:-\s+)?(?:[A-Za-z0-9_.\-]+|"[^"\r\n]+"|\'[^\'\r\n]+\')\s*:\s*(.+)$', line_str)
            if m:
                val = m.group(1).split("#")[0].strip()
                if re.search(r"[^\W\d_]", val):
                    letter_count += 1
                    if letter_count >= 3:
                        return 0.5
            else:
                m_seq = re.match(r"^-\s+(.+)$", line_str)
                if m_seq:
                    val = m_seq.group(1).split("#")[0].strip()
                    if re.search(r"[^\W\d_]", val):
                        letter_count += 1
                        if letter_count >= 3:
                            return 0.5
        return 0.2

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        doc = decode(data)
        try:
            _, top_keys = _scan(doc.text)
        except FormatError:
            return {}
        if len(top_keys) == 1:
            code = language.from_token(top_keys[0], short_ok=True) or language.from_header(top_keys[0])
            if code:
                return {"language": code}
        return {}

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        doc = decode(data)
        items, _ = _scan(doc.text)
        raw_keys = [item.key for item in items]
        keys = unique_keys(raw_keys)
        return [
            Entry(key=k, text=item.text, note=informative_key(k))
            for k, item in zip(keys, items)
        ]

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        if not texts:
            return data
        doc = decode(data)
        items, _ = _scan(doc.text)
        keys = unique_keys([item.key for item in items])
        nl = newline_of(doc.text)
        edits: list[tuple[int, int, str]] = []

        for key, item in zip(keys, items):
            if key not in texts:
                continue
            new_text = texts[key]
            if new_text == item.text:
                continue

            clean_text = new_text.replace("\r\n", "\n").replace("\r", "\n")
            if item.style == "plain":
                if _is_safe_plain(clean_text):
                    repl = clean_text
                else:
                    repl = _quote_double(clean_text)
            elif item.style == "single":
                if "\n" not in clean_text and not _has_control_chars(clean_text):
                    repl = "'" + clean_text.replace("'", "''") + "'"
                else:
                    repl = _quote_double(clean_text)
            elif item.style == "double":
                repl = _quote_double(clean_text)
            elif item.style == "block":
                repl = _format_block_scalar(item, clean_text, nl)
            else:
                repl = _quote_double(clean_text)

            edits.append((item.span_start, item.span_end, repl))

        if not edits:
            return data
        spliced = splice(doc.text, edits)
        out_bytes, _ = encode(doc, spliced)
        return out_bytes

    def validate(self, data: bytes, opts: dict | None = None) -> None:
        doc = decode(data, (opts or {}).get("encoding"))
        items, _ = _scan(doc.text)
        for item in items:
            if item.style == "plain":
                if item.text.endswith(":"):
                    raise FormatError(f"YAML plain scalar ends with ':' ({item.key})")
                if "\t" in item.text:
                    raise FormatError(f"YAML plain scalar contains tab ({item.key})")
                if ": " in item.text or ":\t" in item.text:
                    raise FormatError(f"YAML plain scalar contains ': ' ({item.key})")
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError:
            return
        try:
            list(yaml.safe_load_all(doc.text))
        except Exception as exc:
            raise FormatError(f"invalid YAML: {exc}") from exc
