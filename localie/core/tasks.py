"""Agent tasks: claim a batch, build its workspace, check it, ingest it.

A workspace is a folder of plain text files. The agent (Claude Code, Gemini CLI,
Antigravity, or a human) only edits text; everything else happens here.

Task kinds
  translate  strings with status 'new'           -> translation.txt
  review     strings with status 'translated'    -> translation.txt (EN shown as notes)
  glossary   glossary candidates                 -> glossary.txt
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
from collections import Counter
from pathlib import Path

from . import align, db, glossary, langs, markup, plurals, qa, retention, risk
from .project import STUCK_AFTER, Project, text_hash

log = logging.getLogger(__name__)
_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/][^\s'\":,;]+|(?<![\w.])/(?:[^\s'\":,;]+/)+[^\s'\":,;]+)")


def _safe_sync_error(exc: Exception) -> str:
    if isinstance(exc, OSError) and getattr(exc, "strerror", None):
        msg = str(exc.strerror).strip()
    else:
        msg = (str(exc) or exc.__class__.__name__).splitlines()[0].strip()
    return _PATH_RE.sub("<path>", msg) or exc.__class__.__name__

_BLOCKED_FLAG = {
    "level": "warning",
    "code": "blocked",
    "msg": "the model refused this line (safety filter); try another model or translate it yourself",
}

WORK = "translation.txt"
SOURCE = "source.txt"
GLOSSARY_WORK = "glossary.txt"
BRIEF = "BRIEF.md"
TERMS = "new_terms.json"
SUMMARY = "notes.md"
MANIFEST = "task.json"
CONTEXT = "context.json"

KIND_ORDER = ["name", "rules", "description", "dialogue", "narration", "book"]
KIND_LABEL = {
    "name": "Names & labels", "rules": "Rules & tooltips", "description": "Descriptions",
    "dialogue": "Dialogue", "narration": "Narration", "book": "Books, letters & notes",
}
KIND_NOTES = {
    "name": "Names and labels: items, places, characters, buttons, menu entries, short UI texts. Short, consistent "
            "with the glossary; follow the target language's conventions for menus and buttons; no final full stop.",
    "rules": "Game-mechanics text (skills, effects, battle or system messages). Precise, consistent wording; keep "
             "every placeholder exactly.",
    "description": "Descriptions, tooltips, journal, quest and lore text. Written register, consistent tense.",
    "dialogue": "Spoken lines and player choices. Natural spoken language for the speaker; keep the address form "
                "(familiar/polite, singular/plural) consistent between the same characters.",
    "narration": "Narration addressed to the player. Keep the narrator's literary tone and any surrounding symbols.",
    "book": "Long texts (books, letters, notes, help pages). Keep line breaks where they are and the document's register.",
}
LINE = re.compile(r"^(\d+)(\.f)?\|[ \t]?(.*)$")


class TaskError(Exception):
    pass


class TaskNotFoundError(TaskError):
    pass


# ---- text escaping for one-line-per-string files ---------------------------------------
def escape(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("\r\n", "\n").replace("\n", "\\n").replace("\t", "\\t")


def unescape(text: str) -> str:
    out, i = [], 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            out.append({"n": "\n", "t": "\t", "\\": "\\"}.get(nxt, "\\" + nxt))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def parse_work(text: str) -> tuple[dict[int, dict], list[str]]:
    entries: dict[int, dict] = {}
    problems: list[str] = []
    for ln, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = LINE.match(line)
        if not m:
            problems.append(f"file line {ln}: missing the 'N|' prefix: {line[:70]}")
            continue
        n, fem, body = int(m.group(1)), bool(m.group(2)), unescape(m.group(3))
        slot = entries.setdefault(n, {})
        key = "f" if fem else "text"
        if key in slot:
            problems.append(f"number {n}{'.f' if fem else ''} appears twice")
        slot[key] = body
    return entries, problems


# ---- helpers ---------------------------------------------------------------------------
def _new_task_id(conn, kind: str, label: str = "") -> str:
    n = conn.execute("SELECT count(*) FROM tasks").fetchone()[0] + 1
    return f"t{n:04d}-{label or kind}"


def _manifest(folder: Path) -> dict:
    return json.loads((folder / MANIFEST).read_text(encoding="utf-8"))


def _task_row(project: Project, task_id: str | None, open_only: bool = True):
    conn = project.conn
    if task_id:
        row = conn.execute("SELECT * FROM tasks WHERE id=? OR id LIKE ?", (task_id, f"{task_id}-%")).fetchone()
        if row is None:
            raise TaskError(f"no task '{task_id}'")
        return row
    rows = conn.execute("SELECT * FROM tasks WHERE status='open' ORDER BY created_at").fetchall()
    if len(rows) == 1:
        return rows[0]
    if not rows:
        raise TaskError("no open tasks — run 'next' first")
    raise TaskError("several open tasks; pass the task id: " + ", ".join(r["id"] for r in rows))


def _header(project: Project, task_id: str, count: int, what: str) -> list[str]:
    c = project.config
    return [
        f"# Localie · {project.adapter.GAME_NAME} · {c.get('source_lang', 'English')} → {c['target_lang']} · task {task_id} · {count} {what}",
    ]


def _plain_words(text: str) -> set[str]:
    return langs.fuzzy_tokens(re.sub(r"<[^>]+>", " ", text or ""))


_STOP = set(langs.TM_ENGLISH_STOPWORDS)


def _content_words(text: str) -> set[str]:
    cleaned = re.sub(r"<[^>]+>|\[[^\]]+\]|\{[^}]+\}", " ", text or "")
    return langs.fuzzy_tokens(cleaned, stopwords=_STOP)


_UNSEGMENTED_TM_LIMIT = 50
_TM_CONJUNCTIVE_TERMS = 4
_TM_FALLBACK_TERMS = 2
_TM_FALLBACK_FTS_SCAN = 200
_TM_MAX_QUERIES = 40
_TM_STRONG_SCORE = 0.45


def _has_enough_tm_candidates(scored: dict[str, tuple[float, dict]], limit: int, max_chars: int) -> bool:
    """True when scored candidates already cover limit/max_chars with a re-ranking buffer."""
    if not scored:
        return False
    buffer = max(4, limit // 2)
    strong_count = 0
    strong_chars = 0
    total_chars = 0
    for score, item in scored.values():
        size = len(item["source"]) + len(item["target"])
        total_chars += size
        if score >= _TM_STRONG_SCORE:
            strong_count += 1
            strong_chars += size
    if strong_count >= limit + buffer:
        return True
    if strong_count >= min(limit, 4) and strong_chars >= int(max_chars * 1.5):
        return True
    if len(scored) >= limit * 2 + buffer and total_chars >= max_chars:
        return True
    return False


def _sample_bigrams(text: str, limit: int = 6) -> list[str]:
    grams = list(dict.fromkeys(langs.unsegmented_bigrams(text)))
    if len(grams) <= limit:
        return grams
    step = (len(grams) - 1) / (limit - 1)
    return [grams[round(i * step)] for i in range(limit)]


def similar_examples(project: Project, units: list, limit: int, max_chars: int | None = None,
                     exclude_ids: set[int] | None = None) -> list[dict]:
    """Already-translated lines that share vocabulary with this batch (translation memory)."""
    if max_chars is None:
        max_chars = project.settings.get("tm_example_chars", 4000)
    if limit <= 0 or max_chars <= 0:
        return []
    conn = project.conn
    excluded_ids = {u["id"] for u in units} | (exclude_ids or set())
    batch_hashes = {
        u["source_hash"] if "source_hash" in u.keys() else text_hash(u["source"])
        for u in units
    }
    scored: dict[str, tuple[float, dict]] = {}
    sample = [u for u in units if u["kind"] != "name"][:80]
    single_unit = len(sample) <= 1
    cand_limit = max(16, min(32, limit * 2)) if single_unit else 16
    fallback_limit = max(8, min(16, limit)) if single_unit else 8
    fallback_threshold = min(limit, 6) if single_unit else 4

    has_local_tm = conn.execute(
        "SELECT 1 FROM units WHERE status IN ('translated','checked','reviewed') "
        "AND COALESCE(origin, '') != 'propagated' LIMIT 1"
    ).fetchone() is not None

    seen_signatures: set[frozenset[str]] = set()
    queries_run = 0
    for u in sample if has_local_tm else ():
        if queries_run >= _TM_MAX_QUERIES:
            break
        if not single_unit and _has_enough_tm_candidates(scored, limit, max_chars):
            break
        mine = _content_words(u["source"])
        if not mine:
            continue
        sig = frozenset(mine)
        if sig in seen_signatures:
            continue
        seen_signatures.add(sig)
        fts_words = langs.fts_query_terms(mine, max_terms=max(_TM_CONJUNCTIVE_TERMS, _TM_FALLBACK_TERMS))
        has_unseg = any(langs.has_unsegmented_script(w) for w in mine)
        rows = []
        seen_row_ids: set[int] = set()
        if len(fts_words) >= 2:
            conj_query = langs.fts_conjunctive_query(
                fts_words, max_terms=_TM_CONJUNCTIVE_TERMS, column="{source source_plural}",
            )
            if conj_query:
                queries_run += 1
                try:
                    conj_rows = conn.execute(
                        "SELECT u.id, u.source, u.target, u.status, u.source_hash "
                        "FROM units_fts f JOIN units u ON u.id = f.rowid "
                        "WHERE units_fts MATCH ? AND u.status IN ('translated','checked','reviewed') "
                        "AND COALESCE(u.origin, '') != 'propagated' LIMIT ?",
                        (conj_query, cand_limit),
                    ).fetchall()
                except Exception:
                    conj_rows = []
                for r in conj_rows:
                    rows.append(r)
                    seen_row_ids.add(r["id"])
        if len(rows) < fallback_threshold and fts_words and queries_run < _TM_MAX_QUERIES:
            fb_query = langs.fts_fallback_query(
                fts_words, max_terms=_TM_FALLBACK_TERMS, column="{source source_plural}",
            )
            if fb_query:
                queries_run += 1
                try:
                    fb_rows = conn.execute(
                        "SELECT u.id, u.source, u.target, u.status, u.source_hash "
                        "FROM (SELECT rowid FROM units_fts WHERE units_fts MATCH ? LIMIT ?) f "
                        "JOIN units u ON u.id = f.rowid "
                        "WHERE u.status IN ('translated','checked','reviewed') "
                        "AND COALESCE(u.origin, '') != 'propagated' LIMIT ?",
                        (fb_query, _TM_FALLBACK_FTS_SCAN, fallback_limit),
                    ).fetchall()
                except Exception:
                    fb_rows = []
                for r in fb_rows:
                    if r["id"] not in seen_row_ids:
                        rows.append(r)
                        seen_row_ids.add(r["id"])
        if not rows and has_unseg and queries_run < _TM_MAX_QUERIES:
            cleaned = re.sub(r"<[^>]+>|\[[^\]]+\]|\{[^}]+\}", " ", u["source"] or "")
            probes = _sample_bigrams(cleaned, limit=6)
            if len(probes) >= 2:
                cond = " OR ".join("instr(source, ?) > 0" for _ in probes)
                queries_run += 1
                try:
                    rows = conn.execute(
                        "SELECT id, source, target, status, source_hash FROM units "
                        "WHERE status IN ('translated','checked','reviewed') "
                        "AND COALESCE(origin, '') != 'propagated' "
                        "AND target IS NOT NULL AND target != '' AND length(source) <= 400 "
                        f"AND ({cond}) LIMIT ?",
                        (*probes, _UNSEGMENTED_TM_LIMIT),
                    ).fetchall()
                except Exception:
                    rows = []
        if not rows:
            continue
        for r in rows:
            if (r["id"] in excluded_ids or r["source_hash"] in batch_hashes
                    or not r["target"] or len(r["source"]) > 400):
                continue  # long passages make poor, expensive examples
            theirs = _content_words(r["source"])
            if not theirs:
                continue
            sim = len(mine & theirs) / max(1, len(mine | theirs))
            if sim < 0.3:
                continue
            bonus = {"reviewed": 0.3, "checked": 0.1}.get(r["status"], 0)
            key = r["source_hash"] or str(r["id"])
            if key not in scored or scored[key][0] < sim + bonus:
                item = dict(r)
                item["similarity"] = max(0, min(100, round(sim * 100)))
                scored[key] = (sim + bonus, item)
    ranked = sorted(scored.values(), key=lambda x: (-x[0], x[1]["id"]))
    picked: list[dict] = []
    total_chars = 0
    for _, r in ranked:
        size = len(r["source"]) + len(r["target"])
        if total_chars + size > max_chars:
            continue
        picked.append(r)
        total_chars += size
        if len(picked) >= limit:
            break
    if len(picked) < limit and total_chars < max_chars:
        from . import tm

        exclude_sources = {r["source"] for r in picked} | {u["source"] for u in units}
        picked.extend(
            tm.query_similar(
                project,
                sample,
                limit=limit - len(picked),
                max_chars=max_chars - total_chars,
                exclude_sources=exclude_sources,
            )
        )
    return picked


def _brief(project: Project, task_id: str, kind: str, units: list, matches: list[dict], examples: list[dict],
           commands: bool = True) -> str:
    c = project.config
    lang, src_lang = c["target_lang"], c.get("source_lang", "English")
    kinds = Counter(u["kind"] for u in units)
    kinds_txt = ", ".join(f"{KIND_LABEL.get(k, k)}: {n}" for k, n in kinds.most_common())
    out = []
    if kind == "review":
        out.append(f"# Review {len(units)} {lang} translations — {project.adapter.GAME_NAME}\n")
        out.append(f"Task `{task_id}` · {kinds_txt}\n")
        out.append("## How to do this task\n")
        out.append(f"1. Read this whole brief: game context, style rules, glossary terms.\n"
                   f"2. In `{WORK}`, each `N|` line holds the current {lang} translation; the line above it, "
                   f"starting with `#   EN:`, is the {src_lang} original.\n"
                   f"3. Fix any line that is wrong, unnatural, inconsistent with the glossary or the rest of the "
                   f"batch, or that breaks a style rule. Leave good lines exactly as they are.\n"
                   f"4. Report glossary problems or new recurring terms in `{TERMS}` (see the format below).\n")
    else:
        out.append(f"# Translate {len(units)} strings — {project.adapter.GAME_NAME} — {src_lang} → {lang}\n")
        out.append(f"Task `{task_id}` · {kinds_txt}\n")
        out.append("## How to do this task\n")
        out.append(f"1. Read this whole brief: game context, style rules, glossary terms and similar lines.\n"
                   f"2. Edit `{WORK}`: replace the {src_lang} after each `N|` with {lang}. `{SOURCE}` keeps an untouched "
                   f"copy of the original. Long files: read everything first, then write in passes of ~100 lines; "
                   f"lines still in {src_lang} are simply not done yet.\n"
                   f"3. Add every **new** recurring name, place, organisation, creature, item or game term that is not "
                   f"in the glossary to `{TERMS}` — never everyday words, and never a rendering that only fits one "
                   f"scene (a nickname, an insult, someone's way of addressing another).\n")
    out.append(f"   Format: `[{{\"term\": \"Gauntlet of Shar\", \"translation\": \"…\", \"type\": \"location\", "
               f"\"gender\": \"neuter\", \"note\": \"why\"}}]` — types: {', '.join(glossary.TYPES)}. "
               f"`term` and `translation` are bare dictionary forms: no article (\"Absolute\", not \"The Absolute\"), "
               f"nominative singular, normal accents. "
               f"`gender` is the grammatical gender of the {lang} noun (or the person's gender). "
               f"For a word that also means something else, add `\"sense\": \"…\"` (the sense in which it is the term, "
               f"e.g. \"the menu command\"). To correct an existing glossary term add `\"update\": true`.\n")
    if commands:
        py = r".venv\Scripts\python.exe -m localie"
        out.append(f"5. From the Localie folder run `{py} check {task_id}` (reports problems, changes nothing), fix "
                   f"the listed lines, then `{py} submit {task_id}`. Then `{py} next` for the next batch.\n")
    else:
        out.append("5. When every line is done, reply DONE. Do not run commands or create other files.\n")
    extras = getattr(project.adapter, "PROMPT_EXTRAS", None) or {}
    markup_rule = extras.get("brief_markup") or getattr(
        project.adapter, "MARKUP_HELP", "Keep every tag and placeholder exactly as written."
    )
    out.append("### Format rules for the work file\n")
    out.append("- One string per `N|` line; keep every number exactly once and do not merge or split lines.\n"
               f"- {markup_rule}\n"
               "- `\\n` is a line break inside the string: keep the same number of them.\n"
               "- Lines starting with `#` are notes and are ignored.\n"
               "- `N| =` keeps the original text unchanged — only for strings that must stay as they are "
               "(symbols, codes, a name deliberately kept in Latin letters).\n"
               + extras.get("brief_format_extra", ""))
    guide = project.read_text("context_guide.md").strip()
    out.append("## Game context\n")
    out.append((guide or "_No context guide yet._") + "\n")
    style = project.read_text("style_rules.md").strip()
    if style:
        out.append("## Style rules\n")
        out.append(style + "\n")
    present = [k for k in KIND_ORDER if k in kinds]
    if present:
        out.append("## Notes for the kinds of text in this batch\n")
        notes = getattr(project.adapter, "KIND_NOTES", KIND_NOTES)
        for k in present:
            out.append(f"- **{KIND_LABEL[k]}** — {notes.get(k, KIND_NOTES[k])}")
        out.append("")
    out.append("## Glossary terms in this batch\n")
    if matches:
        out.append(f"Use these renderings where a line uses the word as this game term, declined for case/number as "
                   f"the sentence needs. Where the word means something else (an everyday word, a verb, an idiom), "
                   f"translate it by its meaning in the sentence; a term marked \"only as …\" applies only in that sense. "
                   f"`[proposed]` terms are not reviewed yet but must still be used consistently.\n")
        out.extend(glossary.brief_lines(matches, include_status=True))
        out.append("")
    else:
        out.append("_No glossary terms found in this batch._\n")
    if examples:
        out.append("## Similar lines already translated (stay consistent with these)\n")
        for e in examples:
            out.append(f"- EN: {escape(e['source'])}\n  {lang}: {escape(e['target'])}")
        out.append("")
    return "\n".join(out)


def _dialog_info(project: Project, units: list) -> dict:
    groups = sorted({u["grp"] for u in units if u["grp"]})
    if not groups:
        return {}
    rows = project.conn.execute(f"SELECT grp, synopsis, trigger FROM dialogs WHERE grp IN ({','.join('?' * len(groups))})",
                                groups).fetchall()
    return {r["grp"]: {"synopsis": r["synopsis"] or "", "trigger": r["trigger"] or ""} for r in rows}


def group_label(project: Project) -> str:
    """What a group of lines is: a conversation read from the game's scene data, or a section of a file."""
    return getattr(project.adapter, "GROUP_LABEL", "Conversation")


def group_title(project: Project, grp: str) -> str:
    title = getattr(project.adapter, "group_title", None)
    return title(grp) if title else grp


def _speaker_genders(project: Project, units: list) -> dict:
    """Speaker -> gender, from the glossary's character entries (for agreement in gendered languages)."""
    names = sorted({u["speaker"] for u in units if u["speaker"] and not u["speaker"].startswith(("Player", "Narrator"))})
    if not names:
        return {}
    by_term = {
        (r.get("term") or "").strip().lower(): r["gender"]
        for r in glossary.usable_rows(project.conn, project=project)
        if (r.get("gender") or "").strip() and (r.get("term") or "").strip()
    }
    return {n: by_term[n.strip().lower()] for n in names if n.strip().lower() in by_term}


AROUND = 2  # translated lines shown before/after a line whose conversation is not all in the batch
AROUND_LINE_MAX = 180  # max characters kept per neighbor source/target string (with ellipsis when trimmed)
DEFAULT_AROUND_CHARS = 8000


def _truncate_around(text: str | None, max_chars: int = AROUND_LINE_MAX) -> str:
    """Cap a surrounding-context source/target string, appending an ellipsis when trimmed."""
    s = text or ""
    if max_chars <= 0:
        return ""
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 1].rstrip() + "…"


def _format_around_line(speaker: str | None, source: str, target: str) -> str:
    sp = f"{speaker}: " if speaker else ""
    return f"#   (already translated) {sp}{escape(_truncate_around(source))} → {escape(_truncate_around(target))}"


def _around(
    project: Project,
    units: list,
    seen_ids: set[int] | None = None,
    max_chars: int | None = None,
) -> dict[str, dict]:
    """For a batch that holds only part of a conversation (strings sent back to be translated
    again, leftovers), the already translated lines next to each of its lines, so the model still
    sees the exchange: {n: {"before": [[speaker, source, translation], ...], "after": [...]}}.

    Allocates ``max_chars`` (defaulting to ``around_chars``) in two distance tiers:
    Pass 1 includes immediate neighbors (``abs(nb_ord - ord) == 1``) across the batch first;
    Pass 2 fills remaining capacity with second-degree neighbors (``abs(nb_ord - ord) == 2``).
    """
    if max_chars is None:
        max_chars = project.settings.get("around_chars", DEFAULT_AROUND_CHARS)
    if max_chars <= 0:
        return {}
    by_grp: dict[str, list[tuple[int, int]]] = {}
    batch = {u["id"] for u in units}
    for n, u in enumerate(units, 1):
        if u["grp"]:
            by_grp.setdefault(u["grp"], []).append((u["id"], n))
    candidates: list[tuple[int, int, int, int, str, object]] = []
    for grp, grp_units in by_grp.items():
        all_rows = project.conn.execute(
            "SELECT id, ord, speaker, source, target, status FROM units WHERE grp=? ORDER BY ord, id",
            (grp,),
        ).fetchall()
        if not all_rows:
            continue
        pos_by_id = {r["id"]: idx for idx, r in enumerate(all_rows)}
        batch_items = sorted((pos_by_id[uid], n) for uid, n in grp_units if uid in pos_by_id)
        for k, (idx, n) in enumerate(batch_items):
            lo = max(0, idx - AROUND) if k == 0 else max(idx - AROUND, batch_items[k - 1][0] + AROUND + 1)
            hi = (min(len(all_rows) - 1, idx + AROUND) if k + 1 == len(batch_items)
                  else min(idx + AROUND, batch_items[k + 1][0] - 1))
            for i in range(lo, hi + 1):
                r = all_rows[i]
                if (i == idx or r["id"] in batch or r["target"] is None
                        or r["status"] not in ("translated", "checked", "reviewed")):
                    continue
                candidates.append((abs(i - idx), n, 0, i, "before", r) if i < idx else (i - idx, n, 1, i, "after", r))
    if not candidates:
        return {}
    candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3]))
    kept: dict[int, dict[str, list]] = {}
    total_chars = 0
    for _dist, n, _side_ord, pos, side, r in candidates:
        cost = _around_line_chars(r["speaker"], r["source"], r["target"])
        if total_chars + cost > max_chars:
            continue
        total_chars += cost
        slot = kept.setdefault(n, {"before": [], "after": []})
        slot[side].append((pos, r))
        if seen_ids is not None:
            seen_ids.add(r["id"])
        if total_chars >= max_chars:
            break
    out: dict[str, dict] = {}
    for n in sorted(kept):
        before_rows = [r for _, r in sorted(kept[n]["before"], key=lambda x: x[0])]
        after_rows = [r for _, r in sorted(kept[n]["after"], key=lambda x: x[0])]
        if before_rows or after_rows:
            out[str(n)] = {
                "before": [[r["speaker"] or "", _truncate_around(r["source"]), _truncate_around(r["target"])] for r in before_rows],
                "after": [[r["speaker"] or "", _truncate_around(r["source"]), _truncate_around(r["target"])] for r in after_rows],
            }
    return out


def around_lines(entries: list) -> list[str]:
    return [_format_around_line(sp, src, tgt) for sp, src, tgt in entries]


def _context_notes(project: Project, u, twins: int) -> list[str]:
    notes = []
    if u["speaker"]:
        notes.append(f"# {u['speaker']}:")
    if u["context"]:
        label = getattr(project.adapter, "NOTE_LABEL", "context")
        notes.append(f"#   ({label}: {escape(u['context'])[:300]})")
    plural = plurals.note(u, project.lang)
    if plural:
        notes.append(f"#   ({plural})")
    if twins >= 3:
        notes.append(f"#   (this exact text is used {twins}× in the game)")
    if project.settings.get("include_reference") and u["ref"]:
        notes.append(f"#   old machine translation (may be wrong): {escape(u['ref'])}")
    if u["target"] and "[source changed" in (u["note"] or ""):
        notes.append(f"#   translation of the previous version of this text: {escape(u['target'])}")
    return notes


_REVIEW_BANDS = ((0, 70, 100), (1, 40, 69), (2, 1, 39), (3, 0, 0))
_KNOWN_KINDS_SQL = ",".join(f"'{k}'" for k in KIND_ORDER)


def _iter_nogrp_rows(conn, base_where: str, base_params: tuple, unit_kind: str, page_size: int):
    """Yield rows for a standalone (grp IS NULL) kind in exact (ord, id) order using partial indexes."""
    # Phase 1: ord IS NULL (sorts before all non-NULL ord values in SQLite)
    last_id: int | None = None
    while True:
        if last_id is None:
            sql = f"SELECT * FROM units WHERE {base_where} AND grp IS NULL AND kind = ? AND ord IS NULL ORDER BY id LIMIT ?"
            params = (*base_params, unit_kind, page_size)
        else:
            sql = f"SELECT * FROM units WHERE {base_where} AND grp IS NULL AND kind = ? AND ord IS NULL AND id > ? ORDER BY id LIMIT ?"
            params = (*base_params, unit_kind, last_id, page_size)
        rows = conn.execute(sql, params).fetchall()
        if not rows:
            break
        yield from rows
        if len(rows) < page_size:
            break
        last_id = rows[-1]["id"]

    # Phase 2: ord IS NOT NULL
    last_ord: int | None = None
    last_id = None
    while True:
        if last_ord is None:
            sql = f"SELECT * FROM units WHERE {base_where} AND grp IS NULL AND kind = ? AND ord IS NOT NULL ORDER BY ord, id LIMIT ?"
            params = (*base_params, unit_kind, page_size)
        else:
            sql = (f"SELECT * FROM units WHERE {base_where} AND grp IS NULL AND kind = ? AND ord IS NOT NULL "
                   f"AND (ord, id) > (?, ?) ORDER BY ord, id LIMIT ?")
            params = (*base_params, unit_kind, last_ord, last_id, page_size)
        rows = conn.execute(sql, params).fetchall()
        if not rows:
            break
        yield from rows
        if len(rows) < page_size:
            break
        last_ord, last_id = rows[-1]["ord"], rows[-1]["id"]


def _iter_grp_rows(conn, base_where: str, base_params: tuple, unit_kind: str | None, page_size: int):
    """Yield grouped (grp IS NOT NULL) rows in (grp, ord, id) order using partial indexes."""
    kind_sql = " AND kind = ?" if unit_kind else ""
    kind_params = (unit_kind,) if unit_kind else ()
    cursor_mode = "start"  # start | null_ord | nonnull_ord | after_grp
    last_grp: str | None = None
    last_ord: int | None = None
    last_id: int | None = None
    while True:
        if cursor_mode == "start":
            sql = f"SELECT * FROM units WHERE {base_where} AND grp IS NOT NULL{kind_sql} ORDER BY grp, ord, id LIMIT ?"
            params = (*base_params, *kind_params, page_size)
        elif cursor_mode == "null_ord":
            sql = (f"SELECT * FROM units WHERE {base_where} AND grp IS NOT NULL{kind_sql} "
                   f"AND grp = ? AND ord IS NULL AND id > ? ORDER BY id LIMIT ?")
            params = (*base_params, *kind_params, last_grp, last_id, page_size)
        elif cursor_mode == "nonnull_ord":
            sql = (f"SELECT * FROM units WHERE {base_where} AND grp IS NOT NULL{kind_sql} "
                   f"AND grp = ? AND ord IS NOT NULL ORDER BY ord, id LIMIT ?")
            params = (*base_params, *kind_params, last_grp, page_size)
        elif cursor_mode == "after_grp":
            sql = (f"SELECT * FROM units WHERE {base_where} AND grp IS NOT NULL{kind_sql} "
                   f"AND grp > ? ORDER BY grp, ord, id LIMIT ?")
            params = (*base_params, *kind_params, last_grp, page_size)
        else:  # rowval: (grp, ord, id) > (?, ?, ?)
            sql = (f"SELECT * FROM units WHERE {base_where} AND grp IS NOT NULL{kind_sql} "
                   f"AND (grp, ord, id) > (?, ?, ?) ORDER BY grp, ord, id LIMIT ?")
            params = (*base_params, *kind_params, last_grp, last_ord, last_id, page_size)

        rows = conn.execute(sql, params).fetchall()
        if not rows:
            if cursor_mode == "null_ord":
                cursor_mode = "nonnull_ord"
                continue
            if cursor_mode == "nonnull_ord":
                cursor_mode = "after_grp"
                continue
            break
        yield from rows
        last = rows[-1]
        last_grp, last_ord, last_id = last["grp"], last["ord"], last["id"]
        if len(rows) < page_size:
            if cursor_mode == "null_ord":
                cursor_mode = "nonnull_ord"
                continue
            if cursor_mode == "nonnull_ord":
                cursor_mode = "after_grp"
                continue
            break
        cursor_mode = "null_ord" if last_ord is None else "rowval"


def _iter_other_nogrp_rows(conn, base_where: str, base_params: tuple, page_size: int):
    """Fallback for any custom unit kind not in KIND_ORDER."""
    exists = conn.execute(
        f"SELECT 1 FROM units WHERE {base_where} AND grp IS NULL AND kind NOT IN ({_KNOWN_KINDS_SQL}) LIMIT 1",
        base_params,
    ).fetchone()
    if not exists:
        return
    offset = 0
    while True:
        rows = conn.execute(
            f"SELECT * FROM units WHERE {base_where} AND grp IS NULL AND kind NOT IN ({_KNOWN_KINDS_SQL}) "
            f"ORDER BY ord, id LIMIT ? OFFSET ?",
            (*base_params, page_size, offset),
        ).fetchall()
        if not rows:
            break
        yield from rows
        if len(rows) < page_size:
            break
        offset += len(rows)


_REVIEW_CONTEXT_PREFIX_LEN = len("#   context: ") + 1
_REVIEW_FLAGS_PREFIX_LEN = len("#   automatic check: ") + 1
_REVIEW_GROUP_HEADER_OVERHEAD = len("# === Conversation:  ===\n")
_REVIEW_SYNOPSIS_PREFIX_LEN = len("# About: ") + 1


def _review_base_chars(r) -> int:
    """Per-unit review prompt characters: source, target, optional context note, and optional QA flags."""
    size = len(r["source"]) + len(r["target"] or "")
    ctx_note = r["context"]
    if ctx_note:
        size += _REVIEW_CONTEXT_PREFIX_LEN + len(escape(ctx_note)[:300])
    raw_flags = r["flags"]
    if raw_flags:
        try:
            parsed = json.loads(raw_flags)
        except (TypeError, ValueError):
            parsed = ()
        if isinstance(parsed, list):
            msgs = [str(f["msg"]) for f in parsed if isinstance(f, dict) and f.get("msg")]
            if msgs:
                size += _REVIEW_FLAGS_PREFIX_LEN + len("; ".join(msgs)[:300])
    return size


def _around_line_chars(speaker: str | None, source: str, target: str) -> int:
    return len(_format_around_line(speaker, source, target)) + 1


def _prefetch_around_neighbors(
    conn,
    lane_rows: list,
    around_chars: int = DEFAULT_AROUND_CHARS,
) -> dict[int, list[tuple[int, int]]]:
    """Batch-load nearby translated neighbor sizes (truncated) by positional (ord, id) rank."""
    if around_chars <= 0:
        return {}
    cands_by_grp: dict[str, set[int]] = {}
    for r in lane_rows:
        grp = r["grp"]
        if grp:
            cands_by_grp.setdefault(grp, set()).add(r["id"])
    if not cands_by_grp:
        return {}

    grps = sorted(cands_by_grp)
    cand_nb_ids: dict[int, list[int]] = {}
    needed_nb_ids: set[int] = set()
    for start in range(0, len(grps), 500):
        chunk = grps[start:start + 500]
        rows = conn.execute(
            f"SELECT grp, id FROM units WHERE grp IN ({','.join('?' * len(chunk))}) "
            f"ORDER BY grp, ord, id",
            chunk,
        ).fetchall()
        grp_ids: dict[str, list[int]] = {}
        for row in rows:
            grp_ids.setdefault(row["grp"], []).append(row["id"])
        for grp, ids in grp_ids.items():
            cands = cands_by_grp[grp]
            n_ids = len(ids)
            for idx, uid in enumerate(ids):
                if uid not in cands:
                    continue
                lo = max(0, idx - AROUND)
                hi = min(n_ids - 1, idx + AROUND)
                nbs = [ids[i] for i in range(lo, hi + 1) if i != idx]
                if nbs:
                    cand_nb_ids[uid] = nbs
                    needed_nb_ids.update(nbs)

    if not needed_nb_ids:
        return {}

    nb_chars: dict[int, int] = {}
    nb_id_list = sorted(needed_nb_ids)
    for start in range(0, len(nb_id_list), 500):
        chunk = nb_id_list[start:start + 500]
        rows = conn.execute(
            f"SELECT id, speaker, source, target FROM units "
            f"WHERE id IN ({','.join('?' * len(chunk))}) "
            f"AND target IS NOT NULL AND status IN ('translated','checked','reviewed')",
            chunk,
        ).fetchall()
        for row in rows:
            nb_chars[row["id"]] = _around_line_chars(row["speaker"], row["source"], row["target"])

    if not nb_chars:
        return {}

    neighbors_by_id: dict[int, list[tuple[int, int]]] = {}
    for uid, nbs in cand_nb_ids.items():
        eligible = [(nb_id, nb_chars[nb_id]) for nb_id in nbs if nb_id in nb_chars]
        if eligible:
            neighbors_by_id[uid] = eligible
    return neighbors_by_id


def _prefetch_review_context(
    conn,
    lane_rows: list,
    around_chars: int = DEFAULT_AROUND_CHARS,
) -> tuple[dict[str, int], dict[int, list[tuple[int, int]]]]:
    """Batch-load per-conversation header/synopsis sizes and nearby translated neighbor sizes for review rows."""
    grps = sorted({r["grp"] for r in lane_rows if r["grp"]})
    if not grps:
        return {}, {}

    synopses: dict[str, str] = {}
    for start in range(0, len(grps), 500):
        chunk = grps[start:start + 500]
        rows = conn.execute(
            f"SELECT grp, synopsis FROM dialogs WHERE grp IN ({','.join('?' * len(chunk))})",
            chunk,
        ).fetchall()
        for row in rows:
            if row["synopsis"]:
                synopses[row["grp"]] = row["synopsis"]

    grp_header_chars: dict[str, int] = {}
    for grp in grps:
        total = _REVIEW_GROUP_HEADER_OVERHEAD + len(grp)
        syn = synopses.get(grp)
        if syn:
            total += _REVIEW_SYNOPSIS_PREFIX_LEN + len(escape(syn)[:500])
        grp_header_chars[grp] = total

    neighbors_by_id = _prefetch_around_neighbors(conn, lane_rows, around_chars=around_chars)
    return grp_header_chars, neighbors_by_id


def _around_row_delta(
    r,
    picked_ids: set[int],
    counted_neighbors: dict[int, int],
    counted_around_total: int,
    neighbors_by_id: dict[int, list[tuple[int, int]]],
    around_chars: int = DEFAULT_AROUND_CHARS,
) -> tuple[int, list[tuple[int, int]], int]:
    """Return (capped_around_delta, newly_counted_neighbors, next_counted_around_total) for adding ``r``."""
    if around_chars <= 0:
        return 0, [], counted_around_total
    if not r["grp"]:
        return 0, [], counted_around_total
    new_neighbors: list[tuple[int, int]] = []
    next_total = counted_around_total
    rid = r["id"]
    if rid in counted_neighbors:
        next_total -= counted_neighbors[rid]
    for nb_id, nb_len in neighbors_by_id.get(rid, ()):
        if nb_id == rid or nb_id in picked_ids or nb_id in counted_neighbors:
            continue
        next_total += nb_len
        new_neighbors.append((nb_id, nb_len))
    prev_charged = min(counted_around_total, around_chars)
    next_charged = min(next_total, around_chars)
    return next_charged - prev_charged, new_neighbors, next_total


def _review_row_delta(
    r,
    cur_grp: str | None,
    picked_ids: set[int],
    counted_neighbors: dict[int, int],
    grp_header_chars: dict[str, int],
    neighbors_by_id: dict[int, list[tuple[int, int]]],
    counted_around_total: int | None = None,
    around_chars: int = DEFAULT_AROUND_CHARS,
) -> tuple[int, list[tuple[int, int]]]:
    """Return (char_delta, newly_counted_neighbors) for adding review row ``r`` to the batch."""
    if counted_around_total is None:
        counted_around_total = sum(counted_neighbors.values())
    delta = _review_base_chars(r)
    grp = r["grp"]
    if grp and grp != cur_grp:
        delta += grp_header_chars.get(grp, _REVIEW_GROUP_HEADER_OVERHEAD + len(grp))
    around_delta, new_neighbors, _ = _around_row_delta(
        r, picked_ids, counted_neighbors, counted_around_total, neighbors_by_id, around_chars
    )
    return delta + around_delta, new_neighbors


def _translate_row_delta(
    r,
    picked_ids: set[int],
    counted_neighbors: dict[int, int],
    counted_around_total: int,
    neighbors_by_id: dict[int, list[tuple[int, int]]],
    around_chars: int = DEFAULT_AROUND_CHARS,
) -> tuple[int, list[tuple[int, int]], int]:
    """Return (char_delta, newly_counted_neighbors, next_counted_around_total) for adding translate row ``r``."""
    around_delta, new_neighbors, next_total = _around_row_delta(
        r, picked_ids, counted_neighbors, counted_around_total, neighbors_by_id, around_chars
    )
    return len(r["source"]) + around_delta, new_neighbors, next_total


def _review_tail_fits(
    tail_rows: list,
    chars: int,
    max_chars: int,
    cur_grp: str | None,
    picked_ids: set[int],
    counted_neighbors: dict[int, int],
    grp_header_chars: dict[str, int],
    neighbors_by_id: dict[int, list[tuple[int, int]]],
    counted_around_total: int | None = None,
    around_chars: int = DEFAULT_AROUND_CHARS,
) -> bool:
    sim_chars = chars
    sim_grp = cur_grp
    sim_ids = set(picked_ids)
    sim_counted = dict(counted_neighbors)
    sim_around_total = sum(sim_counted.values()) if counted_around_total is None else counted_around_total
    for x in tail_rows:
        delta, new_nbs = _review_row_delta(
            x, sim_grp, sim_ids, sim_counted, grp_header_chars, neighbors_by_id,
            counted_around_total=sim_around_total, around_chars=around_chars,
        )
        sim_chars += delta
        if sim_chars > max_chars:
            return False
        rid = x["id"]
        sim_ids.add(rid)
        removed = sim_counted.pop(rid, 0)
        sim_around_total -= removed
        for nb_id, nb_len in new_nbs:
            sim_counted[nb_id] = nb_len
            sim_around_total += nb_len
        sim_grp = x["grp"]
    return True


def _translate_tail_fits(
    tail_rows: list,
    chars: int,
    max_chars: int,
    picked_ids: set[int],
    counted_neighbors: dict[int, int],
    neighbors_by_id: dict[int, list[tuple[int, int]]],
    counted_around_total: int,
    around_chars: int = DEFAULT_AROUND_CHARS,
) -> bool:
    sim_chars = chars
    sim_ids = set(picked_ids)
    sim_counted = dict(counted_neighbors)
    sim_around_total = counted_around_total
    for x in tail_rows:
        delta, new_nbs, next_total = _translate_row_delta(
            x, sim_ids, sim_counted, sim_around_total, neighbors_by_id, around_chars
        )
        sim_chars += delta
        if sim_chars > max_chars:
            return False
        rid = x["id"]
        sim_ids.add(rid)
        sim_counted.pop(rid, None)
        for nb_id, nb_len in new_nbs:
            sim_counted[nb_id] = nb_len
        sim_around_total = next_total
    return True


def _select_candidates(
    conn,
    kind: str,
    unit_kind: str | None,
    max_units: int,
    max_chars: int,
    busy: set[str],
    min_risk: int = 0,
    around_chars: int = DEFAULT_AROUND_CHARS,
) -> tuple[list, set[str], str | None]:
    """Select the next batch using indexed tier queries in exact priority order."""
    if kind == "review":
        bands = [(b, lo, hi) for b, lo, hi in _REVIEW_BANDS if min_risk <= hi]
    else:
        bands = [(None, 0, 100)]

    tiers: list[tuple[str, str | None]] = []
    if unit_kind in (None, "name"):
        tiers.append(("nogrp", "name"))
    tiers.append(("grp", unit_kind))
    if unit_kind is None:
        tiers.extend(("nogrp", k) for k in KIND_ORDER[1:])
        tiers.append(("nogrp_other", None))
    elif unit_kind != "name":
        tiers.append(("nogrp", unit_kind))

    active_page = max(64, min(max_units * 4, 1500))
    lane_rows: list = []
    seen_hashes: set[str] = set()
    first_kind: str | None = None
    lookahead = int(max_units * 1.5) + 2
    done = False

    for band_idx, band_lo, _band_hi in bands:
        if kind == "review":
            base_where = (
                f"status = 'translated' AND task_id IS NULL AND coalesce(origin, '') != 'human' "
                f"AND ({db.RISK_BAND_EXPR}) = ?"
            )
            base_params: tuple = (band_idx,)
            if min_risk > band_lo:
                base_where += " AND risk >= ?"
                base_params += (min_risk,)
        else:
            base_where = "status = 'new' AND task_id IS NULL"
            base_params = ()

        for tier_type, tier_kind in tiers:
            if tier_type == "nogrp":
                row_iter = _iter_nogrp_rows(conn, base_where, base_params, tier_kind, active_page)
            elif tier_type == "grp":
                row_iter = _iter_grp_rows(conn, base_where, base_params, tier_kind, active_page)
            else:
                row_iter = _iter_other_nogrp_rows(conn, base_where, base_params, active_page)

            for r in row_iter:
                if r["source_hash"] in busy or r["source_hash"] in seen_hashes:
                    continue
                lane = "dialog" if r["grp"] else r["kind"]
                if first_kind is None:
                    first_kind = lane
                lane_rows.append(r)
                seen_hashes.add(r["source_hash"])
                if len(lane_rows) >= lookahead:
                    done = True
                    break
            if done:
                break
        if done:
            break

    grp_header_chars: dict[str, int] = {}
    neighbors_by_id: dict[int, list[tuple[int, int]]] = {}
    if lane_rows:
        if kind == "review":
            grp_header_chars, neighbors_by_id = _prefetch_review_context(conn, lane_rows, around_chars=around_chars)
        elif around_chars > 0:
            neighbors_by_id = _prefetch_around_neighbors(conn, lane_rows, around_chars=around_chars)

    total = len(lane_rows)
    # If remaining eligible lines in this lane would leave a tail smaller than 20% of
    # max_units, split them evenly across the final two batches.
    limit = (total + 1) // 2 if max_units < total < max_units * 1.2 else max_units
    picked: list = []
    hashes: set[str] = set()
    chars = 0
    char_limit = max_chars
    if kind != "review" and total < lookahead and lane_rows:
        total_chars = sum(len(r["source"]) for r in lane_rows)
        if max_chars < total_chars < max_chars * 1.2:
            char_limit = (total_chars + 1) // 2
    cur_grp: str | None = None
    picked_ids: set[int] = set()
    counted_neighbors: dict[int, int] = {}
    counted_around_total = 0
    source_chars = 0   # the lines themselves, without the context around them: what char_limit balances
    for idx, r in enumerate(lane_rows):
        if kind == "review":
            size, new_nbs = _review_row_delta(
                r, cur_grp, picked_ids, counted_neighbors, grp_header_chars, neighbors_by_id,
                counted_around_total=counted_around_total, around_chars=around_chars,
            )
        else:
            size, new_nbs, _ = _translate_row_delta(
                r, picked_ids, counted_neighbors, counted_around_total, neighbors_by_id,
                around_chars=around_chars,
            )
        if picked and (len(picked) >= limit or chars + size > max_chars
                       or source_chars + len(r["source"]) > char_limit):
            same_grp = bool(r["grp"] and r["grp"] == picked[-1]["grp"])
            over_review_chars = kind == "review" and chars + size > max_chars
            if over_review_chars or not same_grp or len(picked) >= max_units * 1.5:
                # If finishing a conversation group pushed us past limit and only a tiny tail
                # (<= 10% over max_units, < 20% of max_units remaining) is left, absorb it if
                # it stays within max_chars.
                rem = total - idx
                tail_fits = False
                if not over_review_chars and not same_grp and total <= max_units * 1.1 and rem < max_units * 0.2:
                    if kind == "review":
                        tail_fits = _review_tail_fits(
                            lane_rows[idx:], chars, max_chars, cur_grp, picked_ids,
                            counted_neighbors, grp_header_chars, neighbors_by_id,
                            counted_around_total=counted_around_total, around_chars=around_chars,
                        )
                    else:
                        rem_chars = sum(len(x["source"]) for x in lane_rows[idx:])
                        tail_fits = rem_chars < max_chars * 0.2 and _translate_tail_fits(
                            lane_rows[idx:], chars, int(max_chars * 1.1), picked_ids,
                            counted_neighbors, neighbors_by_id,
                            counted_around_total=counted_around_total, around_chars=around_chars,
                        )
                if not tail_fits:
                    break
        picked.append(r)
        hashes.add(r["source_hash"])
        chars += size
        source_chars += len(r["source"])
        if kind == "review" or neighbors_by_id:
            rid = r["id"]
            picked_ids.add(rid)
            removed = counted_neighbors.pop(rid, 0)
            counted_around_total -= removed
            for nb_id, nb_len in new_nbs:
                counted_neighbors[nb_id] = nb_len
                counted_around_total += nb_len
            cur_grp = r["grp"]

    if picked:
        picked_lanes = {("dialog" if r["grp"] else r["kind"]) for r in picked}
        if unit_kind is not None:
            batch_kind = unit_kind if len(picked_lanes) > 1 else first_kind
        else:
            batch_kind = "mixed" if len(picked_lanes) > 1 else first_kind
    else:
        batch_kind = first_kind
    return picked, hashes, batch_kind


def _busy_hashes(conn, want_status: str, max_attempts: int | None) -> set[str]:
    busy = {r[0] for r in conn.execute("SELECT source_hash FROM units WHERE task_id IS NOT NULL")}
    if max_attempts is not None:
        busy |= {
            r[0]
            for r in conn.execute(
                "SELECT source_hash FROM units WHERE +status = ? AND attempts > 0 AND attempts >= ?",
                (want_status, max_attempts),
            )
        }
    return busy


def _pretranslate_claim_candidates(
    project: Project,
    unit_kind: str | None,
    max_units: int,
    max_chars: int,
    max_attempts: int | None,
) -> bool:
    """Fill exact workspace TM matches for the next translation candidate window before claiming.

    Runs outside the project's claim write transaction and bounds each lookup to the selected
    candidate window. Returns False when no eligible ``status='new'`` units remain.
    """
    from . import tm

    if not project.settings.get("auto_pretranslate_tm", True):
        return True
    if not tm.tm_db_path(project).is_file():
        return True

    conn = project.conn
    skip_hashes: set[str] = set()
    while True:
        busy = _busy_hashes(conn, "new", max_attempts)
        picked, hashes, _ = _select_candidates(
            conn, "translate", unit_kind, max_units, max_chars, busy, min_risk=0,
            around_chars=project.settings.get("around_chars", DEFAULT_AROUND_CHARS),
        )
        if not picked:
            return False
        check_hashes = [h for h in hashes if h not in skip_hashes]
        if not check_hashes:
            return True
        tm_by_hash = tm.lookup_exact(project, check_hashes)
        if not tm_by_hash:
            return True
        matched_hashes: list[str] = []
        seen_matched: set[str] = set()
        for r in picked:
            sh = r["source_hash"]
            if sh in skip_hashes or sh in seen_matched:
                continue
            cands = tm_by_hash.get(sh)
            if cands and any(c["source"] == r["source"] and (c["target"] or "").strip() for c in cands):
                seen_matched.add(sh)
                matched_hashes.append(sh)
        if not matched_hashes:
            return True

        placeholders = ",".join("?" * len(matched_hashes))
        twin_rows = conn.execute(
            f"SELECT id, uid, source, source_hash, target, status, kind, task_id "
            f"FROM units WHERE status = 'new' AND task_id IS NULL AND source_hash IN ({placeholders})",
            matched_hashes,
        ).fetchall()
        if not twin_rows:
            skip_hashes.update(matched_hashes)
            continue

        res = tm.pretranslate_units(
            project,
            twin_rows,
            conflict_mode="fill_empty",
            dry_run=False,
            tm_by_hash=tm_by_hash,
        )
        if res["updated"] == 0:
            return True
        if res["invalid"] > 0 or res["skipped_conflict"] > 0:
            still_new = conn.execute(
                f"SELECT DISTINCT source_hash FROM units "
                f"WHERE status = 'new' AND task_id IS NULL AND source_hash IN ({placeholders})",
                matched_hashes,
            ).fetchall()
            skip_hashes.update(r[0] for r in still_new)


def _claim_db(
    project: Project,
    kind: str = "translate",
    unit_kind: str | None = None,
    agent: str = "manual",
    max_units: int | None = None,
    max_chars: int | None = None,
    max_attempts: int | None = None,
    min_risk: int = 0,
) -> tuple[str, list, set[str]] | None:
    """Atomically claim the next translate/review batch in SQLite without writing workspace files."""
    if max_attempts is not None and max_attempts <= 0:
        return None
    if kind == "review" and min_risk > 100:
        return None
    conn = project.conn
    s = project.settings
    max_units = max_units or (s["review_units"] if kind == "review" else s["batch_units"])
    max_chars = max_chars or (s["review_chars"] if kind == "review" else s["batch_chars"])
    around_chars = s.get("around_chars", DEFAULT_AROUND_CHARS)
    want_status = "translated" if kind == "review" else "new"
    if kind == "translate":
        if not _pretranslate_claim_candidates(project, unit_kind, max_units, max_chars, max_attempts):
            return None
    with db.Tx(conn):
        busy = _busy_hashes(conn, want_status, max_attempts)
        picked, hashes, first_kind = _select_candidates(
            conn, kind, unit_kind, max_units, max_chars, busy, min_risk=min_risk, around_chars=around_chars
        )
        if not picked:
            return None
        label = f"{'review-' if kind == 'review' else ''}{first_kind}"
        task_id = _new_task_id(conn, kind, label)
        folder = project.path("work", task_id)
        conn.executemany(
            "UPDATE units SET task_id=?, status=? WHERE id=?",
            [(task_id, "claimed" if kind == "translate" else r["status"], r["id"]) for r in picked],
        )
        conn.executemany(
            "INSERT INTO task_items(task_id, n, ref_id) VALUES (?,?,?)",
            [(task_id, i, r["id"]) for i, r in enumerate(picked, 1)],
        )
        conn.execute(
            "INSERT INTO tasks(id, kind, status, agent, filter, unit_count, path, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, kind, "open", agent, unit_kind or "", len(picked), str(folder), db.now()),
        )
    return task_id, picked, hashes


def _commit_staged_dir(staging: Path, target: Path) -> None:
    """Atomically move a staged workspace directory into its final location."""
    if target.exists():
        shutil.rmtree(target)
    os.rename(staging, target)


def _rollback_claim(project: Project, task_id: str, kind: str) -> None:
    """Remove an uncommitted/failed task claim and release its units in SQLite."""
    conn = project.conn
    with db.Tx(conn):
        if kind == "translate":
            conn.execute("UPDATE units SET task_id=NULL, status='new' WHERE task_id=?", (task_id,))
        elif kind == "review":
            conn.execute("UPDATE units SET task_id=NULL WHERE task_id=?", (task_id,))
        conn.execute("DELETE FROM task_items WHERE task_id=?", (task_id,))
        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))


def _finalize_claim(
    project: Project,
    task_id: str,
    kind: str,
    picked: list,
    hashes: set[str],
    commands: bool = True,
) -> dict:
    """Build workspace files and similar-example lookups outside the DB write transaction.

    Rolls back the SQLite claim if workspace staging fails so no orphaned open task remains.
    """
    conn = project.conn
    try:
        twins = {
            r[0]: r[1]
            for r in conn.execute(
                f"SELECT source_hash, count(*) FROM units WHERE source_hash IN ({','.join('?' * len(hashes))}) GROUP BY source_hash",
                list(hashes),
            )
        }
        _write_workspace(project, task_id, kind, picked, twins, commands)
    except BaseException:
        _rollback_claim(project, task_id, kind)
        raise
    return task_info(project, task_id)


# ---- claim ----------------------------------------------------------------------------
def claim(project: Project, kind: str = "translate", unit_kind: str | None = None, agent: str = "manual",
          max_units: int | None = None, max_chars: int | None = None, commands: bool = True,
          max_attempts: int | None = None, min_risk: int = 0) -> dict | None:
    """Claim the next batch. ``max_attempts`` skips strings that already failed that many times
    (the runner uses it so one impossible line cannot burn quota forever). A review batch takes the
    riskiest translations first, and with ``min_risk`` none below that score."""
    if kind == "glossary":
        return claim_glossary(
            project, agent=agent, max_units=max_units, commands=commands, max_attempts=max_attempts
        )
    claimed = _claim_db(
        project,
        kind=kind,
        unit_kind=unit_kind,
        agent=agent,
        max_units=max_units,
        max_chars=max_chars,
        max_attempts=max_attempts,
        min_risk=min_risk,
    )
    if claimed is None:
        return None
    task_id, picked, hashes = claimed
    return _finalize_claim(project, task_id, kind, picked, hashes, commands=commands)


def _write_workspace(project: Project, task_id: str, kind: str, units: list, twins: dict, commands: bool) -> None:
    work_root = project.path("work")
    work_root.mkdir(parents=True, exist_ok=True)
    target = work_root / task_id
    staging = Path(tempfile.mkdtemp(dir=str(work_root), prefix=f".stage-{task_id}-"))
    try:
        m = glossary.matcher(project.conn, project.vocab(), project=project)
        matches: dict[int, dict] = {}
        for u in units:
            for hit in m.find(plurals.source_line(u)):
                matches[hit["id"]] = hit
        around_ids: set[int] = set()
        around = _around(project, units, seen_ids=around_ids)
        examples = (similar_examples(project, units, project.settings["tm_examples"],
                                     project.settings.get("tm_example_chars"),
                                     exclude_ids=around_ids)
                    if kind == "translate" else [])
        (staging / BRIEF).write_text(_brief(project, task_id, kind, units, list(matches.values()), examples, commands),
                                     encoding="utf-8")
        # what the brief was built from, so prompts for this batch (and resumed batches) stay identical
        (staging / CONTEXT).write_text(json.dumps({
            "glossary": list(matches.values()),
            "examples": [{"source": e["source"], "target": e["target"]} for e in examples],
            "kinds": [u["kind"] for u in units],
            "speakers": [u["speaker"] for u in units],
            "groups": [u["grp"] for u in units],
            "notes": [u["context"] for u in units] if project.settings.get("stage_notes", True) else [],
            "plurals": [plurals.note(u, project.lang) for u in units],
            "note_label": getattr(project.adapter, "PROMPT_NOTE_LABEL", None) or getattr(project.adapter, "NOTE_LABEL", "context"),
            "dialogs": _dialog_info(project, units),
            "group_label": group_label(project),
            "group_titles": {g: group_title(project, g) for g in {u["grp"] for u in units if u["grp"]}},
            "genders": _speaker_genders(project, units),
            "refs": [u["ref"] for u in units] if project.settings.get("include_reference") else [],
            "around": around,
        }, ensure_ascii=False), encoding="utf-8")
        what = "translations to review" if kind == "review" else "strings"
        lines = _header(project, task_id, len(units), what)
        if kind == "review":
            lines.append(f"# Each '#   EN:' note shows the original; the 'N|' line below it is the current translation. "
                         f"Fix the 'N|' lines that need it and leave the rest exactly as they are.")
        else:
            lines.append(f"# Replace the text after each 'N|' with {project.config['target_lang']}. Keep every number exactly once.")
        lines.append("# Keep all tags/placeholders exactly. '\\n' = line break. Lines starting with # are ignored.")
        src_lines = list(lines)
        current_kind = current_grp = None
        dinfo = _dialog_info(project, units)
        for n, u in enumerate(units, 1):
            if u["kind"] != current_kind and not u["grp"]:
                current_kind = u["kind"]
                count = sum(1 for x in units if x["kind"] == current_kind)
                block = ["", f"# ===== {KIND_LABEL.get(current_kind, current_kind)} ({count}) ====="]
                lines += block
                src_lines += block
            if u["grp"] and u["grp"] != current_grp:
                current_grp = u["grp"]
                block = ["", f"# === {group_label(project)}: {group_title(project, current_grp)} ==="]
                info = dinfo.get(current_grp) or {}
                if info.get("synopsis"):
                    block.append(f"# About: {escape(info['synopsis'])[:500]}")
                lines += block
                src_lines += block
            near = around.get(str(n), {})
            notes = around_lines(near.get("before", [])) + _context_notes(project, u, twins.get(u["source_hash"], 1))
            if kind == "review":
                notes.append(f"#   EN: {escape(plurals.source_line(u))}")
                body = escape(plurals.target_line(u, project.lang))
                if u["target_f"]:
                    body += f"\n{n}.f| {escape(u['target_f'])}"
                flags = json.loads(u["flags"] or "[]")
                if flags:
                    notes.append("#   QA: " + "; ".join(f["msg"] for f in flags)[:300])
            else:
                body = escape(plurals.source_line(u))
            after = around_lines(near.get("after", []))
            lines += notes + [f"{n}| {body}"] + after
            src_lines += notes + [f"{n}| {escape(plurals.source_line(u))}"] + after
        (staging / WORK).write_text("\n".join(lines) + "\n", encoding="utf-8")
        if kind == "translate":
            (staging / SOURCE).write_text("\n".join(src_lines) + "\n", encoding="utf-8")
        (staging / TERMS).write_text("[]\n", encoding="utf-8")
        manifest = {"task_id": task_id, "kind": kind, "project": project.slug, "created_at": db.now(),
                    "items": {str(n): u["id"] for n, u in enumerate(units, 1)},
                    "sources": {str(n): plurals.source_line(u) for n, u in enumerate(units, 1)},
                    "before": {str(n): plurals.target_line(u, project.lang) for n, u in enumerate(units, 1)} if kind == "review" else {}}
        (staging / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        _commit_staged_dir(staging, target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _write_glossary_workspace(project: Project, task_id: str, rows: list, commands: bool, staging: Path) -> None:
    conn = project.conn
    c = project.config
    lang = c["target_lang"]
    batch_terms = {(r["term"] or "").strip().lower() for r in rows}
    known_rows = [
        k for k in glossary.usable_rows(conn, project=project)
        if (k.get("term") or "").strip().lower() not in batch_terms
    ]
    known_rows.sort(key=lambda k: (
        0 if k.get("status") == "approved" else 1,
        -int(k.get("freq") or 0),
        (k.get("term") or "").lower(),
    ))
    known = known_rows[:400]
    brief = [f"# Build the glossary — {project.adapter.GAME_NAME} — {c.get('source_lang', 'English')} → {lang}\n",
             f"Task `{task_id}` · {len(rows)} candidate terms, most frequent first.\n",
             "## How to do this task\n",
             f"Every later translation batch will be told to use these renderings, so accuracy and consistency "
             f"matter more than speed. For each `N|` line in `{GLOSSARY_WORK}` replace the English term with:\n",
             f"`N| translation | type | gender | note | used as`\n",
             f"- **translation** — the {lang} rendering in its dictionary form: nominative singular, no article, "
             f"normal accents; for names, the established {lang} transliteration.",
             f"- **type** — one of: {', '.join(glossary.TYPES)}.",
             f"- **gender** — masculine, feminine, neuter or plural: grammatical gender of the {lang} noun, "
             f"or the gender of the person.",
             "- **note** — optional, short (e.g. why this rendering, or a usage hint).",
             "- **used as** — only when the word also has everyday or other meanings (\"Load\", \"Hold\", "
             "\"Lady\"): in a few words, the sense in which it is this game term (\"the menu command\", \"the "
             "spell\", \"a noblewoman's title before her name\"). Translators then use your rendering only there "
             "and translate the other meanings by context. Leave it out for names and unambiguous terms.",
             "- Give the rendering that fits the term's game meaning everywhere — not one that only fits a single "
             "scene (a nickname, an insult, one character's way of addressing someone).",
             "- `N| =` (or `N| = | type | gender | note | used as` to attach metadata) keeps the term exactly as written in the original (Latin letters).",
             "- `N| -` rejects a candidate that is not a real term (an ordinary capitalised word or phrase).\n",
             "Use the example sentences under each term to understand what it is. "
             "Translate meaning for descriptive names (e.g. places like 'Emerald Grove'), transliterate personal "
             f"names, and use established terminology for {(getattr(project.adapter, 'PROMPT_EXTRAS', None) or {}).get('glossary_mechanics', 'game mechanics')}.",
             ]
    if commands:
        py = r".venv\Scripts\python.exe -m localie"
        brief.append(f"\nWhen done: `{py} check {task_id}`, fix what it lists, then `{py} submit {task_id}`.\n")
    else:
        brief.append("\nWhen every line is done, reply DONE. Do not run commands or create other files.\n")
    guide = project.read_text("context_guide.md").strip()
    brief += ["## Game context\n", guide or "_No context guide yet._", ""]
    style = project.read_text("style_rules.md").strip()
    if style:
        brief += ["## Style rules (for reference)\n", style, ""]
    if known:
        brief.append("## Terms already in the glossary (stay consistent with their style)\n")
        brief.extend(glossary.brief_lines(known))
    (staging / BRIEF).write_text("\n".join(brief) + "\n", encoding="utf-8")
    lines = _header(project, task_id, len(rows), "glossary candidates")
    lines.append("# Replace each term with:  translation | type | gender | note | used as     ('=' or '= | type | ...' keep as is, '-' reject)")
    for n, r in enumerate(rows, 1):
        lines.append("")
        info = [f"seen in {r['freq']} strings"]
        if r["translation"]:
            info.append(f"currently {r['translation']}" + (f" (used as {r['sense']})" if r["sense"] else ""))
        cleaned_note = glossary.clean_note(r["note"])
        if cleaned_note:
            info.append(cleaned_note)
        lines.append(f"#   {' · '.join(info)}")
        for ex in json.loads(r["examples"] or "[]")[:3]:
            lines.append(f"#   e.g. {ex}")
        lines.append(f"{n}| {r['term']}")
    (staging / GLOSSARY_WORK).write_text("\n".join(lines) + "\n", encoding="utf-8")
    manifest = {"task_id": task_id, "kind": "glossary", "project": project.slug, "created_at": db.now(),
                "items": {str(n): r["id"] for n, r in enumerate(rows, 1)},
                "sources": {str(n): r["term"] for n, r in enumerate(rows, 1)}}
    (staging / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")


def claim_glossary(project: Project, agent: str = "manual", max_units: int | None = None,
                   commands: bool = True, max_attempts: int | None = None) -> dict | None:
    conn = project.conn
    max_units = max_units or project.settings["glossary_units"]
    where = [
        "status='candidate'",
        "id NOT IN (SELECT ti.ref_id FROM task_items ti JOIN tasks t ON t.id = ti.task_id "
        "WHERE t.kind='glossary' AND t.status='open')",
    ]
    params: list = []
    if max_attempts is not None:
        where.append("attempts < ?")
        params.append(max_attempts)
    ws_keys: set[str] = set()
    if project.settings.get("use_workspace_glossary", True):
        from . import workspace_glossary
        ws_keys = {
            (w.get("term") or "").strip().lower()
            for w in workspace_glossary.list_usable_for_project(project)
            if (w.get("term") or "").strip()
        }
    if ws_keys:
        rows = []
        cursor = conn.execute(
            f"SELECT * FROM glossary WHERE {' AND '.join(where)} ORDER BY freq DESC, term",
            params,
        )
        for r in cursor:
            if (r["term"] or "").strip().lower() in ws_keys:
                continue
            rows.append(r)
            if len(rows) >= max_units:
                break
    else:
        params.append(max_units)
        rows = conn.execute(
            f"SELECT * FROM glossary WHERE {' AND '.join(where)} ORDER BY freq DESC, term LIMIT ?",
            params,
        ).fetchall()
    if not rows:
        return None
    task_id = _new_task_id(conn, "glossary")
    work_root = project.path("work")
    work_root.mkdir(parents=True, exist_ok=True)
    folder = work_root / task_id
    staging = Path(tempfile.mkdtemp(dir=str(work_root), prefix=f".stage-{task_id}-"))
    committed = False
    try:
        _write_glossary_workspace(project, task_id, rows, commands, staging)
        with db.Tx(conn):
            open_ids = {
                r[0]
                for r in conn.execute(
                    "SELECT ti.ref_id FROM task_items ti JOIN tasks t ON t.id = ti.task_id "
                    "WHERE t.kind='glossary' AND t.status='open'"
                )
            }
            fresh_rows = [r for r in rows if r["id"] not in open_ids]
            if not fresh_rows:
                shutil.rmtree(staging, ignore_errors=True)
                return None
            if len(fresh_rows) != len(rows):
                rows = fresh_rows
                shutil.rmtree(staging, ignore_errors=True)
                staging = Path(tempfile.mkdtemp(dir=str(work_root), prefix=f".stage-{task_id}-"))
                _write_glossary_workspace(project, task_id, rows, commands, staging)
            if conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
                task_id = _new_task_id(conn, "glossary")
                folder = work_root / task_id
                shutil.rmtree(staging, ignore_errors=True)
                staging = Path(tempfile.mkdtemp(dir=str(work_root), prefix=f".stage-{task_id}-"))
                _write_glossary_workspace(project, task_id, rows, commands, staging)
            conn.executemany("INSERT INTO task_items(task_id, n, ref_id) VALUES (?,?,?)",
                             [(task_id, i, r["id"]) for i, r in enumerate(rows, 1)])
            conn.execute("INSERT INTO tasks(id, kind, status, agent, filter, unit_count, path, created_at) VALUES (?,?,?,?,?,?,?,?)",
                         (task_id, "glossary", "open", agent, "", len(rows), str(folder), db.now()))
            committed = True
        _commit_staged_dir(staging, folder)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        if committed:
            _rollback_claim(project, task_id, "glossary")
        raise
    return task_info(project, task_id)


# ---- check / submit / release ------------------------------------------------------------
def _glossary_line(body: str) -> dict | None:
    b = body.strip()
    if b == "-":
        return {"reject": True}
    parts = [p.strip() for p in b.split("|")]
    if not parts[0]:
        return None
    meta = {
        "type": (parts[1] if len(parts) > 1 else "").lower(),
        "gender": (parts[2] if len(parts) > 2 else "").lower(),
        "note": parts[3] if len(parts) > 3 else "",
        "sense": " | ".join(parts[4:]).strip(),
    }
    if parts[0] == "=":
        return {"keep": True, **meta}
    return {"translation": parts[0], **meta}


def _useful_note(note: str, term: str) -> str:
    """Drop notes that only repeat the term (models like to do that)."""
    n = note.strip(" .;,-").lower()
    t = term.lower()
    return "" if not n or n in (t, f"the {t}") or n.startswith(t + ",") and len(n) < len(t) + 4 else note.strip()


def check(project: Project, task_id: str | None = None) -> dict:
    task = _task_row(project, task_id)
    folder = Path(task["path"])
    manifest = _manifest(folder)
    kind = task["kind"]
    work = folder / (GLOSSARY_WORK if kind == "glossary" else WORK)
    entries, problems = parse_work(work.read_text(encoding="utf-8"))
    items = {int(k): v for k, v in manifest["items"].items()}
    sources = {int(k): v for k, v in manifest["sources"].items()}
    report = {"task_id": task["id"], "kind": kind, "status": task["status"], "total": len(items), "done": 0,
              "remaining": [], "errors": {}, "warnings": {}, "problems": problems, "lines": {}}
    unknown = sorted(n for n in entries if n not in items)
    if unknown:
        problems.append("numbers that are not part of this task: " + ", ".join(map(str, unknown[:20])))
    if kind == "glossary":
        for n, term in sources.items():
            e = entries.get(n, {}).get("text")
            if e is None:
                report["errors"][n] = [markup.issue(markup.ERROR, "missing", "line is missing")]
                continue
            parsed = _glossary_line(e)
            if parsed is None:
                report["remaining"].append(n)
                continue
            if not parsed.get("reject") and not parsed.get("keep") and parsed["translation"].strip() == term.strip():
                if not any(parsed.get(k) for k in ("type", "gender", "note", "sense")):
                    report["remaining"].append(n)
                    continue
                parsed = {**parsed, "keep": True}
            errs = []
            if parsed.get("type") and parsed["type"] not in glossary.TYPES:
                errs.append(markup.issue(markup.WARNING, "type", f"unknown type '{parsed['type']}'"))
            if parsed.get("gender") and parsed["gender"] not in glossary.GENDERS:
                errs.append(markup.issue(markup.WARNING, "gender", f"unknown gender '{parsed['gender']}'"))
            if errs:
                report["warnings"][n] = errs
            report["lines"][n] = parsed
            report["done"] += 1
        return report

    conn = project.conn
    units = {r["id"]: r for r in conn.execute(
        f"SELECT * FROM units WHERE id IN ({','.join('?' * len(items))})", list(items.values()))}
    vocab = project.vocab()
    m = glossary.matcher(conn, vocab, project=project)
    keep = {r["term"] for r in glossary.usable_rows(conn, project=project) if r["keep_original"]}
    val_ctx = markup.context(project.adapter, project.lang, allow_latin=keep, vocab=vocab)
    before = {int(k): v for k, v in manifest.get("before", {}).items()}
    free = getattr(project.adapter, "free_line_breaks", None)
    unit_targets: list[tuple[int, str | None, dict[str, str] | None, str | None]] = []
    for n, uid in items.items():
        u = units.get(uid)
        e = entries.get(n)
        if u is None or not e or "text" not in e:
            continue
        text = e["text"]
        if text.strip() == "=":
            kept_forms = plurals.source_forms(u, project.lang) if u["source_plural"] else None
            primary = langs.primary_plural_text(kept_forms, project.lang.plural_categories) if kept_forms else u["source"]
            unit_targets.append((uid, primary, kept_forms, None))
            continue
        forms = plurals.split(text, project.lang) if u["source_plural"] else None
        primary = langs.primary_plural_text(forms, project.lang.plural_categories) if forms else text
        unit_targets.append((uid, primary, forms, e.get("f")))
    dismissed_by_unit = db.active_dismissed_codes_batch(conn, unit_targets)
    dismissed_warnings: dict[int, list[dict]] = {}
    for n, uid in items.items():
        u = units.get(uid)
        e = entries.get(n)
        if u is None:
            problems.append(f"{n}: string no longer exists in the project")
            continue
        if not e or "text" not in e:
            report["errors"][n] = [markup.issue(markup.ERROR, "missing", "line is missing from the file")]
            continue
        text = e["text"]
        if text.strip() == "=":
            report["done"] += 1
            report["lines"][n] = {"text": u["source"], "f": None, "changed": True, "kept": True}
            if u["source_plural"]:
                kept_forms = plurals.source_forms(u, project.lang)
                report["lines"][n].update(
                    text=langs.primary_plural_text(kept_forms, project.lang.plural_categories), forms=kept_forms)
            plain = markup.strip_markup(u["source"], project.adapter.PROTECTED, project.adapter, uid=u["uid"])
            src_lang = project.source_lang
            if langs.is_substantial_phrase(plain) and langs.looks_like_source_prose(plain, src_lang, vocab):
                kept_warns = [markup.issue(markup.WARNING, "kept",
                                           f"left unchanged although it looks like {src_lang.name} — check it")]
                active_warns, dropped_warns = qa.partition_issues(kept_warns, dismissed_by_unit.get(uid))
                if active_warns:
                    report["warnings"][n] = active_warns
                if dropped_warns:
                    dismissed_warnings[n] = dropped_warns
            continue
        if kind == "translate" and text.strip() == plurals.source_line(u).strip() and u["kind"] not in ("empty",):
            report["remaining"].append(n)
            continue
        forms = plurals.split(text, project.lang) if u["source_plural"] else None
        if u["source_plural"] and forms is None:
            report["errors"][n] = [markup.issue(markup.ERROR, "plural", plurals.note(u, project.lang))]
            report["lines"][n] = {"text": text, "f": None, "changed": text != before.get(n, None)}
            continue

        primary_text = langs.primary_plural_text(forms, project.lang.plural_categories) if forms else text
        issues = qa.validate_unit(
            u,
            project,
            target=primary_text,
            plural_forms=forms,
            target_f=e.get("f"),
            val_ctx=val_ctx,
            matcher=m,
            free=free,
            include_glossary=True,
            include_kept=False,
            check_stored=False,
        )
        errs = [i for i in issues if i["level"] == markup.ERROR]
        raw_warns = [i for i in issues if i["level"] != markup.ERROR]
        warns, dropped_warns = qa.partition_issues(raw_warns, dismissed_by_unit.get(uid))
        if errs:
            report["errors"][n] = errs
        if warns:
            report["warnings"][n] = warns
        if dropped_warns:
            dismissed_warnings[n] = dropped_warns
        if not errs:
            report["done"] += 1
        report["lines"][n] = {"text": text, "f": e.get("f"), "changed": text != before.get(n, None)}
        if forms:
            report["lines"][n].update(text=primary_text, forms=forms)
    if dismissed_warnings:
        report["dismissed_warnings"] = dismissed_warnings
    stored_as = getattr(project.adapter, "stored_as", None)
    if stored_as:
        pending = {units[items[n]]["uid"]: n for n, line in report["lines"].items()
                   if n not in report["errors"] and not line.get("kept") and items[n] in units}
        texts = {uid: (plurals.complete(report["lines"][n]["forms"], project.lang)
                       if report["lines"][n].get("forms") else report["lines"][n]["text"])
                 for uid, n in pending.items()}
        for uid, stored in (stored_as(texts) if texts else {}).items():
            n = pending[uid]
            report["errors"][n] = [markup.format_issue(stored)]
            report["done"] -= 1
        f_texts = {
            uid: report["lines"][n]["f"]
            for uid, n in pending.items()
            if report["lines"][n].get("f")
            and report["lines"][n]["f"].strip()
            and report["lines"][n]["f"].strip() != units[items[n]]["source"].strip()
        }
        for uid, stored in (stored_as(f_texts) if f_texts else {}).items():
            n = pending[uid]
            fi = markup.format_issue(stored)
            was_ok = n not in report["errors"]
            report["errors"].setdefault(n, []).append(dict(fi, msg=f"feminine: {fi['msg']}"))
            if was_ok:
                report["done"] -= 1
    _check_alignment(project, report, items, units)
    return report


def _check_alignment(project: Project, report: dict, items: dict[int, int], units: dict) -> None:
    """Translations that sit on the wrong line (a reply that lost its place) are errors."""
    order = sorted(items)
    lines = []
    uids = []
    for n in order:
        u, line = units.get(items[n]), report["lines"].get(n)
        ok = u is not None and line is not None and not line.get("kept") and n not in report["errors"]
        lines.append((u["source"] if u else "", line["text"] if ok else None, u["ref"] if u else None))
        uids.append(u["uid"] if u else None)
    for i, problem in align.check_lines(project, lines, uids=uids).items():
        report["errors"].setdefault(order[i], []).append(problem)
        report["done"] -= 1


def _merge_blocked_flags(existing_flags_json: str | None, errs: list[dict]) -> str:
    """Combine validation errors, pre-existing flags, and a blocked warning without duplicates."""
    merged: list[dict] = []
    seen: set[tuple[str | None, str | None]] = set()

    def _add(entry: object) -> None:
        if not isinstance(entry, dict):
            return
        key = (entry.get("code"), entry.get("msg"))
        if key not in seen:
            seen.add(key)
            merged.append(entry)

    for e in errs:
        _add(e)
    if existing_flags_json:
        try:
            parsed = json.loads(existing_flags_json)
            if isinstance(parsed, list):
                for entry in parsed:
                    _add(entry)
        except (TypeError, ValueError):
            pass
    if not any(f.get("code") == "blocked" for f in merged):
        merged.append(dict(_BLOCKED_FLAG))
    return json.dumps(merged, ensure_ascii=False)


def submit(project: Project, task_id: str | None = None, partial: bool = False, agent: str | None = None,
           count_untranslated: bool = True, blocked: set[int] | None = None,
           reviewed: set[int] | None = None, defer_propagation: bool = False) -> dict:
    """Validate and save a batch. With ``partial`` the valid lines are saved and the rest goes back to
    the queue; each returned string counts a failed attempt (strings left untranslated only when
    ``count_untranslated``, i.e. not when the batch was merely interrupted). Line numbers in ``blocked``
    are excluded from saving, marked with a ``blocked`` warning, and capped at ``STUCK_AFTER`` attempts.
    For review tasks, when ``reviewed`` is provided, only line numbers in ``reviewed`` are promoted to
    ``checked``; unreviewed lines are released back to ``translated`` without incrementing ``attempts``
    when ``count_untranslated`` is false."""
    task = _task_row(project, task_id)
    if task["status"] != "open":
        raise TaskError(f"task {task['id']} is already {task['status']}")
    report = check(project, task["id"])
    blocked_set = set(blocked) if blocked else set()
    reviewed_set = set(reviewed) if (task["kind"] == "review" and reviewed is not None) else None
    unreviewed = [n for n in report["lines"] if n not in reviewed_set] if reviewed_set is not None else []
    blocking = report["remaining"] or report["errors"] or report["problems"] or blocked_set or unreviewed
    if blocking and not partial:
        report["ok"] = False
        return report
    agent = (agent or task["agent"] or "manual").removeprefix("runner:")
    origin = f"agent:{agent}" if agent not in ("human", "manual") else agent
    conn = project.conn
    folder = Path(task["path"])
    manifest = _manifest(folder)
    items = {int(k): v for k, v in manifest["items"].items()}
    stamp = db.now()
    terms_result = {}
    affected_terms: list[str] = []
    saved_line_nums: list[int] = []
    saved_ids: list[int] = []
    with db.Tx(conn):
        if task["kind"] == "glossary":
            saved = released = 0
            reject_updates: list[tuple] = []
            keep_updates: list[tuple] = []
            propose_updates: list[tuple] = []
            release_updates: list[tuple] = []
            blocked_updates: list[tuple] = []
            existing_flags: dict[int, str | None] = {}
            if blocked_set:
                blocked_gids = [gid for n, gid in items.items() if n in blocked_set]
                for i in range(0, len(blocked_gids), 500):
                    chunk = blocked_gids[i:i + 500]
                    placeholders = ",".join("?" * len(chunk))
                    for r in conn.execute(f"SELECT id, flags FROM glossary WHERE id IN ({placeholders})", chunk):
                        existing_flags[r["id"]] = r["flags"]
            for n, gid in items.items():
                is_blocked = n in blocked_set
                parsed = report["lines"].get(n)
                ok = (not is_blocked) and parsed is not None and n not in report["errors"]
                if not ok:
                    errs = report["errors"].get(n, [])
                    if is_blocked:
                        flags_json = _merge_blocked_flags(existing_flags.get(gid), errs)
                        blocked_updates.append((STUCK_AFTER, flags_json, gid))
                    else:
                        errs_json = json.dumps(errs, ensure_ascii=False) if errs else None
                        failed = 1 if (errs or count_untranslated) else 0
                        if failed or errs_json is not None:
                            release_updates.append((failed, errs_json, errs_json, gid))
                    released += 1
                    continue
                term_text = manifest["sources"].get(str(n), "")
                if not term_text:
                    grow = conn.execute("SELECT term FROM glossary WHERE id=?", (gid,)).fetchone()
                    term_text = grow[0] if grow else ""
                if term_text:
                    affected_terms.append(term_text)
                warns = report["warnings"].get(n, [])
                flags = json.dumps(warns, ensure_ascii=False) if warns else None
                if parsed.get("reject"):
                    reject_updates.append((flags, origin, stamp, gid))
                elif parsed.get("keep"):
                    ctype = parsed.get("type", "") if parsed.get("type", "") in glossary.TYPES else ""
                    gender = parsed.get("gender", "")
                    note = _useful_note(parsed.get("note", ""), term_text)
                    sense = _useful_note(parsed.get("sense", ""), term_text)
                    keep_updates.append((
                        ctype, gender, note, note, sense, sense,
                        ctype, int(ctype in glossary.CASE_SENSITIVE_TYPES), flags, origin, stamp, gid,
                    ))
                else:
                    ctype = parsed["type"] if parsed["type"] in glossary.TYPES else ""
                    note = _useful_note(parsed["note"], term_text)
                    sense = _useful_note(parsed.get("sense", ""), term_text)
                    propose_updates.append((
                        parsed["translation"], ctype, parsed["gender"], note, note, sense, sense,
                        flags, int(ctype in glossary.CASE_SENSITIVE_TYPES), origin, stamp, gid,
                    ))
                saved += 1
                saved_line_nums.append(n)
            if release_updates:
                conn.executemany(
                    "UPDATE glossary SET attempts=attempts+?, "
                    "flags=CASE WHEN ? IS NULL THEN flags ELSE ? END WHERE id=?",
                    release_updates,
                )
            if blocked_updates:
                conn.executemany(
                    "UPDATE glossary SET attempts=max(attempts+1, ?), flags=? WHERE id=?",
                    blocked_updates,
                )
            if reject_updates:
                conn.executemany(
                    "UPDATE glossary SET status='rejected', flags=?, origin=?, updated_at=? WHERE id=?",
                    reject_updates,
                )
            if keep_updates:
                conn.executemany(
                    "UPDATE glossary SET translation=term, keep_original=1, type=coalesce(nullif(?,''), type), "
                    "gender=coalesce(nullif(?,''), gender), note=CASE WHEN ?='' THEN note ELSE ? END, "
                    "sense=CASE WHEN ?='' THEN sense ELSE ? END, status='proposed', "
                    "case_sensitive=CASE WHEN ?='' THEN case_sensitive ELSE ? END, flags=?, origin=?, updated_at=? WHERE id=?",
                    keep_updates,
                )
            if propose_updates:
                conn.executemany(
                    "UPDATE glossary SET translation=?, type=coalesce(nullif(?,''), type), gender=nullif(?,''), "
                    "note=CASE WHEN ?='' THEN CASE WHEN note LIKE 'game keyword (tooltip %' THEN '' ELSE note END ELSE ? END, "
                    "sense=CASE WHEN ?='' THEN sense ELSE ? END, "
                    "status='proposed', flags=?, case_sensitive=?, origin=?, updated_at=? WHERE id=?",
                    propose_updates,
                )
        else:
            new_status = "checked" if task["kind"] == "review" else "translated"
            before = {int(k): v for k, v in manifest.get("before", {}).items()}
            saved = released = 0
            release_updates: list[tuple] = []
            blocked_updates: list[tuple] = []
            save_updates: list[tuple] = []
            history_inserts: list[tuple] = []
            prop_candidates: list[tuple[int, str, str | None, str | None, list[dict], bool, str]] = []
            existing_flags: dict[int, str | None] = {}
            if blocked_set:
                blocked_uids = [uid for n, uid in items.items() if n in blocked_set]
                for i in range(0, len(blocked_uids), 500):
                    chunk = blocked_uids[i:i + 500]
                    placeholders = ",".join("?" * len(chunk))
                    for r in conn.execute(f"SELECT id, flags FROM units WHERE id IN ({placeholders})", chunk):
                        existing_flags[r["id"]] = r["flags"]
            ok_targets: list[tuple[int, str | None, dict[str, str] | None, str | None]] = []
            for n, uid in items.items():
                line = report["lines"].get(n)
                if (n not in blocked_set) and line is not None and n not in report["errors"]:
                    ok_targets.append((uid, line["text"], line.get("forms"), line.get("f")))
            dismissed_by_unit = db.active_dismissed_codes_batch(conn, ok_targets)
            dismissed_warnings_map = report.get("dismissed_warnings") or {}
            for n, uid in items.items():
                is_blocked = n in blocked_set
                is_reviewed = reviewed_set is None or n in reviewed_set
                line = report["lines"].get(n)
                ok = (not is_blocked) and is_reviewed and line is not None and n not in report["errors"]
                if not ok:
                    back = "translated" if task["kind"] == "review" else "new"
                    errs = report["errors"].get(n, []) if (is_blocked or is_reviewed) else []
                    if is_blocked:
                        flags_json = _merge_blocked_flags(existing_flags.get(uid), errs)
                        blocked_updates.append((back, STUCK_AFTER, flags_json, uid, task["id"]))
                    else:
                        errs_json = json.dumps(errs, ensure_ascii=False) if errs else None
                        if task["kind"] == "review":
                            failed = 1 if count_untranslated else 0
                        else:
                            failed = 1 if (errs or count_untranslated) else 0
                        release_updates.append((back, failed, errs_json, errs_json, uid, task["id"]))
                    released += 1
                    continue
                raw_warns = list(report["warnings"].get(n, [])) + list(dismissed_warnings_map.get(n, []))
                warns, _ = qa.partition_issues(raw_warns, dismissed_by_unit.get(uid))
                flags = json.dumps(warns, ensure_ascii=False) if warns else None
                review_origin = (f"review:{agent}" if line["changed"] else None) if task["kind"] == "review" else origin
                forms_json = plurals.dump(line.get("forms"))
                save_updates.append((line["text"], line.get("f"), forms_json, new_status, review_origin, flags, stamp, uid))
                if task["kind"] == "translate" or line["changed"]:
                    history_inserts.append((uid, line["text"], forms_json, review_origin or origin, stamp))
                before_target = before.get(n) or "" if task["kind"] == "review" else ""
                if line.get("forms"):
                    before_target = langs.primary_plural_text(
                        plurals.split(before_target, project.lang), project.lang.plural_categories)
                prop_candidates.append((uid, line["text"], line.get("f"), forms_json, raw_warns, bool(line["changed"]),
                                        before_target))
                saved += 1
                saved_ids.append(uid)
                saved_line_nums.append(n)
            hashes: dict[int, str] = {}
            before_target_fs: dict[int, str] = {}
            if prop_candidates:
                prop_ids = list(dict.fromkeys(uid for uid, *_ in prop_candidates))
                for i in range(0, len(prop_ids), 500):
                    chunk = prop_ids[i:i + 500]
                    placeholders = ",".join("?" * len(chunk))
                    for r in conn.execute(
                        f"SELECT id, source_hash, target_f FROM units WHERE id IN ({placeholders})", chunk
                    ):
                        hashes[r["id"]] = r["source_hash"]
                        before_target_fs[r["id"]] = r["target_f"] or ""
            if release_updates:
                conn.executemany(
                    "UPDATE units SET task_id=NULL, status=?, attempts=attempts+?, "
                    "flags=CASE WHEN ? IS NULL THEN flags ELSE ? END WHERE id=? AND task_id=?",
                    release_updates,
                )
            if blocked_updates:
                conn.executemany(
                    "UPDATE units SET task_id=NULL, status=?, attempts=max(attempts+1, ?), "
                    "flags=? WHERE id=? AND task_id=?",
                    blocked_updates,
                )
            if save_updates:
                conn.executemany(
                    "UPDATE units SET target=?, target_f=?, plural_forms=?, status=?, origin=coalesce(?, origin), task_id=NULL, flags=?, "
                    "updated_at=? WHERE id=?",
                    save_updates,
                )
            if history_inserts:
                conn.executemany(
                    "INSERT INTO history(unit_id, target, plural_forms, origin, at) VALUES (?,?,?,?,?)",
                    history_inserts,
                )
            if prop_candidates:
                # (unit, text, feminine, plural forms, warnings, translation before the review, its feminine form)
                twin_by_hash: dict[str, tuple[tuple[int, str, str | None, str | None, list[dict], str, str], bool]] = {}
                for uid, text, target_f, forms_json, raw_warns, changed, before_target in prop_candidates:
                    sh = hashes.get(uid)
                    if sh is None:
                        continue
                    entry = (uid, text, target_f, forms_json, raw_warns, before_target, before_target_fs.get(uid, ""))
                    # translate only updates 'new' twins (first saved unit wins);
                    # review also updates propagated and identical non-human translated twins
                    # (last changed unit wins; unchanged never overrides changed)
                    if task["kind"] == "review":
                        if changed or sh not in twin_by_hash:
                            twin_by_hash[sh] = (entry, changed)
                    elif sh not in twin_by_hash:
                        twin_by_hash[sh] = (entry, False)
                matched_twins: list[tuple[int, str, str]] = []     # (twin, source hash, its new origin)
                same_text = ("(status='translated' AND coalesce(origin, '') != 'human' AND ? != '' AND target = ? "
                             "AND (coalesce(target_f, '') = '' OR coalesce(target_f, '') = ?))")
                for sh, ((src_uid, _t, _f, _p, _w, old, old_f), changed) in twin_by_hash.items():
                    params: tuple = (sh, src_uid)
                    if task["kind"] != "review":
                        which = "status='new'"
                    else:
                        propagated = ("(origin='propagated' AND status IN ('translated','checked'))" if changed
                                      else "(origin='propagated' AND status='translated')")
                        which = f"(status='new' OR {propagated} OR {same_text})"
                        params += (old, old, old_f)
                    for r in conn.execute(
                        "SELECT id, status, origin FROM units WHERE source_hash=? AND id != ? AND task_id IS NULL "
                        f"AND {which}", params
                    ).fetchall():
                        keeps_origin = task["kind"] == "review" and not changed and r["status"] != "new"
                        matched_twins.append((r["id"], sh, r["origin"] if keeps_origin else "propagated"))
                if matched_twins:
                    twin_dismissed = db.active_dismissed_codes_batch(
                        conn,
                        [
                            (tid, twin_by_hash[sh][0][1], twin_by_hash[sh][0][3], twin_by_hash[sh][0][2])
                            for tid, sh, _origin in matched_twins
                        ],
                    )
                    twin_updates: list[tuple] = []
                    for tid, sh, twin_origin in matched_twins:
                        _uid, text, target_f, forms_json, raw_warns, _old, _old_f = twin_by_hash[sh][0]
                        twin_warns, _ = qa.partition_issues(raw_warns, twin_dismissed.get(tid))
                        twin_flags = json.dumps(twin_warns, ensure_ascii=False) if twin_warns else None
                        twin_updates.append((text, target_f, forms_json, new_status, twin_origin, twin_flags, stamp, tid))
                    conn.executemany(
                        "UPDATE units SET target=?, target_f=?, plural_forms=?, status=?, origin=?, flags=?, updated_at=? WHERE id=?",
                        twin_updates,
                    )
            risk.rescore_with_copies(conn, saved_ids, expansion=project.lang.expansion)
        terms_file = folder / TERMS
        if terms_file.is_file():
            try:
                items_json = json.loads(terms_file.read_text(encoding="utf-8") or "[]")
                if isinstance(items_json, list):
                    terms_result = glossary.ingest_new_terms(
                        conn, items_json, origin, project.vocab(), _changed_terms=affected_terms
                    )
            except json.JSONDecodeError as exc:
                report["problems"].append(f"{TERMS} is not valid JSON and was ignored: {exc}")
        conn.execute("UPDATE tasks SET status='submitted', finished_at=?, report=? WHERE id=?",
                     (stamp, json.dumps({"saved": saved, "released": released, "terms": terms_result}), task["id"]))
        affected_terms = glossary._dedupe_terms(affected_terms)
        if defer_propagation and affected_terms:
            glossary.add_pending_propagation(conn, affected_terms)
    if affected_terms and not defer_propagation:
        glossary.propagate(conn, project.lang, ordinary=project.vocab(), terms=affected_terms, project=project)
    if task["kind"] == "review" and saved_ids and project.settings.get("share_tm", True):
        from . import tm

        try:
            tm.sync_unit_ids(project, saved_ids)
        except Exception as exc:
            log.warning(
                "Shared tm sync_unit_ids failed for project '%s' (task=%s): %s",
                project.slug,
                task["id"],
                exc,
                exc_info=True,
            )
            msg = f"Shared TM sync failed: {_safe_sync_error(exc)}"
            report["problems"].append(msg)
            report["sync_warning"] = {
                "target": "tm",
                "operation": "sync_unit_ids",
                "message": msg,
            }
    retention.trim_task(project.path("work", task["id"]))   # the brief and the context are not read again
    report.update(ok=True, saved=saved, released=released, saved_lines=saved_line_nums, terms=terms_result)
    if defer_propagation:
        report["affected_terms"] = affected_terms
    return report


def release(project: Project, task_id: str | None = None) -> dict:
    task = _task_row(project, task_id)
    if task["status"] != "open":
        raise TaskError(f"task {task['id']} is already {task['status']}")
    conn = project.conn
    with db.Tx(conn):
        if task["kind"] == "translate":
            conn.execute("UPDATE units SET task_id=NULL, status='new' WHERE task_id=?", (task["id"],))
        elif task["kind"] == "review":
            conn.execute("UPDATE units SET task_id=NULL WHERE task_id=?", (task["id"],))
        conn.execute("UPDATE tasks SET status='released', finished_at=? WHERE id=?", (db.now(), task["id"]))
    return {"task_id": task["id"], "released": task["unit_count"]}


# ---- replies from direct model calls ---------------------------------------------------------
_REPLY_LINE = re.compile(r"^\s*(?:[-*]\s*)?(\d+)(\.f)?\s*\|[ \t]?(.*?)\s*$")
_TERM_LINE = re.compile(r"^\s*\+\s*(.+?)\s*\|\s*(.+?)\s*(?:\|\s*([^|]*?)\s*)?(?:\|\s*([^|]*?)\s*)?(?:\|\s*(.*?))?\s*$")


def parse_reply(text: str, allowed: set[int] | None = None, *, truncated: bool = False) -> tuple[dict[int, dict], list[dict]]:
    """Lines 'N| text' / 'N.f| text' and new terms '+ term | translation | type | gender | note'
    from a model's reply. Code fences and chatter around them are ignored.
    When ``truncated`` is True, the last non-empty line is discarded because it may be cut off."""
    updates: dict[int, dict] = {}
    terms: list[dict] = []
    lines = [raw.rstrip() for raw in (text or "").splitlines() if raw.strip()]
    if truncated and lines:
        lines.pop()
    for line in lines:
        if line.strip().startswith("```"):
            continue
        t = _TERM_LINE.match(line)
        if t and not _REPLY_LINE.match(line):
            terms.append({k: v for k, v in zip(("term", "translation", "type", "gender", "note"), t.groups()) if v})
            continue
        m = _REPLY_LINE.match(line)
        if not m:
            continue
        n = int(m.group(1))
        if allowed is not None and n not in allowed:
            continue
        updates.setdefault(n, {})["f" if m.group(2) else "text"] = unescape(m.group(3))
    return updates, terms


def mark_kept(
    updates: dict[int, dict],
    sources: dict[int, str],
    adapter,
    vocab: set[str] | None = None,
    uids: dict[int, str] | None = None,
    source_lang: langs.Language | None = None,
) -> int:
    """A model that returns a line unchanged means 'keep it' when the original is not source-language prose
    (key names, Latin incantations, codes): record that as '=' so it is not mistaken for unfinished."""
    from .langs import looks_like_source_prose
    kept = 0
    for n, upd in updates.items():
        text = upd.get("text")
        src = sources.get(n, "")
        uid = uids.get(n) if uids else None
        if (
            text is not None
            and text.strip() == src.strip()
            and not looks_like_source_prose(markup.strip_markup(src, adapter.PROTECTED, adapter, uid=uid), source_lang, vocab)
        ):
            upd["text"] = "="
            kept += 1
    return kept


def apply_lines(task_path: str | Path, kind: str, updates: dict[int, dict]) -> int:
    """Write replies into the work file in place, keeping notes, order and untouched lines."""
    folder = Path(task_path)
    work = folder / (GLOSSARY_WORK if kind == "glossary" else WORK)
    out, changed, done_f = [], 0, set()
    lines = work.read_text(encoding="utf-8").splitlines()
    for i, raw in enumerate(lines):
        m = LINE.match(raw)
        if not m:
            out.append(raw)
            continue
        n, fem = int(m.group(1)), bool(m.group(2))
        upd = updates.get(n)
        if fem and upd and "f" in upd:
            out.append(f"{n}.f| {escape(upd['f'])}")
            done_f.add(n)
            changed += 1
            continue
        if not fem and upd and "text" in upd:
            out.append(f"{n}| {escape(upd['text'])}")
            changed += 1
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            if upd.get("f") and not nxt.startswith(f"{n}.f|"):
                out.append(f"{n}.f| {escape(upd['f'])}")
                done_f.add(n)
            continue
        out.append(raw)
    work.write_text("\n".join(out) + "\n", encoding="utf-8")
    return changed


def append_terms(task_path: str | Path, items: list[dict]) -> int:
    if not items:
        return 0
    f = Path(task_path) / TERMS
    try:
        current = json.loads(f.read_text(encoding="utf-8") or "[]")
        if not isinstance(current, list):
            current = []
    except (OSError, json.JSONDecodeError):
        current = []
    seen = {str(x.get("term", "")).lower() for x in current}
    added = [x for x in items if x.get("term") and x["term"].lower() not in seen]
    f.write_text(json.dumps(current + added, ensure_ascii=False, indent=1), encoding="utf-8")
    return len(added)


def batch_context(task) -> dict:
    folder = Path(task["path"])
    try:
        return json.loads((folder / CONTEXT).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"glossary": [], "examples": [], "kinds": [], "speakers": [], "refs": []}


def open_runner_tasks(project: Project) -> list:
    return project.conn.execute(
        "SELECT * FROM tasks WHERE status='open' AND agent LIKE 'runner:%' ORDER BY created_at").fetchall()


# ---- listing ------------------------------------------------------------------------------
def progress(task) -> dict:
    """Lines done so far, read straight from the workspace (cheap; no validation)."""
    folder = Path(task["path"])
    try:
        manifest = _manifest(folder)
        work = folder / (GLOSSARY_WORK if task["kind"] == "glossary" else WORK)
        entries, _ = parse_work(work.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"done": 0, "total": task["unit_count"]}
    sources = manifest["sources"]
    if task["kind"] == "review":
        before = manifest.get("before", {})
        changed = sum(1 for n, e in entries.items() if e.get("text") != before.get(str(n)))
        return {"done": None, "changed": changed, "total": task["unit_count"]}
    done = sum(1 for n, e in entries.items() if e.get("text") is not None and e["text"].strip() != sources.get(str(n), "").strip())
    return {"done": done, "total": task["unit_count"]}


def task_info(project: Project, task_id: str) -> dict:
    row = project.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise TaskNotFoundError(f"task '{task_id}' not found")
    info = dict(row)
    info["report"] = json.loads(row["report"]) if row["report"] else None
    if row["status"] == "open":
        info["progress"] = progress(row)
    info["work_file"] = str(Path(row["path"]) / (GLOSSARY_WORK if row["kind"] == "glossary" else WORK))
    return info


def list_tasks(project: Project, status: str | None = None, limit: int = 200) -> list[dict]:
    q = "SELECT id FROM tasks" + (" WHERE status=?" if status else "") + " ORDER BY created_at DESC LIMIT ?"
    args = (status, limit) if status else (limit,)
    return [task_info(project, r["id"]) for r in project.conn.execute(q, args)]
