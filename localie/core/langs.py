"""Target-language helpers: script detection, light stemming, punctuation checks."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

LATIN_WORD = re.compile(r"\b[A-Za-z][A-Za-z'’]{2,}\b")


@dataclass
class Language:
    code: str
    name: str
    script: re.Pattern | None          # None = Latin-script target
    suffixes: tuple[str, ...] = ()
    punctuation_checks: list[tuple[re.Pattern, str]] = field(default_factory=list)
    spaced: bool = True
    min_ratio: float = 0.35
    max_ratio: float = 2.8
    name_max_ratio: float = 2.2
    stopwords: frozenset[str] = frozenset()
    min_term_len: int = 3


_KEEP_MN = {"\u3099", "\u309a"}  # Japanese combining dakuten and handakuten


def fold(text: str) -> str:
    """Lowercase and strip accents (ά -> α), final sigma -> σ; preserve Japanese voicing marks."""
    nfd = unicodedata.normalize("NFD", text.lower())
    cleaned = "".join(c for c in nfd if unicodedata.category(c) != "Mn" or c in _KEEP_MN)
    return unicodedata.normalize("NFC", cleaned).replace("ς", "σ")


GREEK_SUFFIXES = tuple(sorted({  # compared with folded words, where the final ς is σ
    s.replace("ς", "σ") for s in (
        "ουμε", "ετε", "ουν", "ουσα", "ουσαν", "ησα", "ησε", "ησαν", "ηκε", "ηκαν", "ομαι", "εσαι", "εται",
        "ομαστε", "οντουσαν", "ονται", "ωντας", "οντας", "μενος", "μενη", "μενο", "μενοι", "μενες", "μενα",
        "ματος", "ματα", "ματων", "ιου", "ιων", "ιες", "εις", "εως", "ους", "ων", "ος", "ου", "ον", "ες",
        "ας", "ης", "ις", "υς", "ει", "αν", "ια", "οι", "αι", "η", "ο", "ι", "ε", "α", "σ", "ω", "υ")
}, key=len, reverse=True))

GREEK_STOPWORDS = frozenset(fold(w) for w in (
    "ο", "η", "το", "οι", "τα", "του", "της", "των", "τον", "την", "τους", "τις", "και", "στο", "στη", "στην",
    "στον", "στα", "στις", "στους", "από", "για", "με", "σε", "ένα", "μια", "ενός", "μιας"))

LANGUAGES: dict[str, Language] = {
    "el": Language(
        "el", "Greek", re.compile(r"[Ͱ-Ͽἀ-῿]"), GREEK_SUFFIXES,
        [
            (re.compile(r"\?"), "uses the Latin question mark '?'; Greek uses ';'"),
        ],
        stopwords=GREEK_STOPWORDS,
    ),
    "ru": Language("ru", "Russian", re.compile(r"[Ѐ-ӿ]")),
    "uk": Language("uk", "Ukrainian", re.compile(r"[Ѐ-ӿ]")),
    "ja": Language(
        "ja", "Japanese", re.compile(r"[぀-ヿ一-鿿]"),
        spaced=False, min_ratio=0.20, max_ratio=1.8, name_max_ratio=1.6, min_term_len=1,
    ),
    "zh": Language(
        "zh", "Chinese", re.compile(r"[一-鿿]"),
        spaced=False, min_ratio=0.15, max_ratio=1.5, name_max_ratio=1.4, min_term_len=1,
    ),
    "ko": Language("ko", "Korean", re.compile(r"[가-힯]")),
}


def get(code: str, name: str = "") -> Language:
    return LANGUAGES.get((code or "").lower()) or Language(code, name or code, None)


def stem(word: str, lang: Language) -> str:
    w = fold(word)
    if len(w) <= 3:
        return w
    for suf in lang.suffixes:
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)]
    return w


def words(text: str) -> list[str]:
    return re.findall(r"[^\W\d_]+(?:['’][^\W\d_]+)?", text)


_ENGLISH_COMMON = set("""the a an and or but of to in on at for with from by is are was were be been am i you he she
it we they me him her us them my your his its our their this that these those what who where when why how not no
do does did have has had will would can could should there here all some any just very so if then than as about
into out up down over again go come leave stop help look wait run kill take give get make see know want need think
tell say ask find let keep away back now yes well good bad fine more less one two time way thing man woman
i'm it's don't can't won't you're that's what's who's there's let's i'll i've isn't""".split())


def looks_like_english(text: str, vocab: set[str] | None = None) -> bool:
    """True for English prose; False for key names, codes, names and foreign phrases that are kept as
    they are. ``vocab``: frequent words of the project's own source text (real English words are
    frequent there; incantations and invented languages are not)."""
    raw = re.findall(r"[A-Za-z']+", text)
    if not raw:
        return False
    known_set = _ENGLISH_COMMON | (vocab or set())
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


def is_english_word(word: str, vocab: set[str] | None = None) -> bool:
    w = word.lower()
    return w in _ENGLISH_COMMON or (vocab is None) or w in vocab


_LATIN = "A-Za-zÀ-ÖØ-öø-ÿ"


def mixed_script_words(text: str, lang: Language) -> list[str]:
    """Words that mix Latin letters with the target script ("κρεèche"): broken, never intended."""
    if lang.script is None or not lang.spaced:
        return []
    cls = lang.script.pattern.strip("[]")
    return re.findall(rf"\b\w*(?:[{_LATIN}][{cls}]|[{cls}][{_LATIN}])\w*", text or "")


def has_target_script(text: str, lang: Language) -> bool:
    return bool(lang.script and lang.script.search(text))
