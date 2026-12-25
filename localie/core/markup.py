"""Validation of a translation against its source: markup, completeness, script."""
from __future__ import annotations

import inspect
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache

from . import langs

ERROR, WARNING = "error", "warning"
_LSTAG_INNER = re.compile(r"<LSTag\b[^>]*[^/]>(.*?)</LSTag>")
_LETTER = re.compile(r"[^\W\d_]")
_LATIN_LETTER = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]")
_LATIN_WORD_EXT = re.compile(r"\b[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'’]{2,}\b")
_ITALIC = re.compile(r"<i>(.*?)</i>", re.S | re.I)
_BIDI_CONTROL = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
_BIDI_EMBED_OPEN = frozenset("\u202a\u202b\u202d\u202e")
_BIDI_EMBED_CLOSE = "\u202c"
_BIDI_ISO_OPEN = frozenset("\u2066\u2067\u2068")
_BIDI_ISO_CLOSE = "\u2069"


def _unbalanced_bidi(text: str) -> str | None:
    """Return a diagnostic message when Unicode BiDi embeddings/overrides/isolates are unbalanced."""
    if not text or not _BIDI_CONTROL.search(text):
        return None
    for line in text.splitlines():
        if not _BIDI_CONTROL.search(line):
            continue
        stack: list[str] = []
        for ch in line:
            if ch in _BIDI_EMBED_OPEN:
                stack.append("pdf")
            elif ch in _BIDI_ISO_OPEN:
                stack.append("pdi")
            elif ch == _BIDI_EMBED_CLOSE:
                if not stack or stack[-1] != "pdf":
                    return "unpaired BiDi Pop Directional Formatting (U+202C)"
                stack.pop()
            elif ch == _BIDI_ISO_CLOSE:
                if not stack or stack[-1] != "pdi":
                    return "unpaired BiDi Pop Directional Isolate (U+2069)"
                stack.pop()
        if stack:
            kind = "isolate (missing U+2069)" if stack[-1] == "pdi" else "override/embedding (missing U+202C)"
            return f"unclosed BiDi directional {kind}"
    return None


@lru_cache(maxsize=64)
def _cached_style(openers: tuple[str, ...], closers: tuple[str, ...]) -> frozenset[str]:
    return frozenset(openers) | frozenset(c for c in closers if c != "</LSTag>")


def _style_tags(adapter) -> frozenset[str]:
    return _cached_style(tuple(getattr(adapter, "OPENERS", ())), tuple(getattr(adapter, "CLOSERS", ())))


@dataclass(slots=True)
class ValidationContext:
    """Precomputed validator state reused across units during a QA sweep."""

    adapter: object
    lang: langs.Language
    style: frozenset[str]
    allowed_latin: frozenset[str]
    vocab: set[str] | frozenset[str] | None
    known_set: frozenset[str]
    mixed_pattern: re.Pattern | None
    source_lang: langs.Language | None = None
    scripts_overlap: bool = False
    src_only_script: re.Pattern | None = None
    src_stop: frozenset[str] = frozenset()
    src_only: frozenset[str] = frozenset()
    tgt_only: frozenset[str] = frozenset()


def context(
    adapter,
    lang: langs.Language,
    allow_latin: set[str] | None = None,
    vocab: set[str] | None = None,
    source_lang: langs.Language | None = None,
) -> ValidationContext:
    """Precompute reusable style, allowlist, source vocabulary, stopwords, and script patterns."""
    src_lang = source_lang if source_lang is not None else langs.get("en")
    allowed = frozenset(w.lower() for a in (allow_latin or ()) for w in langs.words(a))
    overlap = langs.scripts_overlap(src_lang, lang)
    src_only_script = langs.exclusive_script_pattern(src_lang, lang)
    if overlap and src_lang.code != lang.code:
        src_stop = src_lang.stopwords
        tgt_stop = lang.stopwords
        src_only = src_stop - tgt_stop
        tgt_only = tgt_stop - src_stop
    else:
        src_stop = frozenset()
        src_only = frozenset()
        tgt_only = frozenset()
    return ValidationContext(
        adapter=adapter,
        lang=lang,
        style=_style_tags(adapter),
        allowed_latin=allowed,
        vocab=vocab,
        known_set=langs.source_known_set(src_lang, vocab),
        mixed_pattern=langs.mixed_script_pattern(lang),
        source_lang=src_lang,
        scripts_overlap=overlap,
        src_only_script=src_only_script,
        src_stop=src_stop,
        src_only=src_only,
        tgt_only=tgt_only,
    )


def issue(level: str, code: str, msg: str) -> dict:
    return {"level": level, "code": code, "msg": msg}


def tokens(text: str, protected: re.Pattern) -> list[str]:
    return protected.findall(text or "")


def _balanced(toks: list[str], openers: dict, closers: dict) -> bool:
    stack = []
    for t in toks:
        if t.startswith("<LSTag") and not t.endswith("/>"):
            stack.append("LSTag")
        elif t in openers:
            stack.append(openers[t])
        elif t in closers:
            if not stack or stack.pop() != closers[t]:
                return False
    return not stack


_EMPTY_STYLE = re.compile(r"<(i|b|hl|I|B)>(\s*)</\1>")


def _drop_empty_style(text: str) -> str:
    """'<i> </i>' carries nothing; translators may drop it."""
    if not text or "<" not in text:
        return text or ""
    return _EMPTY_STYLE.sub(r"\2", text)


def _style_pairs(toks: list[str], adapter) -> int:
    """Matched emphasis open/close pairs (stray unclosed tags in the original do not count)."""
    stack, pairs = [], 0
    for t in toks:
        if t in adapter.OPENERS:
            stack.append(adapter.OPENERS[t])
        elif t in adapter.CLOSERS and adapter.CLOSERS[t] != "LSTag" and stack and stack[-1] == adapter.CLOSERS[t]:
            stack.pop()
            pairs += 1
    return pairs


@lru_cache(maxsize=64)
def _accepts_uid(fn) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if "uid" in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _protected_for(adapter, uid: str | None = None) -> re.Pattern:
    if uid is not None:
        fn = getattr(adapter, "protected_for", None)
        if fn is not None:
            return fn(uid)
    return adapter.PROTECTED


def strip_markup(text: str, protected: re.Pattern | None = None, adapter=None, uid: str | None = None) -> str:
    raw = text or ""
    if adapter is not None:
        extract = getattr(adapter, "extract_translatable", None)
        if extract is not None:
            if uid is not None and _accepts_uid(getattr(extract, "__func__", extract)):
                raw = extract(raw, uid=uid)
            else:
                raw = extract(raw)
        if protected is None or uid is not None:
            protected_fn = getattr(adapter, "protected_for", None)
            if protected_fn is not None and uid is not None:
                protected = protected_fn(uid)
            elif protected is None:
                protected = adapter.PROTECTED
    if protected is None:
        return raw
    return protected.sub(" ", raw)


def format_issue(stored: str | None) -> dict:
    """Issue for a translation the game's file format cannot hold as written."""
    if stored is None:
        msg = "the game's file format cannot hold this text (the entry would be lost)"
    else:
        preview = stored.replace("\r\n", "\n").replace("\n", "\\n")[:120]
        msg = ("the game's file format cannot hold this text as written; it would be stored as “"
               + preview + "” — rewrite it without the characters that change")
    return issue(ERROR, "format", msg)


def _residual_script_tokens(
    text: str,
    script_pat: re.Pattern,
    allowed: set[str] | frozenset[str],
    italic: set[str] | frozenset[str] | tuple,
) -> list[str]:
    if not text or not script_pat.search(text):
        return []
    return [
        w for w in langs.words(text)
        if script_pat.search(w) and w.lower() not in allowed and w.lower() not in italic
    ]


def validate(source: str, target: str, adapter, lang: langs.Language, kind: str = "",
             allow_latin: set[str] | None = None, vocab: set[str] | None = None,
             strict_breaks: bool = True, *, ctx: ValidationContext | None = None,
             uid: str | None = None, source_lang: langs.Language | None = None) -> list[dict]:
    """Issues for one translated string. Errors block a submit; warnings are kept for QA.

    ``allow_latin``: words that may legitimately stay in the source script (glossary keep-original terms).
    ``strict_breaks``: False for formats whose text may be re-wrapped (subtitles).
    ``ctx``: optional precomputed ValidationContext reused across units in a sweep.
    ``uid``: optional unit id for adapters that scope markup rules per resource/format.
    ``source_lang``: optional source Language profile (defaults to ctx.source_lang or English).
    """
    out: list[dict] = []
    t = (target or "").strip()
    if not t:
        return [issue(ERROR, "empty", "translation is empty")]
    protected = _protected_for(adapter, uid)
    src_raw = source or ""
    tgt_raw = target or ""
    src_all = tokens(_drop_empty_style(src_raw), protected)
    tgt_all = tokens(_drop_empty_style(tgt_raw), protected)
    has_extractor = getattr(adapter, "extract_translatable", None) is not None
    src_plain = src_raw if not src_all and not has_extractor and "<" not in src_raw else strip_markup(src_raw, protected, adapter, uid=uid)
    tgt_plain = tgt_raw if not tgt_all and not has_extractor and "<" not in tgt_raw else strip_markup(tgt_raw, protected, adapter, uid=uid)

    if source_lang is not None:
        src_lang = source_lang
    elif ctx is not None and ctx.source_lang is not None:
        src_lang = ctx.source_lang
    else:
        src_lang = langs.get("en")
    ctx_matches = ctx is not None and (ctx.source_lang is None or ctx.source_lang.code == src_lang.code)

    if ctx is not None:
        style = ctx.style
        vocab_use = ctx.vocab if vocab is None else vocab
        known_set = ctx.known_set if (ctx_matches and vocab is None) else None
    else:
        style = _style_tags(adapter)
        vocab_use = vocab
        known_set = None

    overlap = ctx.scripts_overlap if ctx_matches else langs.scripts_overlap(src_lang, lang)
    src_only_script = ctx.src_only_script if ctx_matches else langs.exclusive_script_pattern(src_lang, lang)

    handled: set[str] = set()
    validate_hook = getattr(adapter, "validate_markup", None)
    if validate_hook is not None:
        if uid is not None and _accepts_uid(getattr(validate_hook, "__func__", validate_hook)):
            hook_res = validate_hook(src_raw, tgt_raw, uid=uid)
        else:
            hook_res = validate_hook(src_raw, tgt_raw)
        if hook_res:
            hook_issues, hook_handled = hook_res
            out.extend(hook_issues)
            if hook_handled:
                handled.update(hook_handled)

    if src_all != tgt_all:
        # tooltips, placeholders, variables and line breaks must match exactly
        src_toks = Counter(x for x in src_all if x not in style and x not in handled)
        tgt_toks = Counter(x for x in tgt_all if x not in style and x not in handled)
        if src_toks != tgt_toks:
            missing = list((src_toks - tgt_toks).elements())
            extra = list((tgt_toks - src_toks).elements())
            parts = []
            if missing:
                parts.append("missing " + ", ".join(missing[:6]))
            if extra:
                parts.append("unexpected " + ", ".join(extra[:6]))
            out.append(issue(ERROR, "markup", "tags/placeholders differ from the source: " + "; ".join(parts)))
        elif _balanced(src_all, adapter.OPENERS, adapter.CLOSERS) and not _balanced(tgt_all, adapter.OPENERS, adapter.CLOSERS):
            out.append(issue(ERROR, "markup", "tags are in the wrong order (opened/closed incorrectly)"))
        # emphasis (<i>, <b>) may move or merge in another language; dropping all of it is an error
        src_style = Counter(x for x in src_all if x in style)
        tgt_style = Counter(x for x in tgt_all if x in style)
        if _style_pairs(src_all, adapter) and not tgt_style:
            out.append(issue(ERROR, "markup", "the original uses emphasis (" + ", ".join(sorted(set(src_style))) + "); keep it"))
        elif src_style != tgt_style and src_style:
            out.append(issue(WARNING, "emphasis", "emphasis (<i>/<b>) differs from the original — check it reads right"))

    if "<LSTag" in target:
        for inner in _LSTAG_INNER.findall(target):
            if not inner.strip():
                out.append(issue(ERROR, "markup", "an <LSTag> has no words inside it"))
                break

    # only line breaks inside the text count; a stray Enter at the start or end is trimmed on save
    src_breaks, tgt_breaks = source.strip("\r\n").count("\n"), target.strip("\r\n").count("\n")
    if src_breaks != tgt_breaks:
        level = ERROR if strict_breaks else WARNING
        out.append(issue(level, "newlines", f"source has {src_breaks} line breaks, translation has {tgt_breaks}"))

    src_has_letters = bool(_LETTER.search(src_plain))
    kept_as_is = (t == source.strip()
                  and not langs.looks_like_source_prose(src_plain, src_lang, vocab_use, known_set=known_set))  # keys, spells, codes
    if kept_as_is and langs.is_substantial_phrase(src_plain):  # safety net: a whole phrase left as it is gets a look
        src_tokens = langs.words(src_plain)
        latin_proper = (
            lang.script is None
            and src_lang.script is None
            and (kind == "name" or (bool(src_tokens) and all(w[:1].isupper() for w in src_tokens)))
        )
        if not latin_proper:
            out.append(issue(WARNING, "kept", "left unchanged — check that it should stay in the original language"))

    if src_has_letters and not kept_as_is and src_lang.code != lang.code:
        if src_lang.script is None and lang.script is not None:
            # Latin source -> non-Latin target
            if not langs.has_target_script(tgt_plain, lang):
                out.append(issue(ERROR, "untranslated", f"no {lang.name} text — still in the source language"))
            else:
                latin_pat = langs.LATIN_WORD if src_lang.code == "en" else _LATIN_WORD_EXT
                if ctx is not None and allow_latin is None:
                    allowed = ctx.allowed_latin
                else:
                    allowed = {w.lower() for a in (allow_latin or ()) for w in langs.words(a)}
                leftovers = {w for w in latin_pat.findall(tgt_plain) if not w.isupper() and w.lower() not in allowed}
                if leftovers:
                    src_words = {w.lower() for w in latin_pat.findall(src_plain)}
                    # words the original sets in italics are foreign on purpose (incantations, other languages)
                    if "<i" in source or "<I" in source:
                        italic = {w.lower() for seg in _ITALIC.findall(source)
                                  for w in latin_pat.findall(seg)}
                    else:
                        italic = ()
                    copied = sorted(w for w in leftovers if w.lower() in src_words and w.lower() not in italic)
                    # ordinary source words left in are untranslated; names, brands, keys and rare foreign words
                    # (passwords, invented languages) are usually kept on purpose
                    hard = [
                        w for w in copied
                        if w[:1].islower() and langs.is_source_word(w, src_lang, vocab_use, known_set=known_set)
                    ]
                    soft = [w for w in copied if w not in hard]
                    other = sorted(w for w in leftovers if w.lower() not in src_words)
                    if hard:
                        out.append(issue(ERROR, "untranslated", "source words left untranslated: " + ", ".join(hard[:6])))
                    if soft:
                        out.append(issue(WARNING, "latin", "kept in Latin letters (check this is intended): " + ", ".join(soft[:6])))
                    if other:
                        out.append(issue(WARNING, "latin", "Latin-script words in the translation: " + ", ".join(other[:6])))
        elif src_lang.script is not None and lang.script is None:
            # Non-Latin source -> Latin target (including English)
            if ctx is not None and allow_latin is None:
                allowed = ctx.allowed_latin
            else:
                allowed = {w.lower() for a in (allow_latin or ()) for w in langs.words(a)}
            if "<i" in source or "<I" in source:
                italic = {w.lower() for seg in _ITALIC.findall(source)
                          for w in langs.words(seg)}
            else:
                italic = ()
            residual = _residual_script_tokens(tgt_plain, src_lang.script, allowed, italic)
            if residual:
                if not _LATIN_LETTER.search(tgt_plain):
                    out.append(issue(ERROR, "untranslated", f"no {lang.name} text — still in the source language"))
                else:
                    out.append(issue(ERROR, "untranslated", "source words left untranslated: " + ", ".join(residual[:6])))
            elif not _LATIN_LETTER.search(tgt_plain) and src_lang.script.search(src_plain):
                out.append(issue(ERROR, "untranslated", f"no {lang.name} text — still in the source language"))
        elif not overlap:
            # Disjoint non-Latin source -> non-Latin target (e.g. JA->RU, AR->EL)
            if not langs.has_target_script(tgt_plain, lang):
                out.append(issue(ERROR, "untranslated", f"no {lang.name} text — still in the source language"))
            else:
                if ctx is not None and allow_latin is None:
                    allowed = ctx.allowed_latin
                else:
                    allowed = {w.lower() for a in (allow_latin or ()) for w in langs.words(a)}
                if "<i" in source or "<I" in source:
                    italic = {w.lower() for seg in _ITALIC.findall(source)
                              for w in langs.words(seg)}
                else:
                    italic = ()
                residual = _residual_script_tokens(tgt_plain, src_lang.script, allowed, italic)
                if residual:
                    out.append(issue(ERROR, "untranslated", "source words left untranslated: " + ", ".join(residual[:6])))
        else:
            # Same or overlapping script: Latin->Latin (EN->FR, DE->EN, DE->FR) or non-Latin->non-Latin (RU->UK, JA->ZH-HANS)
            if lang.script is not None and not langs.has_target_script(tgt_plain, lang):
                out.append(issue(ERROR, "untranslated", f"no {lang.name} text — still in the source language"))
            else:
                if ctx is not None and allow_latin is None:
                    allowed = ctx.allowed_latin
                else:
                    allowed = {w.lower() for a in (allow_latin or ()) for w in langs.words(a)}
                if "<i" in source or "<I" in source:
                    italic = {w.lower() for seg in _ITALIC.findall(source)
                              for w in langs.words(seg)}
                else:
                    italic = ()
                residual = (
                    _residual_script_tokens(tgt_plain, src_only_script, allowed, italic)
                    if src_only_script is not None
                    else []
                )
                if residual:
                    out.append(issue(ERROR, "untranslated", "source words left untranslated: " + ", ".join(residual[:6])))
                else:
                    if ctx_matches and ctx is not None and (ctx.src_stop or ctx.tgt_only):
                        src_stop = ctx.src_stop
                        src_only = ctx.src_only
                        tgt_only = ctx.tgt_only
                    else:
                        src_stop = src_lang.stopwords
                        tgt_stop = lang.stopwords
                        src_only = src_stop - tgt_stop
                        tgt_only = tgt_stop - src_stop
                    if langs.has_unsegmented_script(tgt_plain):
                        if t == source.strip() and kind != "name" and (langs.is_prose(src_plain) or len(src_plain.strip()) >= 4):
                            out.append(issue(ERROR, "untranslated", "translation is identical to the source"))
                        elif src_only or tgt_only:
                            src_hits = sum(1 for w in src_only if w in tgt_plain)
                            tgt_hits = sum(1 for w in tgt_only if w in tgt_plain)
                            if src_hits >= 2 and tgt_hits == 0:
                                out.append(issue(ERROR, "untranslated", f"appears to be in the source language, not {lang.name}"))
                    else:
                        tgt_words = langs.words(tgt_plain)
                        if tgt_words and (len(tgt_words) > 2 or (t == source.strip() and kind != "name")):
                            check_words = [w for w in tgt_words if w.lower() not in allowed and w.lower() not in italic]
                            if len(tgt_words) > 2:
                                if check_words and not all(w[:1].isupper() and w.lower() not in src_stop for w in check_words):
                                    if t == source.strip():
                                        out.append(issue(ERROR, "untranslated", "translation is identical to the source"))
                                    else:
                                        src_hits = sum(1 for w in check_words if w.lower() in src_only)
                                        tgt_hits = sum(1 for w in check_words if w.lower() in tgt_only)
                                        if src_hits >= 2 and tgt_hits == 0 and (src_hits >= 3 or src_hits / len(check_words) >= 0.2):
                                            out.append(issue(ERROR, "untranslated", f"appears to be in the source language, not {lang.name}"))
                                        else:
                                            src_words = {w.lower() for w in langs.words(src_plain)}
                                            run: list[str] = []
                                            flagged_run: list[str] = []
                                            for w in tgt_words:
                                                wl = w.lower()
                                                is_name = w[:1].isupper() and wl not in src_stop
                                                if wl in src_words and wl not in allowed and wl not in italic and wl not in tgt_only and not is_name:
                                                    run.append(w)
                                                    if len(run) >= 3 and any(x.lower() in src_only for x in run):
                                                        flagged_run = list(run)
                                                else:
                                                    run = []
                                            if flagged_run:
                                                out.append(issue(ERROR, "untranslated",
                                                                 "source words left untranslated: " + " ".join(flagged_run[:6])))
                            elif check_words:
                                is_all_caps = all(w.isupper() for w in check_words)
                                is_proper_only = all(w[:1].isupper() and w.lower() not in src_stop for w in check_words)
                                has_src_only = any(w.lower() in src_only for w in check_words)
                                has_tgt_only = any(w.lower() in tgt_only for w in check_words)
                                if has_src_only and not has_tgt_only and not is_all_caps and not is_proper_only:
                                    out.append(issue(ERROR, "untranslated", "translation is identical to the source"))
                                elif any(not w.isupper() and sum(c.isalpha() for c in w) >= 3 for w in check_words):
                                    out.append(issue(WARNING, "kept", "left unchanged — check that it should stay in the original language"))

    if ctx is not None:
        mixed_allow = ctx.allowed_latin if allow_latin is None else allow_latin
        mixed = (
            langs.mixed_script_words(tgt_plain, lang, allow_latin=mixed_allow, pattern=ctx.mixed_pattern)
            if ctx.mixed_pattern is not None
            else []
        )
    else:
        mixed = langs.mixed_script_words(tgt_plain, lang, allow_latin=allow_latin)
    if mixed:
        out.append(issue(ERROR, "script", "letters of two alphabets mixed in a word: " + ", ".join(mixed[:4])))
    bidi_err = _unbalanced_bidi(tgt_raw)
    if bidi_err:
        out.append(issue(ERROR, "bidi", f"unbalanced Unicode BiDi control: {bidi_err}"))
    if not kept_as_is:
        for pattern, msg in lang.punctuation_checks:
            if pattern.search(tgt_plain):
                out.append(issue(WARNING, "punctuation", msg))

    s = source.strip()
    if s.startswith("*") and s.endswith("*") and not (t.startswith("*") and t.endswith("*")):
        out.append(issue(WARNING, "asterisks", "source is *narration* wrapped in asterisks; keep them"))

    src_exp = src_lang.expansion if src_lang.expansion and src_lang.expansion > 0 else 1.0
    tgt_exp = lang.expansion if lang.expansion and lang.expansion > 0 else 1.0
    exp = max(0.25, tgt_exp / src_exp)
    ratio_limit = (2.2 if kind == "name" else 2.8) * exp
    if len(src_plain) >= 8 and len(tgt_plain) > ratio_limit * len(src_plain) + 15:
        out.append(issue(WARNING, "length", f"translation is {len(tgt_plain) / max(1, len(src_plain)):.1f}× longer than the source"))
    if kind != "book" and len(src_plain) >= 20 and len(tgt_plain) < 0.35 * exp * len(src_plain):
        out.append(issue(WARNING, "length", "translation is much shorter than the source — something may be missing"))
    return out


def has_errors(issues: list[dict]) -> bool:
    return any(i["level"] == ERROR for i in issues)
