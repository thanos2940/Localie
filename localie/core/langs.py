"""Target-language helpers: script detection, light stemming, punctuation checks."""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

from ..lang import ALIASES, PROFILES as LANGUAGES, Language, all_profiles, get, target_languages  # noqa: F401

LATIN_WORD = re.compile(r"\b[A-Za-z][A-Za-z'’]{2,}\b")
_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?")
_ASCII_WORD = re.compile(r"[A-Za-z']+")

GREEK_SUFFIXES = get("el").suffixes


def _build_fold_table() -> dict[int, str]:
    table: dict[int, str] = {}
    for cp in range(0x0400):
        ch = chr(cp)
        nfd = unicodedata.normalize("NFD", ch.lower())
        folded = "".join(c for c in nfd if unicodedata.category(c) != "Mn").replace("ς", "σ")
        if folded != ch:
            table[cp] = folded
    return table


_FOLD_TABLE = _build_fold_table()
_NON_FAST_FOLD = re.compile(r"[^\x00-\u03ff\u2002-\u206f]")


def fold(text: str) -> str:
    """Lowercase and strip accents (ά -> α), final sigma -> σ."""
    if text.isascii():
        return text.lower()
    if not _NON_FAST_FOLD.search(text):
        return text.translate(_FOLD_TABLE)
    nfd = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in nfd if unicodedata.category(c) != "Mn").replace("ς", "σ")


def _stem_folded(w: str, suffixes: tuple[str, ...]) -> str:
    if len(w) <= 3:
        return w
    for suf in suffixes:
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)]
    return w


def stem(word: str, lang: Language) -> str:
    return _stem_folded(fold(word), lang.suffixes)


@lru_cache(maxsize=64)
def _folded_stopwords(stopwords: frozenset[str]) -> frozenset[str]:
    return frozenset(fold(w) for w in stopwords)


def folded_stopwords(lang: Language) -> frozenset[str]:
    """Cached accent-folded stopwords for ``lang``."""
    return _folded_stopwords(lang.stopwords)


def words(text: str) -> list[str]:
    return _WORD.findall(text)


_ENGLISH_COMMON = frozenset("""the a an and or but of to in on at for with from by is are was were be been am i you he she
it we they me him her us them my your his its our their this that these those what who where when why how not no
do does did have has had will would can could should there here all some any just very so if then than as about
into out up down over again go come leave stop help look wait run kill take give get make see know want need think
tell say ask find let keep away back now yes well good bad fine more less one two time way thing man woman
i'm it's don't can't won't you're that's what's who's there's let's i'll i've isn't""".split())


def english_known_set(vocab: set[str] | frozenset[str] | None = None) -> frozenset[str]:
    """Precompute the combined English vocabulary set for repeated looks_like_english() calls."""
    return _ENGLISH_COMMON | vocab if vocab else _ENGLISH_COMMON


def looks_like_english(
    text: str,
    vocab: set[str] | frozenset[str] | None = None,
    *,
    known_set: set[str] | frozenset[str] | None = None,
) -> bool:
    """True for English prose; False for key names, codes, names and foreign phrases that are kept as
    they are. ``vocab``: frequent words of the project's own source text (real English words are
    frequent there; incantations and invented languages are not)."""
    raw = _ASCII_WORD.findall(text)
    if not raw:
        return False
    if known_set is None:
        known_set = english_known_set(vocab)
    if len(raw) <= 2 and all(w[:1].isupper() for w in raw):
        # "Ctrl", "Xbox", "Numpad Enter", "Caedo!": names, keys, spells — but "Perhaps." and "Find Minsc." are English
        return any(w.lower() in _ENGLISH_COMMON for w in raw) or all(w.lower() in known_set for w in raw)
    if not vocab:
        return any(w.lower() in _ENGLISH_COMMON for w in raw)
    # set names aside (capitalised words the game's English does not use as ordinary words), then most of
    # the remaining words must be ordinary English. Latin and invented languages fail this ("Demerge in carne").
    considered = [w for w in raw if not (w[:1].isupper() and w.lower() not in known_set)]
    if not considered:
        return False
    return sum(w.lower() in known_set for w in considered) >= 0.6 * len(considered)


def is_english_word(word: str, vocab: set[str] | frozenset[str] | None = None) -> bool:
    w = word.lower()
    return w in _ENGLISH_COMMON or (vocab is None) or w in vocab


_LATIN = "A-Za-zÀ-ÖØ-öø-ÿ"


@lru_cache(maxsize=32)
def _mixed_script_pattern(script_pattern: str) -> re.Pattern:
    cls = script_pattern.strip("[]")
    return re.compile(rf"\b\w*(?:[{_LATIN}][{cls}]|[{cls}][{_LATIN}])\w*")


def mixed_script_pattern(lang: Language) -> re.Pattern | None:
    """Cached compiled regex for mixed-script words for ``lang``, or None for Latin-script targets."""
    if lang.script is None:
        return None
    return _mixed_script_pattern(lang.script.pattern)


def mixed_script_words(text: str, lang: Language) -> list[str]:
    """Words that mix Latin letters with the target script ("κρεèche"): broken, never intended."""
    pat = mixed_script_pattern(lang)
    return pat.findall(text or "") if pat is not None else []


def has_target_script(text: str, lang: Language) -> bool:
    return bool(lang.script and lang.script.search(text))


_SPACELESS_CHAR = re.compile(
    r"[\u3040-\u309f\u30a0-\u30ff\u31f0-\u31ff\uff66-\uff9f"
    r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\u0e01-\u0e3a\u0e40-\u0e4e"
    r"\u0e81-\u0edf"
    r"\u1780-\u17d3"
    r"\u1000-\u103f]"
)
_SPACELESS_STRONG_MARK = re.compile(r"[。！？…「」『』။។!?]")
_SPACELESS_CLAUSE_MARK = re.compile(r"[；、，]")
_SPACELESS_END_MARK = re.compile(r"[；：;:.\u104a]$")
_SENTENCE_END = re.compile(r"[.!?…:;,»”\"')\]。！？；：」』]$")
_OPEN_TRIM = "\"'([{¡¿«“‘"
_CLOSE_TRIM = "\"')]}»”’"
_SPOKEN_END = re.compile(r"[!?…]+$|\.+$")
_NATURAL_WORD = re.compile(r"^[^\W\d_]+(?:['’-][^\W\d_]+)*$")


def _is_natural_spoken_word(token: str) -> bool:
    core = token.lstrip(_OPEN_TRIM).rstrip(_CLOSE_TRIM)
    m = _SPOKEN_END.search(core)
    if not m:
        return False
    stem = core[:m.start()]
    if not stem or not _NATURAL_WORD.match(stem):
        return False
    if sum(1 for c in stem if unicodedata.category(c).startswith("L")) < 2:
        return False
    if stem.isupper() and stem != stem.lower():
        return False
    parts = re.split(r"['’-]", stem)
    if any(p[1:] != p[1:].lower() for p in parts if len(p) > 1):
        return False
    return True


def is_prose(text: str) -> bool:
    """A sentence or a spoken line in any script, not a UI label, constant, or code identifier."""
    t = (text or "").strip()
    if not t:
        return False
    spaceless = len(_SPACELESS_CHAR.findall(t))
    if spaceless:
        if (
            spaceless >= 10
            or (spaceless >= 1 and _SPACELESS_STRONG_MARK.search(t))
            or (spaceless >= 4 and _SPACELESS_CLAUSE_MARK.search(t))
            or (spaceless >= 2 and _SPACELESS_END_MARK.search(t))
        ):
            return True
    words = t.split()
    if len(words) >= 4 or (len(words) >= 2 and bool(_SENTENCE_END.search(t))):
        return True
    return len(words) == 1 and _is_natural_spoken_word(words[0])

