"""Project-wide quality checks over every translated string."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from typing import Callable

from . import align, db, glossary, langs, markup, plurals, risk
from .project import Project

_UNSET = object()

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
RETRANSLATE = ("shifted", "markup", "script", "bidi", "newlines", "untranslated", "empty", "format", "plural")
# issue codes that are always hard errors and can never be dismissed
ERROR_CODES = frozenset({"empty", "markup", "format", "script", "bidi", "untranslated", "shifted"})

PAGE_SIZE = 2000
WRITE_CHUNK = 500
_TRANSLATED_SQL = "('translated','checked','reviewed')"

target_hash = db.target_hash


def _dump_flags(issues: list[dict]) -> str | None:
    return json.dumps(issues, ensure_ascii=False) if issues else None


def active_dismissed_codes(
    conn,
    unit_id: int,
    target: str | None,
    plural_forms: str | dict[str, str] | None = None,
    target_f: str | None = None,
) -> set[str]:
    """Return warning codes currently dismissed for ``unit_id`` matching its translation payload hash."""
    th = db.target_hash(target, plural_forms, target_f)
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
        f"AND df.target_hash = target_hash(u.target, u.plural_forms, u.target_f) "
        f"GROUP BY df.code"
    ).fetchall()
    return {r[0]: int(r[1]) for r in rows}


def prune_stale_dismissals(conn) -> int:
    """Remove dismissed_flags rows whose unit is missing, untranslated, or has a different target hash."""
    cur = conn.execute(
        f"DELETE FROM dismissed_flags WHERE NOT EXISTS ("
        f"SELECT 1 FROM units u WHERE u.id = dismissed_flags.unit_id "
        f"AND u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL "
        f"AND dismissed_flags.target_hash = target_hash(u.target, u.plural_forms, u.target_f))"
    )
    return cur.rowcount


def _normalized_translation_key(
    target: str, plural_forms: str | None, target_f: str | None
) -> tuple[str, tuple[tuple[str, str], ...], str]:
    t_fold = langs.fold(target.strip())
    pf = plurals.parse(plural_forms)
    pf_key = tuple(sorted((k, langs.fold(v.strip())) for k, v in pf.items())) if pf else ()
    tf_key = langs.fold(target_f.strip()) if target_f and target_f.strip() else ""
    return (t_fold, pf_key, tf_key)


def _inconsistent_counts(conn) -> tuple[int, dict[str, int]]:
    """Count translated rows and detect inconsistent source_hashes via SQLite pre-filtering."""
    total = conn.execute(
        f"SELECT count(*) FROM units WHERE status IN {_TRANSLATED_SQL} AND target IS NOT NULL"
    ).fetchone()[0]
    seen: dict[str, tuple | set[tuple]] = {}
    for r in conn.execute(
        f"SELECT DISTINCT u.source_hash, u.target, u.plural_forms, u.target_f "
        f"FROM units u "
        f"JOIN ("
        f"    SELECT source_hash FROM units "
        f"    WHERE status IN {_TRANSLATED_SQL} AND target IS NOT NULL "
        f"    GROUP BY source_hash "
        f"    HAVING min(target) != max(target) "
        f"        OR min(coalesce(plural_forms, '')) != max(coalesce(plural_forms, '')) "
        f"        OR min(coalesce(target_f, '')) != max(coalesce(target_f, ''))"
        f") dup ON u.source_hash = dup.source_hash "
        f"WHERE u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL"
    ):
        sh = r["source_hash"]
        key = _normalized_translation_key(r["target"], r["plural_forms"], r["target_f"])
        prev = seen.get(sh)
        if prev is None:
            seen[sh] = key
        elif isinstance(prev, tuple):
            if prev != key:
                seen[sh] = {prev, key}
        else:
            prev.add(key)
    inconsistent = {h: len(v) for h, v in seen.items() if isinstance(v, set)}
    return total, inconsistent


def check_stored_batch(project: Project, texts_by_uid: dict[str, str | dict[str, str]]) -> dict[str, dict]:
    """Run adapter.stored_as in one batched call and return uid -> format QA issue."""
    if not texts_by_uid:
        return {}
    stored_as = getattr(project.adapter, "stored_as", None)
    if stored_as is None:
        return {}
    differ = stored_as(texts_by_uid)
    return {uid: markup.format_issue(stored) for uid, stored in differ.items()}


def _parse_forms_arg(raw_pf, tgt: str | None, lang) -> dict[str, str]:
    if isinstance(raw_pf, str):
        forms = plurals.parse(raw_pf)
    elif isinstance(raw_pf, dict):
        forms = {str(k): str(v) for k, v in raw_pf.items() if v}
    else:
        forms = {}
    if not forms and tgt and tgt.strip():
        forms = {lang.primary_plural_category: tgt}
    return forms


def _is_kept_unit(
    src: str,
    src_pl: str | None,
    tgt: str,
    forms: dict[str, str],
    lang,
) -> bool:
    if not src_pl:
        return tgt.strip() == src.strip()
    if not forms:
        return tgt.strip() == src.strip()
    src_forms = plurals.source_forms({"source": src, "source_plural": src_pl}, lang)
    return all((forms.get(c) or "").strip() == (src_forms.get(c) or "").strip() for c in lang.plural_categories)


def stored_payload(
    unit,
    lang,
    *,
    target: str | None = None,
    plural_forms: dict[str, str] | str | None | object = _UNSET,
    source: str | None = None,
    source_plural: str | None | object = _UNSET,
) -> str | dict[str, str] | None:
    """Build the payload to pass to ``adapter.stored_as`` for ``unit``, or ``None`` if empty or kept unchanged."""
    keys = unit.keys()
    src = (unit["source"] if "source" in keys else "") if source is None else source
    src_pl = (unit["source_plural"] if "source_plural" in keys else None) if source_plural is _UNSET else source_plural
    tgt = (unit["target"] if "target" in keys else "") if target is None else target
    tgt_str = tgt or ""
    raw_pf = (unit["plural_forms"] if "plural_forms" in keys else None) if plural_forms is _UNSET else plural_forms
    if src_pl:
        forms = _parse_forms_arg(raw_pf, tgt_str, lang)
        if not forms:
            return None
        if _is_kept_unit(src, src_pl, tgt_str, forms, lang):
            return None
        return plurals.complete(forms, lang)
    if not tgt_str.strip() or tgt_str.strip() == (src or "").strip():
        return None
    return tgt_str


def validate_unit(
    unit,
    project: Project,
    *,
    target: str | None = None,
    plural_forms: dict[str, str] | str | None | object = _UNSET,
    target_f: str | None | object = _UNSET,
    kind: str | None = None,
    source: str | None = None,
    source_plural: str | None | object = _UNSET,
    uid: str | None = None,
    val_ctx: markup.ValidationContext | None = None,
    matcher=None,
    free=None,
    keep: set[str] | None = None,
    vocab: set[str] | None = None,
    include_glossary: bool = True,
    include_kept: bool = True,
    check_stored: bool = False,
    stored_as=None,
    matches: list[dict] | None = None,
    inconsistent: dict[str, int] | None = None,
) -> list[dict]:
    """Shared multi-form QA validator for singular, plural, and feminine translations."""
    keys = unit.keys()
    src = (unit["source"] if "source" in keys else "") if source is None else source
    src_pl = (unit["source_plural"] if "source_plural" in keys else None) if source_plural is _UNSET else source_plural
    tgt = (unit["target"] if "target" in keys else None) if target is None else target
    tgt_str = tgt or ""
    raw_pf = (unit["plural_forms"] if "plural_forms" in keys else None) if plural_forms is _UNSET else plural_forms
    tgt_f = (unit["target_f"] if "target_f" in keys else None) if target_f is _UNSET else target_f
    u_kind = (unit["kind"] if "kind" in keys else "ui") if kind is None else kind
    u_uid = (unit["uid"] if "uid" in keys else None) if uid is None else uid

    if free is None:
        free = getattr(project.adapter, "free_line_breaks", None)
    strict_breaks = not (u_uid and free and free(u_uid))

    if val_ctx is None:
        if vocab is None:
            vocab = project.vocab()
        if keep is None:
            bundle_m, keep = glossary.matcher_bundle(project.conn, vocab, project=project)
            if matcher is None:
                matcher = bundle_m
        val_ctx = markup.context(
            project.adapter, project.lang, allow_latin=keep, vocab=vocab,
            source_lang=project.source_lang,
        )

    def _validate_one(s: str, t: str) -> list[dict]:
        return markup.validate(
            s, t, project.adapter, project.lang, u_kind,
            strict_breaks=strict_breaks,
            ctx=val_ctx,
            uid=u_uid,
            source_lang=project.source_lang,
        )

    is_plural = bool(src_pl)
    unit_dict = {"source": src, "source_plural": src_pl}
    forms = _parse_forms_arg(raw_pf, tgt_str, project.lang) if is_plural else {}

    if is_plural:
        issues = plurals.check_forms(
            unit_dict, forms, _validate_one,
            required=project.lang.plural_categories,
        )
    else:
        issues = _validate_one(src, tgt_str)

    is_kept = _is_kept_unit(src, src_pl, tgt_str, forms, project.lang)
    if include_kept and is_kept and any(i["code"] == "untranslated" for i in issues):
        # saved unchanged on purpose (a translator's "keep as is": incantations, voice cues, key names)
        issues = [i for i in issues if i["code"] not in ("untranslated", "kept")]
        issues.append(markup.issue(
            markup.WARNING, "kept",
            "left unchanged — check that it should stay in the original language",
        ))

    tgt_f_str = tgt_f if isinstance(tgt_f, str) else ""
    if tgt_f_str.strip():
        f_issues = [i for i in _validate_one(src, tgt_f_str) if i["level"] == markup.ERROR]
        issues += [dict(i, msg=f"feminine: {i['msg']}") for i in f_issues]

    if check_stored:
        fn_stored = stored_as if stored_as is not None else getattr(project.adapter, "stored_as", None)
        if fn_stored is not None and u_uid:
            payload = stored_payload(
                unit_dict, project.lang,
                target=tgt_str, plural_forms=forms if is_plural else None,
            )
            if payload is not None:
                issues += [markup.format_issue(s) for s in fn_stored({u_uid: payload}).values()]
            if tgt_f_str.strip() and tgt_f_str.strip() != (src or "").strip():
                for s in fn_stored({u_uid: tgt_f_str}).values():
                    fi = markup.format_issue(s)
                    issues.append(dict(fi, msg=f"feminine: {fi['msg']}"))

    if include_glossary and not is_kept:
        if matches is None:
            m = matcher if matcher is not None else glossary.matcher(project.conn, val_ctx.vocab, project=project)
            hits = m.find(plurals.source_line(unit_dict))
        else:
            hits = matches
        if hits:
            issues += glossary.check_unit_terms(
                unit_dict, hits, project.lang,
                target=tgt_str,
                plural_forms=forms if is_plural else None,
                target_f=tgt_f_str or None,
            )

    if inconsistent is not None and "source_hash" in keys:
        n_diff = inconsistent.get(unit["source_hash"])
        if n_diff:
            issues.append(markup.issue(
                markup.WARNING, "inconsistent",
                f"this text has {n_diff} different translations",
            ))
    return issues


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
        r,
        project,
        val_ctx=val_ctx,
        matcher=matcher,
        free=free,
        include_glossary=True,
        include_kept=True,
        check_stored=False,
        inconsistent=inconsistent,
    )


def _retranslated_in(conn, unit_ids: list[int]) -> set[int]:
    """Return unit_ids that have at least 2 history rows, queried in bounded chunks via ix_history_unit."""
    if not unit_ids:
        return set()
    out: set[int] = set()
    for i in range(0, len(unit_ids), WRITE_CHUNK):
        chunk = unit_ids[i:i + WRITE_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"SELECT unit_id FROM history WHERE unit_id IN ({placeholders}) "
            f"GROUP BY unit_id HAVING count(*) >= 2",
            chunk,
        ):
            out.add(r[0])
    return out


def _has_extra_flag(flags_json: str | None) -> bool:
    """Return True if persisted flags JSON may contain an extra-pass issue ('format' or 'shifted')."""
    return bool(flags_json and ('"format"' in flags_json or '"shifted"' in flags_json))


def _flush_pending(conn, pending: dict[int, tuple[str | None, int, str, str | None, str | None, str]]) -> None:
    """Write ``pending`` updates in WRITE_CHUNK transactions and clear ``pending``."""
    if not pending:
        return
    items = [
        (flags_json, new_risk, unit_id, expected_target, expected_pf, expected_tf, expected_status)
        for unit_id, (flags_json, new_risk, expected_target, expected_pf, expected_tf, expected_status) in pending.items()
    ]
    pending.clear()
    for i in range(0, len(items), WRITE_CHUNK):
        chunk = items[i:i + WRITE_CHUNK]
        with db.Tx(conn):
            conn.executemany(
                "UPDATE units SET flags=?, risk=? "
                "WHERE id=? AND target IS ? AND plural_forms IS ? AND target_f IS ? AND status=?",
                chunk,
            )


def _flush_null_target_risk_updates(conn, updates: list[tuple[int, int, str]]) -> None:
    """Write ``null_target_risk_updates`` in WRITE_CHUNK transactions and clear the list."""
    if not updates:
        return
    items = list(updates)
    updates.clear()
    for i in range(0, len(items), WRITE_CHUNK):
        chunk = items[i:i + WRITE_CHUNK]
        with db.Tx(conn):
            conn.executemany(
                "UPDATE units SET risk=? WHERE id=? AND target IS NULL AND status=?",
                chunk,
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
    stored_as_stream = getattr(project.adapter, "stored_as_stream", None)
    stored_as = getattr(project.adapter, "stored_as", None)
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
        f"AND df.target_hash = target_hash(u.target, u.plural_forms, u.target_f)"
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
    # unit_id -> (flags_json, new_risk, expected_target, expected_plural_forms, expected_target_f, expected_status)
    pending: dict[int, tuple[str | None, int, str, str | None, str | None, str]] = {}
    # Rows whose persisted flags already include 'format'/'shifted' are deferred until
    # extra_issues is computed so unchanged extra flags incur zero DB writes.
    deferred_extra: dict[int, tuple[str | None, int, str, str | None, str | None, str]] = {}
    null_target_risk_updates: list[tuple[int, int, str]] = []
    by_uid: dict[str, int] = {}
    stored_texts: dict[str, str | dict[str, str]] = {}
    by_uid_f: dict[str, int] = {}
    stored_f_texts: dict[str, str] = {}
    adapter_dict = getattr(project.adapter, "__dict__", {})
    use_stream = stored_as_stream is not None and (
        "stored_as" not in adapter_dict or "stored_as_stream" in adapter_dict
    )

    last_id = 0
    while True:
        page = conn.execute(
            f"SELECT id, uid, source, source_plural, source_hash, target, target_f, plural_forms, "
            f"kind, status, origin, attempts, flags, risk "
            f"FROM units WHERE id > ? AND status IN {_TRANSLATED_SQL} "
            f"ORDER BY id LIMIT ?",
            (last_id, PAGE_SIZE),
        ).fetchall()
        if not page:
            break
        page_retranslated = _retranslated_in(conn, [r["id"] for r in page])
        for r in page:
            uid_id = r["id"]
            tgt = r["target"]
            hist = 2 if uid_id in page_retranslated else 0
            if tgt is None:
                new_risk = risk.score(
                    risk._parse_flags(r["flags"]), r["source"], None,
                    origin=r["origin"], status=r["status"], attempts=r["attempts"], history=hist,
                    expansion=project.lang.expansion,
                )
                bands[risk.band(new_risk)] += 1
                if new_risk != r["risk"]:
                    null_target_risk_updates.append((new_risk, uid_id, r["status"]))
                    if len(null_target_risk_updates) >= WRITE_CHUNK:
                        _flush_null_target_risk_updates(conn, null_target_risk_updates)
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
                entry = (flags_json, new_risk, tgt, r["plural_forms"], r["target_f"], r["status"])
                if _has_extra_flag(r["flags"]):
                    deferred_extra[uid_id] = entry
                else:
                    pending[uid_id] = entry
                    if len(pending) >= WRITE_CHUNK:
                        _flush_pending(conn, pending)

            if stored_as is not None:
                if not use_stream:
                    payload = stored_payload(r, project.lang)
                    if payload is not None:
                        by_uid[r["uid"]] = uid_id
                        stored_texts[r["uid"]] = payload
                tgt_f = r["target_f"]
                if tgt_f and tgt_f.strip() and tgt_f.strip() != r["source"].strip():
                    by_uid_f[r["uid"]] = uid_id
                    stored_f_texts[r["uid"]] = tgt_f
        last_id = page[-1]["id"]

    extra_issues: dict[int, list[dict]] = defaultdict(list)
    if use_stream:
        progress("Checking that the game's files can hold every translation…")

        def _fetch_prefix(lower: str, upper: str):
            for row in conn.execute(
                f"SELECT uid, source, source_plural, target, plural_forms FROM units "
                f"WHERE uid >= ? AND uid < ? AND +status IN {_TRANSLATED_SQL} AND target IS NOT NULL",
                (lower, upper),
            ):
                payload = stored_payload(row, project.lang)
                if payload is not None:
                    yield row["uid"], payload

        differ = stored_as_stream(_fetch_prefix)
        if differ:
            fail_uids = list(differ)
            uid_to_id: dict[str, int] = {}
            for i in range(0, len(fail_uids), WRITE_CHUNK):
                chunk = fail_uids[i:i + WRITE_CHUNK]
                placeholders = ",".join("?" * len(chunk))
                for row in conn.execute(
                    f"SELECT id, uid FROM units WHERE uid IN ({placeholders})",
                    chunk,
                ):
                    uid_to_id[row["uid"]] = row["id"]
            for uid, stored in differ.items():
                unit_id = uid_to_id.get(uid)
                if unit_id is not None:
                    extra_issues[unit_id].append(markup.format_issue(stored))
                    error_ids.add(unit_id)
        if stored_f_texts and stored_as is not None:
            differ_f = stored_as(stored_f_texts)
            for uid, stored in differ_f.items():
                unit_id = by_uid_f[uid]
                fi = markup.format_issue(stored)
                extra_issues[unit_id].append(dict(fi, msg=f"feminine: {fi['msg']}"))
                error_ids.add(unit_id)
        by_uid_f.clear()
        stored_f_texts.clear()
    elif stored_as is not None:
        progress("Checking that the game's files can hold every translation…")
        for uid, fmt_issue in check_stored_batch(project, stored_texts).items():
            unit_id = by_uid[uid]
            extra_issues[unit_id].append(fmt_issue)
            error_ids.add(unit_id)
        if stored_f_texts:
            differ_f = stored_as(stored_f_texts)
            for uid, stored in differ_f.items():
                unit_id = by_uid_f[uid]
                fi = markup.format_issue(stored)
                extra_issues[unit_id].append(dict(fi, msg=f"feminine: {fi['msg']}"))
                error_ids.add(unit_id)
        by_uid.clear()
        stored_texts.clear()
        by_uid_f.clear()
        stored_f_texts.clear()

    for unit_id, issue in alignment(project, None, progress, error_ids=error_ids).items():
        extra_issues[unit_id].append(issue)

    if extra_issues:
        extra_ids = list(extra_issues)
        for i in range(0, len(extra_ids), WRITE_CHUNK):
            chunk = extra_ids[i:i + WRITE_CHUNK]
            chunk_retranslated = _retranslated_in(conn, chunk)
            placeholders = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT id, uid, source, source_plural, source_hash, target, target_f, plural_forms, "
                f"kind, status, origin, attempts, flags, risk "
                f"FROM units WHERE id IN ({placeholders}) AND status IN {_TRANSLATED_SQL} AND target IS NOT NULL",
                chunk,
            ):
                unit_id = r["id"]
                hist = 2 if unit_id in chunk_retranslated else 0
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

                deferred_extra.pop(unit_id, None)
                flags_json = _dump_flags(merged_issues)
                if flags_json != r["flags"] or new_risk != r["risk"]:
                    pending[unit_id] = (flags_json, new_risk, r["target"], r["plural_forms"], r["target_f"], r["status"])
                    if len(pending) >= WRITE_CHUNK:
                        _flush_pending(conn, pending)
                else:
                    pending.pop(unit_id, None)

    if deferred_extra:
        pending.update(deferred_extra)
        deferred_extra.clear()

    if pending or null_target_risk_updates or stale_risk_ids:
        progress("Saving quality check results…")
        _flush_pending(conn, pending)
        _flush_null_target_risk_updates(conn, null_target_risk_updates)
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
        f"AND df.target_hash = target_hash(u.target, u.plural_forms, u.target_f)"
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
    ids = [r[0] for r in conn.execute(
        f"SELECT DISTINCT uf.unit_id "
        f"FROM unit_flags uf JOIN units u ON u.id = uf.unit_id "
        f"WHERE uf.code IN ({','.join('?' * len(codes))}) "
        f"AND u.status IN {_TRANSLATED_SQL} AND u.target IS NOT NULL",
        codes)]
    count = requeue_chunked(conn, ids)
    skipped = len(ids) - count
    last = db.get_meta(conn, "qa_last")
    if last:  # keep the summary honest until the next full check
        summary = _live_summary(conn, at=last.get("at"))
        with db.Tx(conn):
            db.set_meta(conn, "qa_last", summary)
    return {"count": count, "skipped": skipped}


def requeue_chunked(conn, ids: list[int], *, chunk_size: int = WRITE_CHUNK) -> int:
    """Put translated strings back in the translation queue in bounded write transactions.

    Each chunk of ``chunk_size`` IDs commits in its own ``db.Tx(conn)`` so the SQLite write lock
    is yielded between chunks, keeping concurrent writers responsive.
    """
    if not ids:
        return 0
    total = 0
    for i in range(0, len(ids), chunk_size):
        chunk = ids[i:i + chunk_size]
        with db.Tx(conn):
            total += requeue(conn, chunk)
    return total


def requeue(conn, ids: list[int]) -> int:
    """Put translated strings back in the translation queue (inside a transaction); the current text
    is kept in the history. Your own edits, approved strings and strings in open batches are skipped."""
    if not ids:
        return 0
    rows = []
    for i in range(0, len(ids), WRITE_CHUNK):
        chunk = ids[i:i + WRITE_CHUNK]
        rows += conn.execute(
            f"SELECT id, target, target_f, plural_forms, status, origin FROM units WHERE id IN ({','.join('?' * len(chunk))}) AND task_id IS NULL "
            "AND status IN ('translated','checked') AND coalesce(origin, '') != 'human'", chunk).fetchall()
    if not rows:
        return 0
    stamp = db.now()
    conn.executemany(
        "INSERT INTO history(unit_id, target, target_f, plural_forms, status, origin, at) VALUES (?,?,?,?,?,?,?)",
        [(r["id"], r["target"], r["target_f"], r["plural_forms"], r["status"], r["origin"], stamp) for r in rows],
    )
    conn.executemany(
        "UPDATE units SET status='new', target=NULL, target_f=NULL, plural_forms=NULL, origin=NULL, flags=NULL, "
        "attempts=0, risk=0, updated_at=? WHERE id=?",
        [(stamp, r["id"]) for r in rows],
    )
    return len(rows)


def last(project: Project) -> dict | None:
    row = project.conn.execute("SELECT value FROM meta WHERE key='qa_last'").fetchone()
    return json.loads(row[0]) if row else None
