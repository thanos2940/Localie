"""Generic YAML localization files.

Reads text from nested YAML mappings and sequences (such as Rails/i18n, Godot, and Unity localization
files). Replaces only the text scalar spans when writing translations back, preserving comments, blank
lines, order, quotes, indentation, and formatting.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import yaml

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
_FLOW_INDICATORS = set(",[]{}")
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


def _is_safe_plain(text: str, *, in_flow: bool = False) -> bool:
    if not text or text != text.strip():
        return False
    if text[0] in _UNSAFE_PLAIN_START:
        return False
    if in_flow and any(c in _FLOW_INDICATORS for c in text):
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


def _format_block_scalar(item: _YamlItem, clean_text: str, nl: str) -> str:
    if not clean_text or _has_control_chars(clean_text):
        return _quote_double(clean_text) + item.header_suffix

    indicator = item.indicator
    is_folded = indicator.startswith(">")

    if "-" in indicator:
        if clean_text.endswith("\n") or "\n" not in clean_text:
            return _quote_double(clean_text) + item.header_suffix
        content_body = clean_text
        trailing_blanks = 0
    elif "+" in indicator:
        if not clean_text.endswith("\n"):
            return _quote_double(clean_text) + item.header_suffix
        stripped = clean_text.rstrip("\n")
        if not stripped:
            return _quote_double(clean_text) + item.header_suffix
        content_body = stripped
        trailing_blanks = len(clean_text) - len(stripped) - 1
    else:
        if not clean_text.endswith("\n") or clean_text.endswith("\n\n"):
            return _quote_double(clean_text) + item.header_suffix
        content_body = clean_text[:-1]
        if not content_body:
            return _quote_double(clean_text) + item.header_suffix
        trailing_blanks = 0

    lines = content_body.split("\n")
    if any(line and not line.strip() for line in lines):
        return _quote_double(clean_text) + item.header_suffix

    if is_folded:
        if content_body.startswith("\n"):
            return _quote_double(clean_text) + item.header_suffix
        if any(line.startswith((" ", "\t")) for line in lines if line):
            return _quote_double(clean_text) + item.header_suffix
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
                    return _quote_double(clean_text) + item.header_suffix
        body = nl.join((item.block_indent + line if line else "") for line in lines)

    if trailing_blanks:
        body += nl * trailing_blanks
    return f"{indicator}{item.header_suffix}{nl}{body}"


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
    in_flow: bool = False
    header_suffix: str = "" # e.g. " # header comment"


_YAML_STR_TAG = "tag:yaml.org,2002:str"
_YAML_NON_STR_TAGS = frozenset(
    {
        "tag:yaml.org,2002:null",
        "tag:yaml.org,2002:bool",
        "tag:yaml.org,2002:int",
        "tag:yaml.org,2002:float",
        "tag:yaml.org,2002:timestamp",
        "tag:yaml.org,2002:binary",
        "tag:yaml.org,2002:merge",
        "tag:yaml.org,2002:value",
    }
)


@dataclass
class _Frame:
    kind: str               # "map", "seq", "skip_key", "skip_val"
    flow: bool = False
    is_top_level: bool = False
    expecting_key: bool = True
    current_key: str | None = None
    key_col: int = 0
    index: int = 0
    indent: int = 0


def _advance_past_properties(
    text: str,
    start: int,
    end: int,
    anchor: str | None,
    tag: str | None,
) -> int:
    """Advance span_start past any leading &anchor or !tag prefix so write() keeps them."""
    if anchor is None and tag is None:
        return start
    pos = start
    seen_anchor = False
    seen_tag = False
    while pos < end:
        c = text[pos]
        if c in (" ", "\t", "\r", "\n"):
            pos += 1
        elif c == "#":
            while pos < end and text[pos] not in ("\r", "\n"):
                pos += 1
        elif anchor is not None and not seen_anchor and c == "&":
            seen_anchor = True
            if text[pos + 1 :].startswith(anchor):
                pos += 1 + len(anchor)
            else:
                pos += 1
                while pos < end and text[pos] not in (" ", "\t", "\r", "\n", ",", "[", "]", "{", "}"):
                    pos += 1
        elif tag is not None and not seen_tag and c == "!":
            seen_tag = True
            if pos + 1 < end and text[pos + 1] == "<":
                gt = text.find(">", pos + 2, end)
                pos = gt + 1 if gt != -1 else end
            else:
                pos += 1
                while pos < end and text[pos] not in (" ", "\t", "\r", "\n", ",", "[", "]", "{", "}"):
                    pos += 1
        else:
            break
    return pos


def _extract_block_metadata(
    text: str,
    span_start: int,
    span_end: int,
    parent_indent: int,
) -> tuple[int, str, str, str]:
    """Return (trimmed_span_end, indicator, header_suffix, block_indent) for a block scalar."""
    raw = text[span_start:span_end]
    lines = raw.splitlines(keepends=True)
    header_no_nl = lines[0].rstrip("\r\n") if lines else ""
    m = re.match(r"^([|>](?:[+-]?[1-9]?|[1-9][+-]))(.*)$", header_no_nl)
    if m:
        indicator = m.group(1)
        header_suffix = m.group(2)
    else:
        indicator = raw[:1] if raw else "|"
        header_suffix = ""

    explicit_m = re.search(r"[1-9]", indicator)
    if explicit_m:
        block_indent_len = parent_indent + int(explicit_m.group(0))
    else:
        block_indent_len = None
        for line in lines[1:]:
            stripped_nl = line.rstrip("\r\n")
            if stripped_nl.strip():
                block_indent_len = len(stripped_nl) - len(stripped_nl.lstrip(" "))
                break
        if block_indent_len is None:
            block_indent_len = parent_indent + 2
    block_indent = " " * block_indent_len

    trimmed_end = span_end
    if "+" in indicator:
        if raw.endswith("\r\n"):
            trimmed_end -= 2
        elif raw.endswith(("\n", "\r")):
            trimmed_end -= 1
    else:
        idx = len(lines) - 1
        while idx > 0 and not lines[idx].strip():
            trimmed_end -= len(lines[idx])
            idx -= 1
        if idx >= 0:
            last_line = lines[idx]
            if last_line.endswith("\r\n"):
                trimmed_end -= 2
            elif last_line.endswith(("\n", "\r")):
                trimmed_end -= 1

    return trimmed_end, indicator, header_suffix, block_indent


def _scan(text: str) -> tuple[list[_YamlItem], list[str]]:
    items: list[_YamlItem] = []
    top_level_keys: list[str] = []
    stack: list[_Frame] = []
    resolver = yaml.SafeLoader("")

    def _finish_value() -> None:
        if not stack:
            return
        parent = stack[-1]
        if parent.kind == "map":
            parent.expecting_key = True
            parent.current_key = None
        elif parent.kind == "seq":
            parent.index += 1

    def _current_path() -> list[str]:
        path: list[str] = []
        for frame in stack:
            if frame.kind == "map":
                if frame.current_key is not None:
                    path.append(frame.current_key)
            elif frame.kind == "seq":
                path.append(str(frame.index))
        return path

    def _parent_indent() -> int:
        if not stack:
            return 0
        parent = stack[-1]
        if parent.kind == "map":
            return parent.key_col
        if parent.kind == "seq":
            return parent.indent
        return 0

    try:
        for ev in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(
                ev,
                (yaml.StreamStartEvent, yaml.StreamEndEvent, yaml.DocumentStartEvent, yaml.DocumentEndEvent),
            ):
                continue

            if stack and stack[-1].kind in ("skip_key", "skip_val"):
                if isinstance(ev, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                    stack.append(_Frame(kind=stack[-1].kind))
                elif isinstance(ev, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                    popped = stack.pop()
                    if not (stack and stack[-1].kind in ("skip_key", "skip_val")):
                        if popped.kind == "skip_key":
                            if stack and stack[-1].kind == "map":
                                stack[-1].current_key = None
                                stack[-1].expecting_key = False
                        else:
                            _finish_value()
                continue

            in_key_pos = bool(stack and stack[-1].kind == "map" and stack[-1].expecting_key)
            in_skipped_val = bool(
                stack and stack[-1].kind == "map" and not stack[-1].expecting_key and stack[-1].current_key is None
            )

            if isinstance(ev, yaml.MappingStartEvent):
                if in_key_pos:
                    stack.append(_Frame(kind="skip_key"))
                elif in_skipped_val:
                    stack.append(_Frame(kind="skip_val"))
                else:
                    in_flow = bool(ev.flow_style) or (stack[-1].flow if stack else False)
                    stack.append(
                        _Frame(
                            kind="map",
                            flow=in_flow,
                            is_top_level=(len(stack) == 0),
                        )
                    )
                continue

            if isinstance(ev, yaml.SequenceStartEvent):
                if in_key_pos:
                    stack.append(_Frame(kind="skip_key"))
                elif in_skipped_val:
                    stack.append(_Frame(kind="skip_val"))
                else:
                    in_flow = bool(ev.flow_style) or (stack[-1].flow if stack else False)
                    stack.append(
                        _Frame(
                            kind="seq",
                            flow=in_flow,
                            index=0,
                            indent=ev.start_mark.column,
                        )
                    )
                continue

            if isinstance(ev, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                if stack:
                    stack.pop()
                _finish_value()
                continue

            if isinstance(ev, yaml.AliasEvent):
                if in_key_pos:
                    stack[-1].current_key = None
                    stack[-1].expecting_key = False
                else:
                    _finish_value()
                continue

            if isinstance(ev, yaml.ScalarEvent):
                if in_key_pos:
                    parent = stack[-1]
                    parent.current_key = ev.value
                    parent.key_col = ev.start_mark.column
                    parent.expecting_key = False
                    if parent.is_top_level:
                        top_level_keys.append(ev.value)
                    continue

                if in_skipped_val:
                    _finish_value()
                    continue

                path = _current_path()
                if path:
                    if ev.style == '"':
                        style = "double"
                    elif ev.style == "'":
                        style = "single"
                    elif ev.style in ("|", ">"):
                        style = "block"
                    else:
                        style = "plain"

                    include = True
                    if ev.tag is not None:
                        if ev.tag in _YAML_NON_STR_TAGS:
                            include = False
                    elif style == "plain":
                        if not ev.value:
                            include = False
                        elif resolver.resolve(yaml.ScalarNode, ev.value, ev.implicit) != _YAML_STR_TAG:
                            include = False

                    if include:
                        span_start = _advance_past_properties(
                            text,
                            ev.start_mark.index,
                            ev.end_mark.index,
                            ev.anchor,
                            ev.tag,
                        )
                        span_end = ev.end_mark.index
                        if span_start < span_end:
                            in_flow = stack[-1].flow if stack else False
                            if style == "block":
                                p_indent = _parent_indent()
                                span_end, indicator, header_suffix, block_indent = _extract_block_metadata(
                                    text, span_start, span_end, p_indent
                                )
                                items.append(
                                    _YamlItem(
                                        key=".".join(path),
                                        text=ev.value,
                                        span_start=span_start,
                                        span_end=span_end,
                                        style="block",
                                        indicator=indicator,
                                        block_indent=block_indent,
                                        parent_indent=p_indent,
                                        in_flow=in_flow,
                                        header_suffix=header_suffix,
                                    )
                                )
                            else:
                                items.append(
                                    _YamlItem(
                                        key=".".join(path),
                                        text=ev.value,
                                        span_start=span_start,
                                        span_end=span_end,
                                        style=style,
                                        in_flow=in_flow,
                                    )
                                )

                _finish_value()
                continue
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            problem = getattr(exc, "problem", None) or str(exc)
            raise FormatError(
                f"invalid YAML at line {mark.line + 1}, column {mark.column + 1}: {problem}"
            ) from exc
        raise FormatError(f"invalid YAML: {exc}") from exc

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
        doc = decode(data, (opts or {}).get("encoding"))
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
        doc = decode(data, (opts or {}).get("encoding"))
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
                if _is_safe_plain(clean_text, in_flow=item.in_flow):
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
            list(yaml.safe_load_all(doc.text))
        except Exception as exc:
            raise FormatError(f"invalid YAML: {exc}") from exc
