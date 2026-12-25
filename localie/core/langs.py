"""Target-language helpers: script detection, light stemming, punctuation checks."""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

from ..lang import (  # noqa: F401
    ALIASES,
    CLDR_PLURAL_ORDER,
    PROFILES as LANGUAGES,
    Language,
    all_profiles,
    categories_for_nplurals,
    get,
    primary_plural_text,
    target_languages,
)

# Precomputed Unicode general categories Mn (Nonspacing_Mark) and Mc (Spacing_Mark)
# across all Unicode planes so module import avoids scanning all 1,114,112 code points.
_COMBINING_MARKS = (
    "\u0300-\u036f\u0483-\u0487\u0591-\u05bd\u05bf\u05c1-\u05c2\u05c4-\u05c5\u05c7\u0610-\u061a"
    "\u064b-\u065f\u0670\u06d6-\u06dc\u06df-\u06e4\u06e7-\u06e8\u06ea-\u06ed\u0711\u0730-\u074a"
    "\u07a6-\u07b0\u07eb-\u07f3\u07fd\u0816-\u0819\u081b-\u0823\u0825-\u0827\u0829-\u082d"
    "\u0859-\u085b\u0898-\u089f\u08ca-\u08e1\u08e3-\u0903\u093a-\u093c\u093e-\u094f\u0951-\u0957"
    "\u0962-\u0963\u0981-\u0983\u09bc\u09be-\u09c4\u09c7-\u09c8\u09cb-\u09cd\u09d7\u09e2-\u09e3\u09fe"
    "\u0a01-\u0a03\u0a3c\u0a3e-\u0a42\u0a47-\u0a48\u0a4b-\u0a4d\u0a51\u0a70-\u0a71\u0a75\u0a81-\u0a83"
    "\u0abc\u0abe-\u0ac5\u0ac7-\u0ac9\u0acb-\u0acd\u0ae2-\u0ae3\u0afa-\u0aff\u0b01-\u0b03\u0b3c"
    "\u0b3e-\u0b44\u0b47-\u0b48\u0b4b-\u0b4d\u0b55-\u0b57\u0b62-\u0b63\u0b82\u0bbe-\u0bc2"
    "\u0bc6-\u0bc8\u0bca-\u0bcd\u0bd7\u0c00-\u0c04\u0c3c\u0c3e-\u0c44\u0c46-\u0c48\u0c4a-\u0c4d"
    "\u0c55-\u0c56\u0c62-\u0c63\u0c81-\u0c83\u0cbc\u0cbe-\u0cc4\u0cc6-\u0cc8\u0cca-\u0ccd"
    "\u0cd5-\u0cd6\u0ce2-\u0ce3\u0cf3\u0d00-\u0d03\u0d3b-\u0d3c\u0d3e-\u0d44\u0d46-\u0d48"
    "\u0d4a-\u0d4d\u0d57\u0d62-\u0d63\u0d81-\u0d83\u0dca\u0dcf-\u0dd4\u0dd6\u0dd8-\u0ddf\u0df2-\u0df3"
    "\u0e31\u0e34-\u0e3a\u0e47-\u0e4e\u0eb1\u0eb4-\u0ebc\u0ec8-\u0ece\u0f18-\u0f19\u0f35\u0f37\u0f39"
    "\u0f3e-\u0f3f\u0f71-\u0f84\u0f86-\u0f87\u0f8d-\u0f97\u0f99-\u0fbc\u0fc6\u102b-\u103e"
    "\u1056-\u1059\u105e-\u1060\u1062-\u1064\u1067-\u106d\u1071-\u1074\u1082-\u108d\u108f"
    "\u109a-\u109d\u135d-\u135f\u1712-\u1715\u1732-\u1734\u1752-\u1753\u1772-\u1773\u17b4-\u17d3"
    "\u17dd\u180b-\u180d\u180f\u1885-\u1886\u18a9\u1920-\u192b\u1930-\u193b\u1a17-\u1a1b\u1a55-\u1a5e"
    "\u1a60-\u1a7c\u1a7f\u1ab0-\u1abd\u1abf-\u1ace\u1b00-\u1b04\u1b34-\u1b44\u1b6b-\u1b73"
    "\u1b80-\u1b82\u1ba1-\u1bad\u1be6-\u1bf3\u1c24-\u1c37\u1cd0-\u1cd2\u1cd4-\u1ce8\u1ced\u1cf4"
    "\u1cf7-\u1cf9\u1dc0-\u1dff\u20d0-\u20dc\u20e1\u20e5-\u20f0\u2cef-\u2cf1\u2d7f\u2de0-\u2dff"
    "\u302a-\u302f\u3099-\u309a\ua66f\ua674-\ua67d\ua69e-\ua69f\ua6f0-\ua6f1\ua802\ua806\ua80b"
    "\ua823-\ua827\ua82c\ua880-\ua881\ua8b4-\ua8c5\ua8e0-\ua8f1\ua8ff\ua926-\ua92d\ua947-\ua953"
    "\ua980-\ua983\ua9b3-\ua9c0\ua9e5\uaa29-\uaa36\uaa43\uaa4c-\uaa4d\uaa7b-\uaa7d\uaab0\uaab2-\uaab4"
    "\uaab7-\uaab8\uaabe-\uaabf\uaac1\uaaeb-\uaaef\uaaf5-\uaaf6\uabe3-\uabea\uabec-\uabed\ufb1e"
    "\ufe00-\ufe0f\ufe20-\ufe2f\U000101fd\U000102e0\U00010376-\U0001037a\U00010a01-\U00010a03"
    "\U00010a05-\U00010a06\U00010a0c-\U00010a0f\U00010a38-\U00010a3a\U00010a3f\U00010ae5-\U00010ae6"
    "\U00010d24-\U00010d27\U00010eab-\U00010eac\U00010efd-\U00010eff\U00010f46-\U00010f50"
    "\U00010f82-\U00010f85\U00011000-\U00011002\U00011038-\U00011046\U00011070\U00011073-\U00011074"
    "\U0001107f-\U00011082\U000110b0-\U000110ba\U000110c2\U00011100-\U00011102\U00011127-\U00011134"
    "\U00011145-\U00011146\U00011173\U00011180-\U00011182\U000111b3-\U000111c0\U000111c9-\U000111cc"
    "\U000111ce-\U000111cf\U0001122c-\U00011237\U0001123e\U00011241\U000112df-\U000112ea"
    "\U00011300-\U00011303\U0001133b-\U0001133c\U0001133e-\U00011344\U00011347-\U00011348"
    "\U0001134b-\U0001134d\U00011357\U00011362-\U00011363\U00011366-\U0001136c\U00011370-\U00011374"
    "\U00011435-\U00011446\U0001145e\U000114b0-\U000114c3\U000115af-\U000115b5\U000115b8-\U000115c0"
    "\U000115dc-\U000115dd\U00011630-\U00011640\U000116ab-\U000116b7\U0001171d-\U0001172b"
    "\U0001182c-\U0001183a\U00011930-\U00011935\U00011937-\U00011938\U0001193b-\U0001193e\U00011940"
    "\U00011942-\U00011943\U000119d1-\U000119d7\U000119da-\U000119e0\U000119e4\U00011a01-\U00011a0a"
    "\U00011a33-\U00011a39\U00011a3b-\U00011a3e\U00011a47\U00011a51-\U00011a5b\U00011a8a-\U00011a99"
    "\U00011c2f-\U00011c36\U00011c38-\U00011c3f\U00011c92-\U00011ca7\U00011ca9-\U00011cb6"
    "\U00011d31-\U00011d36\U00011d3a\U00011d3c-\U00011d3d\U00011d3f-\U00011d45\U00011d47"
    "\U00011d8a-\U00011d8e\U00011d90-\U00011d91\U00011d93-\U00011d97\U00011ef3-\U00011ef6"
    "\U00011f00-\U00011f01\U00011f03\U00011f34-\U00011f3a\U00011f3e-\U00011f42\U00013440"
    "\U00013447-\U00013455\U00016af0-\U00016af4\U00016b30-\U00016b36\U00016f4f\U00016f51-\U00016f87"
    "\U00016f8f-\U00016f92\U00016fe4\U00016ff0-\U00016ff1\U0001bc9d-\U0001bc9e\U0001cf00-\U0001cf2d"
    "\U0001cf30-\U0001cf46\U0001d165-\U0001d169\U0001d16d-\U0001d172\U0001d17b-\U0001d182"
    "\U0001d185-\U0001d18b\U0001d1aa-\U0001d1ad\U0001d242-\U0001d244\U0001da00-\U0001da36"
    "\U0001da3b-\U0001da6c\U0001da75\U0001da84\U0001da9b-\U0001da9f\U0001daa1-\U0001daaf"
    "\U0001e000-\U0001e006\U0001e008-\U0001e018\U0001e01b-\U0001e021\U0001e023-\U0001e024"
    "\U0001e026-\U0001e02a\U0001e08f\U0001e130-\U0001e136\U0001e2ae\U0001e2ec-\U0001e2ef"
    "\U0001e4ec-\U0001e4ef\U0001e8d0-\U0001e8d6\U0001e944-\U0001e94a\U000e0100-\U000e01ef"
)
_WORD_PART = f"(?:[^\\W\\d_][{_COMBINING_MARKS}]*)+"
_TOKEN_PART = f"(?:[^\\W_][{_COMBINING_MARKS}]*)+"

_UNSEGMENTED_CLASS = (
    r"\u3040-\u309f\u30a0-\u30ff\u31f0-\u31ff\uff66-\uff9f"
    r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\u0e01-\u0e3a\u0e40-\u0e4e"
    r"\u0e81-\u0edf"
    r"\u1780-\u17dd"
)
_UNSEGMENTED_CHAR = re.compile(f"[{_UNSEGMENTED_CLASS}]")
_UNSEGMENTED_RUN = re.compile(f"[{_UNSEGMENTED_CLASS}]+")

LATIN_WORD = re.compile(r"\b[A-Za-z][A-Za-z'’]{2,}\b")
_ASCII_WORD = re.compile(r"[A-Za-z']+")


@lru_cache(maxsize=1)
def _word_pattern() -> re.Pattern:
    return re.compile(f"{_WORD_PART}(?:['\u2019]{_WORD_PART})?")


@lru_cache(maxsize=1)
def source_token_pattern() -> re.Pattern:
    """Shared Unicode word pattern keeping combining marks, digits, and internal apostrophes intact."""
    return re.compile(f"{_TOKEN_PART}(?:['\u2019]{_TOKEN_PART})*")


@lru_cache(maxsize=1)
def _natural_word_pattern() -> re.Pattern:
    return re.compile(f"^{_WORD_PART}(?:['\u2019-]{_WORD_PART})*$")


def has_unsegmented_script(text: str) -> bool:
    """True when ``text`` contains Han, Hiragana, Katakana, Thai, Khmer, or Lao characters."""
    return bool(text and _UNSEGMENTED_CHAR.search(text))


def source_tokens(text: str) -> list[str]:
    """Extract whole Unicode word tokens (letters, digits, combining marks, internal apostrophes)."""
    return source_token_pattern().findall(text or "")


def unsegmented_bigrams(text: str) -> list[str]:
    """Extract overlapping 2-character bigrams from unsegmented-script runs."""
    out: list[str] = []
    for run in _UNSEGMENTED_RUN.findall(text or ""):
        if len(run) >= 2:
            for i in range(len(run) - 1):
                out.append(run[i:i + 2])
    return out


def fuzzy_tokens(
    text: str,
    *,
    stopwords: set[str] | frozenset[str] = frozenset(),
    min_len: int = 3,
) -> set[str]:
    """Tokenize source text for fuzzy TM similarity across segmented and unsegmented scripts.

    Segmented scripts yield lowercased Unicode words (with English stopwords applied only to ASCII
    tokens); unsegmented-script runs (Han, Hiragana, Katakana, Thai, Khmer, Lao) yield overlapping
    character bigrams.
    """
    tokens: set[str] = set()
    for w in words(text or ""):
        if _UNSEGMENTED_CHAR.search(w):
            tokens.update(unsegmented_bigrams(w))
            rem = _UNSEGMENTED_RUN.sub(" ", w)
            if rem.strip():
                for part in words(rem):
                    lp = part.lower()
                    if len(lp) >= min_len and not (lp.isascii() and lp in stopwords):
                        tokens.add(lp)
        else:
            lw = w.lower()
            if len(lw) >= min_len and not (lw.isascii() and lw in stopwords):
                tokens.add(lw)
    return tokens


TM_ENGLISH_STOPWORDS: frozenset[str] = frozenset(
    (
        "the and you for are not but was has had her him his she its our out who how why can may all any too "
        "did don won now yet nor off "
        "that this with have from they them their there what when where which would could should about "
        "your yours been were will just like into than then only some more very also here want know "
        "above across after again against ain almost along already although always among amongst another "
        "anybody anyhow anyone anything anyway aren around away back because before behind being below "
        "beneath beside besides between beyond both certainly couldn didn does doesn doing done down during "
        "each either else enough even ever every everybody everyone everything except few fewer furthermore "
        "hadn hasn haven having hence hers herself himself however indeed inside instead isn itself least "
        "less let lets many maybe might moreover most much must myself near neither never nobody none "
        "nothing often once onto other others otherwise ours ourselves outside over own perhaps please "
        "quite rather really same self shall shouldn since somebody someone something sometimes soon still "
        "such surely theirs themselves therefore these they though through throughout till toward towards "
        "twice under unless until upon via wasn well weren whatever whenever whereas wherever whether "
        "while whilst whoever whom whose within without wouldn yourself yourselves"
    ).split()
)


def fts_query_terms(
    tokens: set[str] | list[str],
    *,
    ascii_stopwords: set[str] | frozenset[str] = frozenset(),
    max_terms: int = 10,
) -> list[str]:
    """Select and fold segmented-script tokens for FTS5 word-level queries."""
    folded: list[str] = []
    seen: set[str] = set()
    for w in sorted(tokens, key=lambda t: (-len(t), t)):
        if _UNSEGMENTED_CHAR.search(w):
            continue
        if w.isascii():
            if len(w) < 4 or w in ascii_stopwords:
                continue
        elif len(w) < 3:
            continue
        fw = fold(w)
        if fw and fw not in seen:
            seen.add(fw)
            folded.append(fw)
            if len(folded) >= max_terms:
                break
    return folded


def fts_conjunctive_query(terms: list[str], *, max_terms: int = 4, column: str = "source") -> str | None:
    """Build a selective FTS5 query intersecting pairs of the most informative terms."""
    core = terms[:max_terms]
    if len(core) < 2:
        return None
    pairs = [
        f'("{core[i]}" AND "{core[j]}")'
        for i in range(len(core))
        for j in range(i + 1, len(core))
    ]
    return f"{column} : (" + " OR ".join(pairs) + ")"


def fts_fallback_query(terms: list[str], *, max_terms: int = 2, column: str = "source") -> str | None:
    """Build a small bounded FTS5 probe over the most informative terms."""
    core = terms[:max_terms]
    if not core:
        return None
    if len(core) == 1:
        return f'{column} : "{core[0]}"'
    return f"{column} : (" + " OR ".join(f'"{w}"' for w in core) + ")"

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


@lru_cache(maxsize=64)
def _folded_suffixes(suffixes: tuple[str, ...]) -> tuple[str, ...]:
    if not suffixes:
        return ()
    folded = [fold(s) for s in suffixes]
    if all(a == b for a, b in zip(suffixes, folded)):
        return suffixes
    return tuple(sorted({fs for fs in folded if fs}, key=lambda s: (-len(s), s)))


@lru_cache(maxsize=64)
def _folded_suffix_set(suffixes: tuple[str, ...]) -> frozenset[str]:
    return frozenset(_folded_suffixes(suffixes))


@lru_cache(maxsize=64)
def _char_table(char_map_items: tuple[tuple[str, str], ...]) -> dict[int, str] | None:
    if not char_map_items:
        return None
    table: dict[int, str] = {}
    for src, dst in char_map_items:
        fsrc = fold(src)
        if len(fsrc) == 1:
            table[ord(fsrc)] = fold(dst)
    return table or None


@lru_cache(maxsize=64)
def _normalized_suffixes(
    suffixes: tuple[str, ...],
    char_map_items: tuple[tuple[str, str], ...],
) -> tuple[str, ...]:
    base = _folded_suffixes(suffixes)
    table = _char_table(char_map_items)
    if not base or not table:
        return base
    return tuple(sorted({s.translate(table) for s in base if s}, key=lambda s: (-len(s), s)))


@lru_cache(maxsize=64)
def _folded_prefixes(
    prefixes: tuple[str, ...],
    char_map_items: tuple[tuple[str, str], ...],
) -> tuple[str, ...]:
    if not prefixes:
        return ()
    table = _char_table(char_map_items)
    out = []
    for p in prefixes:
        fp = fold(p)
        if table:
            fp = fp.translate(table)
        if fp:
            out.append(fp)
    return tuple(sorted(set(out), key=lambda p: (-len(p), p)))


@lru_cache(maxsize=64)
def _folded_construct_endings(
    construct_endings: tuple[tuple[str, str], ...],
    char_map_items: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    if not construct_endings:
        return ()
    table = _char_table(char_map_items)
    out: list[tuple[str, str]] = []
    for src, dst in construct_endings:
        fsrc, fdst = fold(src), fold(dst)
        if table:
            fsrc, fdst = fsrc.translate(table), fdst.translate(table)
        if fsrc and fdst:
            out.append((fsrc, fdst))
    return tuple(out)


def _normalize_folded(
    w: str,
    char_map_items: tuple[tuple[str, str], ...],
    construct_endings: tuple[tuple[str, str], ...],
) -> str:
    table = _char_table(char_map_items)
    if table:
        w = w.translate(table)
    if construct_endings and len(w) >= 3:
        for src_end, dst_end in _folded_construct_endings(construct_endings, char_map_items):
            if w.endswith(src_end):
                w = w[: -len(src_end)] + dst_end
                break
    return w


def _stem_folded(w: str, suffixes: tuple[str, ...]) -> str:
    if len(w) <= 3:
        return w
    for suf in suffixes:
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)]
    return w


def stem(word: str, lang: Language) -> str:
    char_items = tuple(sorted(lang.char_map.items())) if lang.char_map else ()
    fw = _normalize_folded(fold(word), char_items, lang.construct_endings)
    return _stem_folded(fw, _normalized_suffixes(lang.suffixes, char_items))


def stem_variants(word: str, lang: Language) -> tuple[str, ...]:
    """Candidate stems for ``word`` after profile folding/normalization, suffix stripping, and conservative proclitic stripping."""
    char_items = tuple(sorted(lang.char_map.items())) if lang.char_map else ()
    sufs = _normalized_suffixes(lang.suffixes, char_items)
    base = _normalize_folded(fold(word), char_items, lang.construct_endings)
    base_stem = _stem_folded(base, sufs)
    if not lang.prefixes:
        return (base_stem,)
    variants: list[str] = [base_stem]
    seen: set[str] = {base_stem}
    for pref in _folded_prefixes(lang.prefixes, char_items):
        if base.startswith(pref) and len(base) - len(pref) >= 3:
            rem = base[len(pref):]
            st = _stem_folded(rem, sufs)
            if st not in seen:
                seen.add(st)
                variants.append(st)
    return tuple(variants)


@lru_cache(maxsize=64)
def _folded_stopwords(stopwords: frozenset[str]) -> frozenset[str]:
    return frozenset(fold(w) for w in stopwords)


def folded_stopwords(lang: Language) -> frozenset[str]:
    """Cached accent-folded stopwords for ``lang``."""
    return _folded_stopwords(lang.stopwords)


def words(text: str) -> list[str]:
    return _word_pattern().findall(text)


_ENGLISH_COMMON = frozenset("""the a an and or but of to in on at for with from by is are was were be been am i you he she
it we they me him her us them my your his its our their this that these those what who where when why how not no
do does did have has had will would can could should there here all some any just very so if then than as about
into out up down over again go come leave stop help look wait run kill take give get make see know want need think
tell say ask find let keep away back now yes well good bad fine more less one two time way thing man woman
i'm it's don't can't won't you're that's what's who's there's let's i'll i've isn't""".split())


def english_known_set(vocab: set[str] | frozenset[str] | None = None) -> frozenset[str]:
    """Precompute the combined English vocabulary set for repeated looks_like_english() calls."""
    return _ENGLISH_COMMON | vocab if vocab else _ENGLISH_COMMON


def source_known_set(
    source_lang: Language | None = None,
    vocab: set[str] | frozenset[str] | None = None,
) -> frozenset[str]:
    """Precompute the combined known-word set for repeated looks_like_source_prose() calls."""
    if source_lang is None or source_lang.code == "en":
        return english_known_set(vocab)
    base = source_lang.stopwords
    return base | vocab if vocab else base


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


def looks_like_source_prose(
    text: str,
    source_lang: Language | None = None,
    vocab: set[str] | frozenset[str] | None = None,
    *,
    known_set: set[str] | frozenset[str] | None = None,
) -> bool:
    """True for prose in ``source_lang``; False for key names, codes, and keep-as-is items."""
    if source_lang is None or source_lang.code == "en":
        return looks_like_english(text, vocab, known_set=known_set)
    if not text:
        return False
    if source_lang.script is not None:
        if not source_lang.script.search(text):
            return False
        if is_prose(text):
            return True
        return any(source_lang.script.search(w) for w in words(text))
    raw = words(text)
    if not raw:
        return False
    stop = source_lang.stopwords
    if known_set is None:
        known_set = source_known_set(source_lang, vocab)
    if not known_set:
        return is_prose(text)
    if len(raw) <= 2 and all(w[:1].isupper() for w in raw):
        return any(w.lower() in stop for w in raw) or all(w.lower() in known_set for w in raw)
    if not vocab:
        return any(w.lower() in stop for w in raw)
    considered = [w for w in raw if not (w[:1].isupper() and w.lower() not in known_set)]
    if not considered:
        return False
    return sum(w.lower() in known_set for w in considered) >= 0.6 * len(considered)


def is_english_word(word: str, vocab: set[str] | frozenset[str] | None = None) -> bool:
    w = word.lower()
    return w in _ENGLISH_COMMON or (vocab is None) or w in vocab


def is_source_word(
    word: str,
    source_lang: Language | None = None,
    vocab: set[str] | frozenset[str] | None = None,
    *,
    known_set: set[str] | frozenset[str] | None = None,
) -> bool:
    """True when ``word`` looks like an ordinary word in ``source_lang``."""
    if source_lang is None or source_lang.code == "en":
        return is_english_word(word, vocab)
    w = word.lower()
    if vocab is None:
        return True
    if known_set is not None:
        return w in known_set
    return w in source_lang.stopwords or w in vocab


def is_substantial_phrase(text: str) -> bool:
    """True when ``text`` is long enough to merit a 'kept' review warning (segmented or unsegmented)."""
    if not text:
        return False
    if len(text.split()) >= 3:
        return True
    if has_unsegmented_script(text):
        return is_prose(text) or len(_UNSEGMENTED_CHAR.findall(text)) >= 4
    return False


@lru_cache(maxsize=64)
def _parse_char_ranges(pattern: str) -> tuple[tuple[int, int], ...]:
    """Extract sorted (lo, hi) inclusive codepoint ranges from a simple ``[...]`` script pattern."""
    body = pattern.strip()
    if body.startswith("[") and body.endswith("]"):
        body = body[1:-1]
    tokens: list[int] = []
    i = 0
    n = len(body)
    ranges: list[tuple[int, int]] = []
    while i < n:
        if body[i] == "\\" and i + 1 < n:
            nxt = body[i + 1]
            if nxt == "u" and i + 6 <= n:
                ch = int(body[i + 2 : i + 6], 16)
                i += 6
            elif nxt == "U" and i + 10 <= n:
                ch = int(body[i + 2 : i + 10], 16)
                i += 10
            elif nxt == "x" and i + 4 <= n:
                ch = int(body[i + 2 : i + 4], 16)
                i += 4
            else:
                ch = ord(nxt)
                i += 2
        else:
            ch = ord(body[i])
            i += 1
        if tokens and tokens[-1] == -1:
            tokens.pop()
            lo = tokens.pop()
            ranges.append((lo, ch))
        elif i < n and body[i] == "-" and i + 1 < n:
            tokens.append(ch)
            tokens.append(-1)
            i += 1
        else:
            ranges.append((ch, ch))
    return tuple(sorted(ranges))


@lru_cache(maxsize=128)
def _ranges_overlap(pat_a: str, pat_b: str) -> bool:
    if pat_a == pat_b:
        return True
    ra = _parse_char_ranges(pat_a)
    rb = _parse_char_ranges(pat_b)
    for a0, a1 in ra:
        for b0, b1 in rb:
            if a0 <= b1 and b0 <= a1:
                return True
    return False


def scripts_overlap(src_lang: Language, tgt_lang: Language) -> bool:
    """True when ``src_lang`` and ``tgt_lang`` share the same or overlapping script."""
    if src_lang.script is None and tgt_lang.script is None:
        return True
    if src_lang.script is None or tgt_lang.script is None:
        return False
    return _ranges_overlap(src_lang.script.pattern, tgt_lang.script.pattern)


@lru_cache(maxsize=128)
def _exclusive_script_pattern(pat_a: str, pat_b: str) -> re.Pattern | None:
    """Regex matching codepoints in ``pat_a`` that are absent from ``pat_b``, or None if empty."""
    ra = list(_parse_char_ranges(pat_a))
    rb = _parse_char_ranges(pat_b)
    rem: list[tuple[int, int]] = []
    for a0, a1 in ra:
        segs = [(a0, a1)]
        for b0, b1 in rb:
            nxt: list[tuple[int, int]] = []
            for s0, s1 in segs:
                if b1 < s0 or b0 > s1:
                    nxt.append((s0, s1))
                else:
                    if s0 < b0:
                        nxt.append((s0, b0 - 1))
                    if b1 < s1:
                        nxt.append((b1 + 1, s1))
            segs = nxt
        rem.extend(segs)
    if not rem:
        return None
    parts = [
        f"\\u{lo:04x}" if lo == hi else f"\\u{lo:04x}-\\u{hi:04x}"
        for lo, hi in rem
    ]
    return re.compile("[" + "".join(parts) + "]")


def exclusive_script_pattern(lang: Language, other: Language) -> re.Pattern | None:
    """Regex matching script characters of ``lang`` not present in ``other.script``."""
    if lang.script is None:
        return None
    if other.script is None:
        return lang.script
    return _exclusive_script_pattern(lang.script.pattern, other.script.pattern)


_SAME_SCRIPT_MARKERS: dict[str, str] = {
    "uk": "іїєґ",
    "ru": "ыэъё",
    "bg": "ъ",
    "sr": "ђјљњћџ",
}


def unique_script_chars(lang: Language, other: Language) -> frozenset[str]:
    """Lowercase letters distinctive to ``lang`` relative to a same-script ``other`` language."""
    own = set(_SAME_SCRIPT_MARKERS.get(lang.code, ""))
    if not own:
        return frozenset()
    return frozenset(own - set(_SAME_SCRIPT_MARKERS.get(other.code, "")))


_LATIN = "A-Za-zÀ-ÖØ-öø-ÿ"


@lru_cache(maxsize=32)
def _mixed_script_pattern(script_pattern: str) -> re.Pattern:
    cls = script_pattern.strip("[]")
    word_ch = f"\\w{_COMBINING_MARKS}"
    return re.compile(
        f"(?<![{word_ch}])[{word_ch}]*"
        f"(?:[{_LATIN}][{_COMBINING_MARKS}]*[{cls}]|[{cls}][{_COMBINING_MARKS}]*[{_LATIN}])"
        f"[{word_ch}]*"
    )


def mixed_script_pattern(lang: Language) -> re.Pattern | None:
    """Cached compiled regex for mixed-script words for ``lang``, or None for Latin-script targets."""
    if lang.script is None:
        return None
    return _mixed_script_pattern(lang.script.pattern)


@lru_cache(maxsize=32)
def _latin_suffix_pattern(script_pattern: str) -> re.Pattern:
    cls = script_pattern.strip("[]")
    return re.compile(
        f"^([{_LATIN}][{_LATIN}{_COMBINING_MARKS}]*)([{cls}][{cls}{_COMBINING_MARKS}]*)$"
    )


def _is_allowed_latin_suffix_token(
    token: str,
    lang: Language,
    allowed_lower: frozenset[str],
    suffix_set: frozenset[str],
    split_pat: re.Pattern,
) -> bool:
    m = split_pat.match(token)
    if not m:
        return False
    prefix, suffix = m.group(1), m.group(2)
    if fold(suffix) not in suffix_set:
        return False
    if prefix.lower() in allowed_lower:
        return True
    if len(fold(prefix)) < 2:
        return False
    return prefix.isupper() or (prefix[0].isupper() and prefix[1:].islower())


def mixed_script_words(
    text: str,
    lang: Language,
    allow_latin: set[str] | frozenset[str] | None = None,
    *,
    pattern: re.Pattern | None = None,
) -> list[str]:
    """Words that mix Latin letters with the target script ("κρεèche"): broken, never intended."""
    if not text:
        return []
    pat = pattern if pattern is not None else mixed_script_pattern(lang)
    if pat is None:
        return []
    found = pat.findall(text)
    if not found or not lang.allow_latin_suffixes or lang.script is None or not lang.suffixes:
        return found
    allowed_lower = (
        frozenset(w.lower() for a in allow_latin for w in words(a))
        if allow_latin
        else frozenset()
    )
    suffix_set = _folded_suffix_set(lang.suffixes)
    split_pat = _latin_suffix_pattern(lang.script.pattern)
    return [
        tok for tok in found
        if not _is_allowed_latin_suffix_token(tok, lang, allowed_lower, suffix_set, split_pat)
    ]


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


def _is_natural_spoken_word(token: str) -> bool:
    core = token.lstrip(_OPEN_TRIM).rstrip(_CLOSE_TRIM)
    m = _SPOKEN_END.search(core)
    if not m:
        return False
    stem = core[:m.start()]
    if not stem or not _natural_word_pattern().match(stem):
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


def __getattr__(name: str):
    if name == "_WORD":
        return _word_pattern()
    if name == "_NATURAL_WORD":
        return _natural_word_pattern()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

