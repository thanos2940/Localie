"""Workspace-level shared Glossary (glossary.db) across Localie projects."""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Iterable

from . import db, langs, tm
from . import project as project_mod

log = logging.getLogger(__name__)

GLOSSARY_SCHEMA_VERSION = 1

WORKSPACE_GLOSSARY_SCHEMA = """
CREATE TABLE IF NOT EXISTS glossary_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS workspace_glossary (
    id             INTEGER PRIMARY KEY,
    source_lang    TEXT NOT NULL,
    target_code    TEXT NOT NULL,
    term_key       TEXT NOT NULL,
    term           TEXT NOT NULL,
    translation    TEXT NOT NULL DEFAULT '',
    type           TEXT NOT NULL DEFAULT '',
    gender         TEXT NOT NULL DEFAULT '',
    note           TEXT NOT NULL DEFAULT '',
    sense          TEXT NOT NULL DEFAULT '',
    case_sensitive INTEGER NOT NULL DEFAULT 0,
    keep_original  INTEGER NOT NULL DEFAULT 0,
    origin_project TEXT NOT NULL DEFAULT '',
    updated_at     TEXT NOT NULL,
    UNIQUE(source_lang, target_code, term_key)
);

CREATE INDEX IF NOT EXISTS ix_wg_pair ON workspace_glossary(source_lang, target_code);
CREATE INDEX IF NOT EXISTS ix_wg_origin ON workspace_glossary(source_lang, target_code, origin_project);

CREATE VIRTUAL TABLE IF NOT EXISTS workspace_glossary_fts USING fts5(
    term, translation, note, tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS wg_ai AFTER INSERT ON workspace_glossary BEGIN
    INSERT INTO workspace_glossary_fts(rowid, term, translation, note)
    VALUES (new.id, fold(new.term), fold(new.translation), fold(new.note));
END;

CREATE TRIGGER IF NOT EXISTS wg_ad AFTER DELETE ON workspace_glossary BEGIN
    DELETE FROM workspace_glossary_fts WHERE rowid = old.id;
END;

CREATE TRIGGER IF NOT EXISTS wg_au AFTER UPDATE OF term, translation, note ON workspace_glossary
WHEN old.term IS NOT new.term OR old.translation IS NOT new.translation OR old.note IS NOT new.note BEGIN
    DELETE FROM workspace_glossary_fts WHERE rowid = old.id;
    INSERT INTO workspace_glossary_fts(rowid, term, translation, note)
    VALUES (new.id, fold(new.term), fold(new.translation), fold(new.note));
END;
"""

def glossary_db_path(project: project_mod.Project | None = None, projects_dir: Path | None = None) -> Path:
    if projects_dir is not None:
        return Path(projects_dir) / "glossary.db"
    if project is not None:
        return project.folder.parent / "glossary.db"
    return project_mod.PROJECTS_DIR / "glossary.db"


def init_workspace_glossary(conn: sqlite3.Connection) -> None:
    try:
        row = conn.execute("SELECT value FROM glossary_meta WHERE key='schema_version'").fetchone()
        if row and int(json.loads(row[0])) >= GLOSSARY_SCHEMA_VERSION:
            return
    except (sqlite3.OperationalError, ValueError, TypeError):
        pass
    conn.executescript(WORKSPACE_GLOSSARY_SCHEMA)
    with db.Tx(conn):
        conn.execute(
            "INSERT OR REPLACE INTO glossary_meta(key, value) VALUES ('schema_version', ?)",
            (json.dumps(GLOSSARY_SCHEMA_VERSION),),
        )


def _norm_term_key(term: str) -> str:
    return (term or "").strip().lower()


def project_name_map(projects_dir: Path | None = None) -> dict[str, str]:
    base = Path(projects_dir) if projects_dir is not None else project_mod.PROJECTS_DIR
    names: dict[str, str] = {}
    if base.is_dir():
        for d in base.iterdir():
            cfg_path = d / "project.json"
            if d.is_dir() and cfg_path.is_file():
                try:
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(cfg, dict) and cfg.get("name"):
                        names[d.name] = str(cfg["name"])
                except Exception:
                    pass
    return names


def _lang_display_name(code: str, fallback: str = "") -> str:
    if fallback:
        return fallback
    norm = (code or "").strip().lower()
    profiles = langs.all_profiles()
    profile = profiles.get(norm) or profiles.get(norm.split("-")[0].split("_")[0])
    return profile.name if profile else (code or "").upper()


def _upsert_entries(
    conn: sqlite3.Connection,
    entries: Iterable[tuple[str, str, str, str, str, str, str, str, str, int, int, str, str]],
) -> int:
    rows = list(entries)
    if not rows:
        return 0
    with db.Tx(conn):
        conn.executemany(
            "INSERT INTO workspace_glossary("
            "source_lang, target_code, term_key, term, translation, type, gender, note, sense, "
            "case_sensitive, keep_original, origin_project, updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(source_lang, target_code, term_key) DO UPDATE SET "
            "term=excluded.term, translation=excluded.translation, type=excluded.type, "
            "gender=excluded.gender, note=excluded.note, sense=excluded.sense, "
            "case_sensitive=excluded.case_sensitive, keep_original=excluded.keep_original, "
            "origin_project=excluded.origin_project, updated_at=excluded.updated_at",
            rows,
        )
    return len(rows)


def _row_to_payload(
    src_lang: str,
    tgt_code: str,
    project_slug: str,
    r: dict | sqlite3.Row,
    stamp: str,
) -> tuple[str, str, str, str, str, str, str, str, str, int, int, str, str] | None:
    keys = r.keys()
    status = (r["status"] if "status" in keys else "") or ""
    if status != "approved":
        return None
    origin = (r["origin"] if "origin" in keys else "") or ""
    if origin == "local_override":
        return None
    term = (r["term"] or "").strip()
    if not term:
        return None
    translation = (r["translation"] or "").strip()
    keep_original = int(bool(r["keep_original"])) if "keep_original" in keys else 0
    if not translation and not keep_original:
        return None
    ctype = (r["type"] if "type" in keys else "") or ""
    gender = (r["gender"] if "gender" in keys else "") or ""
    note = (r["note"] if "note" in keys else "") or ""
    sense = (r["sense"] if "sense" in keys else "") or ""
    case_sensitive = int(bool(r["case_sensitive"])) if "case_sensitive" in keys else 0
    updated_at = (r["updated_at"] if "updated_at" in keys else None) or stamp
    return (
        src_lang,
        tgt_code,
        _norm_term_key(term),
        term,
        translation,
        ctype,
        gender,
        note,
        sense,
        case_sensitive,
        keep_original,
        project_slug,
        updated_at,
    )


def sync_terms(project: project_mod.Project, term_rows: Iterable[dict | sqlite3.Row], *, force: bool = False) -> int:
    """Sync approved glossary rows from an opted-in project into workspace glossary.db."""
    if not force and not project.settings.get("share_glossary", True):
        return 0
    src_lang, tgt_code = tm.project_lang_pair(project)
    stamp = db.now()
    dedup: dict[str, tuple] = {}
    for r in term_rows:
        rec = _row_to_payload(src_lang, tgt_code, project.slug, r, stamp)
        if rec is None:
            continue
        dedup[rec[2]] = rec
    if not dedup:
        return 0
    path = glossary_db_path(project)
    with db.pooled(path, initialize=False) as conn:
        init_workspace_glossary(conn)
        return _upsert_entries(conn, dedup.values())


def sync_term_ids(project: project_mod.Project, term_ids: Iterable[int], *, force: bool = False) -> int:
    """Sync specific approved glossary IDs from an opted-in project into workspace glossary.db."""
    if not force and not project.settings.get("share_glossary", True):
        return 0
    ids = list(dict.fromkeys(int(i) for i in term_ids))
    if not ids:
        return 0
    rows: list[sqlite3.Row] = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        placeholders = ",".join("?" * len(chunk))
        rows.extend(
            project.conn.execute(
                f"SELECT term, translation, type, gender, note, sense, status, "
                f"case_sensitive, keep_original, origin, updated_at "
                f"FROM glossary WHERE id IN ({placeholders}) AND status='approved' "
                f"AND ((translation IS NOT NULL AND trim(translation) != '') OR keep_original=1)",
                chunk,
            ).fetchall()
        )
    return sync_terms(project, rows, force=force)


def sync_project(project: project_mod.Project, *, force: bool = False) -> int:
    """Sync all approved non-override glossary terms from one project into workspace glossary.db."""
    if not force and not project.settings.get("share_glossary", True):
        return 0
    rows = project.conn.execute(
        "SELECT term, translation, type, gender, note, sense, status, "
        "case_sensitive, keep_original, origin, updated_at "
        "FROM glossary WHERE status='approved' "
        "AND coalesce(origin, '') != 'local_override' "
        "AND ((translation IS NOT NULL AND trim(translation) != '') OR keep_original=1) "
        "ORDER BY updated_at ASC, id ASC"
    ).fetchall()
    if not rows:
        return 0
    return sync_terms(project, rows, force=force)


def rebuild_workspace_glossary(projects_dir: Path | None = None) -> dict:
    """Sync all approved glossary terms from opted-in projects into glossary.db."""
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
            if p.settings.get("share_glossary", True):
                n = sync_project(p)
                if n > 0:
                    synced_projects += 1
                    synced_entries += n
        finally:
            p.close()
    return {"projects": synced_projects, "entries": synced_entries}


def list_usable_for_project(project: project_mod.Project) -> list[dict]:
    """Return approved workspace glossary entries for ``project``'s language pair.

    Entries use negative integer IDs (``-row['id']``) so they never collide with
    positive local ``glossary.id`` keys inside ``glossary.Matcher``.
    """
    if not project.settings.get("use_workspace_glossary", True):
        return []
    path = glossary_db_path(project)
    if not path.is_file():
        return []
    src_lang, tgt_code = tm.project_lang_pair(project)
    try:
        with db.pooled(path, initialize=False) as conn:
            init_workspace_glossary(conn)
            rows = conn.execute(
                "SELECT id, term, translation, type, gender, note, sense, "
                "case_sensitive, keep_original, origin_project, updated_at "
                "FROM workspace_glossary "
                "WHERE source_lang=? AND target_code=? "
                "AND (trim(translation) != '' OR keep_original=1)",
                (src_lang, tgt_code),
            ).fetchall()
    except sqlite3.Error:
        return []
    out: list[dict] = []
    for r in rows:
        out.append({
            "id": -int(r["id"]),
            "workspace_id": int(r["id"]),
            "term": r["term"],
            "translation": r["translation"],
            "type": r["type"],
            "gender": r["gender"],
            "note": r["note"],
            "sense": r["sense"],
            "status": "approved",
            "case_sensitive": int(r["case_sensitive"]),
            "keep_original": int(r["keep_original"]),
            "origin_project": r["origin_project"],
            "updated_at": r["updated_at"],
            "source": "workspace",
        })
    return out


def terms_by_language_pair(
    projects_dir: Path | None = None,
    *,
    source_lang: str = "",
    target_code: str = "",
) -> dict[tuple[str, str], list[str]]:
    """Return workspace glossary term texts grouped by ``(source_lang, target_code)``."""
    path = glossary_db_path(projects_dir=projects_dir)
    if not path.is_file():
        return {}
    where = ["(trim(translation) != '' OR keep_original=1)"]
    params: list[str] = []
    if source_lang.strip():
        where.append("source_lang=?")
        params.append(tm.normalize_source_lang(source_lang))
    if target_code.strip():
        where.append("target_code=?")
        params.append(tm.normalize_target_code(target_code))
    by_pair: dict[tuple[str, str], list[str]] = {}
    try:
        with db.pooled(path, initialize=False) as conn:
            init_workspace_glossary(conn)
            rows = conn.execute(
                f"SELECT source_lang, target_code, term FROM workspace_glossary WHERE {' AND '.join(where)}",
                params,
            ).fetchall()
            for r in rows:
                term = (r["term"] or "").strip()
                if term:
                    by_pair.setdefault((r["source_lang"], r["target_code"]), []).append(term)
    except sqlite3.Error:
        return {}
    return by_pair


def workspace_stats(project: project_mod.Project) -> dict:
    """Return workspace glossary stats and contributing projects for the project's language pair."""
    src_lang, tgt_code = tm.project_lang_pair(project)
    path = glossary_db_path(project)
    name_map = project_name_map(path.parent)

    total_terms = 0
    projects_list: list[dict] = []
    error: str | None = None
    if path.is_file():
        try:
            with db.pooled(path, initialize=False) as conn:
                init_workspace_glossary(conn)
                rows = conn.execute(
                    "SELECT origin_project, count(*) AS cnt FROM workspace_glossary "
                    "WHERE source_lang=? AND target_code=? "
                    "GROUP BY origin_project ORDER BY cnt DESC, origin_project",
                    (src_lang, tgt_code),
                ).fetchall()
                for r in rows:
                    slug = r["origin_project"] or ""
                    cnt = int(r["cnt"])
                    total_terms += cnt
                    label = name_map.get(slug) or (slug if slug else "Workspace")
                    projects_list.append({
                        "slug": slug,
                        "name": label,
                        "count": cnt,
                        "is_current": slug == project.slug,
                    })
        except sqlite3.Error as exc:
            log.warning(
                "Shared glossary workspace_stats failed for project '%s': %s",
                project.slug,
                exc,
                exc_info=True,
            )
            error = str(exc) or exc.__class__.__name__

    return {
        "ok": error is None,
        "error": error,
        "source_lang": project.config.get("source_lang", "English"),
        "source_code": src_lang,
        "target_lang": project.config.get("target_lang", ""),
        "target_code": tgt_code,
        "total_terms": total_terms,
        "project_count": len(projects_list),
        "projects": projects_list,
        "share_glossary": bool(project.settings.get("share_glossary", True)),
        "use_workspace_glossary": bool(project.settings.get("use_workspace_glossary", True)),
        "exists": path.is_file(),
    }


def total_workspace_count(projects_dir: Path | None = None) -> int:
    path = glossary_db_path(projects_dir=projects_dir)
    if not path.is_file():
        return 0
    try:
        with db.pooled(path, initialize=False) as conn:
            init_workspace_glossary(conn)
            row = conn.execute("SELECT count(*) FROM workspace_glossary").fetchone()
            return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def list_language_pairs(projects_dir: Path | None = None) -> list[dict]:
    """Return distinct language pairs present in glossary.db (and any workspace projects)."""
    base = Path(projects_dir) if projects_dir is not None else project_mod.PROJECTS_DIR
    path = glossary_db_path(projects_dir=base)
    pair_labels: dict[tuple[str, str], tuple[str, str]] = {}
    if base.is_dir():
        for d in sorted(base.iterdir()):
            cfg_path = d / "project.json"
            if d.is_dir() and cfg_path.is_file():
                try:
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(cfg, dict):
                        sc = tm.normalize_source_lang(cfg.get("source_lang", "English"))
                        tc = tm.normalize_target_code(cfg.get("target_code", "el"))
                        pair_labels.setdefault(
                            (sc, tc),
                            (str(cfg.get("source_lang") or _lang_display_name(sc)),
                             str(cfg.get("target_lang") or _lang_display_name(tc))),
                        )
                except Exception:
                    pass

    counts: dict[tuple[str, str], int] = {}
    if path.is_file():
        try:
            with db.pooled(path, initialize=False) as conn:
                init_workspace_glossary(conn)
                for r in conn.execute(
                    "SELECT source_lang, target_code, count(*) AS cnt FROM workspace_glossary "
                    "GROUP BY source_lang, target_code ORDER BY cnt DESC, source_lang, target_code"
                ):
                    counts[(r["source_lang"], r["target_code"])] = int(r["cnt"])
        except sqlite3.Error:
            pass

    all_keys = sorted(
        set(counts.keys()) | set(pair_labels.keys()),
        key=lambda k: (-counts.get(k, 0), k[0], k[1]),
    )
    out: list[dict] = []
    for sc, tc in all_keys:
        sl_name, tl_name = pair_labels.get((sc, tc), (_lang_display_name(sc), _lang_display_name(tc)))
        out.append({
            "source_lang": sc,
            "target_code": tc,
            "source_label": sl_name,
            "target_label": tl_name,
            "count": counts.get((sc, tc), 0),
        })
    return out


def list_workspace_terms(
    *,
    projects_dir: Path | None = None,
    source_lang: str = "",
    target_code: str = "",
    origin_project: str = "",
    ctype: str = "",
    q: str = "",
    sort: str = "term",
    offset: int = 0,
    limit: int = 100,
) -> dict:
    """Query workspace glossary entries with filtering, search, sorting, and pagination."""
    base = Path(projects_dir) if projects_dir is not None else project_mod.PROJECTS_DIR
    path = glossary_db_path(projects_dir=base)
    name_map = project_name_map(base)
    pairs = list_language_pairs(base)
    page_limit = max(1, min(int(limit or 100), 500))
    page_offset = max(0, int(offset or 0))

    norm_src = tm.normalize_source_lang(source_lang) if source_lang.strip() else ""
    norm_tgt = tm.normalize_target_code(target_code) if target_code.strip() else ""

    if not path.is_file():
        return {
            "total": 0,
            "total_all": 0,
            "rows": [],
            "pairs": pairs,
            "origins": [],
        }

    where = ["1=1"]
    params: list = []
    from_sql = "workspace_glossary g"
    if norm_src:
        where.append("g.source_lang=?")
        params.append(norm_src)
    if norm_tgt:
        where.append("g.target_code=?")
        params.append(norm_tgt)
    if origin_project:
        where.append("g.origin_project=?")
        params.append(origin_project)
    if ctype:
        where.append("g.type=?")
        params.append(ctype)
    q_clean = (q or "").strip()
    if q_clean:
        match_expr = db.fts_query(q_clean, ("term", "translation", "note"))
        if match_expr is not None:
            from_sql = "workspace_glossary_fts f JOIN workspace_glossary g ON g.id = f.rowid"
            where.insert(0, "workspace_glossary_fts MATCH ?")
            params.insert(0, match_expr)
        else:
            like = f"%{langs.fold(q_clean)}%"
            where.append("(fold(g.term) LIKE ? OR fold(g.translation) LIKE ? OR fold(g.note) LIKE ?)")
            params += [like, like, like]

    if sort == "updated":
        order_sql = "g.updated_at DESC, g.id DESC"
    elif sort == "origin":
        order_sql = "g.origin_project COLLATE NOCASE ASC, g.term COLLATE NOCASE ASC, g.id ASC"
    else:
        order_sql = "g.term COLLATE NOCASE ASC, g.id ASC"

    where_sql = " AND ".join(where)
    origin_where = ["1=1"]
    origin_params: list = []
    if norm_src:
        origin_where.append("source_lang=?")
        origin_params.append(norm_src)
    if norm_tgt:
        origin_where.append("target_code=?")
        origin_params.append(norm_tgt)

    with db.pooled(path, initialize=False) as conn:
        init_workspace_glossary(conn)
        total_all = int(conn.execute("SELECT count(*) FROM workspace_glossary").fetchone()[0])
        total = int(conn.execute(f"SELECT count(*) FROM {from_sql} WHERE {where_sql}", params).fetchone()[0])
        fetched = conn.execute(
            f"SELECT g.* FROM {from_sql} WHERE {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            (*params, page_limit, page_offset),
        ).fetchall()
        origin_rows = conn.execute(
            f"SELECT origin_project, count(*) AS cnt FROM workspace_glossary "
            f"WHERE {' AND '.join(origin_where)} GROUP BY origin_project ORDER BY cnt DESC, origin_project",
            origin_params,
        ).fetchall()

    origins = [
        {
            "slug": r["origin_project"] or "",
            "name": name_map.get(r["origin_project"] or "") or (r["origin_project"] or "Workspace"),
            "count": int(r["cnt"]),
        }
        for r in origin_rows
    ]
    rows: list[dict] = []
    for r in fetched:
        d = dict(r)
        slug = d.get("origin_project") or ""
        d["origin_project_name"] = name_map.get(slug) or (slug if slug else "Workspace")
        rows.append(d)

    return {
        "total": total,
        "total_all": total_all,
        "rows": rows,
        "pairs": pairs,
        "origins": origins,
    }


def get_entry(entry_id: int, *, projects_dir: Path | None = None) -> dict | None:
    path = glossary_db_path(projects_dir=projects_dir)
    if not path.is_file():
        return None
    with db.pooled(path, initialize=False) as conn:
        init_workspace_glossary(conn)
        row = conn.execute("SELECT * FROM workspace_glossary WHERE id=?", (int(entry_id),)).fetchone()
        return dict(row) if row is not None else None


def add_entry(data: dict, *, projects_dir: Path | None = None) -> dict:
    term = (data.get("term") or "").strip()
    if not term:
        raise ValueError("term is empty")
    src_lang = tm.normalize_source_lang(data.get("source_lang") or "en")
    tgt_code = tm.normalize_target_code(data.get("target_code") or "el")
    translation = (data.get("translation") or "").strip()
    keep_original = int(bool(data.get("keep_original")))
    if not translation and not keep_original:
        raise ValueError("translation is empty")
    ctype = (data.get("type") or "").strip()
    gender = (data.get("gender") or "").strip()
    note = (data.get("note") or "").strip()
    sense = (data.get("sense") or "").strip()
    case_sensitive = int(bool(data.get("case_sensitive", False)))
    origin_project = (data.get("origin_project") or "").strip()
    stamp = db.now()
    term_key = _norm_term_key(term)

    path = glossary_db_path(projects_dir=projects_dir)
    with db.pooled(path, initialize=False) as conn:
        init_workspace_glossary(conn)
        with db.Tx(conn):
            conn.execute(
                "INSERT INTO workspace_glossary("
                "source_lang, target_code, term_key, term, translation, type, gender, note, sense, "
                "case_sensitive, keep_original, origin_project, updated_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(source_lang, target_code, term_key) DO UPDATE SET "
                "term=excluded.term, translation=excluded.translation, type=excluded.type, "
                "gender=excluded.gender, note=excluded.note, sense=excluded.sense, "
                "case_sensitive=excluded.case_sensitive, keep_original=excluded.keep_original, "
                "origin_project=CASE WHEN excluded.origin_project != '' THEN excluded.origin_project ELSE workspace_glossary.origin_project END, "
                "updated_at=excluded.updated_at",
                (
                    src_lang, tgt_code, term_key, term, translation, ctype, gender, note, sense,
                    case_sensitive, keep_original, origin_project, stamp,
                ),
            )
            row = conn.execute(
                "SELECT * FROM workspace_glossary WHERE source_lang=? AND target_code=? AND term_key=?",
                (src_lang, tgt_code, term_key),
            ).fetchone()
    return dict(row)


def update_entry(entry_id: int, changes: dict, *, projects_dir: Path | None = None) -> dict | None:
    allowed = ("term", "translation", "type", "gender", "note", "sense", "case_sensitive", "keep_original", "origin_project")
    sets: dict = {}
    for k in allowed:
        if k in changes:
            if k in ("case_sensitive", "keep_original"):
                sets[k] = int(bool(changes[k]))
            else:
                sets[k] = str(changes[k] or "").strip()
    if "term" in sets:
        if not sets["term"]:
            raise ValueError("term is empty")
        sets["term_key"] = _norm_term_key(sets["term"])
    path = glossary_db_path(projects_dir=projects_dir)
    if not path.is_file():
        return None
    with db.pooled(path, initialize=False) as conn:
        init_workspace_glossary(conn)
        existing = conn.execute("SELECT * FROM workspace_glossary WHERE id=?", (int(entry_id),)).fetchone()
        if existing is None:
            return None
        if not sets:
            return dict(existing)
        with db.Tx(conn):
            conn.execute(
                f"UPDATE workspace_glossary SET {', '.join(k + '=?' for k in sets)}, updated_at=? WHERE id=?",
                (*sets.values(), db.now(), int(entry_id)),
            )
            updated = conn.execute("SELECT * FROM workspace_glossary WHERE id=?", (int(entry_id),)).fetchone()
        return dict(updated) if updated is not None else None


def delete_entry(entry_id: int, *, projects_dir: Path | None = None) -> bool:
    path = glossary_db_path(projects_dir=projects_dir)
    if not path.is_file():
        return False
    with db.pooled(path, initialize=False) as conn:
        init_workspace_glossary(conn)
        with db.Tx(conn):
            cur = conn.execute("DELETE FROM workspace_glossary WHERE id=?", (int(entry_id),))
            return cur.rowcount > 0


def delete_origin_terms(project: project_mod.Project, terms: Iterable[str]) -> int:
    """Remove workspace glossary entries that originated from ``project`` when deleted there."""
    keys = list(dict.fromkeys(_norm_term_key(t) for t in terms if (t or "").strip()))
    if not keys:
        return 0
    path = glossary_db_path(project)
    if not path.is_file():
        return 0
    src_lang, tgt_code = tm.project_lang_pair(project)
    removed = 0
    with db.pooled(path, initialize=False) as conn:
        init_workspace_glossary(conn)
        with db.Tx(conn):
            for i in range(0, len(keys), 400):
                chunk = keys[i:i + 400]
                placeholders = ",".join("?" * len(chunk))
                cur = conn.execute(
                    f"DELETE FROM workspace_glossary "
                    f"WHERE source_lang=? AND target_code=? AND origin_project=? AND term_key IN ({placeholders})",
                    (src_lang, tgt_code, project.slug, *chunk),
                )
                removed += cur.rowcount
    return removed
