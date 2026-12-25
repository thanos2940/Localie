"""Unreal Engine localization resources (``Content/Localization/<Target>/<culture>/<Target>.locres``).

Versions: legacy (no magic), 1 Compact (string table at the end), 2 Optimized (CRC32 key hashes),
3 Optimized CityHash64. Entries are (namespace, key) -> text; the source-string hash stored with each
entry stays the English one, so the game keeps accepting the text as current.

Writing keeps the namespace/key part byte for byte, rebuilds the string table and points every entry
at its new string, so hashes never need recomputing.
"""
from __future__ import annotations

from collections import Counter
import re
import struct

from .base import PH_TAGS, BinaryReader, Entry, Format, FormatError
from .uefstring import pack_fstring, read_fstring

MAGIC = bytes.fromhex("0E147475674A03FC4A15909DC3377F1B")

_CLDR_PLURAL_KEYS = frozenset({"zero", "one", "two", "few", "many", "other"})
_UNREAL_EXPR = re.compile(
    r"(?:(?P<arg>\{[A-Za-z0-9_]+\})\|(?P<func>[a-z]+)|\|(?P<bare_func>plural|gender|ordinal|cardinal))\((?P<body>[^)]*)\)"
)
_UNREAL_LEFTOVER = re.compile(
    r"\{[A-Za-z0-9_]+\}\||\|(?:plural|gender|ordinal|cardinal)\b"
)


def _split_unreal_args(body: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    esc = False
    for ch in body:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            cur.append(ch)
            esc = True
        elif quote:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
            cur.append(ch)
        elif ch == ",":
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def _unquote_unreal_val(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1]
    return s


_UNREAL_NESTED_PLACEHOLDER = re.compile(r"\{[A-Za-z0-9_]+\}")
_UNREAL_NESTED_TAG = re.compile(r"<[A-Za-z0-9_.]+(?:\s+[^<>]*)?>|</>")


def _unreal_tags_balanced(tags: list[str]) -> bool:
    depth = 0
    for tag in tags:
        if tag == "</>":
            if depth == 0:
                return False
            depth -= 1
        elif not tag.endswith("/>"):
            depth += 1
    return depth == 0


def _unreal_branch_tokens(value: str) -> tuple[Counter[str], bool]:
    ph = _UNREAL_NESTED_PLACEHOLDER.findall(value)
    tags = _UNREAL_NESTED_TAG.findall(value)
    toks = Counter(ph)
    toks.update(tags)
    return toks, _unreal_tags_balanced(tags)


def _validate_unreal_nested_tokens(
    sig: tuple[str, str],
    src_values: list[str],
    tgt_values: list[str],
) -> list[dict]:
    if not src_values or not tgt_values:
        return []
    src_parsed = [_unreal_branch_tokens(v) for v in src_values]
    tgt_parsed = [_unreal_branch_tokens(v) for v in tgt_values]

    # Tokens present in every source branch are required in every target branch.
    required_per_branch: Counter[str] = Counter(src_parsed[0][0])
    for toks, _ in src_parsed[1:]:
        required_per_branch &= toks

    # Tokens present in any source branch must survive in at least one target branch
    # and define the maximum per-branch multiplicity allowed.
    allowed_per_branch: Counter[str] = Counter()
    for toks, _ in src_parsed:
        allowed_per_branch |= toks

    src_all_balanced = all(bal for _, bal in src_parsed)
    label = f"{sig[0]}|{sig[1]}(...)"
    issues: list[dict] = []

    if src_all_balanced and any(not bal for _, bal in tgt_parsed):
        issues.append({
            "level": "error",
            "code": "markup",
            "msg": f"unbalanced rich-text tags inside Unreal {label}",
        })

    missing_branch: Counter[str] = Counter()
    extra_branch: Counter[str] = Counter()
    tgt_union: Counter[str] = Counter()
    for toks, _ in tgt_parsed:
        tgt_union |= toks
        missing_branch |= (required_per_branch - toks)
        extra_branch |= (toks - allowed_per_branch)

    missing_overall = allowed_per_branch - tgt_union
    missing_all = missing_branch | missing_overall

    if missing_all or extra_branch:
        parts: list[str] = []
        if missing_all:
            parts.append("missing " + ", ".join(list(missing_all.elements())[:6]))
        if extra_branch:
            parts.append("unexpected " + ", ".join(list(extra_branch.elements())[:6]))
        issues.append({
            "level": "error",
            "code": "markup",
            "msg": f"nested tags/placeholders differ inside Unreal {label}: " + "; ".join(parts),
        })
    return issues


def _parse_unreal_body(func: str, body: str) -> tuple[list[str], str | None, set[str]]:
    """Parse arguments inside an Unreal ``|func(...)`` expression."""
    if not body.strip():
        return [], f"empty |{func}(...) expression", set()
    parts = _split_unreal_args(body)
    if func in ("plural", "cardinal", "ordinal"):
        keys: set[str] = set()
        values: list[str] = []
        for part in parts:
            if "=" not in part:
                return [], f"invalid |{func}(...) entry {part.strip()!r} (expected key=value)", keys
            k, _, v = part.partition("=")
            k = k.strip()
            if k not in _CLDR_PLURAL_KEYS:
                return [], f"invalid |{func}(...) category {k!r} (use zero, one, two, few, many, or other)", keys
            if k in keys:
                return [], f"duplicate |{func}(...) category {k!r}", keys
            keys.add(k)
            values.append(_unquote_unreal_val(v))
        return values, None, keys
    if func == "gender":
        if not (2 <= len(parts) <= 3):
            return [], f"|gender(...) expects 2 or 3 forms, got {len(parts)}", set()
        values = [_unquote_unreal_val(p) for p in parts if _unquote_unreal_val(p)]
        if not values:
            return [], "|gender(...) has no forms", set()
        return values, None, set()
    values = []
    for part in parts:
        raw_v = part.partition("=")[2] if "=" in part else part
        val = _unquote_unreal_val(raw_v)
        if val:
            values.append(val)
    return values, None, set()


def _scan_unreal_exprs(text: str):
    """Return ``(exprs, handled_tokens, has_broken)`` for Unreal expressions in ``text``."""
    if not text or "|" not in text:
        return [], set(), False
    exprs = []
    handled: set[str] = set()
    masked = list(text)
    for m in _UNREAL_EXPR.finditer(text):
        arg = m.group("arg") or ""
        func = m.group("func") or m.group("bare_func")
        body = m.group("body")
        full = m.group(0)
        handled.add(full)
        if arg:
            handled.add(full[len(arg):])
        exprs.append((arg, func, body, full))
        for i in range(m.start(), m.end()):
            masked[i] = " "
    has_broken = bool(_UNREAL_LEFTOVER.search("".join(masked)))
    return exprs, handled, has_broken


def validate_unreal_markup(source: str, target: str) -> tuple[list[dict], set[str]]:
    """Structurally validate Unreal ``|plural(...)``, ``|gender(...)``, and ``{Arg}|func(...)`` expressions."""
    src_exprs, src_handled, _ = _scan_unreal_exprs(source)
    tgt_exprs, tgt_handled, tgt_broken = _scan_unreal_exprs(target)
    handled = src_handled | tgt_handled
    if not src_exprs and not tgt_exprs and not tgt_broken:
        return [], handled

    issues: list[dict] = []
    if tgt_broken:
        issues.append({
            "level": "error",
            "code": "markup",
            "msg": "malformed Unreal expression syntax (check |plural(...)/|gender(...) parentheses and name)",
        })

    src_parsed_by_sig: dict[tuple[str, str], list[tuple[list[str], str | None, set[str]]]] = {}
    for arg, func, body, _ in src_exprs:
        src_parsed_by_sig.setdefault((arg, func), []).append(_parse_unreal_body(func, body))

    tgt_parsed_by_sig: dict[tuple[str, str], list[tuple[list[str], str | None, set[str]]]] = {}
    for arg, func, body, full in tgt_exprs:
        values, err, keys = _parse_unreal_body(func, body)
        if err:
            issues.append({"level": "error", "code": "markup", "msg": f"invalid Unreal expression {full}: {err}"})
        tgt_parsed_by_sig.setdefault((arg, func), []).append((values, err, keys))

    src_sigs = Counter((arg, func) for arg, func, _, _ in src_exprs)
    tgt_sigs = Counter((arg, func) for arg, func, _, _ in tgt_exprs)
    if src_sigs != tgt_sigs:
        missing = [f"{a}|{f}(...)" for a, f in (src_sigs - tgt_sigs).elements()]
        extra = [f"{a}|{f}(...)" for a, f in (tgt_sigs - src_sigs).elements()]
        parts = []
        if missing:
            parts.append("missing " + ", ".join(missing[:6]))
        if extra:
            parts.append("unexpected " + ", ".join(extra[:6]))
        issues.append({
            "level": "error",
            "code": "markup",
            "msg": "Unreal expressions differ from the source: " + "; ".join(parts),
        })
    else:
        for sig, src_list in src_parsed_by_sig.items():
            tgt_list = tgt_parsed_by_sig.get(sig, [])
            if sig[1] in ("plural", "cardinal", "ordinal"):
                if any("other" in sk for _, _, sk in src_list) and any(tk and "other" not in tk for _, _, tk in tgt_list):
                    issues.append({
                        "level": "error",
                        "code": "markup",
                        "msg": f"Unreal {sig[0]}|{sig[1]}(...) must include an 'other' category",
                    })
            if sig[1] in ("plural", "cardinal", "ordinal", "gender"):
                for (src_vals, src_err, _), (tgt_vals, tgt_err, _) in zip(src_list, tgt_list):
                    if src_err is None and tgt_err is None:
                        issues.extend(_validate_unreal_nested_tokens(sig, src_vals, tgt_vals))
    return issues, handled


def extract_unreal_translatable(text: str) -> str:
    """Replace Unreal expressions with their translatable branch text for QA checks."""
    if not text or "|" not in text:
        return text or ""

    def _repl(m: re.Match) -> str:
        func = m.group("func") or m.group("bare_func")
        values, err, _ = _parse_unreal_body(func, m.group("body"))
        if err is not None:
            return " "
        non_empty = [v for v in values if v]
        return " " + " ".join(non_empty) + " " if non_empty else " "

    return _UNREAL_EXPR.sub(_repl, text)


def _read_fstring(r: BinaryReader, what: str = "FString") -> str:
    return read_fstring(r, what)


def _fstring(text: str) -> bytes:
    return pack_fstring(text, fmt_name="locres")


class _Locres:
    def __init__(self, data: bytes):
        self.data = data
        self.version = 0
        self.array_offset = None
        r = BinaryReader(data, "locres")
        if data[:16] == MAGIC:
            r.skip(16, "magic")
            self.version = r.read_u8("version")
            if self.version > 3:
                raise FormatError(f"locres version {self.version} is not supported")
            self.array_offset = r.unpack_one("<q", "string table offset")
            self.strings, self.refs = self._read_array(self.array_offset)
        else:
            self.strings, self.refs = [], []
        if self.version >= 2:
            r.skip(4, "entries count")
        ns_count = r.unpack_one("<I", "namespace count")
        self.entries = []   # (namespace, key, text, index position or None, index)
        for _ in range(ns_count):
            if self.version >= 2:
                r.skip(4, "namespace hash")
            ns = _read_fstring(r, "namespace")
            key_count = r.unpack_one("<I", "key count")
            for _ in range(key_count):
                if self.version >= 2:
                    r.skip(4, "key hash")
                key = _read_fstring(r, "key")
                r.skip(4, "source string hash")
                if self.version >= 1:
                    idx_pos = r.pos
                    idx = r.unpack_one("<i", "string table index")
                    if not (0 <= idx < len(self.strings)):
                        r.fail(f"string table index {idx} out of range (table has {len(self.strings)} entries)",
                               offset=idx_pos)
                    self.entries.append((ns, key, self.strings[idx], idx_pos, idx))
                else:
                    text = _read_fstring(r, "text")
                    self.entries.append((ns, key, text, None, None))
        if self.version == 0 and r.pos != len(data):
            r.fail(f"unexpected trailing bytes in legacy locres ({len(data) - r.pos} bytes remaining)")
        self.end = r.pos

    def _read_array(self, offset: int):
        if not (0 < offset < len(self.data)):
            raise FormatError(f"locres at offset {offset}: damaged locres (bad string table offset)")
        r = BinaryReader(self.data, "locres", pos=offset)
        n = r.unpack_one("<i", "string table count")
        if n < 0:
            r.fail(f"negative string table count ({n})", offset=offset)
        strings, refs = [], []
        for _ in range(n):
            strings.append(_read_fstring(r, "string table entry"))
            if self.version >= 2:
                refs.append(r.unpack_one("<i", "string ref count"))
        self.array_end = r.pos
        return strings, refs


def _escape_key_part(part: str) -> str:
    return part.replace("\\", "\\\\").replace("::", "\\:\\:")


def entry_key(ns: str, key: str) -> str:
    esc_key = _escape_key_part(key)
    if not ns:
        return esc_key
    esc_ns = _escape_key_part(ns)
    if (len(ns) - len(ns.rstrip(":"))) % 2 == 1:
        esc_ns = esc_ns[:-1] + "\\:"
    return f"{esc_ns}::{esc_key}"


class LocresFormat(Format):
    id = "locres"
    name = "Unreal localization (.locres)"
    extensions = (".locres",)
    placeholders = (r"\{[A-Za-z0-9_]+\}\|[a-z]+\([^)]*\)", r"\|plural\([^)]*\)", r"\|gender\([^)]*\)",
                    r"\{[A-Za-z0-9_]+\}", r"<[A-Za-z0-9_.]+(?:\s+[^<>]*)?>", r"</>")
    markup_help = ("Keep every argument and tag exactly as written: {Name}, {0}, rich-text tags like <Bold> … </>, "
                   "<img id=\"…\"/>, and plural/gender forms like {Count}|plural(one=…,other=…) (translate only the words "
                   "inside them).")
    install = "patch-pak"

    def validate_markup(self, source: str, target: str) -> tuple[list[dict], set[str]]:
        return validate_unreal_markup(source, target)

    def extract_translatable(self, text: str) -> str:
        return extract_unreal_translatable(text)

    def sniff(self, name: str, head: bytes) -> float:
        if head[:16] == MAGIC:
            return 0.99
        return 0.5 if name.lower().endswith(".locres") else 0.0

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        return {"version": _Locres(data).version}

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        loc = _Locres(data)
        out, seen = [], set()
        for ns, key, text, _, _ in loc.entries:
            raw_id = (ns, key)
            if raw_id in seen or not text.strip():
                continue
            seen.add(raw_id)
            k = entry_key(ns, key)
            out.append(Entry(key=k, text=text, note=f"{ns}: {key}" if ns and len(key) < 60 and not key.isalnum() else ""))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        loc = _Locres(data)
        if not any(texts.get(entry_key(ns, key), text) != text for ns, key, text, _, _ in loc.entries):
            return data
        if loc.version == 0:
            return self._write_legacy(loc, texts)
        if loc.array_offset < loc.end or loc.array_end != len(data):
            raise FormatError("unusual locres layout (string table not at the end)")
        head = bytearray(data[:loc.array_offset])
        strings: list[str] = []
        index: dict[str, int] = {}
        refs: list[int] = []
        for ns, key, text, pos, _ in loc.entries:
            new = texts.get(entry_key(ns, key), text)
            if new not in index:
                index[new] = len(strings)
                strings.append(new)
                refs.append(0)
            i = index[new]
            refs[i] += 1
            struct.pack_into("<i", head, pos, i)
        table = bytearray(struct.pack("<i", len(strings)))
        for s, r in zip(strings, refs):
            table += _fstring(s)
            if loc.version >= 2:
                table += struct.pack("<i", r)
        return bytes(head + table)

    @staticmethod
    def _write_legacy(loc: _Locres, texts: dict[str, str]) -> bytes:
        data = loc.data
        r = BinaryReader(data, "locres")
        ns_count = r.unpack_one("<I", "namespace count")
        out = bytearray(struct.pack("<I", ns_count))
        for _ in range(ns_count):
            p1 = r.pos
            ns = _read_fstring(r, "namespace")
            out += data[p1:r.pos]
            p_kc = r.pos
            kc = r.unpack_one("<I", "key count")
            out += data[p_kc:r.pos]
            for _ in range(kc):
                p_k = r.pos
                key = _read_fstring(r, "key")
                r.skip(4, "source string hash")
                out += data[p_k:r.pos]                  # key + source hash, unchanged
                text = _read_fstring(r, "text")
                out += _fstring(texts.get(entry_key(ns, key), text))
        return bytes(out + data[r.pos:])
