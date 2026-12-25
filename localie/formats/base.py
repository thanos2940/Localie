"""Shared pieces of the file-format readers and writers.

A format turns a file's bytes into entries (key, text, context) and writes translated texts back into
the same bytes, changing nothing else: the parsers remember where each text sits (its span in the
decoded file) and the writer only replaces those spans. Encoding, byte-order mark and line endings
stay as they were, unless the translation cannot be stored in the old encoding (then UTF-8).
"""
from __future__ import annotations

import codecs
import json
import re
import struct
from dataclasses import dataclass
from functools import lru_cache
from typing import Any


@dataclass
class Entry:
    key: str                  # unique inside the resource
    text: str                 # the source text, with real line breaks
    note: str = ""            # context for translators: a comment, a context column, an informative key
    kind: str = ""            # hint for the classifier: name, description, dialogue, book, dev, ...
    group: str = ""           # scene / conversation id: lines of a group are batched together, in order
    order: int | None = None  # position inside the group
    speaker: str = ""
    plural: str | None = None                    # source plural text (e.g. msgid_plural or Android 'other')
    plural_forms: dict[str, str] | None = None   # CLDR plural forms map when present


class FormatError(ValueError):
    """The bytes are not in the expected format (or are damaged)."""


def require_codec(encoding: str, fmt_name: str = "format") -> str:
    """Validate that ``encoding`` is a known Python codec name, else raise ``FormatError``."""
    if not isinstance(encoding, str) or not encoding.strip():
        raise FormatError(f"{fmt_name}: invalid charset/encoding {encoding!r}")
    try:
        codecs.lookup(encoding)
    except LookupError:
        raise FormatError(f"{fmt_name}: unsupported charset/encoding {encoding!r}") from None
    return encoding


class BinaryReader:
    """Bounds-checked reader over a ``bytes`` buffer that raises ``FormatError`` with format name and offset."""

    def __init__(self, data: bytes, fmt_name: str, pos: int = 0):
        self.data = data
        self.fmt_name = fmt_name
        self.size = len(data)
        if not (0 <= pos <= self.size):
            raise FormatError(f"{fmt_name} at offset {pos}: initial offset out of bounds (size {self.size})")
        self.pos = pos

    @property
    def remaining(self) -> int:
        return self.size - self.pos

    def fail(self, msg: str, offset: int | None = None) -> None:
        off = self.pos if offset is None else offset
        raise FormatError(f"{self.fmt_name} at offset {off}: {msg}")

    def check_range(self, offset: int, length: int, what: str = "data") -> None:
        if offset < 0 or length < 0 or offset + length > self.size:
            self.fail(f"truncated or out-of-bounds {what} (need {length} bytes, size {self.size})", offset=offset)

    def seek(self, offset: int, what: str = "offset") -> None:
        if not (0 <= offset <= self.size):
            self.fail(f"out-of-bounds {what} (size {self.size})", offset=offset)
        self.pos = offset

    def skip(self, length: int, what: str = "bytes") -> None:
        self.check_range(self.pos, length, what)
        self.pos += length

    def unpack(self, fmt: str, what: str = "data") -> tuple[Any, ...]:
        n = struct.calcsize(fmt)
        self.check_range(self.pos, n, what)
        vals = struct.unpack_from(fmt, self.data, self.pos)
        self.pos += n
        return vals

    def unpack_one(self, fmt: str, what: str = "value") -> Any:
        return self.unpack(fmt, what)[0]

    def unpack_at(self, fmt: str, offset: int, what: str = "data") -> tuple[Any, ...]:
        n = struct.calcsize(fmt)
        self.check_range(offset, n, what)
        return struct.unpack_from(fmt, self.data, offset)

    def read_u8(self, what: str = "byte") -> int:
        self.check_range(self.pos, 1, what)
        val = self.data[self.pos]
        self.pos += 1
        return val

    def read_bytes(self, length: int, what: str = "bytes") -> bytes:
        self.check_range(self.pos, length, what)
        start = self.pos
        self.pos += length
        return self.data[start:self.pos]

    def slice_at(self, offset: int, length: int, what: str = "slice") -> bytes:
        self.check_range(offset, length, what)
        return self.data[offset:offset + length]

    def read_cstr(self, what: str = "NUL-terminated string") -> bytes:
        start = self.pos
        raw = self.read_cstr_at(start, what)
        self.pos = start + len(raw) + 1
        return raw

    def read_cstr_at(self, offset: int, what: str = "NUL-terminated string") -> bytes:
        if not (0 <= offset < self.size):
            self.fail(f"out-of-bounds {what} (size {self.size})", offset=offset)
        end = self.data.find(b"\x00", offset)
        if end < 0:
            self.fail(f"unterminated {what}", offset=offset)
        return self.data[offset:end]

    def read_len_bytes(self, len_fmt: str, unit_size: int = 1, what: str = "length-prefixed bytes") -> bytes:
        start = self.pos
        n = self.unpack_one(len_fmt, f"{what} length")
        if n < 0:
            self.fail(f"negative {what} length ({n})", offset=start)
        return self.read_bytes(n * unit_size, what)

    def read_len_str(self, len_fmt: str, encoding: str, unit_size: int = 1, errors: str = "replace",
                     what: str = "length-prefixed string") -> str:
        codec = require_codec(encoding, self.fmt_name)
        raw = self.read_len_bytes(len_fmt, unit_size=unit_size, what=what)
        return raw.decode(codec, errors)


def _type_names(expected: type | tuple[type, ...]) -> str:
    types = expected if isinstance(expected, tuple) else (expected,)
    return " or ".join(t.__name__ for t in types)


def _matches_type(value: Any, expected: type | tuple[type, ...]) -> bool:
    types = expected if isinstance(expected, tuple) else (expected,)
    if isinstance(value, bool) and bool not in types:
        return False
    return isinstance(value, types)


def parse_json_object(data: bytes, fmt_name: str, encoding: str = "utf-8") -> dict[str, Any]:
    """Decode and parse ``data`` as a JSON object, raising ``FormatError`` on failure."""
    codec = require_codec(encoding, fmt_name)
    try:
        doc = json.loads(data.decode(codec))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise FormatError(f"{fmt_name}: invalid JSON ({exc})") from None
    if not isinstance(doc, dict):
        raise FormatError(f"{fmt_name}: expected a JSON object, got {type(doc).__name__}")
    return doc


def require_field(obj: Any, key: str, expected_type: type | tuple[type, ...], fmt_name: str,
                  context: str = "") -> Any:
    """Validate that ``obj`` is a dict containing ``key`` of ``expected_type``, else raise ``FormatError``."""
    loc = f" in {context}" if context else ""
    if not isinstance(obj, dict):
        raise FormatError(f"{fmt_name}: expected object{loc}, got {type(obj).__name__}")
    if key not in obj:
        raise FormatError(f"{fmt_name}: missing required field {key!r}{loc}")
    val = obj[key]
    if not _matches_type(val, expected_type):
        raise FormatError(f"{fmt_name}: field {key!r}{loc} must be {_type_names(expected_type)}, got {type(val).__name__}")
    return val


def optional_field(obj: Any, key: str, expected_type: type | tuple[type, ...], fmt_name: str,
                   default: Any = None, context: str = "") -> Any:
    """Validate optional ``key`` in ``obj`` if present, else return ``default``."""
    loc = f" in {context}" if context else ""
    if not isinstance(obj, dict):
        raise FormatError(f"{fmt_name}: expected object{loc}, got {type(obj).__name__}")
    if key not in obj:
        return default
    val = obj[key]
    if not _matches_type(val, expected_type):
        raise FormatError(f"{fmt_name}: field {key!r}{loc} must be {_type_names(expected_type)}, got {type(val).__name__}")
    return val


def validate_schema(obj: Any, required: dict[str, type | tuple[type, ...]], fmt_name: str,
                    optional: dict[str, type | tuple[type, ...]] | None = None,
                    context: str = "") -> dict[str, Any]:
    """Validate required and optional fields of a JSON object, raising ``FormatError`` on mismatch."""
    loc = f" in {context}" if context else ""
    if not isinstance(obj, dict):
        raise FormatError(f"{fmt_name}: expected object{loc}, got {type(obj).__name__}")
    for key, expected_type in required.items():
        require_field(obj, key, expected_type, fmt_name, context=context)
    for key, expected_type in (optional or {}).items():
        optional_field(obj, key, expected_type, fmt_name, context=context)
    return obj


@dataclass
class Text:
    """A decoded file plus what is needed to encode it back exactly."""
    text: str
    encoding: str   # Python codec name
    bom: bytes = b""


_BOMS = ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"))


_C0_CONTROL = frozenset(range(1, 32)) - {9, 10, 13}


def _detect_utf16(data: bytes, lenient: bool = False) -> str | None:
    if len(data) < 4:
        return None
    if not lenient and len(data) % 2 != 0:
        return None
    sample = data[:4000]
    if len(sample) % 2 != 0:
        sample = sample[:-1]
    if len(sample) < 4:
        return None
    even, odd = sample[0::2], sample[1::2]
    n = len(odd)
    even_nul, odd_nul = even.count(0), odd.count(0)
    enc: str | None = None
    if odd_nul > 3 * even_nul and even_nul < 0.1 * n and (odd_nul >= 2 or (n <= 16 and odd_nul >= 1)):
        enc = "utf-16-le"
    elif even_nul > 3 * odd_nul and odd_nul < 0.1 * n and (even_nul >= 2 or (n <= 16 and even_nul >= 1)):
        enc = "utf-16-be"
    else:
        even_c0 = sum(1 for b in even if b in _C0_CONTROL)
        odd_c0 = sum(1 for b in odd if b in _C0_CONTROL)
        if odd_c0 > 0.5 * n and even_c0 < 0.1 * n:
            enc = "utf-16-le"
        elif even_c0 > 0.5 * n and odd_c0 < 0.1 * n:
            enc = "utf-16-be"
    if not enc:
        return None
    if not lenient:
        try:
            data.decode(enc)
        except UnicodeDecodeError:
            return None
    return enc


def _looks_utf16le(data: bytes) -> bool:
    return _detect_utf16(data) == "utf-16-le"


def decode(data: bytes, encoding: str | None = None, lenient: bool = False) -> Text:
    """Decode by BOM, else UTF-16 by its zero bytes, else UTF-8, else Windows-1252."""
    errors = "replace" if lenient else "strict"
    if encoding:
        req_name = codecs.lookup(require_codec(encoding, "decode")).name
        try:
            for bom, enc in _BOMS:
                if data.startswith(bom) and (
                    codecs.lookup(enc).name == req_name
                    or (req_name == "utf-16" and enc in ("utf-16-le", "utf-16-be"))
                ):
                    raw = data[len(bom):]
                    if lenient and enc.startswith("utf-16") and len(raw) % 2 != 0:
                        raw = raw[:-1]
                    return Text(raw.decode(enc, errors=errors), enc, bom)
            raw = data[:-1] if lenient and encoding.lower().replace("_", "-").startswith("utf-16") and len(data) % 2 != 0 else data
            return Text(raw.decode(encoding, errors=errors), encoding)
        except UnicodeDecodeError as e:
            raise FormatError(f"cannot decode as {encoding}: {e}") from e
    for bom, enc in _BOMS:
        if data.startswith(bom):
            raw = data[len(bom):]
            if lenient and enc.startswith("utf-16") and len(raw) % 2 != 0:
                raw = raw[:-1]
            try:
                return Text(raw.decode(enc, errors=errors), enc, bom)
            except UnicodeDecodeError as e:
                raise FormatError(f"invalid {enc} bytes after BOM: {e}") from e
    utf16_enc = _detect_utf16(data, lenient=lenient)
    if utf16_enc:
        raw = data[:-1] if lenient and len(data) % 2 != 0 else data
        return Text(raw.decode(utf16_enc, errors=errors), utf16_enc)
    try:
        return Text(data.decode("utf-8"), "utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return Text(data.decode("cp1252"), "cp1252")
    except UnicodeDecodeError:
        return Text(data.decode("latin-1"), "latin-1")


def encode(doc: Text, text: str, fallback: str = "utf-8") -> tuple[bytes, str]:
    """Bytes in the document's own encoding; UTF-8 when the translation does not fit a legacy code page.
    Returns ``(bytes, encoding used)``."""
    try:
        return doc.bom + text.encode(doc.encoding), doc.encoding
    except UnicodeEncodeError:
        bom = codecs.BOM_UTF8 if doc.bom else b""
        return bom + text.encode(fallback), fallback


def splice(text: str, edits: list[tuple[int, int, str]]) -> str:
    """Replace ``text[start:end]`` by ``new`` for every ``(start, end, new)`` (spans must not overlap)."""
    out, pos = [], 0
    for start, end, new in sorted(edits, key=lambda e: (e[0], e[1])):
        if start < pos:
            raise ValueError("overlapping edits")
        out.append(text[pos:start])
        out.append(new)
        pos = end
    out.append(text[pos:])
    return "".join(out)


def newline_of(raw: str) -> str:
    return "\r\n" if "\r\n" in raw else "\n"


def with_newlines(text: str, newline: str) -> str:
    """Line breaks of a translation (always \\n) in the file's own style."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.replace("\n", newline) if newline != "\n" else text


def unique_keys(keys: list[str]) -> list[str]:
    """``a, a, b`` -> ``a, a#2, b``: keys must be unique inside a resource."""
    seen: dict[str, int] = {}
    out = []
    for k in keys:
        n = seen.get(k, 0) + 1
        seen[k] = n
        out.append(k if n == 1 else f"{k}#{n}")
    return out


# ---- markup that must survive translation, shared by several formats -------------------------
PH_BRACES = r"\{\{[^{}\n]{1,40}\}\}|\{[A-Za-z0-9_.:#$@!?|/\-]{0,40}\}"   # {0} {name} {player.name} {{var}} {i}
_PRINTF_BODY = r"[-+#0]*(?:\d+|\*)?(?:\.(?:\d+|\*))?(?:hh|h|ll|l|L|z)?[sdifuxXoeEgGcprS@]"
PH_PRINTF_NAMED = rf"%%|%\([A-Za-z_][A-Za-z0-9_.-]*\){_PRINTF_BODY}"     # %(name)s %(ratio).2f %%
PH_PRINTF = rf"%%|%(?:\([A-Za-z_][A-Za-z0-9_.-]*\)|\d+\$)?{_PRINTF_BODY}"  # %s %d %1$s %(name)s %.2f %%
PH_TAGS = r"</?[A-Za-z][A-Za-z0-9_.:-]*(?:\s*=\s*(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s>]*))?(?:\s+[A-Za-z_:][\w:.-]*(?:\s*=\s*(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s>]*))?)*\s*/?>"
PH_ESCAPES = r"\\[nrt]"                                                  # literal \n kept as text by the game
PH_BBCODE = r"\[/?(?:b|i|u|s|url|color|size|img|center|quote|code)(?:=[^\]\n]*)?\]"

_PRINTF_PARSE = re.compile(
    r"(%%)|%(?:\((?P<name>[A-Za-z_][A-Za-z0-9_.-]*)\)|(?P<pos>\d+)\$)?"
    r"(?P<flags>[-+#0]*)(?P<width>\d+|\*)?(?:\.(?P<prec>\d+|\*))?"
    r"(?P<len>hh|h|ll|l|L|z)?(?P<conv>[sdifuxXoeEgGcprS@])"
)
_PRINTF_NAMED_PARSE = re.compile(
    r"(%%)|%\((?P<name>[A-Za-z_][A-Za-z0-9_.-]*)\)"
    r"(?P<flags>[-+#0]*)(?P<width>\d+|\*)?(?:\.(?P<prec>\d+|\*))?"
    r"(?P<len>hh|h|ll|l|L|z)?(?P<conv>[sdifuxXoeEgGcprS@])"
)


def _parse_printf_slots(text: str, *, named_only: bool = False):
    """Parse printf argument slots from ``text``, skipping literal ``%%``.

    Returns ``(slots, tokens, has_positional, has_unindexed, bad_messages)`` where ``slots`` maps
    slot identity (``int`` 1-based index or ``str`` key name) to ``(type_key, example_token)``.
    """
    rx = _PRINTF_NAMED_PARSE if named_only else _PRINTF_PARSE
    slots: dict[int | str, tuple[tuple[str, str], str]] = {}
    toks: set[str] = set()
    has_pos = False
    has_unindexed = False
    errors: list[str] = []
    next_idx = 1

    for m in rx.finditer(text or ""):
        if m.group(1) == "%%":
            continue
        tok = m.group(0)
        toks.add(tok)
        name = m.group("name")
        pos = None if named_only else m.group("pos")
        type_key = (m.group("len") or "", m.group("conv"))
        if name is not None:
            key: int | str = name
        elif pos is not None:
            has_pos = True
            idx = int(pos)
            if idx < 1:
                errors.append(f"invalid printf positional index {tok}")
                continue
            key = idx
        else:
            has_unindexed = True
            if m.group("width") == "*":
                slots.setdefault(next_idx, (("", "d"), tok))
                next_idx += 1
            if m.group("prec") == "*":
                slots.setdefault(next_idx, (("", "d"), tok))
                next_idx += 1
            key = next_idx
            next_idx += 1

        prev = slots.get(key)
        if prev is not None and prev[0] != type_key:
            errors.append(f"conflicting printf types for slot {key}: {prev[1]} vs {tok}")
        else:
            slots[key] = (type_key, tok)

    return slots, toks, has_pos, has_unindexed, errors


@lru_cache(maxsize=64)
def _compile_mask_pattern(patterns: tuple[str, ...]) -> re.Pattern:
    return re.compile("|".join(f"(?:{p})" for p in patterns))


def _mask_text(text: str, mask: re.Pattern | tuple[str, ...] | None) -> str:
    if not text or not mask:
        return text or ""
    rx = mask if isinstance(mask, re.Pattern) else _compile_mask_pattern(tuple(mask))
    return rx.sub(lambda m: " " * len(m.group(0)), text)


def validate_printf(
    source: str,
    target: str,
    *,
    named_only: bool = False,
    mask: re.Pattern | tuple[str, ...] | None = None,
) -> tuple[list[dict], set[str]]:
    """Validate printf placeholders by slot identity and conversion type."""
    src_scan = _mask_text(source, mask)
    tgt_scan = _mask_text(target, mask)
    src_slots, src_toks, _, _, _ = _parse_printf_slots(src_scan, named_only=named_only)
    tgt_slots, tgt_toks, tgt_pos, tgt_unindexed, tgt_errors = _parse_printf_slots(tgt_scan, named_only=named_only)
    handled = src_toks | tgt_toks
    if not src_slots and not tgt_slots and not tgt_errors:
        return [], handled

    issues: list[dict] = []
    for msg in tgt_errors:
        issues.append({"level": "error", "code": "markup", "msg": msg})
    if tgt_pos and tgt_unindexed:
        issues.append({
            "level": "error",
            "code": "markup",
            "msg": "cannot mix positional (%1$s) and unindexed (%s) printf placeholders",
        })
        return issues, handled

    mismatches: list[str] = []
    missing: list[str] = []
    extra: list[str] = []
    for key, (src_type, src_tok) in src_slots.items():
        if key not in tgt_slots:
            missing.append(src_tok)
        elif tgt_slots[key][0] != src_type:
            mismatches.append(f"slot {key}: expected {src_tok}, got {tgt_slots[key][1]}")
    for key, (_, tgt_tok) in tgt_slots.items():
        if key not in src_slots:
            extra.append(tgt_tok)

    if mismatches:
        issues.append({
            "level": "error",
            "code": "markup",
            "msg": "printf placeholder type mismatch (" + "; ".join(mismatches[:6]) + ")",
        })
    if missing or extra:
        parts = []
        if missing:
            parts.append("missing " + ", ".join(missing[:6]))
        if extra:
            parts.append("unexpected " + ", ".join(extra[:6]))
        issues.append({
            "level": "error",
            "code": "markup",
            "msg": "placeholders differ from the source: " + "; ".join(parts),
        })
    return issues, handled

STYLE_OPENERS = {"<b>": "b", "<i>": "i", "<u>": "u", "<B>": "b", "<I>": "i", "[b]": "bb", "[i]": "bi",
                 "{b}": "rb", "{i}": "ri", "{u}": "ru"}
STYLE_CLOSERS = {"</b>": "b", "</i>": "i", "</u>": "u", "</B>": "b", "</I>": "i", "[/b]": "bb", "[/i]": "bi",
                 "{/b}": "rb", "{/i}": "ri", "{/u}": "ru"}

_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:/\\#@$-]+$")


def informative_key(key: str) -> str:
    """A key worth showing to translators ('menu.options.volume', 'ITEM_SWORD_DESC'), else ''.
    Generated ids ('abli_albik_z_u_dostal_jsi_rHzD', hashes, numbers) say nothing."""
    k = key.split("#")[0]
    if not k or len(k) > 80 or re.fullmatch(r"[0-9a-fA-F-]{8,}|\d+|row\d+", k):
        return ""
    words = [w for w in re.split(r"[._/\\:\-\s]+|(?<=[a-z])(?=[A-Z])", k) if w]
    english = sum(1 for w in words if re.fullmatch(r"[A-Za-z]{3,}", w) and w.lower() in _KEY_WORDS)
    return k if english >= 1 and _IDENTIFIER.match(k) else ""


_KEY_WORDS = set("""menu option options setting settings audio video sound music volume graphics display control controls
key keys button buttons title name names desc description descriptions tooltip tooltips hint hints label labels item items
weapon weapons armor armour skill skills spell spells quest quests journal objective objectives dialog dialogue dialogues
conversation tutorial tutorials help message messages error errors warning warnings confirm cancel accept yes no ok back
next prev previous start new continue load save quit exit pause resume play game difficulty easy normal hard map world
inventory character characters class classes race stats stat level levels achievement achievements credits loading tip
tips status effect effects ability abilities perk perks trait traits unit units building buildings resource resources
mission missions chapter chapters episode scene subtitle subtitles text body header footer prompt popup notification
lore codex book books note notes letter letters location locations region regions faction factions npc enemy enemies
boss reward rewards shop store price buy sell craft crafting recipe recipes upgrade upgrades event events news intro
outro ending summary short long full action actions command commands mode modes type types category categories""".split())


class Format:
    """One file format. Subclasses set the class attributes and implement ``read``/``write``."""
    id = ""
    name = ""
    extensions: tuple[str, ...] = ()
    placeholders: tuple[str, ...] = ()   # regex fragments of markup that must survive translation
    markup_help = ""                     # how that markup is explained to translators
    install = "replace"                  # default way back into the game
    free_line_breaks = False             # True: a translation may have a different number of line breaks

    def sniff(self, name: str, head: bytes) -> float:
        """0..1: how sure this format can read a file with this name starting with these bytes."""
        return 0.0

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        """Options for ``read``/``write`` found from the content (columns, languages, encoding...).
        May include ``languages``: the languages present (multi-language tables)."""
        return {}

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        raise NotImplementedError

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        """``data`` with the text of every key in ``texts`` replaced; everything else unchanged."""
        raise NotImplementedError

    def validate(self, data: bytes, opts: dict | None = None) -> None:
        """Raise an exception (e.g. ``FormatError``) if ``data`` fails strict syntax validation."""
        return None

    def validate_markup(self, source: str, target: str) -> tuple[list[dict], set[str]] | None:
        """Semantic markup/placeholder validation hook for QA.

        Returns ``(issues, handled_tokens)`` where ``handled_tokens`` are protected tokens already
        validated here (so core skips literal multiset comparison for them), or ``None`` to use
        core's default literal token checks.
        """
        if PH_PRINTF in self.placeholders:
            idx = self.placeholders.index(PH_PRINTF)
            mask = self.placeholders[:idx] or None
            return validate_printf(source, target, mask=mask)
        return None

    def extract_translatable(self, text: str) -> str:
        """Return ``text`` with any translatable text inside format expressions exposed for QA."""
        return text
