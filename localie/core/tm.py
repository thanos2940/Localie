"""Workspace-level shared Translation Memory (tm.db) across Localie projects."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Iterable

from . import db, glossary, langs, markup
from . import project as project_mod

TM_SCHEMA_VERSION = 1

TM_SCHEMA = """
CREATE TABLE IF NOT EXISTS tm_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS tm_entries (
    id           INTEGER PRIMARY KEY,
    source_lang  TEXT NOT NULL,
    target_code  TEXT NOT NULL,
    source_hash  TEXT NOT NULL,
    source       TEXT NOT NULL,
    target       TEXT NOT NULL,
    project_slug TEXT NOT NULL,
    origin       TEXT NOT NULL DEFAULT 'human',
    status       TEXT NOT NULL DEFAULT 'reviewed',
    updated_at   TEXT NOT NULL,
    UNIQUE(source_lang, target_code, source_hash, project_slug)
);

CREATE INDEX IF NOT EXISTS ix_tm_lookup ON tm_entries(source_lang, target_code, source_hash);
CREATE INDEX IF NOT EXISTS ix_tm_pair_proj ON tm_entries(source_lang, target_code, project_slug);

CREATE VIRTUAL TABLE IF NOT EXISTS tm_entries_fts USING fts5(
    source, target, tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS tm_entries_ai AFTER INSERT ON tm_entries BEGIN
    INSERT INTO tm_entries_fts(rowid, source, target)
    VALUES (new.id, fold(new.source), fold(new.target));
END;

CREATE TRIGGER IF NOT EXISTS tm_entries_ad AFTER DELETE ON tm_entries BEGIN
    DELETE FROM tm_entries_fts WHERE rowid = old.id;
END;

CREATE TRIGGER IF NOT EXISTS tm_entries_au AFTER UPDATE OF source, target ON tm_entries
WHEN old.source IS NOT new.source OR old.target IS NOT new.target BEGIN
    DELETE FROM tm_entries_fts WHERE rowid = old.id;
    INSERT INTO tm_entries_fts(rowid, source, target)
    VALUES (new.id, fold(new.source), fold(new.target));
END;
"""

_LANG_NAME_TO_CODE = {
    "english": "en",
    "greek": "el",
    "french": "fr",
    "german": "de",
    "spanish": "es",
    "italian": "it",
    "portuguese": "pt",
    "russian": "ru",
    "ukrainian": "uk",
    "polish": "pl",
    "czech": "cs",
    "turkish": "tr",
    "japanese": "ja",
    "korean": "ko",
    "chinese": "zh",
    "arabic": "ar",
    "dutch": "nl",
    "swedish": "sv",
    "norwegian": "no",
    "danish": "da",
    "finnish": "fi",
    "hungarian": "hu",
    "romanian": "ro",
    "bulgarian": "bg",
}

_PLAIN_WORD = re.compile(r"[A-Za-z]{3,}")
_TAG_RE = re.compile(r"<[^>]+>")
_STOP = set(
    "that this with have from they them their there what when where which would could should about "
    "your yours been were will just like into than then only some more very also here want know".split()
)

PRETRANSLATE_CONFLICT_MODES = ("fill_empty", "overwrite_unapproved")


def normalize_source_lang(value: str | None) -> str:
    raw = (value or "en").strip().lower()
    if not raw:
        return "en"
    if raw in _LANG_NAME_TO_CODE:
        return _LANG_NAME_TO_CODE[raw]
    if re.fullmatch(r"[a-z]{2,3}(?:[-_][a-z0-9]+)?", raw):
        return raw.split("-")[0].split("_")[0]
    return raw


def normalize_target_code(value: str | None) -> str:
    raw = (value or "").strip().lower().replace("_", "-")
    return raw or "el"


def project_lang_pair(project: project_mod.Project) -> tuple[str, str]:
    src = normalize_source_lang(project.config.get("source_lang", "English"))
    tgt = normalize_target_code(project.config.get("target_code", "el"))
    return src, tgt


def tm_db_path(project: project_mod.Project | None = None, projects_dir: Path | None = None) -> Path:
    if projects_dir is not None:
        return Path(projects_dir) / "tm.db"
    if project is not None:
        return project.folder.parent / "tm.db"
    return project_mod.PROJECTS_DIR / "tm.db"


def init_tm(conn: sqlite3.Connection) -> None:
    try:
        row = conn.execute("SELECT value FROM tm_meta WHERE key='schema_version'").fetchone()
        if row and int(json.loads(row[0])) >= TM_SCHEMA_VERSION:
            return
    except (sqlite3.OperationalError, ValueError, TypeError):
        pass
    conn.executescript(TM_SCHEMA)
    with db.Tx(conn):
        conn.execute(
            "INSERT OR REPLACE INTO tm_meta(key, value) VALUES ('schema_version', ?)",
            (json.dumps(TM_SCHEMA_VERSION),),
        )


def _open_tm(path: Path, *, create: bool = False):
    if not create and not path.is_file():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    return db.pooled(path, initialize=False)


def _upsert_entries(
    conn: sqlite3.Connection,
    entries: Iterable[tuple[str, str, str, str, str, str, str, str, str]],
) -> int:
    rows = list(entries)
    if not rows:
        return 0
    with db.Tx(conn):
        conn.executemany(
            "INSERT INTO tm_entries("
            "source_lang, target_code, source_hash, source, target, project_slug, origin, status, updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(source_lang, target_code, source_hash, project_slug) DO UPDATE SET "
            "source=excluded.source, target=excluded.target, origin=excluded.origin, "
            "status=CASE WHEN tm_entries.status='reviewed' AND excluded.status!='reviewed' THEN tm_entries.status ELSE excluded.status END, "
            "updated_at=excluded.updated_at",
            rows,
        )
    return len(rows)


def sync_units(project: project_mod.Project, unit_rows: Iterable[dict | sqlite3.Row]) -> int:
    """Sync approved/reviewed/checked units from an opted-in project into workspace tm.db."""
    if not project.settings.get("share_tm", True):
        return 0
    src_lang, tgt_code = project_lang_pair(project)
    stamp = db.now()
    payload: list[tuple[str, str, str, str, str, str, str, str, str]] = []
    seen_hashes: dict[str, int] = {}
    for r in unit_rows:
        source = (r["source"] or "")
        target = (r["target"] or "")
        status = (r["status"] or "")
        if not source.strip() or not target.strip():
            continue
        if status not in ("reviewed", "checked"):
            continue
        sh = r["source_hash"] if "source_hash" in r.keys() and r["source_hash"] else project_mod.text_hash(source)
        origin = (r["origin"] if "origin" in r.keys() else None) or "human"
        updated = (r["updated_at"] if "updated_at" in r.keys() else None) or stamp
        rec = (src_lang, tgt_code, sh, source, target, project.slug, origin, status, updated)
        prev_idx = seen_hashes.get(sh)
        if prev_idx is None:
            seen_hashes[sh] = len(payload)
            payload.append(rec)
        elif status == "reviewed" and payload[prev_idx][7] != "reviewed":
            payload[prev_idx] = rec
    if not payload:
        return 0
    path = tm_db_path(project)
    with db.pooled(path, initialize=False) as conn:
        init_tm(conn)
        return _upsert_entries(conn, payload)


def sync_unit_ids(project: project_mod.Project, unit_ids: Iterable[int]) -> int:
    """Sync specific unit IDs from an opted-in project into workspace tm.db."""
    if not project.settings.get("share_tm", True):
        return 0
    ids = list(dict.fromkeys(int(i) for i in unit_ids))
    if not ids:
        return 0
    rows: list[sqlite3.Row] = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        placeholders = ",".join("?" * len(chunk))
        rows.extend(
            project.conn.execute(
                f"SELECT source, source_hash, target, status, origin, updated_at "
                f"FROM units WHERE id IN ({placeholders}) AND status IN ('reviewed', 'checked') "
                f"AND target IS NOT NULL AND trim(target) != ''",
                chunk,
            ).fetchall()
        )
    return sync_units(project, rows)


def sync_project(project: project_mod.Project, *, force: bool = False) -> int:
    """Sync all reviewed and checked units from one project into workspace tm.db."""
    if not force and not project.settings.get("share_tm", True):
        return 0
    rows = project.conn.execute(
        "SELECT source, source_hash, target, status, origin, updated_at "
        "FROM units WHERE status IN ('reviewed', 'checked') "
        "AND target IS NOT NULL AND trim(target) != '' "
        "ORDER BY CASE status WHEN 'reviewed' THEN 0 ELSE 1 END, updated_at DESC, id DESC"
    ).fetchall()
    if not rows:
        return 0
    # Call _upsert_entries directly when force=True even if share_tm is False
    src_lang, tgt_code = project_lang_pair(project)
    stamp = db.now()
    payload: list[tuple[str, str, str, str, str, str, str, str, str]] = []
    seen_hashes: set[str] = set()
    for r in rows:
        source = r["source"] or ""
        target = r["target"] or ""
        if not source.strip() or not target.strip():
            continue
        sh = r["source_hash"] or project_mod.text_hash(source)
        if sh in seen_hashes:
            continue
        seen_hashes.add(sh)
        payload.append((
            src_lang,
            tgt_code,
            sh,
            source,
            target,
            project.slug,
            r["origin"] or "human",
            r["status"],
            r["updated_at"] or stamp,
        ))
    if not payload:
        return 0
    path = tm_db_path(project)
    with db.pooled(path, initialize=False) as conn:
        init_tm(conn)
        return _upsert_entries(conn, payload)


def rebuild_workspace_tm(projects_dir: Path | None = None) -> dict:
    """Rebuild tm.db from all opted-in projects in the workspace."""
    base = Path(projects_dir) if projects_dir is not None else project_mod.PROJECTS_DIR
    synced_projects = 0
    synced_entries = 0
    if not base.is_dir():
        return {"projects": 0, "entries": 0}
    for d in sorted(base.iterdir()):
        if not d.is_dir() or not (d / "project.json").is_file():
            continue
        try:
            p = project_mod.Project(d)
        except Exception:
            continue
        try:
            if p.settings.get("share_tm", True):
                n = sync_project(p)
                if n > 0:
                    synced_projects += 1
                    synced_entries += n
        finally:
            p.close()
    return {"projects": synced_projects, "entries": synced_entries}


def workspace_stats(project: project_mod.Project) -> dict:
    """Return indexed segment count and contributing projects for the project's language pair."""
    src_lang, tgt_code = project_lang_pair(project)
    path = tm_db_path(project)
    name_map: dict[str, str] = {}
    base = path.parent
    if base.is_dir():
        for d in base.iterdir():
            cfg_path = d / "project.json"
            if d.is_dir() and cfg_path.is_file():
                try:
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(cfg, dict) and cfg.get("name"):
                        name_map[d.name] = str(cfg["name"])
                except Exception:
                    pass

    total_segments = 0
    projects_list: list[dict] = []
    if path.is_file():
        try:
            with db.pooled(path, initialize=False) as conn:
                init_tm(conn)
                rows = conn.execute(
                    "SELECT project_slug, count(*) AS cnt FROM tm_entries "
                    "WHERE source_lang=? AND target_code=? "
                    "GROUP BY project_slug ORDER BY cnt DESC, project_slug",
                    (src_lang, tgt_code),
                ).fetchall()
                for r in rows:
                    slug = r["project_slug"]
                    cnt = int(r["cnt"])
                    total_segments += cnt
                    label = name_map.get(slug)
                    if not label:
                        label = f"TMX import ({slug[4:]})" if slug.startswith("tmx:") else slug
                    projects_list.append({
                        "slug": slug,
                        "name": label,
                        "count": cnt,
                        "is_current": slug == project.slug,
                    })
        except sqlite3.Error:
            pass

    return {
        "source_lang": project.config.get("source_lang", "English"),
        "source_code": src_lang,
        "target_lang": project.config.get("target_lang", ""),
        "target_code": tgt_code,
        "total_segments": total_segments,
        "projects": projects_list,
        "share_tm": bool(project.settings.get("share_tm", True)),
        "auto_pretranslate_tm": bool(project.settings.get("auto_pretranslate_tm", True)),
        "exists": path.is_file(),
    }


def lookup_exact(
    project: project_mod.Project,
    hashes: Iterable[str],
    *,
    exclude_project: str | None = None,
) -> dict[str, list[dict]]:
    """Look up exact source_hash matches in tm.db for the project's language pair.

    Returns ``{source_hash: [entry_dict, ...]}`` ordered by quality (reviewed > checked > tmx,
    newest updated_at first).
    """
    path = tm_db_path(project)
    if not path.is_file():
        return {}
    unique_hashes = list(dict.fromkeys(h for h in hashes if h))
    if not unique_hashes:
        return {}
    src_lang, tgt_code = project_lang_pair(project)
    out: dict[str, list[dict]] = {}
    try:
        with db.pooled(path, initialize=False) as conn:
            init_tm(conn)
            for i in range(0, len(unique_hashes), 400):
                chunk = unique_hashes[i:i + 400]
                placeholders = ",".join("?" * len(chunk))
                params: list = [src_lang, tgt_code, *chunk]
                excl_sql = ""
                if exclude_project:
                    excl_sql = " AND project_slug != ?"
                    params.append(exclude_project)
                rows = conn.execute(
                    f"SELECT id, source_hash, source, target, project_slug, origin, status, updated_at "
                    f"FROM tm_entries WHERE source_lang=? AND target_code=? "
                    f"AND source_hash IN ({placeholders}){excl_sql} "
                    f"ORDER BY CASE status WHEN 'reviewed' THEN 0 WHEN 'checked' THEN 1 ELSE 2 END, "
                    f"updated_at DESC, id DESC",
                    params,
                ).fetchall()
                for r in rows:
                    out.setdefault(r["source_hash"], []).append(dict(r))
    except sqlite3.Error:
        return {}
    return out


PRETRANSLATE_PAGE_SIZE = 2000
PRETRANSLATE_WRITE_CHUNK = 500


def _iter_row_pages(rows_or_pages, page_size: int):
    """Yield pages of row mappings from either an iterable of pages or a flat sequence/iterable of rows."""
    if isinstance(rows_or_pages, (list, tuple)):
        if not rows_or_pages:
            return
        if isinstance(rows_or_pages[0], (list, tuple)):
            for page in rows_or_pages:
                if page:
                    yield page
            return
        for i in range(0, len(rows_or_pages), page_size):
            yield rows_or_pages[i:i + page_size]
        return

    buf: list = []
    for item in rows_or_pages:
        if isinstance(item, (list, tuple)):
            if buf:
                yield buf
                buf = []
            if item:
                yield item
        else:
            buf.append(item)
            if len(buf) >= page_size:
                yield buf
                buf = []
    if buf:
        yield buf


def _validate_tm_candidate(
    project: project_mod.Project,
    uid: str,
    source: str,
    target: str,
    kind: str,
    keep_original: set[str],
    vocab: set[str],
    *,
    val_ctx: markup.ValidationContext | None = None,
    check_stored: bool = True,
) -> list[dict]:
    free = getattr(project.adapter, "free_line_breaks", None)
    strict_breaks = not (free and free(uid))
    if val_ctx is not None:
        issues = markup.validate(
            source,
            target,
            project.adapter,
            project.lang,
            kind,
            strict_breaks=strict_breaks,
            ctx=val_ctx,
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
        )
    if check_stored:
        stored_as = getattr(project.adapter, "stored_as", None)
        if stored_as and target.strip() and target.strip() != source.strip():
            issues += [markup.format_issue(stored) for stored in stored_as({uid: target}).values()]
    return issues


def pretranslate_units(
    project: project_mod.Project,
    rows,
    *,
    conflict_mode: str = "fill_empty",
    dry_run: bool = True,
    exclude_ids: set[int] | None = None,
    preview_limit: int = 200,
    exclude_project: str | None = None,
) -> dict:
    """Pre-translate exact 100% TM matches from streamed row pages or a flat row sequence."""
    if conflict_mode not in PRETRANSLATE_CONFLICT_MODES:
        raise ValueError(
            f"invalid conflict_mode: {conflict_mode!r} (expected {', '.join(PRETRANSLATE_CONFLICT_MODES)})"
        )
    excluded = exclude_ids or set()
    conn = project.conn
    stored_as = getattr(project.adapter, "stored_as", None)
    stamp = db.now() if not dry_run else ""
    write_chunk = PRETRANSLATE_WRITE_CHUNK

    keep_original: set[str] | None = None
    vocab: set[str] | None = None
    val_ctx: markup.ValidationContext | None = None

    locked_count = 0
    skipped_conflict = 0
    skipped_no_match = 0
    matched = 0
    valid = 0
    updated = 0
    invalid = 0
    preview_rows: list[dict] = []

    for page in _iter_row_pages(rows, PRETRANSLATE_PAGE_SIZE):
        eligible_rows: list[sqlite3.Row | dict] = []
        for r in page:
            if r["id"] in excluded:
                continue
            if r["status"] in ("skip", "obsolete"):
                continue
            if r["task_id"] is not None:
                locked_count += 1
                continue
            if r["status"] == "reviewed":
                skipped_conflict += 1
                continue
            old_target = (r["target"] or "").strip()
            if conflict_mode == "fill_empty" and old_target:
                skipped_conflict += 1
                continue
            eligible_rows.append(r)

        if not eligible_rows:
            continue

        hashes = [r["source_hash"] or project_mod.text_hash(r["source"]) for r in eligible_rows]
        tm_by_hash = lookup_exact(project, hashes, exclude_project=exclude_project)

        page_candidates: list[tuple[sqlite3.Row | dict, str, str, str, str, list[dict]]] = []
        stored_texts: dict[str, str] = {}

        for r in eligible_rows:
            sh = r["source_hash"] or project_mod.text_hash(r["source"])
            cands = tm_by_hash.get(sh) or []
            best = next((c for c in cands if c["source"] == r["source"] and (c["target"] or "").strip()), None)
            if best is None:
                skipped_no_match += 1
                continue
            new_target = best["target"].replace("\r\n", "\n")
            old_target = (r["target"] or "").replace("\r\n", "\n")
            if new_target == old_target:
                skipped_conflict += 1
                continue

            if val_ctx is None:
                keep_original = {g["term"] for g in glossary.usable_rows(conn) if g["keep_original"]}
                vocab = project.vocab()
                val_ctx = markup.context(project.adapter, project.lang, allow_latin=keep_original, vocab=vocab)

            matched += 1
            origin = f"tm:{best['project_slug']}"
            issues = _validate_tm_candidate(
                project,
                r["uid"],
                r["source"],
                new_target,
                r["kind"],
                keep_original,
                vocab,
                val_ctx=val_ctx,
                check_stored=False,
            )
            page_candidates.append((r, old_target, new_target, best["project_slug"], origin, issues))
            if stored_as is not None and r["uid"] and new_target.strip() and new_target.strip() != r["source"].strip():
                stored_texts[r["uid"]] = new_target

        if stored_texts and stored_as is not None:
            differ = stored_as(stored_texts)
            if differ:
                for r, _old_t, _new_t, _src_proj, _origin, issues in page_candidates:
                    uid = r["uid"]
                    if uid in stored_texts and uid in differ:
                        issues.append(markup.format_issue(differ[uid]))

        page_to_apply: list[tuple[int, str, str, str | None]] = []
        for r, old_target, new_target, src_proj, origin, issues in page_candidates:
            has_err = markup.has_errors(issues)
            if has_err:
                invalid += 1
            else:
                valid += 1
                warns = [i for i in issues if i["level"] != markup.ERROR] or None
                flags_json = json.dumps(warns, ensure_ascii=False) if warns else None
                page_to_apply.append((r["id"], new_target, origin, flags_json))

            if len(preview_rows) < preview_limit:
                preview_rows.append({
                    "id": r["id"],
                    "uid": r["uid"],
                    "source": r["source"],
                    "before": old_target,
                    "after": new_target,
                    "source_project": src_proj,
                    "origin": origin,
                    "issues": issues,
                    "has_error": has_err,
                })

        if not dry_run and page_to_apply:
            for i in range(0, len(page_to_apply), write_chunk):
                chunk = page_to_apply[i:i + write_chunk]
                chunk_ids = [uid for uid, _t, _o, _f in chunk]
                placeholders = ",".join("?" * len(chunk_ids))
                with db.Tx(conn):
                    status_by_id = {
                        row[0]: (row[1], row[2])
                        for row in conn.execute(
                            f"SELECT id, task_id, status FROM units WHERE id IN ({placeholders})",
                            chunk_ids,
                        )
                    }
                    active_chunk: list[tuple[int, str, str, str | None]] = []
                    for item in chunk:
                        st = status_by_id.get(item[0])
                        if st is None:
                            continue
                        t_id, u_status = st
                        if t_id is not None:
                            locked_count += 1
                        elif u_status == "reviewed":
                            skipped_conflict += 1
                        else:
                            active_chunk.append(item)
                    if active_chunk:
                        cur = conn.executemany(
                            "UPDATE units SET target=?, status='translated', origin=?, flags=?, "
                            "updated_at=?, attempts=0, risk=0 WHERE id=? AND task_id IS NULL AND status != 'reviewed'",
                            [(new_t, origin, flags_json, stamp, uid) for uid, new_t, origin, flags_json in active_chunk],
                        )
                        conn.executemany(
                            "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                            [(uid, new_t, origin, stamp) for uid, new_t, origin, _flags in active_chunk],
                        )
                        updated += cur.rowcount

    if not dry_run and updated > 0:
        project_mod.clear_caches(project.folder)

    return {
        "ok": True,
        "action": "pretranslate",
        "dry_run": dry_run,
        "conflict_mode": conflict_mode,
        "matched": matched,
        "valid": valid,
        "updated": valid if dry_run else updated,
        "invalid": invalid,
        "skipped_locked": locked_count,
        "skipped_conflict": skipped_conflict,
        "skipped_no_match": skipped_no_match,
        "preview_truncated": matched > preview_limit,
        "rows": preview_rows,
    }


def pretranslate_project(
    project: project_mod.Project,
    *,
    conflict_mode: str = "fill_empty",
    dry_run: bool = True,
    exclude_ids: set[int] | None = None,
    preview_limit: int = 200,
    exclude_project: str | None = None,
) -> dict:
    """Pre-translate exact 100% TM matches across all eligible units in a project."""
    def _iter_pages():
        page_size = PRETRANSLATE_PAGE_SIZE
        last_id = 0
        while True:
            page = project.conn.execute(
                "SELECT id, uid, source, source_hash, target, status, kind, task_id "
                "FROM units WHERE status NOT IN ('skip', 'obsolete') AND id > ? ORDER BY id ASC LIMIT ?",
                (last_id, page_size),
            ).fetchall()
            if not page:
                break
            yield page
            if len(page) < page_size:
                break
            last_id = page[-1]["id"]

    return pretranslate_units(
        project,
        _iter_pages(),
        conflict_mode=conflict_mode,
        dry_run=dry_run,
        exclude_ids=exclude_ids,
        preview_limit=preview_limit,
        exclude_project=exclude_project,
    )


def _plain_words(text: str) -> set[str]:
    return {w.lower() for w in _PLAIN_WORD.findall(_TAG_RE.sub(" ", text or ""))}


def query_similar(
    project: project_mod.Project,
    sample_units: list,
    *,
    limit: int,
    max_chars: int,
    exclude_sources: set[str] | None = None,
) -> list[dict]:
    """Retrieve cross-project fuzzy examples from workspace tm.db for LLM translation briefs."""
    if limit <= 0 or max_chars <= 0 or not sample_units:
        return []
    path = tm_db_path(project)
    if not path.is_file():
        return []
    src_lang, tgt_code = project_lang_pair(project)
    seen_sources = set(exclude_sources or ())
    scored: dict[str, tuple[float, dict]] = {}

    try:
        with db.pooled(path, initialize=False) as conn:
            init_tm(conn)
            for u in sample_units:
                words = [w for w in _plain_words(u["source"]) if len(w) >= 4 and w not in _STOP]
                if len(words) < 2:
                    continue
                words = sorted(words, key=len, reverse=True)[:10]
                query = "source : (" + " OR ".join(f'"{w}"' for w in words) + ")"
                try:
                    rows = conn.execute(
                        "SELECT e.id, e.source, e.target, e.status, e.project_slug "
                        "FROM tm_entries_fts f JOIN tm_entries e ON e.id = f.rowid "
                        "WHERE tm_entries_fts MATCH ? AND e.source_lang=? AND e.target_code=? "
                        "AND e.project_slug != ? ORDER BY f.rank LIMIT 4",
                        (query, src_lang, tgt_code, project.slug),
                    ).fetchall()
                except sqlite3.Error:
                    continue
                mine = _plain_words(u["source"])
                for r in rows:
                    src = r["source"] or ""
                    tgt = r["target"] or ""
                    if not tgt or len(src) > 400 or src in seen_sources:
                        continue
                    theirs = _plain_words(src)
                    sim = len(mine & theirs) / max(1, len(mine | theirs))
                    if sim < 0.3:
                        continue
                    bonus = {"reviewed": 0.25, "checked": 0.1, "tmx": 0.05}.get(r["status"], 0.0)
                    score = sim + bonus
                    if src not in scored or scored[src][0] < score:
                        scored[src] = (
                            score,
                            {
                                "id": -int(r["id"]),
                                "source": src,
                                "target": tgt,
                                "status": r["status"],
                                "project_slug": r["project_slug"],
                            },
                        )
    except sqlite3.Error:
        return []

    ranked = sorted(scored.values(), key=lambda x: (-x[0], -x[1]["id"]))
    picked: list[dict] = []
    total_chars = 0
    for _, item in ranked:
        size = len(item["source"]) + len(item["target"])
        if total_chars + size > max_chars:
            continue
        picked.append(item)
        total_chars += size
        if len(picked) >= limit:
            break
    return picked


def list_workspace_entries(project: project_mod.Project) -> list[dict]:
    """Return all tm_entries for the project's language pair (for workspace TMX export)."""
    path = tm_db_path(project)
    if not path.is_file():
        return []
    src_lang, tgt_code = project_lang_pair(project)
    try:
        with db.pooled(path, initialize=False) as conn:
            init_tm(conn)
            rows = conn.execute(
                "SELECT id, source_hash, source, target, project_slug, origin, status, updated_at "
                "FROM tm_entries WHERE source_lang=? AND target_code=? "
                "ORDER BY CASE status WHEN 'reviewed' THEN 0 WHEN 'checked' THEN 1 ELSE 2 END, "
                "updated_at DESC, id DESC",
                (src_lang, tgt_code),
            ).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def import_entries(
    project: project_mod.Project,
    segments: list[dict],
    *,
    source_slug: str = "tmx:import",
    dry_run: bool = True,
    preview_limit: int = 50,
) -> dict:
    """Dry-run or commit parsed TMX segments into workspace tm.db for the project's language pair."""
    src_lang, tgt_code = project_lang_pair(project)
    path = tm_db_path(project)
    existing_by_hash: dict[str, dict] = {}
    if path.is_file():
        try:
            with db.pooled(path, initialize=False) as conn:
                init_tm(conn)
                for r in conn.execute(
                    "SELECT source_hash, source, target, project_slug FROM tm_entries "
                    "WHERE source_lang=? AND target_code=?",
                    (src_lang, tgt_code),
                ):
                    existing_by_hash[r["source_hash"]] = dict(r)
        except sqlite3.Error:
            pass

    stamp = db.now()
    new_count = 0
    matched_count = 0
    invalid_count = 0
    skipped_count = 0
    preview: list[dict] = []
    errors: list[dict] = []
    to_write: list[tuple[str, str, str, str, str, str, str, str, str]] = []
    seen_hashes: set[str] = set()

    for idx, seg in enumerate(segments, start=1):
        source = (seg.get("source") or "").replace("\r\n", "\n")
        target = (seg.get("target") or "").replace("\r\n", "\n")
        err = seg.get("error")
        if err or not source.strip() or not target.strip():
            reason = err or ("Empty source segment" if not source.strip() else "Empty target segment")
            invalid_count += 1
            skipped_count += 1
            if len(errors) < preview_limit:
                errors.append({"index": idx, "source": source, "error": reason})
            if len(preview) < preview_limit:
                preview.append({
                    "uid": seg.get("uid") or f"#{idx}",
                    "source": source,
                    "old_target": "",
                    "new_target": target,
                    "action": "invalid",
                    "reason": reason,
                })
            continue

        sh = project_mod.text_hash(source)
        if sh in seen_hashes:
            skipped_count += 1
            continue
        seen_hashes.add(sh)

        prev = existing_by_hash.get(sh)
        if prev and prev["source"] == source:
            matched_count += 1
            action = "matched"
            old_target = prev["target"]
            reason = "Updates existing TM segment" if old_target != target else "Already in workspace TM"
        else:
            new_count += 1
            action = "new"
            old_target = ""
            reason = "New TM segment"

        origin = seg.get("origin") or "tmx:import"
        updated = seg.get("updated_at") or stamp
        to_write.append((src_lang, tgt_code, sh, source, target, source_slug, origin, "tmx", updated))
        if len(preview) < preview_limit:
            preview.append({
                "uid": seg.get("uid") or f"#{idx}",
                "source": source,
                "old_target": old_target,
                "new_target": target,
                "action": action,
                "reason": reason,
            })

    if not dry_run and to_write:
        with db.pooled(path, initialize=False) as conn:
            init_tm(conn)
            _upsert_entries(conn, to_write)

    return {
        "dry_run": dry_run,
        "format": "tmx",
        "total": len(segments),
        "new": new_count,
        "matched": matched_count,
        "imported": len(to_write),
        "invalid": invalid_count,
        "skipped": skipped_count,
        "errors": errors,
        "preview": preview,
    }
