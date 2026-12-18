"""Data-driven language profiles: scripts, stopwords, stemming suffixes, punctuation, expansion."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

DATA_DIR = Path(__file__).with_name("data")
DEFAULT_LENGTH_BAND: tuple[float, float] = (0.5, 2.6)
_LENGTH_BANDS: dict[str, tuple[float, float]] = {
    "ja": (0.2, 1.8),
    "zh": (0.18, 1.5),
    "zh-hans": (0.18, 1.5),
    "zh-hant": (0.18, 1.5),
    "ko": (0.22, 1.8),
}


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
    length_band: tuple[float, float] = DEFAULT_LENGTH_BAND


def _load_profile(path: Path) -> Language:
    raw = json.loads(path.read_text(encoding="utf-8"))
    code = raw["code"].lower()
    script_src = raw.get("script")
    script = re.compile(script_src) if script_src else None
    suffixes = tuple(sorted({s.lower().replace("ς", "σ") for s in raw.get("suffixes", ())}, key=len, reverse=True))
    punct_checks = [(re.compile(pat), msg) for pat, msg in raw.get("punctuation_checks", ())]
    aliases = tuple(a.lower().replace("_", "-") for a in raw.get("aliases", ()))
    stopwords = frozenset(w.lower() for w in raw.get("stopwords", ()))
    question_marks = tuple(raw.get("question_marks") or ("?",))
    sentence_stops = tuple(raw.get("sentence_stops") or (".", "!", "?"))
    raw_band = raw.get("length_band")
    length_band = (
        (float(raw_band[0]), float(raw_band[1]))
        if isinstance(raw_band, (list, tuple)) and len(raw_band) == 2
        else _LENGTH_BANDS.get(code, DEFAULT_LENGTH_BAND)
    )
    return Language(
        code=code,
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
        length_band=length_band,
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
