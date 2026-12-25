"""Collects the displayed text stored inside an Unreal game's asset files (read-only).

A text in a cooked asset is written as: namespace, key, source string. Keys made by the editor are 32
hexadecimal characters, which makes a text findable without knowing the asset's layout: look for such a key
and read the string after it. Only assets whose header names a text property are opened, so a game with
tens of thousands of assets is read in seconds.

Games that keep several languages side by side (one data-table column per language) are handled by looking
at the property each text belongs to: per file, the columns whose text is not in the source language are
left out."""
from __future__ import annotations

import re
import struct
from collections import Counter, defaultdict
from typing import Callable

from ..formats import uetext
from .base import ArchiveError, ArchiveMissingCodecError, ArchiveMissingCompanionError

_KEY = re.compile(rb"\x21\x00\x00\x00([0-9A-F]{32})\x00")
_HEADER_EXTS = (".uasset", ".umap")
_TAG_BACK = 34          # property tag (name, type, size, flag) + text flags + history + empty namespace
MAX_TEXT = 20000
MIN_COLUMN = 8          # texts a column needs before its language is judged as a whole
LOCRES_TARGET = "Game"  # the string-table target every Unreal game loads by default

# words that are frequent in English and rare as whole words in the other languages games ship in
_ENGLISH = frozenset("the and you of is it that this with have are what there can my your for not was were will "
                     "they from but his her all one out about when would here just know like get".split())
_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")


def _fstring(data: bytes, at: int) -> str | None:
    if at + 4 > len(data):
        return None
    (n,) = struct.unpack_from("<i", data, at)
    try:
        if 0 < n <= MAX_TEXT and data[at + 3 + n:at + 4 + n] == b"\0":
            return data[at + 4:at + 3 + n].decode("utf-8")
        if -MAX_TEXT <= n < 0 and data[at + 2 - 2 * n:at + 4 - 2 * n] == b"\0\0":
            return data[at + 4:at + 2 - 2 * n].decode("utf-16-le")
    except UnicodeDecodeError:
        return None
    return None


def _namespace(data: bytes, key_at: int) -> str | None:
    """The namespace string that ends right before a key; ``None`` when the bytes there are something else."""
    if data[key_at - 4:key_at] == b"\0\0\0\0":
        return ""
    for n in range(2, 120):                      # an ASCII string of n bytes (with its final zero)
        at = key_at - n - 4
        if at < 0:
            break
        if data[key_at - 1] == 0 and struct.unpack_from("<i", data, at)[0] == n:
            raw = data[at + 4:key_at - 1]
            if raw and all(32 <= b < 127 for b in raw):
                return raw.decode("ascii")
    return None


def texts_in(data: bytes) -> list[tuple[str, str, str, int | None]]:
    """``(namespace, key, text, column)`` for every keyed text in one asset body, in file order. ``column``
    identifies the property the text belongs to (the same number for every row of a data table), when the
    text is stored as a plain property."""
    out = []
    for hit in _KEY.finditer(data):
        text = _fstring(data, hit.end())
        if text is None or not text.strip():
            continue
        ns = _namespace(data, hit.start())
        if ns is None:
            continue
        column = None
        tag = hit.start() - _TAG_BACK
        if not ns and tag >= 0:
            name, kind, size = struct.unpack_from("<qqq", data, tag)
            if 0 <= name < 1 << 24 and 0 < kind < 1 << 24 and 0 < size < MAX_TEXT * 2 + 200:
                column = name
        out.append((ns, hit.group(1).decode("ascii"), text, column))
    return out


def english_share(texts: list[str]) -> float:
    """Share of the words that are common English words (about 0.25 for English prose, near 0 otherwise)."""
    words = [w.lower() for t in texts for w in _WORD.findall(t)]
    return sum(1 for w in words if w in _ENGLISH) / len(words) if words else 0.0


def _foreign(texts: list[str]) -> bool:
    """A column that is plainly not English: letters outside ASCII, or prose without English words."""
    letters = [c for t in texts for c in t if c.isalpha()]
    if not letters:
        return False
    # only letters decide for a whole column: a list of names or labels has no common English words either
    return sum(1 for c in letters if ord(c) > 127) > 0.03 * len(letters)


_OTHER = frozenset("de la el que los las por para una uno est les des une pas je vous und der die das ist nicht ich "
                   "sie nie się jest na że czy não um uma você com il di che per non sono és egy nem hogy az bir ve bu "
                   "için değil le du au en se es del al mi tu su te lo ha ho sem mas ele ela koniec po "
                   "er hat wir ein eine zu mit den dem auf geh nimm sei".split())


def foreign_text(text: str) -> bool:
    """One text that is plainly not English: accented or non-Latin letters, or a sentence made of another
    language's common words and none of English's. (Columns mix languages in some games, so every text is
    judged, not only whole columns.)"""
    letters = [c for c in text if c.isalpha()]
    beyond = sum(1 for c in letters if ord(c) > 127)
    words = [w.lower() for w in _WORD.findall(text)]
    english = any(w in _ENGLISH for w in words)
    if beyond >= 2 or (beyond == 1 and (len(letters) < 30 or not english)):
        return True
    if len(words) < 3 or english:
        return False
    return sum(1 for w in words if w in _OTHER) >= max(1, len(words) // 6)


def source_columns(found: list[tuple[str, str, str, int | None]]) -> list[tuple[str, str, str]]:
    """The texts of one file that are in the source language (English): columns judged to be another
    language are dropped; loose texts are judged one by one."""
    by_column: dict[int | None, list[str]] = defaultdict(list)
    for _, _, text, column in found:
        by_column[column].append(text)
    drop = {c for c, texts in by_column.items() if c is not None and len(texts) >= MIN_COLUMN and _foreign(texts)}
    out = []
    for ns, key, text, column in found:
        if column in drop:
            continue
        if foreign_text(text):
            continue
        out.append((ns, key, text))
    return out


def project_dir(names) -> str:
    """The game's own top folder inside the pak ('TheBeastInside'), by where most of its assets are."""
    own = [n for n in names if "/" in n and not n.startswith("Engine/")]
    tops = Counter(n.split("/", 1)[0] for n in own if "/Content/" in n) or \
        Counter(n.split("/", 1)[0] for n in own if "/Config/" in n)      # a UE5 pak may hold only settings
    return tops.most_common(1)[0][0] if tops else ""


def table_member(names, culture: str = "en") -> str:
    """Where the new string table goes inside the patch pak."""
    project = project_dir(names)
    return f"{project}/Content/Localization/{LOCRES_TARGET}/{culture}/{LOCRES_TARGET}.locres" if project else ""


def has_own_tables(names) -> bool:
    """Does the game ship string tables of its own (then its text is read from them, not from assets)?"""
    return any(n.lower().endswith(".locres") and not n.startswith("Engine/") and "/Plugins/" not in n for n in names)


_ENUM_NAME = re.compile(r"^(E|ENUM|Enum|EN)_")
_LABEL = re.compile(r"^[A-Za-z0-9_]+$")


def internal_names(stem: str, texts: list[str]) -> bool:
    """A package whose texts are the display names of an enumeration (``E_DialogueName``: 'GirlStolenCar1',
    'Walking', …). They are the game's own labels for states and ids, sometimes compared by its scripts:
    they are never shown as sentences and must not be translated."""
    if _ENUM_NAME.match(stem):
        return True
    return len(texts) >= 8 and sum(1 for t in texts if _LABEL.match(t.strip())) >= 0.8 * len(texts)


def collect(bodies, culture: str = "en") -> bytes | None:
    """The JSON document (``formats/uetext``) from ``(file name, asset bytes)`` pairs, or ``None`` when no
    source-language text was found."""
    texts: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for name, body in bodies:
        stem = name.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        kept = source_columns(texts_in(body))
        if not kept or internal_names(stem, [t for _, _, t in kept]):
            continue
        for ns, key, text in kept:
            if (ns, key) not in seen:
                seen.add((ns, key))
                texts.append({"ns": ns, "key": key, "text": text, "file": stem})
    return uetext.dump(texts, culture) if texts else None


def pak_bodies(read: Callable[[str], bytes], names: list[str], progress: Callable[[str], None] = lambda m: None,
               over: Callable[[], bool] = lambda: False, problems: list[str] | None = None):
    """Asset bodies of an ordinary pak: only those whose header names a text property are opened."""
    have = set(names)
    heads = [n for n in names if n.lower().endswith(_HEADER_EXTS) and not n.startswith("Engine/")]
    attempted = 0
    failed = 0
    first_error: Exception | None = None
    for i, name in enumerate(heads):
        if over():
            break
        if i % 2000 == 0:
            progress(f"Looking for text in the game's assets… {i:,} / {len(heads):,}")
        attempted += 1
        try:
            header = read(name)
            if b"TextProperty" not in header:
                continue
            body_name = name.rsplit(".", 1)[0] + ".uexp"
            body = read(body_name) if body_name in have else header
        except (ArchiveMissingCodecError, ArchiveMissingCompanionError):
            raise
        except Exception as exc:
            failed += 1
            if first_error is None:
                first_error = exc
            continue
        yield name, body
    if attempted > 0 and failed == attempted and first_error is not None:
        if isinstance(first_error, ArchiveError):
            raise first_error
        raise ArchiveError(f"failed reading assets ({first_error})") from None
    if 0 < failed < attempted and problems is not None and first_error is not None:
        err = (str(first_error) or type(first_error).__name__)[:200]
        problems.append(f"could not read {failed:,} of {attempted:,} asset(s) ({err})")


def container_bodies(utoc, game_dir=None, progress: Callable[[str], None] = lambda m: None,
                     over: Callable[[], bool] = lambda: False, problems: list[str] | None = None):
    """Package data of a UE5 container (``.utoc``/``.ucas``). Every package is read: their headers do not
    say whether they hold text."""
    from . import iostore

    with iostore.IoStore(utoc, game_dir) as io:
        chunks = io.packages()
        attempted = 0
        failed = 0
        first_error: Exception | None = None
        for i, chunk in enumerate(chunks):
            if over():
                break
            if i % 500 == 0:
                progress(f"Looking for text in the game's assets… {i:,} / {len(chunks):,}")
            attempted += 1
            try:
                data = io.read(chunk)
            except (ArchiveMissingCodecError, ArchiveMissingCompanionError):
                raise
            except Exception as exc:
                failed += 1
                if first_error is None:
                    first_error = exc
                continue
            yield io.names.get(chunk, f"package{chunk}"), data
        if attempted > 0 and failed == attempted and first_error is not None:
            if isinstance(first_error, ArchiveError):
                raise first_error
            raise ArchiveError(f"{io.path.name}: failed reading container packages ({first_error})") from None
        if 0 < failed < attempted and problems is not None and first_error is not None:
            err = (str(first_error) or type(first_error).__name__)[:200]
            problems.append(f"could not read {failed:,} of {attempted:,} container package(s) ({err})")


def extract(read: Callable[[str], bytes], names: list[str], culture: str = "en",
            progress: Callable[[str], None] = lambda m: None, over: Callable[[], bool] = lambda: False,
            problems: list[str] | None = None) -> bytes | None:
    """The document with every source-language text of an ordinary pak's assets, or ``None``."""
    return collect(pak_bodies(read, names, progress, over, problems=problems), culture)
