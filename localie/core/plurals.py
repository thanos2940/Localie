"""Strings with plural forms ("%d apple" / "%d apples").

A unit keeps the source's plural in ``source_plural`` and its translation, one text per CLDR category
of the target language, as JSON in ``plural_forms``; ``target`` always holds the main form (see
``langs.primary_plural_text``). In batches and prompts all forms share one line, separated by ``¦``:
``12| %d apple ¦ %d apples`` is answered with one form per category of the target language.
"""
from __future__ import annotations

import json

from . import langs

MARK = "¦"
_JOIN = f" {MARK} "


def parse(raw: str | None) -> dict[str, str]:
    """The filled-in forms stored with a string ({} if there are none)."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in parsed.items() if v} if isinstance(parsed, dict) else {}


def dump(forms: dict[str, str] | None) -> str | None:
    return json.dumps(forms, ensure_ascii=False) if forms else None


def complete(forms: dict[str, str], lang) -> dict[str, str]:
    """``forms`` with every category of the language. A game must never show an empty plural form, so a
    missing one gets the closest that is there."""
    spare = (next((forms[c] for c in ("other", "many", "few") if forms.get(c)), None)
             or langs.primary_plural_text(forms, lang.plural_categories))
    return {**forms, **{c: spare for c in lang.plural_categories if not forms.get(c)}}


def _plural_of(unit) -> str:
    return (unit["source_plural"] if "source_plural" in unit.keys() else None) or ""


def source_line(unit) -> str:
    """A unit's source as batches and prompts show it."""
    plural = _plural_of(unit)
    return f"{unit['source']}{_JOIN}{plural}" if plural else unit["source"]


def target_line(unit, lang) -> str:
    """A unit's current translation in the same form."""
    if not _plural_of(unit) or not unit["target"]:
        return unit["target"] or ""
    forms = parse(unit["plural_forms"]) or {lang.primary_plural_category: unit["target"]}
    return join(forms, lang)


def join(forms: dict[str, str], lang) -> str:
    """All forms on one line ("" without any)."""
    if not forms:
        return ""
    full = complete(forms, lang)
    return _JOIN.join(full[c] for c in lang.plural_categories)


def note(unit, lang) -> str:
    """What a line with plural forms must be answered with ("" for every other line)."""
    if not _plural_of(unit):
        return ""
    wanted = _JOIN.join(f"{c} ({lang.plural_examples[c]})" if lang.plural_examples.get(c) else c
                        for c in lang.plural_categories)
    count = len(lang.plural_categories)
    return (f"plural forms: singular {MARK} plural — answer with one form, for every number" if count == 1 else
            f"plural forms: singular {MARK} plural — answer with {count} forms separated by {MARK}, for: {wanted}")


def split(text: str, lang) -> dict[str, str] | None:
    """An answered line as {category: text}; None unless it has exactly one text per category."""
    parts = [x.strip(" ") for x in text.split(MARK)]
    if len(parts) != len(lang.plural_categories) or not all(x.strip() for x in parts):
        return None
    return dict(zip(lang.plural_categories, parts))


def source_forms(unit, lang) -> dict[str, str]:
    """The source itself as plural forms, for a line that stays as it is."""
    return {c: unit["source"] if c == "one" else _plural_of(unit) for c in lang.plural_categories}


def check_forms(
    unit,
    forms: dict[str, str],
    validate,
    *,
    required: tuple[str, ...] | list[str] | None = None,
) -> list[dict]:
    """The issues of every form. ``validate(source, text)`` checks one text; a form is compared with the
    source text that has the same number of things, and accepted if it fits the other one (Russian "one"
    also covers 21, so it may need the number that the English singular leaves out).

    When ``required`` (e.g. ``lang.plural_categories``) is given, any missing or blank category is
    reported as a blocking ``plural`` error.
    """
    out: list[dict] = []
    req_cats = tuple(required) if required is not None else ()
    if req_cats:
        missing = [c for c in req_cats if not (forms.get(c) or "").strip()]
        if missing:
            out.append({
                "level": "error",
                "code": "plural",
                "msg": f"missing plural form(s): {', '.join(missing)}",
            })
    src_one = unit["source"]
    src_pl = _plural_of(unit) or src_one
    multi = len(forms) > 1 or len(req_cats) > 1
    seen: set[tuple] = set()
    for cat, text in forms.items():
        pair = (src_one, src_pl) if cat == "one" else (src_pl, src_one)
        found = validate(pair[0], text)
        if any(i["level"] == "error" for i in found):
            other = validate(pair[1], text)
            if not any(i["level"] == "error" for i in other):
                found = other
        for i in found:
            key = (cat, i["code"], i["msg"])
            if key not in seen:
                seen.add(key)
                out.append(dict(i, msg=f"{cat}: {i['msg']}") if multi else i)
    return out
