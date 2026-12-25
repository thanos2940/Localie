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
    "script": "Letters of two scripts mixed in a word",
    "bidi": "Unpaired Unicode BiDi directional controls",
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
RETRANSLATE = ("shifted", "markup", "script", "bidi", "newlines", "untranslated", "empty", "format")
# issue codes that are always hard errors and can never be dismissed
ERROR_CODES = frozenset({"empty", "markup", "format", "script", "bidi", "untranslated", "shifted"})

PAGE_SIZE = 2000
WRITE_CHUNK = 500
_TRANSLATED_SQL = "('translated','checked','reviewed')"

target_hash = db.target_hash


def _dump_flags(issues: list[dict]) -> str | None:
    return json.dumps(issues, ensure_ascii=False) if issues else None


def active_dismissed_codes(conn, unit_id: int, target: str | None) -> set[str]:
    """Return warning codes currently dismissed for ``unit_id`` matching ``target``'s hash."""
    th = db.target_hash(target)
    if not th:
        return set()
    return {
        r[0]
        for r in conn.execute(
            "SELECT code FROM dismissed_flags WHERE unit_id=? AND target_hash=?",
            (unit_id, th),
        )
    }


def partition_issues(
    issues: list[dict], dismissed_codes: set[str] | None
) -> tuple[list[dict], list[dict]]:
    """Split ``issues`` into (active, dismissed). Only warning-level issues can be dismissed."""
    if not dismissed_codes:
        return list(issues), []
    active: list[dict] = []
    dismissed: list[dict] = []
    for item in issues:
        code = item.get("code")
        if item.get("level") == markup.WARNING and code not in ERROR_CODES and code in dismissed_codes:
            dismissed.append(item)
        else:
            active.append(item)
    return active, dismissed


def dismissed_counts(conn) -> dict[str, int]:
    """Count translated units with active (hash-matching) dismissed warnings per code."""
    rows = conn.execute(
        f"SELECT df.code, count(DISTINCT df.unit_id) "
        f"FROM dismissed_flags df JOIN units u ON u.id = df.unit_id "
        f"WHERE u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL "
        f"AND df.target_hash = target_hash(u.target) "
        f"GROUP BY df.code"
    ).fetchall()
    return {r[0]: int(r[1]) for r in rows}


def prune_stale_dismissals(conn) -> int:
    """Remove dismissed_flags rows whose unit is missing, untranslated, or has a different target hash."""
    cur = conn.execute(
        f"DELETE FROM dismissed_flags WHERE NOT EXISTS ("
        f"SELECT 1 FROM units u WHERE u.id = dismissed_flags.unit_id "
        f"AND u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL "
        f"AND dismissed_flags.target_hash = target_hash(u.target))"
    )
    return cur.rowcount


def _inconsistent_counts(conn) -> tuple[int, dict[str, int]]:
    """Count translated rows and detect inconsistent source_hashes via SQLite pre-filtering."""
    total = conn.execute(
        f"SELECT count(*) FROM units WHERE status IN {_TRANSLATED_SQL} AND target IS NOT NULL"
    ).fetchone()[0]
    seen: dict[str, str | set[str]] = {}
    for r in conn.execute(
        f"SELECT DISTINCT u.source_hash, u.target "
        f"FROM units u "
        f"JOIN ("
        f"    SELECT source_hash FROM units "
        f"    WHERE status IN {_TRANSLATED_SQL} AND target IS NOT NULL "
        f"    GROUP BY source_hash "
        f"    HAVING min(target) != max(target)"
        f") dup ON u.source_hash = dup.source_hash "
        f"WHERE u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL"
    ):
        sh = r["source_hash"]
        folded = langs.fold(r["target"].strip())
        prev = seen.get(sh)
        if prev is None:
            seen[sh] = folded
        elif isinstance(prev, str):
            if prev != folded:
                seen[sh] = {prev, folded}
        else:
            prev.add(folded)
    inconsistent = {h: len(v) for h, v in seen.items() if isinstance(v, set)}
    return total, inconsistent


_UNSET = object()


def validate_unit(
    project: Project,
    uid: str,
    source: str,
    target: str,
    kind: str,
    *,
    val_ctx: markup.ValidationContext | None = None,
    matcher: glossary.Matcher | None = None,
    free: Callable[[str], bool] | None | object = _UNSET,
    keep_original: set[str] | None = None,
    vocab: set[str] | None = None,
    include_glossary: bool = True,
    check_stored: bool = False,
    stored_value: str | None = None,
    inconsistent_count: int = 0,
) -> list[dict]:
    """Validate one translated unit with markup, kept-original downgrade, format, and glossary checks."""
    free_fn = getattr(project.adapter, "free_line_breaks", None) if free is _UNSET else free
    strict_breaks = not (free_fn and free_fn(uid))
    if val_ctx is not None:
        issues = markup.validate(
            source,
            target,
            project.adapter,
            project.lang,
            kind,
            strict_breaks=strict_breaks,
            ctx=val_ctx,
            uid=uid,
            source_lang=project.source_lang,
        )
    else:
        issues = markup.validate(
            source,
            target,
            project.adapter,
            project.lang,
            kind,
            allow_latin=keep_original,
            vocab=vocab,
            strict_breaks=strict_breaks,
            uid=uid,
            source_lang=project.source_lang,
        )
    src_stripped = source.strip()
    tgt_stripped = target.strip()
    if tgt_stripped and tgt_stripped == src_stripped and any(i["code"] == "untranslated" for i in issues):
        # saved unchanged on purpose (a translator's "keep as is": incantations, voice cues, key names)
        issues = [i for i in issues if i["code"] not in ("untranslated", "kept")]
        issues.append(
            markup.issue(
                markup.WARNING,
                "kept",
                "left unchanged — check that it should stay in the original language",
            )
        )
    if tgt_stripped and tgt_stripped != src_stripped:
        if stored_value is not None:
            issues.append(markup.format_issue(stored_value))
        elif check_stored:
            stored_as = getattr(project.adapter, "stored_as", None)
            if stored_as and uid:
                issues += [markup.format_issue(stored) for stored in stored_as({uid: target}).values()]
        if include_glossary:
            active_matcher = matcher
            if active_matcher is None:
                active_vocab = vocab if vocab is not None else (val_ctx.vocab if val_ctx is not None else project.vocab())
                active_matcher = glossary.matcher(project.conn, active_vocab, project=project)
            hits = active_matcher.find(source)
            if hits:
                issues += glossary.check_terms(target, hits, project.lang)
    if inconsistent_count:
        issues.append(
            markup.issue(
                markup.WARNING,
                "inconsistent",
                f"this text has {inconsistent_count} different translations",
            )
        )
    return issues


def check_stored_batch(project: Project, texts_by_uid: dict[str, str | dict[str, str]]) -> dict[str, dict]:
    """Run adapter.stored_as in one batched call and return uid -> format QA issue."""
    if not texts_by_uid:
        return {}
    stored_as = getattr(project.adapter, "stored_as", None)
    if stored_as is None:
        return {}
    differ = stored_as(texts_by_uid)
    return {uid: markup.format_issue(stored) for uid, stored in differ.items()}


def _validate_unit(
    r,
    project: Project,
    val_ctx: markup.ValidationContext,
    matcher,
    free,
    inconsistent: dict[str, int],
) -> list[dict]:
    """Compute base QA issues for one translated unit row."""
    return validate_unit(
        project,
        r["uid"],
        r["source"],
        r["target"],
        r["kind"],
        val_ctx=val_ctx,
        matcher=matcher,
        free=free,
        include_glossary=True,
        check_stored=False,
        inconsistent_count=inconsistent.get(r["source_hash"], 0),
    )


def run(project: Project, progress: Callable[[str], None] = lambda m: None) -> dict:
    conn = project.conn
    total, inconsistent = _inconsistent_counts(conn)
    progress(f"Checking {total:,} translated strings…")

    vocab = project.vocab()
    m = glossary.matcher(conn, vocab, project=project)
    keep = {r["term"] for r in glossary.usable_rows(conn, project=project) if r["keep_original"]}
    val_ctx = markup.context(project.adapter, project.lang, allow_latin=keep, vocab=vocab,
                             source_lang=project.source_lang)
    free = getattr(project.adapter, "free_line_breaks", None)
    stored_as = getattr(project.adapter, "stored_as", None)
    retranslated = {
        r[0] for r in conn.execute(
            "SELECT unit_id FROM history GROUP BY unit_id HAVING count(*) >= 2"
        )
    }
    stale_risk_ids = [
        r[0] for r in conn.execute(
            f"SELECT id FROM units WHERE risk != 0 AND status NOT IN {_TRANSLATED_SQL}"
        )
    ]
    dismissed_map: dict[int, set[str]] = defaultdict(set)
    for r in conn.execute(
        f"SELECT df.unit_id, df.code "
        f"FROM dismissed_flags df JOIN units u ON u.id = df.unit_id "
        f"WHERE u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL "
        f"AND df.target_hash = target_hash(u.target)"
    ):
        dismissed_map[r[0]].add(r[1])

    checked = 0
    flagged = 0
    errors = 0
    ignored_units = 0
    counts: Counter[str] = Counter()
    ignored_counts: Counter[str] = Counter()
    bands = {"high": 0, "medium": 0, "low": 0, "none": 0}
    error_ids: set[int] = set()
    # unit_id -> (flags_json, new_risk, expected_target, expected_status)
    pending: dict[int, tuple[str | None, int, str, str]] = {}
    null_target_risk_updates: list[tuple[int, int, str]] = []
    by_uid: dict[str, int] = {}
    stored_texts: dict[str, str] = {}

    last_id = 0
    while True:
        page = conn.execute(
            f"SELECT id, uid, source, source_hash, target, kind, status, origin, attempts, flags, risk "
            f"FROM units WHERE id > ? AND status IN {_TRANSLATED_SQL} "
            f"ORDER BY id LIMIT ?",
            (last_id, PAGE_SIZE),
        ).fetchall()
        if not page:
            break
        for r in page:
            uid_id = r["id"]
            tgt = r["target"]
            hist = 2 if uid_id in retranslated else 0
            if tgt is None:
                new_risk = risk.score(
                    risk._parse_flags(r["flags"]), r["source"], None,
                    origin=r["origin"], status=r["status"], attempts=r["attempts"], history=hist,
                    expansion=project.lang.expansion,
                )
                bands[risk.band(new_risk)] += 1
                if new_risk != r["risk"]:
                    null_target_risk_updates.append((new_risk, uid_id, r["status"]))
                continue

            if checked and checked % 20000 == 0:
                progress(f"Checked {checked:,} / {total:,}…")
            checked += 1

            raw_issues = _validate_unit(r, project, val_ctx, m, free, inconsistent)
            unit_dismissed = dismissed_map.get(uid_id)
            issues, ignored_here = (
                partition_issues(raw_issues, unit_dismissed)
                if unit_dismissed
                else (raw_issues, [])
            )
            if ignored_here:
                ignored_units += 1
                for code in {x["code"] for x in ignored_here}:
                    ignored_counts[code] += 1
            if issues:
                flagged += 1
                if markup.has_errors(issues):
                    errors += 1
                    error_ids.add(uid_id)
                for code in {x["code"] for x in issues}:
                    counts[code] += 1

            new_risk = risk.score(
                issues, r["source"], tgt,
                origin=r["origin"], status=r["status"], attempts=r["attempts"], history=hist,
                expansion=project.lang.expansion,
            )
            bands[risk.band(new_risk)] += 1

            flags_json = _dump_flags(issues)
            if flags_json != r["flags"] or new_risk != r["risk"]:
                pending[uid_id] = (flags_json, new_risk, tgt, r["status"])

            if stored_as is not None and tgt.strip() != r["source"].strip():
                by_uid[r["uid"]] = uid_id
                stored_texts[r["uid"]] = tgt
        last_id = page[-1]["id"]

    extra_issues: dict[int, list[dict]] = defaultdict(list)
    if stored_as is not None:
        progress("Checking that the game's files can hold every translation…")
        for uid, fmt_issue in check_stored_batch(project, stored_texts).items():
            unit_id = by_uid[uid]
            extra_issues[unit_id].append(fmt_issue)
            error_ids.add(unit_id)
        by_uid.clear()
        stored_texts.clear()

    for unit_id, issue in alignment(project, None, progress, error_ids=error_ids).items():
        extra_issues[unit_id].append(issue)

    if extra_issues:
        extra_ids = list(extra_issues)
        for i in range(0, len(extra_ids), 500):
            chunk = extra_ids[i:i + 500]
            placeholders = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT id, uid, source, source_hash, target, kind, status, origin, attempts, flags, risk "
                f"FROM units WHERE id IN ({placeholders}) AND status IN {_TRANSLATED_SQL} AND target IS NOT NULL",
                chunk,
            ):
                unit_id = r["id"]
                hist = 2 if unit_id in retranslated else 0
                unit_dismissed = dismissed_map.get(unit_id)
                raw_base = _validate_unit(r, project, val_ctx, m, free, inconsistent)
                base_issues, _ = partition_issues(raw_base, unit_dismissed)
                merged_issues, _ = partition_issues(raw_base + extra_issues[unit_id], unit_dismissed)

                old_flagged = bool(base_issues)
                old_err = markup.has_errors(base_issues)
                old_codes = {x["code"] for x in base_issues}
                old_risk = risk.score(
                    base_issues, r["source"], r["target"],
                    origin=r["origin"], status=r["status"], attempts=r["attempts"], history=hist,
                    expansion=project.lang.expansion,
                )

                new_flagged = bool(merged_issues)
                new_err = markup.has_errors(merged_issues)
                new_codes = {x["code"] for x in merged_issues}
                new_risk = risk.score(
                    merged_issues, r["source"], r["target"],
                    origin=r["origin"], status=r["status"], attempts=r["attempts"], history=hist,
                    expansion=project.lang.expansion,
                )

                flagged += int(new_flagged) - int(old_flagged)
                errors += int(new_err) - int(old_err)
                for code in new_codes - old_codes:
                    counts[code] += 1
                old_band, new_band = risk.band(old_risk), risk.band(new_risk)
                if new_band != old_band:
                    bands[old_band] -= 1
                    bands[new_band] += 1

                flags_json = _dump_flags(merged_issues)
                if flags_json != r["flags"] or new_risk != r["risk"]:
                    pending[unit_id] = (flags_json, new_risk, r["target"], r["status"])
                else:
                    pending.pop(unit_id, None)

    if pending or null_target_risk_updates or stale_risk_ids:
        progress("Saving quality check results…")
        if pending:
            items = [
                (flags_json, new_risk, unit_id, expected_target, expected_status)
                for unit_id, (flags_json, new_risk, expected_target, expected_status) in pending.items()
            ]
            for i in range(0, len(items), WRITE_CHUNK):
                chunk = items[i:i + WRITE_CHUNK]
                with db.Tx(conn):
                    conn.executemany(
                        "UPDATE units SET flags=?, risk=? WHERE id=? AND target IS ? AND status=?",
                        chunk,
                    )
        if null_target_risk_updates:
            for i in range(0, len(null_target_risk_updates), WRITE_CHUNK):
                chunk = null_target_risk_updates[i:i + WRITE_CHUNK]
                with db.Tx(conn):
                    conn.executemany(
                        "UPDATE units SET risk=? WHERE id=? AND target IS NULL AND status=?",
                        chunk,
                    )
        if stale_risk_ids:
            for i in range(0, len(stale_risk_ids), WRITE_CHUNK):
                chunk = [(unit_id,) for unit_id in stale_risk_ids[i:i + WRITE_CHUNK]]
                with db.Tx(conn):
                    conn.executemany(
                        f"UPDATE units SET risk=0 WHERE id=? AND status NOT IN {_TRANSLATED_SQL}",
                        chunk,
                    )

    stamp = db.now()
    summary = {
        "checked": checked,
        "flagged": flagged,
        "errors": errors,
        "by_code": dict(counts),
        "ignored": ignored_units,
        "ignored_by_code": dict(ignored_counts),
        "risk": bands,
        "at": stamp,
    }
    with db.Tx(conn):
        prune_stale_dismissals(conn)
        db.set_meta(conn, "risk_scored", stamp)
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('qa_last', ?)", (json.dumps(summary),))
    return summary


def alignment(
    project: Project,
    flags: dict[int, list] | None = None,
    progress: Callable[[str], None] = lambda m: None,
    *,
    error_ids: set[int] | None = None,
) -> dict[int, dict]:
    """Translations that sit on the wrong line, batch by batch (the order the model saw them in).
    ``flags``: the other issues found so far, by unit id (lines with broken markup are judged there);
    pass ``None`` with ``error_ids`` when streaming."""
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
        if flags is not None:
            lines = [(r["source"], r["target"] if align.usable(r) and r["origin"] != "human" and r["id"] in flags
                      and not markup.has_errors(flags[r["id"]]) else None, r["ref"]) for r in rows]
        else:
            lines = [(r["source"], r["target"] if align.usable(r) and r["origin"] != "human"
                      and (error_ids is None or r["id"] not in error_ids) else None, r["ref"]) for r in rows]
        for i, issue in align.check_lines(project, lines, model, uids=[r["uid"] for r in rows]).items():
            found.setdefault(rows[i]["id"], issue)
    if found:  # copies made for identical originals carry the same mistake
        ids = list(found)
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            if flags is not None:
                sql = (
                    f"SELECT c.id, o.id AS orig FROM units o JOIN units c ON c.source_hash = o.source_hash "
                    f"AND c.target = o.target AND c.id != o.id AND c.origin = 'propagated' "
                    f"WHERE o.id IN ({','.join('?' * len(chunk))})"
                )
            else:
                sql = (
                    f"SELECT c.id, o.id AS orig FROM units o JOIN units c ON c.source_hash = o.source_hash "
                    f"AND c.target = o.target AND c.id != o.id AND c.origin = 'propagated' "
                    f"AND c.status IN {_TRANSLATED_SQL} AND c.target IS NOT NULL "
                    f"WHERE o.id IN ({','.join('?' * len(chunk))})"
                )
            for r in conn.execute(sql, chunk):
                if (flags is None or r["id"] in flags) and r["id"] not in found:
                    found[r["id"]] = found[r["orig"]]
    return found


def _live_summary(conn, *, at: str | None = None) -> dict:
    """Aggregate live QA summary counts from units, unit_flags, and dismissed_flags."""
    checked = conn.execute(
        f"SELECT count(*) FROM units WHERE status IN {_TRANSLATED_SQL} AND target IS NOT NULL"
    ).fetchone()[0]
    by_code_rows = conn.execute(
        f"SELECT uf.code, count(DISTINCT uf.unit_id) "
        f"FROM unit_flags uf JOIN units u ON u.id = uf.unit_id "
        f"WHERE u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL "
        f"GROUP BY uf.code"
    ).fetchall()
    by_code = {r[0]: int(r[1]) for r in by_code_rows}
    flagged = conn.execute(
        f"SELECT count(DISTINCT uf.unit_id) "
        f"FROM unit_flags uf JOIN units u ON u.id = uf.unit_id "
        f"WHERE u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL"
    ).fetchone()[0]
    errors = conn.execute(
        f"SELECT count(DISTINCT u.id) "
        f"FROM units u, json_each(u.flags) j "
        f"WHERE u.id IN (SELECT DISTINCT unit_id FROM unit_flags) "
        f"AND u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL "
        f"AND u.flags IS NOT NULL AND json_valid(u.flags) AND json_type(u.flags) = 'array' "
        f"AND json_extract(j.value, '$.level') = ?",
        (markup.ERROR,),
    ).fetchone()[0]
    ignored_by_code = dismissed_counts(conn)
    ignored = conn.execute(
        f"SELECT count(DISTINCT df.unit_id) "
        f"FROM dismissed_flags df JOIN units u ON u.id = df.unit_id "
        f"WHERE u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL "
        f"AND df.target_hash = target_hash(u.target)"
    ).fetchone()[0]
    return {
        "checked": int(checked),
        "flagged": int(flagged),
        "errors": int(errors),
        "by_code": by_code,
        "ignored": int(ignored),
        "ignored_by_code": ignored_by_code,
        "risk": risk.summary(conn)["bands"],
        "at": at,
    }


def send_back(project: Project, codes: list[str]) -> dict:
    """Strings flagged with these problems go back to the translation queue; their current text
    stays in the history. Your own edits and approved strings are left alone."""
    codes = [c for c in codes if c in RETRANSLATE]
    if not codes:
        return {"count": 0, "skipped": 0}
    conn = project.conn
    with db.Tx(conn):
        ids = [r[0] for r in conn.execute(
            f"SELECT DISTINCT uf.unit_id "
            f"FROM unit_flags uf JOIN units u ON u.id = uf.unit_id "
            f"WHERE uf.code IN ({','.join('?' * len(codes))}) "
            f"AND u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL",
            codes)]
        count = requeue(conn, ids)
        skipped = len(ids) - count
        last = db.get_meta(conn, "qa_last")
        if last:  # keep the summary honest until the next full check
            db.set_meta(conn, "qa_last", _live_summary(conn, at=last.get("at")))
    return {"count": count, "skipped": skipped}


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
    conn.executemany("UPDATE units SET status='new', target=NULL, target_f=NULL, origin=NULL, flags=NULL, "
                     "attempts=0, risk=0, updated_at=? WHERE id=?", [(stamp, r["id"]) for r in rows])
    return len(rows)


def last(project: Project) -> dict | None:
    row = project.conn.execute("SELECT value FROM meta WHERE key='qa_last'").fetchone()
    return json.loads(row[0]) if row else None
