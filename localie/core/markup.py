"""Validation of a translation against its source: markup, completeness, script."""
from __future__ import annotations

import re
from collections import Counter
from functools import lru_cache

from . import langs

ERROR, WARNING = "error", "warning"


def issue(level: str, code: str, msg: str) -> dict:
    return {"level": level, "code": code, "msg": msg}


def tokens(text: str, protected: re.Pattern) -> list[str]:
    return protected.findall(text or "")


def _balanced(toks: list[str], openers: dict, closers: dict) -> bool:
    stack = []
    for t in toks:
        if t in openers:
            stack.append(openers[t])
        elif t in closers:
            if not stack or stack.pop() != closers[t]:
                return False
    return not stack


@lru_cache(maxsize=16)
def _empty_style_re(openers: tuple[tuple[str, str], ...],
                    closers: tuple[tuple[str, str], ...]) -> re.Pattern | None:
    by_kind: dict[str, tuple[list[str], list[str]]] = {}
    for tok, kind in openers:
        by_kind.setdefault(kind, ([], []))[0].append(re.escape(tok))
    for tok, kind in closers:
        if kind in by_kind:
            by_kind[kind][1].append(re.escape(tok))
    parts = [f"(?:{'|'.join(ops)})(\\s*)(?:{'|'.join(cls)})"
             for ops, cls in by_kind.values() if ops and cls]
    return re.compile("|".join(parts)) if parts else None


def _drop_empty_style(text: str, openers: dict, closers: dict) -> str:
    """Empty emphasis tags (e.g. '<i> </i>', '[i] [/i]', '{i} {/i}') carry nothing; translators may drop them."""
    out = text or ""
    if not openers or not closers:
        return out
    pat = _empty_style_re(tuple(openers.items()), tuple(closers.items()))
    return pat.sub(lambda m: m.group(m.lastindex), out) if pat else out


_HTML_ITALIC = re.compile(r"<i>(.*?)</i>", re.S | re.I)


def _style_pairs(toks: list[str], adapter) -> int:
    """Matched emphasis open/close pairs (stray unclosed tags in the original do not count)."""
    openers = getattr(adapter, "OPENERS", {})
    closers = getattr(adapter, "CLOSERS", {})
    stack, pairs = [], 0
    for t in toks:
        if t in openers:
            stack.append(openers[t])
        elif t in closers and stack and stack[-1] == closers[t]:
            stack.pop()
            pairs += 1
    return pairs


def strip_markup(text: str, protected: re.Pattern) -> str:
    return protected.sub(" ", text or "")


def format_issue(stored: str | None) -> dict:
    """Issue for a translation the game's file format cannot hold as written."""
    if stored is None:
        msg = "the game's file format cannot hold this text (the entry would be lost)"
    else:
        preview = stored.replace("\r\n", "\n").replace("\n", "\\n")[:120]
        msg = ("the game's file format cannot hold this text as written; it would be stored as “"
               + preview + "” — rewrite it without the characters that change")
    return issue(ERROR, "format", msg)


def validate(source: str, target: str, adapter, lang: langs.Language, kind: str = "",
             allow_latin: set[str] | None = None, vocab: set[str] | None = None,
             strict_breaks: bool = True) -> list[dict]:
    """Issues for one translated string. Errors block a submit; warnings are kept for QA.

    ``allow_latin``: words that may legitimately stay in Latin script (glossary keep-original terms).
    ``strict_breaks``: False for formats whose text may be re-wrapped (subtitles).
    """
    out: list[dict] = []
    t = (target or "").strip()
    if not t:
        return [issue(ERROR, "empty", "translation is empty")]
    protected = adapter.PROTECTED
    src_plain = strip_markup(source, protected)
    tgt_plain = strip_markup(target, protected)

    openers = getattr(adapter, "OPENERS", {})
    closers = getattr(adapter, "CLOSERS", {})
    style = set(openers) | set(closers)
    src_all = tokens(_drop_empty_style(source, openers, closers), protected)
    tgt_all = tokens(_drop_empty_style(target, openers, closers), protected)
    # tooltips, placeholders, variables and line breaks must match exactly
    src_toks = Counter(x for x in src_all if x not in style)
    tgt_toks = Counter(x for x in tgt_all if x not in style)
    balanced_fn = getattr(adapter, "balanced", None)
    is_balanced = balanced_fn if balanced_fn else (lambda toks: _balanced(toks, openers, closers))
    if src_toks != tgt_toks:
        missing = list((src_toks - tgt_toks).elements())
        extra = list((tgt_toks - src_toks).elements())
        parts = []
        if missing:
            parts.append("missing " + ", ".join(missing[:6]))
        if extra:
            parts.append("unexpected " + ", ".join(extra[:6]))
        out.append(issue(ERROR, "markup", "tags/placeholders differ from the source: " + "; ".join(parts)))
    elif is_balanced(src_all) and not is_balanced(tgt_all):
        out.append(issue(ERROR, "markup", "tags are in the wrong order (opened/closed incorrectly)"))
    # emphasis (<i>, <b>) may move or merge in another language; dropping all of it is an error
    src_style = Counter(x for x in src_all if x in style)
    tgt_style = Counter(x for x in tgt_all if x in style)
    if _style_pairs(src_all, adapter) and not tgt_style:
        out.append(issue(ERROR, "markup", "the original uses emphasis (" + ", ".join(sorted(set(src_style))) + "); keep it"))
    elif src_style != tgt_style and src_style:
        out.append(issue(WARNING, "emphasis", "emphasis (<i>/<b>) differs from the original — check it reads right"))

    # only line breaks inside the text count; a stray Enter at the start or end is trimmed on save
    src_breaks, tgt_breaks = source.strip("\r\n").count("\n"), target.strip("\r\n").count("\n")
    if src_breaks != tgt_breaks:
        level = ERROR if strict_breaks else WARNING
        out.append(issue(level, "newlines", f"source has {src_breaks} line breaks, translation has {tgt_breaks}"))

    src_has_letters = bool(re.search(r"[^\W\d_]", src_plain))
    kept_as_is = t == source.strip() and not langs.looks_like_english(src_plain, vocab)  # keys, spells, codes
    if kept_as_is and len(src_plain.split()) >= 3:  # safety net: a whole phrase left as it is gets a look
        out.append(issue(WARNING, "kept", "left unchanged — check that it should stay in the original language"))
    if src_has_letters and lang.script is not None and not kept_as_is:
        if not langs.has_target_script(tgt_plain, lang):
            out.append(issue(ERROR, "untranslated", f"no {lang.name} text — still in the source language"))
        else:
            allowed = {w.lower() for a in (allow_latin or ()) for w in langs.LATIN_WORD.findall(a)}
            leftovers = {w for w in langs.LATIN_WORD.findall(tgt_plain) if not w.isupper() and w.lower() not in allowed}
            src_words = {w.lower() for w in langs.LATIN_WORD.findall(src_plain)}
            # words the original sets in italics are foreign on purpose (incantations, other languages)
            italic_fn = getattr(adapter, "italic_segments", None)
            italic_segs = italic_fn(source) if italic_fn else _HTML_ITALIC.findall(source or "")
            italic = {w.lower() for seg in italic_segs for w in langs.LATIN_WORD.findall(seg)}
            copied = sorted(w for w in leftovers if w.lower() in src_words and w.lower() not in italic)
            # ordinary English words left in are untranslated; names, brands, keys and rare foreign words
            # (passwords, invented languages) are usually kept on purpose
            hard = [w for w in copied if w[:1].islower() and langs.is_english_word(w, vocab)]
            soft = [w for w in copied if w not in hard]
            other = sorted(w for w in leftovers if w.lower() not in src_words)
            if hard:
                out.append(issue(ERROR, "untranslated", "source words left untranslated: " + ", ".join(hard[:6])))
            if soft:
                out.append(issue(WARNING, "latin", "kept in Latin letters (check this is intended): " + ", ".join(soft[:6])))
            if other:
                out.append(issue(WARNING, "latin", "Latin-script words in the translation: " + ", ".join(other[:6])))
    elif src_has_letters and t == source.strip() and not kept_as_is and len(src_plain.split()) > 2:
        out.append(issue(ERROR, "untranslated", "translation is identical to the source"))

    mixed = langs.mixed_script_words(tgt_plain, lang)
    if mixed:
        out.append(issue(ERROR, "script", "letters of two alphabets mixed in a word: " + ", ".join(mixed[:4])))
    for pattern, msg in lang.punctuation_checks:
        if pattern.search(tgt_plain):
            out.append(issue(WARNING, "punctuation", msg))

    validate_extra = getattr(adapter, "validate_extra", None)
    if validate_extra:
        out.extend(validate_extra(source, target))

    ratio_limit = 2.2 if kind == "name" else 2.8
    if len(src_plain) >= 8 and len(tgt_plain) > ratio_limit * len(src_plain) + 15:
        out.append(issue(WARNING, "length", f"translation is {len(tgt_plain) / max(1, len(src_plain)):.1f}× longer than the source"))
    if kind != "book" and len(src_plain) >= 20 and len(tgt_plain) < 0.35 * len(src_plain):
        out.append(issue(WARNING, "length", "translation is much shorter than the source — something may be missing"))
    return out


def has_errors(issues: list[dict]) -> bool:
    return any(i["level"] == ERROR for i in issues)
