"""Data-driven language profiles: scripts, stopwords, stemming suffixes, punctuation, expansion."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

DATA_DIR = Path(__file__).with_name("data")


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
    spaced: bool = True
    min_ratio: float = 0.35
    max_ratio: float = 2.8
    name_max_ratio: float = 2.2
    min_term_len: int = 3


def _load_profile(path: Path) -> Language:
    raw = json.loads(path.read_text(encoding="utf-8"))
    script_src = raw.get("script")
    script = re.compile(script_src) if script_src else None
    suffixes = tuple(sorted({s.lower().replace("ς", "σ") for s in raw.get("suffixes", ())}, key=len, reverse=True))
    punct_checks = [(re.compile(pat), msg) for pat, msg in raw.get("punctuation_checks", ())]
    aliases = tuple(a.lower().replace("_", "-") for a in raw.get("aliases", ()))
    stopwords = frozenset(w.lower() for w in raw.get("stopwords", ()))
    question_marks = tuple(raw.get("question_marks") or ("?",))
    sentence_stops = tuple(raw.get("sentence_stops") or (".", "!", "?"))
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
        spaced=bool(raw.get("spaced", True)),
        min_ratio=float(raw.get("min_ratio", 0.35)),
        max_ratio=float(raw.get("max_ratio", 2.8)),
        name_max_ratio=float(raw.get("name_max_ratio", 2.2)),
        min_term_len=int(raw.get("min_term_len", 3)),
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
