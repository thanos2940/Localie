"""Prompts for direct model calls: one request per batch, all context inline, no tool use.

Every prompt starts with a static block ordered for maximum prefix-cache reuse: shared project
header, game context, and style rules first; shared translate/review guidance next; and phase-
specific role and answer format last. The batch-specific part (glossary hits, examples, lines)
comes in the dynamic payload. Fix rounds resend only broken lines.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from . import glossary
from .project import Project
from .tasks import AROUND, KIND_LABEL, KIND_NOTES, KIND_ORDER, around_lines, escape, group_label, _truncate_around

ROLES = {"translate": "translating", "review": "reviewing the translation of", "glossary": "building the terminology for"}
GLOSSARY_KNOWN_LIMIT = 50


@dataclass(frozen=True)
class PromptParts:
    """Split prompt: byte-identical project-level static prefix, optional run-level shared prefix, and dynamic content."""

    static: str
    batch: str = ""
    dynamic: str = ""
    shared: str = ""

    def __post_init__(self) -> None:
        if self.batch and not self.dynamic:
            object.__setattr__(self, "dynamic", self.batch + ("\n" if not self.batch.endswith("\n") else ""))
        elif self.dynamic and not self.batch:
            object.__setattr__(self, "batch", self.dynamic.rstrip("\n"))

    @property
    def combined(self) -> str:
        parts = [p for p in (self.static, self.shared, self.batch) if p]
        return "\n\n".join(parts) + "\n"

    def joined(self) -> str:
        parts = [p for p in (self.static, self.shared, self.dynamic) if p]
        return "\n\n".join(parts)

    def __str__(self) -> str:
        return self.joined()


def _static(project: Project, kind: str) -> str:
    c = project.config
    src, lang = c.get("source_lang", "English"), c["target_lang"]
    game = project.adapter.GAME_NAME
    markup = getattr(project.adapter, "MARKUP_HELP", "Keep every tag and placeholder exactly as written.")
    extras = getattr(project.adapter, "PROMPT_EXTRAS", None) or {}
    out = [
        f"You are an expert video-game localizer working on {game} from {src} into {lang}. "
        f"Accuracy, natural {lang} and consistency matter more than speed.",
        "Do not use tools and do not open or write files: everything you need is in this message. "
        "Answer with plain text only, in exactly the format below.",
    ]
    guide = project.read_text("context_guide.md").strip()
    if guide:
        out.append("## Game context\n" + guide)
    style = project.read_text("style_rules.md").strip()
    if style:
        out.append(f"## {lang} style rules\n" + style)
    if kind in ("translate", "review"):
        out.append("## How to translate\n"
                   "- Translate what each line means in its scene, not word by word. Read the whole conversation "
                   "first: a line answers the one before it, and who speaks to whom, their mood and the situation decide "
                   "the wording, the register and the address form.\n"
                   "- The glossary gives the agreed rendering of game terms (names, places, spells, rules). Use it where "
                   "the line uses the word as that term, declined to fit the sentence. The same English word can also be "
                   "an everyday word, a verb, part of an idiom or a different thing altogether (\"a heavy load\" is "
                   "not the \"Load\" menu command; \"hold on\" is not the Hold spell): then translate it by its "
                   "meaning in the sentence. A term marked \"only as …\" applies only in that sense.")
        out.append(SECTION_NOTES if group_label(project) == "Section" else CONVERSATION_NOTES)
    out.append(f"Your current task is {ROLES[kind]} {game} from {src} into {lang}.")
    if kind == "translate":
        adapter_notes = getattr(project.adapter, "KIND_NOTES", KIND_NOTES)
        kind_keys = list(KIND_ORDER) + [k for k in adapter_notes if k not in KIND_ORDER]
        kind_lines = [
            f"- {KIND_LABEL.get(k, k)}: {adapter_notes.get(k, KIND_NOTES.get(k, ''))}"
            for k in kind_keys
            if adapter_notes.get(k, KIND_NOTES.get(k, ""))
        ]
        if kind_lines:
            out.append("## Kinds of text\n" + "\n".join(kind_lines))
        out.append("## Answer format\n"
                   f"- One answer line per input line: `N| translation`, with the same number N. Never skip, merge, "
                   f"split or reorder lines. No code fences, no comments, no {src} text in the answer.\n"
                   "- Before each answer, look again at the line with that number: if one line is skipped, every "
                   "later answer lands on the wrong line.\n"
                   f"- {markup}\n"
                   "- `\\n` inside a line is a line break in the game: keep the same number of them.\n"
                   + extras.get("translate_format_extra", "")
                   + "- A line that must stay exactly as it is (key names, codes, names, Latin incantations, invented "
                   "languages) is answered `N| =` — do not copy it. Everything else is translated.\n"
                   "- At the very end you may list recurring names or game terms that are NOT in the glossary below, one "
                   f"per line: `+ term | translation | type | gender | note` (term/translation in dictionary form, no "
                   f"article; type: {', '.join(glossary.TYPES)}; gender of the {lang} noun or person). Only names and "
                   "fixed game terms — not everyday words, and not a rendering that only fits this scene (a nickname, "
                   "an insult, one character's way of addressing another).")
    elif kind == "review":
        out.append("## Answer format\n"
                   f"- Each item shows the {src} original (`N EN:`) and the current {lang} translation (`N TR:`).\n"
                   f"- Fix mistranslations, missing meaning, unnatural or literal {lang}, glossary inconsistencies, wrong "
                   "address form (singular/plural, familiar/polite) or gender, broken tags, and style-rule violations.\n"
                   f"- A translation that does not match its {src} line at all (it belongs to another line) is "
                   "translated again from that line.\n"
                   "- Answer ONLY with corrected lines, `N| corrected translation`, for the items that need a change. "
                   "Leave out items that are fine. If nothing needs a change, answer `OK`.\n"
                   f"- {markup}\n"
                   "- You may add new recurring terms at the end as `+ term | translation | type | gender | note`.")
    else:
        out.append("## Answer format\n"
                   "- One answer line per term: `N| translation | type | gender | note | used as`.\n"
                   f"- translation: the {lang} rendering in dictionary form (nominative singular, no article, normal accents); "
                   f"for personal names the established {lang} transliteration; translate the meaning of descriptive "
                   f"names (places, titles, factions); use established terminology for {extras.get('glossary_rules', 'game rules')}.\n"
                   f"- type: one of {', '.join(glossary.TYPES)}. gender: masculine, feminine, neuter or plural "
                   f"(of the {lang} noun, or the person's gender). note: optional and short — only something useful for "
                   "translators (e.g. 'indeclinable', 'title, used before names'); leave it empty otherwise and never "
                   "repeat the term there.\n"
                   "- used as: only when the word also has everyday or other meanings ('Load', 'Hold', 'Lady'): in a few "
                   "words, the sense in which it is this game term ('the menu command', 'the spell', 'a noblewoman's "
                   "title before her name'). Translators use your rendering only there and translate other meanings by "
                   "context. Leave it out for names and unambiguous terms.\n"
                   "- Give the rendering that fits the term's game meaning everywhere, not one that only fits one scene "
                   "(a nickname, an insult, one character's way of addressing someone). A term marked 'currently …' "
                   "already has a rendering that was questioned: confirm it, correct it or reject the term.\n"
                   "- `N| =` (or `N| = | type | gender | note | used as` when keeping a term with metadata) keeps the "
                   "term exactly as written (Latin letters). `N| -` rejects a candidate that is not a real term (an "
                   "ordinary capitalised word or phrase).")
    return "\n\n".join(out)


def _glossary_section(matches: list[dict]) -> str:
    if not matches:
        return ""
    return "## Glossary terms in these lines\n" + "\n".join(glossary.brief_lines(matches))


def filter_glossary(project: Project, entries: list[dict], items: list[int], sources: dict[int, str]) -> list[dict]:
    """Return the deduplicated subset of ``entries`` that match any line in ``items``."""
    if not entries or not items:
        return []
    rows = [e if e.get("id") is not None else {**e, "id": -(i + 1)} for i, e in enumerate(entries)]
    m = glossary.Matcher(rows, project.vocab())
    matches: dict[int, dict] = {}
    for n in items:
        src = sources.get(n)
        if not src:
            continue
        for hit in m.find(src):
            prev = matches.get(hit["id"])
            if prev and prev.get("in_tag") and not hit.get("in_tag"):
                continue
            matches[hit["id"]] = hit
    return list(matches.values())


def translate_prompt_parts(project: Project, ctx: dict, items: list[int], sources: dict[int, str]) -> PromptParts:
    batch_parts: list[str] = []
    g = _glossary_section(ctx.get("glossary") or [])
    if g:
        batch_parts.append(g)
    ex = ctx.get("examples") or []
    if ex:
        batch_parts.append("## Lines translated earlier (stay consistent with their wording)\n" + "\n".join(
            f"- {escape(e['source'])} → {escape(e['target'])}" for e in ex))
    batch_parts.append("\n".join([f"## Lines to translate ({len(items)})", *_line_block(ctx, items, sources)]))
    return PromptParts(static=_static(project, "translate"), batch="\n\n".join(batch_parts))


def translate_prompt(project: Project, ctx: dict, items: list[int], sources: dict[int, str]) -> str:
    return translate_prompt_parts(project, ctx, items, sources).combined


def _suggest_static(project: Project, kind: str) -> str:
    """Compact static instructions for a single-string inline suggestion."""
    c = project.config
    src, lang = c.get("source_lang", "English"), c["target_lang"]
    game = project.adapter.GAME_NAME
    markup_help = getattr(project.adapter, "MARKUP_HELP", "Keep every tag and placeholder exactly as written.")
    extras = getattr(project.adapter, "PROMPT_EXTRAS", None) or {}
    out = [
        f"You are an expert video-game localizer working on {game} from {src} into {lang}. "
        f"Accuracy, natural {lang} and consistency matter more than speed.",
        "Do not use tools and do not open or write files: everything you need is in this message. "
        "Answer with plain text only, in exactly the format below.",
    ]
    guide = project.read_text("context_guide.md").strip()
    if guide:
        out.append("## Game context\n" + guide)
    style = project.read_text("style_rules.md").strip()
    if style:
        out.append(f"## {lang} style rules\n" + style)
    adapter_notes = getattr(project.adapter, "KIND_NOTES", KIND_NOTES)
    kind_note = adapter_notes.get(kind, KIND_NOTES.get(kind, "")) if kind else ""
    if kind_note:
        out.append(f"## Text kind\n- {KIND_LABEL.get(kind, kind)}: {kind_note}")
    out.append(
        "## Answer format\n"
        f"- Translate the single {src} line into natural {lang}, using any glossary terms and nearby context where they apply.\n"
        f"- Answer with one line: `1| translation`. No code fences, no comments, no {src} text in the answer.\n"
        f"- {markup_help}\n"
        "- `\\n` inside the line is a line break in the game: keep the same number of them.\n"
        + extras.get("translate_format_extra", "")
        + "- If the line must stay exactly as it is (key names, codes, names, Latin incantations, invented languages), "
        "answer `1| =` — do not copy it."
    )
    return "\n\n".join(out)


def suggest_prompt_parts(project: Project, ctx: dict, source: str, kind: str = "") -> PromptParts:
    """Compact prompt for a single-string inline suggestion."""
    resolved_kind = kind or ((ctx.get("kinds") or [""])[0] or "")
    batch_parts: list[str] = []
    g = _glossary_section(ctx.get("glossary") or [])
    if g:
        batch_parts.append(g)
    ex = ctx.get("examples") or []
    if ex:
        batch_parts.append(
            "## Lines translated earlier (stay consistent with their wording)\n"
            + "\n".join(f"- {escape(e['source'])} → {escape(e['target'])}" for e in ex)
        )
    batch_parts.append("\n".join(["## Line to translate", *_line_block(ctx, [1], {1: source})]))
    return PromptParts(static=_suggest_static(project, resolved_kind), batch="\n\n".join(batch_parts))


CONVERSATION_NOTES = (
    "## Conversations\n"
    "Lines from the same conversation are grouped under `# === Conversation ===`, in the order they are spoken "
    "(branches follow each other), with what the scene is about. `# Name:` says who speaks the following lines "
    "(until the next `# Name:` header or section boundary) and, when known, their gender — use it for first-person "
    "adjectives and participles. `Player (choice)` lines are "
    "the player's dialogue options; `Player` lines are spoken by the player character — the player's gender is "
    "unknown (see the answer format). `Narrator` lines are the narrator. Stage notes describe what happens on "
    "screen; they help with tone and are not translated. `(already translated)` lines are neighbouring lines of the "
    "same conversation, shown for context only — do not answer them.")

SECTION_NOTES = (
    "## Sections\n"
    "Lines that follow each other in the game's file are grouped under `# === Section ===`, in the order of the "
    "file. Read a section as one passage before translating it — a conversation, a scene, the pages of a note, "
    "the steps of a tutorial — so that its lines fit together: who speaks to whom, the same form of address, "
    "the same words for the same things, sentences that continue from one line to the next. `# Name:` says who "
    "speaks the following lines (until the next `# Name:` header or section boundary) and, when known, their gender. "
    "`(already translated)` lines are neighbouring lines of "
    "the same section, shown for context only — do not answer them.")

_GENDER_TAG = {"masculine": "m", "feminine": "f", "neuter": "n", "plural": "pl"}


def _line_block(ctx: dict, items: list[int], sources: dict[int, str], current: dict[int, str] | None = None) -> list[str]:
    kinds = ctx.get("kinds") or []
    speakers = ctx.get("speakers") or []
    groups = ctx.get("groups") or []
    notes = ctx.get("notes") or []
    refs = ctx.get("refs") or []
    dialogs = ctx.get("dialogs") or {}
    genders = ctx.get("genders") or {}
    around = ctx.get("around") or {}

    def at(seq, n):
        return seq[n - 1] if n - 1 < len(seq) else None

    out: list[str] = []
    cur_kind = cur_group = None
    cur_speaker: tuple[str, str] | None = None
    for n in items:
        g = at(groups, n)
        if g:
            if g != cur_group:
                cur_group, cur_kind, cur_speaker = g, None, None
                title = (ctx.get("group_titles") or {}).get(g) or g
                out.append(f"# === {ctx.get('group_label') or 'Conversation'}: {title} ===")
                info = dialogs.get(g) or {}
                if info.get("synopsis"):
                    out.append(f"# About: {escape(info['synopsis'])[:500]}")
        else:
            k = at(kinds, n) or ""
            if k != cur_kind or cur_group:
                cur_kind, cur_group, cur_speaker = k, None, None
                out.append(f"# {KIND_LABEL.get(k, k)}")
        near = around.get(str(n)) or {}
        before = around_lines(near.get("before", []))
        if before:
            out += before
            cur_speaker = None
        sp = at(speakers, n)
        if sp:
            tag = _GENDER_TAG.get(genders.get(sp, ""), "")
            speaker_key = (sp, tag)
            if speaker_key != cur_speaker:
                out.append(f"# {sp}{f' ({tag})' if tag else ''}:")
                cur_speaker = speaker_key
        else:
            cur_speaker = None
        note = at(notes, n)
        if note:
            out.append(f"#   {ctx.get('note_label') or 'context'}: {escape(note)[:300]}")
        plural = at(ctx.get("plurals") or [], n)
        if plural:
            out.append(f"#   {plural}")
        ref = at(refs, n)
        if ref:
            out.append(f"#   old machine translation (often wrong): {escape(ref)}")
        if current is not None:
            out.append(f"{n} EN: {escape(sources[n])}")
            out.append(f"{n} TR: {escape(current.get(n, ''))}")
        else:
            out.append(f"{n}| {escape(sources[n])}")
        after = around_lines(near.get("after", []))
        if after:
            out += after
            cur_speaker = None
    return out


def _fix_around(ctx: dict, target: list[int], report: dict, sources: dict[int, str],
                current: dict[int, str]) -> dict[str, dict]:
    """Merge claim-time ``around`` entries with valid in-batch sibling translations from ``current``."""
    base_around = ctx.get("around") or {}
    merged: dict[str, dict] = {}
    for n in target:
        near = base_around.get(str(n))
        if near:
            before = list(near.get("before") or [])[-AROUND:]
            after = list(near.get("after") or [])[:AROUND]
            if before or after:
                merged[str(n)] = {"before": before, "after": after}

    groups = ctx.get("groups") or []
    if not groups or not current:
        return merged

    speakers = ctx.get("speakers") or []
    bad = set(report["remaining"]) | set(report["errors"])

    def _valid_sibling(m: int) -> bool:
        if m in bad or m not in sources:
            return False
        tgt = current.get(m)
        return isinstance(tgt, str) and bool(tgt.strip())

    def _entry(m: int) -> list[str]:
        sp = speakers[m - 1] if m - 1 < len(speakers) else ""
        return [sp or "", _truncate_around(sources[m]), _truncate_around(current[m])]

    target_groups: dict[str, list[int]] = {}
    for n in target:
        g = groups[n - 1] if n - 1 < len(groups) else None
        if g:
            target_groups.setdefault(g, []).append(n)

    for g, grp_targets in target_groups.items():
        grp_lines = [m for m in range(1, len(groups) + 1) if groups[m - 1] == g]
        pos_by_n = {m: idx for idx, m in enumerate(grp_lines)}
        tgt_items = [(pos_by_n[n], n) for n in grp_targets if n in pos_by_n]
        for k, (idx, n) in enumerate(tgt_items):
            lo = max(0, idx - AROUND) if k == 0 else max(idx - AROUND, tgt_items[k - 1][0] + AROUND + 1)
            hi = (min(len(grp_lines) - 1, idx + AROUND) if k + 1 == len(tgt_items)
                  else min(idx + AROUND, tgt_items[k + 1][0] - 1))
            live_before = [_entry(grp_lines[i]) for i in range(lo, idx) if _valid_sibling(grp_lines[i])]
            live_after = [_entry(grp_lines[i]) for i in range(idx + 1, hi + 1) if _valid_sibling(grp_lines[i])]
            claim_near = merged.get(str(n)) or {}
            before = (list(claim_near.get("before") or []) + live_before)[-AROUND:]
            after = (live_after + list(claim_near.get("after") or []))[:AROUND]
            if before or after:
                merged[str(n)] = {"before": before, "after": after}
    return merged


def _fix_error_notes(n: int, report: dict, current: dict[int, str], kind: str = "") -> list[str]:
    prev = current.get(n)
    if n in report["errors"] and prev is not None:
        return [
            f"#   your answer: {escape(prev)}",
            "#   problem: " + "; ".join(i["msg"] for i in report["errors"][n]),
        ]
    if kind == "glossary":
        return [
            "#   problem: unresolved term — reply `N| translation | type | gender | note | used as`, "
            "`N| = | type | gender | note | used as` (or `N| =`) to keep as written, or `N| -` to reject"
        ]
    return ["#   problem: not translated yet"]


def fix_prompt_parts(project: Project, kind: str, ctx: dict, report: dict, sources: dict[int, str],
                     current: dict[int, str]) -> PromptParts:
    """Only the lines that are missing or failed validation, with the reason."""
    batch_parts: list[str] = []
    target = sorted(set(report["remaining"]) | set(report["errors"]))
    g = _glossary_section(filter_glossary(project, ctx.get("glossary") or [], target, sources))
    if g:
        batch_parts.append(g)
    if kind == "review":
        intro = (
            "Your previous answer left these lines missing or wrong. Every line listed below needs a fix — "
            "answer with `N| corrected translation` for every listed line, rather than `OK`."
        )
    elif kind == "glossary":
        intro = (
            "Your previous answer left these terms missing or unresolved. Answer with "
            "`N| translation | type | gender | note | used as`, "
            "`N| =` (or `N| = | type | gender | note | used as` to keep the term as written with metadata), "
            "or `N| -` to reject."
        )
    else:
        intro = (
            "Your previous answer left these lines missing or wrong. Answer with the corrected lines only, in the "
            "same format."
        )
    lines = ["## Lines to fix", intro]
    if kind == "glossary":
        for n in target:
            lines.append(f"{n}| {escape(sources[n])}")
            lines.extend(_fix_error_notes(n, report, current, kind))
    else:
        fix_ctx = {**ctx, "around": _fix_around(ctx, target, report, sources, current)}
        for line in _line_block(fix_ctx, target, sources):
            lines.append(line)
            m = re.match(r"^(\d+)\| ", line)
            if m:
                lines.extend(_fix_error_notes(int(m.group(1)), report, current))
    batch_parts.append("\n".join(lines))
    return PromptParts(static=_static(project, kind),
                       batch="\n\n".join(batch_parts))


def fix_prompt(project: Project, kind: str, ctx: dict, report: dict, sources: dict[int, str],
               current: dict[int, str]) -> str:
    """Only the lines that are missing or failed validation, with the reason."""
    return fix_prompt_parts(project, kind, ctx, report, sources, current).combined


def review_prompt_parts(project: Project, ctx: dict, items: list[int], sources: dict[int, str],
                        current: dict[int, str], flags: dict[int, list]) -> PromptParts:
    batch_parts: list[str] = []
    g = _glossary_section(ctx.get("glossary") or [])
    if g:
        batch_parts.append(g)
    block = _line_block(ctx, items, sources, current)
    lines = [f"## Items to review ({len(items)})"]
    for line in block:  # add the automatic-check notes after each item's TR line
        lines.append(line)
        m = re.match(r"^(\d+) TR: ", line)
        if m and flags.get(int(m.group(1))):
            lines.append("#   automatic check: " + "; ".join(f["msg"] for f in flags[int(m.group(1))])[:300])
    batch_parts.append("\n".join(lines))
    return PromptParts(static=_static(project, "review"), batch="\n\n".join(batch_parts))


def review_prompt(project: Project, ctx: dict, items: list[int], sources: dict[int, str],
                  current: dict[int, str], flags: dict[int, list]) -> str:
    return review_prompt_parts(project, ctx, items, sources, current, flags).combined


def _any_decided(project: Project, terms: set[str]) -> bool:
    if not terms:
        return False
    target_terms = {(t or "").strip().lower() for t in terms if (t or "").strip()}
    if not target_terms:
        return False
    found = {
        (r.get("term") or "").strip().lower()
        for r in glossary.usable_rows(project.conn, project=project)
        if (r.get("term") or "").strip()
    }
    return bool(found & target_terms)


def glossary_decided_section(project: Project, exclude: set[str] | frozenset[str] = frozenset()) -> str:
    """The most used terms already decided (at most ``GLOSSARY_KNOWN_LIMIT``), without those in ``exclude``
    (lower case). The same for every batch of a run, so a model's prompt cache can hold it."""
    excluded = {(e or "").strip().lower() for e in exclude}
    known_rows = [
        k for k in glossary.usable_rows(project.conn, project=project)
        if (k.get("term") or "").strip().lower() not in excluded
    ]
    known_rows.sort(key=lambda k: (
        0 if k.get("status") == "approved" else 1,
        -int(k.get("freq") or 0),
        (k.get("term") or "").lower(),
    ))
    known = known_rows[:GLOSSARY_KNOWN_LIMIT]
    if not known:
        return ""
    return "## Terms already decided (keep the same style)\n" + "\n".join(glossary.brief_lines(known))


def glossary_prompt_parts(
    project: Project,
    rows: list,
    items: list[int],
    decided_terms: str | None = None,
) -> PromptParts:
    by_n = dict(zip(range(1, len(rows) + 1), rows))
    batch_terms = {(by_n[n]["term"] or "").lower() for n in items}
    if decided_terms is None or _any_decided(project, batch_terms):
        # a term asked about again must not be shown as already decided
        shared = glossary_decided_section(project, exclude=batch_terms)
    else:
        shared = decided_terms
    lines = [f"## Candidate terms ({len(items)})"]
    for n in items:
        r = by_n[n]
        info = [f"seen in {r['freq']} strings"]
        if r["translation"]:
            info.append(f"currently {r['translation']}" + (f" (used as {r['sense']})" if r["sense"] else ""))
        cleaned_note = glossary.clean_note(r["note"])
        if cleaned_note:
            info.append(cleaned_note)
        lines.append(f"{n}| {r['term']}")
        lines.append(f"#   {' · '.join(info)}")
        for ex in json.loads(r["examples"] or "[]")[:2]:
            lines.append(f"#   e.g. {ex}")
    return PromptParts(static=_static(project, "glossary"), batch="\n".join(lines), shared=shared)


def glossary_prompt(
    project: Project,
    rows: list,
    items: list[int],
    decided_terms: str | None = None,
) -> str:
    return glossary_prompt_parts(project, rows, items, decided_terms=decided_terms).combined
