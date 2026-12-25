"""Data-driven language profiles: scripts, stopwords, stemming suffixes, punctuation, expansion."""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

DATA_DIR = Path(__file__).with_name("data")


CLDR_PLURAL_ORDER: tuple[str, ...] = ("zero", "one", "two", "few", "many", "other")

DEFAULT_PLURAL_CATEGORIES: tuple[str, ...] = ("one", "other")
DEFAULT_PLURAL_EXAMPLES: dict[str, str] = {"one": "1", "other": "0, 2+"}
DEFAULT_PLURAL_FORMS_HEADER: str = "nplurals=2; plural=(n != 1);"


def primary_plural_text(
    forms: dict[str, str] | None,
    categories: tuple[str, ...] = DEFAULT_PLURAL_CATEGORIES,
) -> str:
    """Pick the primary display/search text from a CLDR plural forms map (`one` if present, else `other`)."""
    if not isinstance(forms, dict) or not forms:
        return ""
    if "one" in categories and forms.get("one"):
        return str(forms["one"])
    if "other" in categories and forms.get("other"):
        return str(forms["other"])
    for cat in categories:
        if forms.get(cat):
            return str(forms[cat])
    for val in forms.values():
        if val:
            return str(val)
    return ""


def categories_for_nplurals(n: int) -> tuple[str, ...]:
    """Fallback CLDR category order when only gettext `nplurals=N` is known."""
    mapping: dict[int, tuple[str, ...]] = {
        1: ("other",),
        2: ("one", "other"),
        3: ("one", "few", "other"),
        4: ("one", "few", "many", "other"),
        5: ("one", "two", "few", "many", "other"),
        6: ("zero", "one", "two", "few", "many", "other"),
    }
    if n in mapping:
        return mapping[n]
    if n <= 0:
        return DEFAULT_PLURAL_CATEGORIES
    base = list(CLDR_PLURAL_ORDER)
    while len(base) < n:
        base.append(f"form{len(base)}")
    return tuple(base[:n])


@dataclass
class Language:
    code: str
    name: str
    script: re.Pattern | None = None          # None = Latin-script target
    suffixes: tuple[str, ...] = ()
    punctuation_checks: list[tuple[re.Pattern, str]] = field(default_factory=list)
    aliases: tuple[str, ...] = ()
    stopwords: frozenset[str] = frozenset()
    question_marks: tuple[str, ...] = ("?",)
    sentence_stops: tuple[str, ...] = (".", "!", "?")
    cased: bool = True
    expansion: float = 1.0
    allow_latin_suffixes: bool = False
    plural_categories: tuple[str, ...] = DEFAULT_PLURAL_CATEGORIES
    plural_examples: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_PLURAL_EXAMPLES))
    plural_forms_header: str = DEFAULT_PLURAL_FORMS_HEADER
    uses_sentence_periods: bool = True
    capitalizes_nouns: bool = False
    prefixes: tuple[str, ...] = ()
    definite_articles: tuple[str, ...] = ()
    char_map: dict[str, str] = field(default_factory=dict)
    construct_endings: tuple[tuple[str, str], ...] = ()

    @property
    def primary_plural_category(self) -> str:
        if "one" in self.plural_categories:
            return "one"
        if "other" in self.plural_categories:
            return "other"
        return self.plural_categories[0] if self.plural_categories else "other"

    def plural_defs(self) -> list[dict[str, str]]:
        return [
            {"category": cat, "example": self.plural_examples.get(cat, "")}
            for cat in self.plural_categories
        ]


def _fold(text: str) -> str:
    nfd = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in nfd if unicodedata.category(c) != "Mn").replace("ς", "σ")


def _load_profile(path: Path) -> Language:
    raw = json.loads(path.read_text(encoding="utf-8"))
    script_src = raw.get("script")
    script = re.compile(script_src) if script_src else None
    suffixes = tuple(
        sorted(
            {fs for s in raw.get("suffixes", ()) if (fs := _fold(s))},
            key=lambda s: (-len(s), s),
        )
    )
    prefixes = tuple(
        sorted(
            {fp for p in raw.get("prefixes", ()) if (fp := _fold(p))},
            key=lambda p: (-len(p), p),
        )
    )
    definite_articles = tuple(
        sorted(
            {fa for a in raw.get("definite_articles", ()) if (fa := _fold(a))},
            key=lambda a: (-len(a), a),
        )
    )
    raw_char_map = raw.get("char_map")
    char_map = (
        {_fold(str(k)): _fold(str(v)) for k, v in raw_char_map.items() if _fold(str(k))}
        if isinstance(raw_char_map, dict)
        else {}
    )
    construct_endings = tuple(
        (fk, fv)
        for pair in raw.get("construct_endings", ())
        if isinstance(pair, (list, tuple)) and len(pair) == 2
        and (fk := _fold(str(pair[0]))) and (fv := _fold(str(pair[1])))
    )
    punct_checks = [(re.compile(pat), msg) for pat, msg in raw.get("punctuation_checks", ())]
    aliases = tuple(a.lower().replace("_", "-") for a in raw.get("aliases", ()))
    stopwords = frozenset(w.lower() for w in raw.get("stopwords", ()))
    question_marks = tuple(raw.get("question_marks") or ("?",))
    sentence_stops = tuple(raw.get("sentence_stops") or (".", "!", "?"))
    plural_categories = tuple(raw.get("plural_categories") or DEFAULT_PLURAL_CATEGORIES)
    raw_examples = raw.get("plural_examples")
    plural_examples = (
        {str(k): str(v) for k, v in raw_examples.items()}
        if isinstance(raw_examples, dict)
        else {cat: DEFAULT_PLURAL_EXAMPLES.get(cat, "") for cat in plural_categories}
    )
    plural_forms_header = str(raw.get("plural_forms_header") or DEFAULT_PLURAL_FORMS_HEADER)
    return Language(
        code=raw["code"].lower(),
        name=raw["name"],
        script=script,
        suffixes=suffixes,
        punctuation_checks=punct_checks,
        aliases=aliases,
        stopwords=stopwords,
        question_marks=question_marks,
        sentence_stops=sentence_stops,
        cased=bool(raw.get("cased", True)),
        expansion=float(raw.get("expansion", 1.0)),
        allow_latin_suffixes=bool(raw.get("allow_latin_suffixes", False)),
        plural_categories=plural_categories,
        plural_examples=plural_examples,
        plural_forms_header=plural_forms_header,
        uses_sentence_periods=bool(raw.get("uses_sentence_periods", True)),
        capitalizes_nouns=bool(raw.get("capitalizes_nouns", False)),
        prefixes=prefixes,
        definite_articles=definite_articles,
        char_map=char_map,
        construct_endings=construct_endings,
    )


def _load_all() -> tuple[dict[str, Language], dict[str, str]]:
    profiles: dict[str, Language] = {}
    aliases: dict[str, str] = {}
    if DATA_DIR.is_dir():
        for path in sorted(DATA_DIR.glob("*.json")):
            prof = _load_profile(path)
            profiles[prof.code] = prof
            for alias in prof.aliases:
                aliases.setdefault(alias, prof.code)
    return profiles, aliases


PROFILES, ALIASES = _load_all()


def get(code: str, name: str = "") -> Language:
    """Resolve a language code (canonical, alias, or BCP-47 base-code fallback) to its Language profile."""
    norm = (code or "").strip().lower().replace("_", "-")
    if norm in PROFILES:
        return PROFILES[norm]
    if norm in ALIASES:
        return PROFILES[ALIASES[norm]]
    if "-" in norm:
        base = norm.split("-", 1)[0]
        if base in PROFILES:
            return PROFILES[base]
        if base in ALIASES:
            return PROFILES[ALIASES[base]]
    return Language(code, name or code, None)


def all_profiles() -> dict[str, Language]:
    return dict(PROFILES)


def target_languages() -> list[tuple[str, str]]:
    """Ordered (code, name) list for the GUI selector (Greek first as default, then alphabetical)."""
    items = []
    if "el" in PROFILES:
        items.append(("el", PROFILES["el"].name))
    for code, prof in sorted(PROFILES.items(), key=lambda kv: kv[1].name):
        if code not in ("el", "en"):
            items.append((code, prof.name))
    return items
