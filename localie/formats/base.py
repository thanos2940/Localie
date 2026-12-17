"""Shared pieces of the file-format readers and writers.

A format turns a file's bytes into entries (key, text, context) and writes translated texts back into
the same bytes, changing nothing else: the parsers remember where each text sits (its span in the
decoded file) and the writer only replaces those spans. Encoding, byte-order mark and line endings
stay as they were, unless the translation cannot be stored in the old encoding (then UTF-8).
"""
from __future__ import annotations

import codecs
import re
from dataclasses import dataclass


@dataclass
class Entry:
    key: str                  # unique inside the resource
    text: str                 # the source text, with real line breaks
    note: str = ""            # context for translators: a comment, a context column, an informative key
    kind: str = ""            # hint for the classifier: name, description, dialogue, book, dev, ...
    group: str = ""           # scene / conversation id: lines of a group are batched together, in order
    order: int | None = None  # position inside the group
    speaker: str = ""


class FormatError(ValueError):
    """The bytes are not in the expected format (or are damaged)."""


@dataclass
class Text:
    """A decoded file plus what is needed to encode it back exactly."""
    text: str
    encoding: str   # Python codec name
    bom: bytes = b""


_BOMS = ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"))


def _looks_utf16le(data: bytes) -> bool:
    sample = data[:4000]
    if len(sample) < 4:
        return False
    odd, even = sample[1::2], sample[0::2]
    return odd.count(0) > 0.7 * len(odd) and even.count(0) < 0.1 * len(even)


def decode(data: bytes, encoding: str | None = None) -> Text:
    """Decode by BOM, else UTF-16 by its zero bytes, else UTF-8, else Windows-1252."""
    if encoding:
        for bom, enc in _BOMS:
            if data.startswith(bom) and codecs.lookup(enc).name == codecs.lookup(encoding).name:
                return Text(data[len(bom):].decode(enc), enc, bom)
        return Text(data.decode(encoding), encoding)
    for bom, enc in _BOMS:
        if data.startswith(bom):
            return Text(data[len(bom):].decode(enc, errors="replace"), enc, bom)
    if _looks_utf16le(data):
        return Text(data.decode("utf-16-le", errors="replace"), "utf-16-le")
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
    text = text.replace("\r\n", "\n")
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
PH_PRINTF = r"%%|%(?:\d+\$)?[-+#0]*(?:\d+|\*)?(?:\.\d+)?(?:hh|h|ll|l|L|z)?[sdifuxXoeEgGcpS@]"   # %s %d %1$s %.2f %%
PH_TAGS = r"</?[A-Za-z][A-Za-z0-9_.:-]*(?:\s*=\s*(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s>]*))?(?:\s+[A-Za-z_:][\w:.-]*(?:\s*=\s*(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s>]*))?)*\s*/?>"
PH_ESCAPES = r"\\[nrt]"                                                  # literal \n kept as text by the game
PH_BBCODE = r"\[/?(?:b|i|u|s|url|color|size|img|center|quote|code)(?:=[^\]\n]*)?\]"

STYLE_OPENERS = {"<b>": "b", "<i>": "i", "<u>": "u", "<B>": "b", "<I>": "i", "[b]": "bb", "[i]": "bi",
                 "{b}": "rb", "{i}": "ri", "{u}": "ru"}
STYLE_CLOSERS = {"</b>": "b", "</i>": "i", "</u>": "u", "</B>": "b", "</I>": "i", "[/b]": "bb", "[/i]": "bi",
                 "{/b}": "rb", "{/i}": "ri", "{/u}": "ru"}

_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:/\\#@$-]+$")
_KEY_SPLIT = re.compile(r"[._/\\:\-\s]+|(?<=[a-z])(?=[A-Z])")


def informative_key(key: str) -> str:
    """A key worth showing to translators ('menu.options.volume', 'ITEM_SWORD_DESC'), else ''.
    Generated ids ('abli_albik_z_u_dostal_jsi_rHzD', hashes, numbers) say nothing."""
    k = key.split("#")[0]
    if not k or len(k) > 80 or re.fullmatch(r"[0-9a-fA-F-]{8,}|\d+|row\d+", k):
        return ""
    words = [w for w in _KEY_SPLIT.split(k) if w]
    english = sum(1 for w in words if re.fullmatch(r"[A-Za-z]{3,}", w) and w.lower() in _KEY_WORDS)
    return k if english >= 1 and _IDENTIFIER.match(k) else ""


def informative_key_token(key: str) -> str:
    """First informative English slot token from an identifier-like key, lowercased, or ''."""
    inf = informative_key(key)
    if not inf:
        return ""
    for w in _KEY_SPLIT.split(inf):
        if re.fullmatch(r"[A-Za-z]{3,}", w) and w.lower() in _KEY_WORDS:
            return w.lower()
    return ""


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
