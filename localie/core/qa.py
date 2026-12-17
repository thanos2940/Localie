"""Project-wide quality checks over every translated string."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from typing import Callable

from . import align, db, glossary, langs, markup, risk
from .project import Project

CODES = {
    "shifted": "Translation belongs to another line (the reply slipped)",
    "markup": "Tags / placeholders differ from the source",
    "script": "Latin and Greek letters mixed in a word",
    "newlines": "Line breaks differ from the source",
    "format": "The game's file cannot hold this text as written",
    "untranslated": "Still in the source language",
    "empty": "Empty translation",
    "glossary": "Glossary term not used",
    "latin": "Latin-script words left over",
    "punctuation": "Punctuation for the target language",
    "asterisks": "Narration asterisks missing",
    "length": "Unusual length",
    "inconsistent": "Same source text translated differently",
    "blocked": "Refused by the model's safety filter",
    "kept": "Left unchanged (check it should stay as is)",
    "emphasis": "Emphasis (italics/bold) differs",
}
# problems a new translation fixes; strings flagged with them can be sent back to the queue
RETRANSLATE = ("shifted", "markup", "script", "newlines", "untranslated", "empty", "format")


def run(project: Project, progress: Callable[[str], None] = lambda m: None) -> dict:
    conn = project.conn
    rows = conn.execute(
        "SELECT id, uid, source, source_hash, coalesce(context_key, '') AS context_key, target, target_f, kind "
        "FROM units WHERE status IN ('translated','checked','reviewed') AND target IS NOT NULL").fetchall()
    progress(f"Checking {len(rows):,} translated strings…")
    vocab = project.vocab()
    m = glossary.matcher(conn, vocab)
    keep = {r["term"] for r in glossary.usable_rows(conn) if r["keep_original"]}
    by_key: dict[tuple[str, str], set] = defaultdict(set)
    for r in rows:
        by_key[(r["source_hash"], r["context_key"])].add(langs.fold(r["target"].strip()))
    free = getattr(project.adapter, "free_line_breaks", None)
    flags: dict[int, list] = {}
    for i, r in enumerate(rows):
        if i and i % 20000 == 0:
            progress(f"Checked {i:,} / {len(rows):,}…")
        issues = markup.validate(r["source"], r["target"], project.adapter, project.lang, r["kind"],
                                 allow_latin=keep, vocab=vocab, strict_breaks=not (free and free(r["uid"])))
        if r["target"].strip() == r["source"].strip() and any(i["code"] == "untranslated" for i in issues):
            # saved unchanged on purpose (a translator's "keep as is": incantations, voice cues, key names)
            issues = [i for i in issues if i["code"] not in ("untranslated", "kept")]
            issues.append(markup.issue(markup.WARNING, "kept", "left unchanged — check that it should stay in the original language"))
        if r["target"].strip() != r["source"].strip():  # a line kept as it is has no renderings to check
            issues += glossary.check_terms(r["target"], m.find(r["source"]), project.lang)
        key = (r["source_hash"], r["context_key"])
        if len(by_key[key]) > 1:
            issues.append(markup.issue(markup.WARNING, "inconsistent",
                                       f"this text has {len(by_key[key])} different translations"))
        flags[r["id"]] = issues
    stored_as = getattr(project.adapter, "stored_as", None)
    if stored_as:
        progress("Checking that the game's files can hold every translation…")
        by_uid = {r["uid"]: r["id"] for r in rows if r["target"].strip() != r["source"].strip()}
        differ = stored_as({r["uid"]: r["target"] for r in rows if r["uid"] in by_uid}) if by_uid else {}
        for uid, stored in differ.items():
            flags[by_uid[uid]].append(markup.format_issue(stored))
    for uid, issue in alignment(project, flags, progress).items():
        flags[uid].append(issue)
    counts = Counter(code for v in flags.values() for code in {x["code"] for x in v})
    with db.Tx(conn):
        conn.executemany("UPDATE units SET flags=? WHERE id=?",
                         [(json.dumps(v, ensure_ascii=False) if v else None, k) for k, v in flags.items()])
        progress("Scoring how likely each translation is wrong…")
        risk.rescore(conn, progress=progress)
        db.set_meta(conn, "risk_scored", db.now())
        summary = {"checked": len(rows), "flagged": sum(1 for v in flags.values() if v),
                   "errors": sum(1 for v in flags.values() if markup.has_errors(v)),
                   "by_code": dict(counts), "risk": risk.summary(conn)["bands"], "at": db.now()}
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('qa_last', ?)", (json.dumps(summary),))
    return summary


def alignment(project: Project, flags: dict[int, list], progress: Callable[[str], None] = lambda m: None) -> dict[int, dict]:
    """Translations that sit on the wrong line, batch by batch (the order the model saw them in).
    ``flags``: the other issues found so far, by unit id (lines with broken markup are judged there)."""
    conn = project.conn
    model = align.retrain(project, progress)
    task_ids = [r[0] for r in conn.execute(
        "SELECT id FROM tasks WHERE kind IN ('translate','review') AND status='submitted' ORDER BY created_at")]
    progress(f"Checking that every translation sits on its own line ({len(task_ids):,} batches)…")
    found: dict[int, dict] = {}
    for k, tid in enumerate(task_ids):
        if k and k % 200 == 0:
            progress(f"Line order: {k:,} / {len(task_ids):,} batches…")
        rows = align.batch_rows(project, tid)
        lines = [(r["source"], r["target"] if align.usable(r) and r["origin"] != "human" and r["id"] in flags
                  and not markup.has_errors(flags[r["id"]]) else None, r["ref"]) for r in rows]
        for i, issue in align.check_lines(project, lines, model).items():
            found.setdefault(rows[i]["id"], issue)
    if found:  # copies made for identical originals carry the same mistake
        frontier = list(found)
        while frontier:
            next_frontier: list[int] = []
            for i in range(0, len(frontier), 500):
                chunk = frontier[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                for r in conn.execute(
                        f"SELECT c.id, o.id AS orig FROM units o JOIN units c ON c.id != o.id AND c.origin = 'propagated' "
                        f"AND (c.copied_from = o.id OR (c.copied_from IS NULL AND c.source_hash = o.source_hash "
                        f"AND coalesce(c.context_key, '') = coalesce(o.context_key, '') AND c.target = o.target)) "
                        f"WHERE o.id IN ({placeholders})", chunk):
                    if r["id"] in flags and r["id"] not in found:
                        found[r["id"]] = found[r["orig"]]
                        next_frontier.append(r["id"])
            frontier = next_frontier
    return found


def send_back(project: Project, codes: list[str]) -> dict:
    """Strings flagged with these problems go back to the translation queue; their current text
    stays in the history. Your own edits and approved strings are left alone."""
    codes = [c for c in codes if c in RETRANSLATE]
    if not codes:
        return {"count": 0}
    conn = project.conn
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM units WHERE (" + " OR ".join("flags LIKE ?" for _ in codes) + ")",
        [f'%"code": "{c}"%' for c in codes])]
    with db.Tx(conn):
        count = requeue(conn, ids)
        last = db.get_meta(conn, "qa_last")
        if last:  # keep the summary honest until the next full check
            for c in codes:
                last["by_code"].pop(c, None)
            db.set_meta(conn, "qa_last", last)
    return {"count": count}


def requeue(conn, ids: list[int]) -> int:
    """Put translated strings back in the translation queue (inside a transaction); the current text
    is kept in the history. Your own edits, approved strings and strings in open batches are skipped."""
    rows = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        rows += conn.execute(
            f"SELECT id, target, origin FROM units WHERE id IN ({','.join('?' * len(chunk))}) AND task_id IS NULL "
            "AND status IN ('translated','checked') AND coalesce(origin, '') != 'human'", chunk).fetchall()
    stamp = db.now()
    conn.executemany("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                     [(r["id"], r["target"], r["origin"], stamp) for r in rows])
    conn.executemany("UPDATE units SET status='new', target=NULL, target_f=NULL, origin=NULL, copied_from=NULL, "
                     "flags=NULL, attempts=0, risk=0, updated_at=? WHERE id=?", [(stamp, r["id"]) for r in rows])
    return len(rows)


def last(project: Project) -> dict | None:
    row = project.conn.execute("SELECT value FROM meta WHERE key='qa_last'").fetchone()
    return json.loads(row[0]) if row else None
