"""Validation of a translation against its source: markup, completeness, script."""
from __future__ import annotations

import re
from collections import Counter

from . import langs

ERROR, WARNING = "error", "warning"


def issue(level: str, code: str, msg: str, autofix: dict | None = None) -> dict:
    d = {"level": level, "code": code, "msg": msg}
    if autofix is not None:
        d["autofix"] = autofix
    return d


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
    return _EMPTY_STYLE.sub(r"\2", text or "")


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


def strip_markup(text: str, protected: re.Pattern) -> str:
    return protected.sub(" ", text or "")


def plain_length(text: str, protected: re.Pattern) -> int:
    """Character count of plain text outside protected markup tokens."""
    return len(protected.sub("", text or "").strip())


def max_chars(source: str, adapter, max_length_pct: int | None = None) -> tuple[int, int]:
    """Return ``(source_len, max_chars)`` for plain text outside protected markup."""
    src_len = plain_length(source, adapter.PROTECTED)
    if src_len == 0:
        return 0, 0
    pct = max_length_pct if max_length_pct is not None else 200
    return src_len, max(1, round(src_len * pct / 100))


def _sub_outside_protected(text: str, protected: re.Pattern, fn) -> str:
    """Apply ``fn`` only to segments of ``text`` outside ``protected`` matches."""
    parts: list[str] = []
    last = 0
    for m in protected.finditer(text):
        if m.start() > last:
            parts.append(fn(text[last:m.start()]))
        parts.append(m.group(0))
        last = m.end()
    if last < len(text):
        parts.append(fn(text[last:]))
    return "".join(parts)


def _fix_whitespace(target: str, source: str, protected: re.Pattern) -> tuple[str, list[str]]:
    """Collapse repeated horizontal spaces and strip unintended leading/trailing whitespace outside protected tokens."""
    pieces: list[tuple[bool, str]] = []
    last = 0
    for m in protected.finditer(target):
        if m.start() > last:
            pieces.append((False, target[last:m.start()]))
        pieces.append((True, m.group(0)))
        last = m.end()
    if last < len(target):
        pieces.append((False, target[last:]))

    has_repeated = False
    has_trailing = False
    has_leading = False
    out_pieces: list[str] = []
    for idx, (is_prot, seg) in enumerate(pieces):
        if is_prot:
            out_pieces.append(seg)
            continue
        s = seg
        s2 = re.sub(r"[ \t]{2,}", " ", s)
        if s2 != s:
            has_repeated = True
            s = s2
        s2 = re.sub(r"[ \t]+(?=\n)", "", s)
        if s2 != s:
            has_trailing = True
            s = s2
        if idx == len(pieces) - 1 and not source.endswith((" ", "\t")):
            s2 = re.sub(r"[ \t]+$", "", s)
            if s2 != s:
                has_trailing = True
                s = s2
        if idx == 0 and not source.startswith((" ", "\t")):
            s2 = re.sub(r"^[ \t]+", "", s)
            if s2 != s:
                has_leading = True
                s = s2
        out_pieces.append(s)

    reasons: list[str] = []
    if has_repeated:
        reasons.append("repeated")
    if has_trailing:
        reasons.append("trailing")
    if has_leading:
        reasons.append("leading")
    return "".join(out_pieces), reasons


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
             strict_breaks: bool = True, max_length_pct: int | None = None) -> list[dict]:
    """Issues for one translated string. Errors block a submit; warnings are kept for QA.

    ``allow_latin``: words that may legitimately stay in Latin script (glossary keep-original terms).
    ``strict_breaks``: False for formats whose text may be re-wrapped (subtitles).
    ``max_length_pct``: optional max length as a percent of source plain text (e.g. 200 = 200%).
    """
    out: list[dict] = []
    t = (target or "").strip()
    if not t:
        return [issue(ERROR, "empty", "translation is empty")]
    protected = adapter.PROTECTED
    src_plain = strip_markup(source, protected)
    tgt_plain = strip_markup(target, protected)

    style = set(getattr(adapter, "OPENERS", {})) | {c for c in getattr(adapter, "CLOSERS", {}) if c != "</LSTag>"}
    src_all = tokens(_drop_empty_style(source), protected)
    tgt_all = tokens(_drop_empty_style(target), protected)
    # tooltips, placeholders, variables and line breaks must match exactly
    src_toks = Counter(x for x in src_all if x not in style)
    tgt_toks = Counter(x for x in tgt_all if x not in style)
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

    for inner in re.findall(r"<LSTag\b[^>]*[^/]>(.*?)</LSTag>", target):
        if not inner.strip():
            out.append(issue(ERROR, "markup", "an <LSTag> has no words inside it"))
            break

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
            italic = {w.lower() for seg in re.findall(r"<i>(.*?)</i>", source, re.S | re.I)
                      for w in langs.LATIN_WORD.findall(seg)}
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
    for check in lang.punctuation_checks:
        pattern, msg, *rest = check
        repl = rest[0] if rest else None
        if pattern.search(tgt_plain):
            autofix = None
            if repl is not None:
                fixed = _sub_outside_protected(target, protected, lambda seg, p=pattern, r=repl: p.sub(r, seg))
                if fixed != target:
                    autofix = {"label": f"Replace with '{repl}'", "target": fixed}
            out.append(issue(WARNING, "punctuation", msg, autofix=autofix))

    ws_fixed, ws_reasons = _fix_whitespace(target, source, protected)
    if ws_fixed != target:
        if ws_reasons == ["trailing"]:
            ws_msg = "Extra trailing whitespace"
        elif ws_reasons == ["leading"]:
            ws_msg = "Extra leading whitespace"
        elif ws_reasons == ["repeated"]:
            ws_msg = "Repeated whitespace"
        else:
            ws_msg = "Extra " + " and ".join(ws_reasons) + " whitespace"
        out.append(issue(WARNING, "whitespace", ws_msg, autofix={"label": "Fix whitespace", "target": ws_fixed}))

    s = source.strip()
    if s.startswith("*") and s.endswith("*") and not (t.startswith("*") and t.endswith("*")):
        lead = target[: len(target) - len(target.lstrip())]
        trail = target[len(target.rstrip()):] if target.rstrip() else ""
        inner = target.strip()
        fixed_inner = ("*" if not inner.startswith("*") else "") + inner + ("*" if not inner.endswith("*") else "")
        out.append(issue(WARNING, "asterisks", "source is *narration* wrapped in asterisks; keep them",
                         autofix={"label": "Wrap in *asterisks*", "target": lead + fixed_inner + trail}))

    if max_length_pct is not None:
        src_len, limit = max_chars(source, adapter, max_length_pct)
        tgt_len = plain_length(target, protected)
        if src_len >= 8 and tgt_len > limit:
            out.append(issue(WARNING, "length", f"translation is {tgt_len / src_len:.1f}× longer than the source (max {max_length_pct}%)"))
    else:
        ratio_limit = 2.2 if kind == "name" else 2.8
        if len(src_plain) >= 8 and len(tgt_plain) > ratio_limit * len(src_plain) + 15:
            out.append(issue(WARNING, "length", f"translation is {len(tgt_plain) / max(1, len(src_plain)):.1f}× longer than the source"))
    if kind != "book" and len(src_plain) >= 20 and len(tgt_plain) < 0.35 * len(src_plain):
        out.append(issue(WARNING, "length", "translation is much shorter than the source — something may be missing"))
    return out


def has_errors(issues: list[dict]) -> bool:
    return any(i["level"] == ERROR for i in issues)
