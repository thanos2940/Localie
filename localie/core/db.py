"""SQLite storage for one localization project (one game, one target language)."""
from __future__ import annotations

import atexit
import hashlib
import re
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS units (
    id          INTEGER PRIMARY KEY,
    uid         TEXT NOT NULL UNIQUE,      -- game string id (BG3: contentuid handle)
    version     INTEGER NOT NULL DEFAULT 1,
    source      TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    kind        TEXT NOT NULL,             -- name, dialogue, narration, rules, description, book, dev, empty
    grp         TEXT,                      -- context group (e.g. dialog file), when known
    ord         INTEGER,                   -- order inside the group
    speaker     TEXT,
    ref         TEXT,                      -- reference translation (e.g. an older machine translation)
    target      TEXT,
    target_f    TEXT,                      -- feminine variant for the player character, when needed
    status      TEXT NOT NULL DEFAULT 'new',  -- new, claimed, translated, checked, reviewed, skip, obsolete
    origin      TEXT,                      -- who produced target: agent:claude, agent:gemini, human, propagated
    task_id     TEXT,
    flags       TEXT,                      -- JSON list of QA issues
    note        TEXT,
    updated_at  TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0, -- batches that returned this string unfinished or invalid
    context     TEXT                        -- note from the game's own data (e.g. a dialog's stage direction)
);

CREATE TABLE IF NOT EXISTS dialogs (
    grp       TEXT PRIMARY KEY,               -- units.grp
    path      TEXT,                           -- file inside the game data
    synopsis  TEXT,
    trigger   TEXT,
    category  TEXT,
    lines     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_units_status ON units(status, kind);
CREATE INDEX IF NOT EXISTS ix_units_hash ON units(source_hash);
CREATE INDEX IF NOT EXISTS ix_units_task ON units(task_id);
CREATE INDEX IF NOT EXISTS ix_units_grp ON units(grp, ord);

CREATE VIRTUAL TABLE IF NOT EXISTS units_fts USING fts5(
    source, target, content='units', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS units_ai AFTER INSERT ON units BEGIN
    INSERT INTO units_fts(rowid, source, target) VALUES (new.id, new.source, coalesce(new.target, ''));
END;
CREATE TRIGGER IF NOT EXISTS units_ad AFTER DELETE ON units BEGIN
    INSERT INTO units_fts(units_fts, rowid, source, target) VALUES ('delete', old.id, old.source, coalesce(old.target, ''));
END;
CREATE TRIGGER IF NOT EXISTS units_au AFTER UPDATE OF source, target ON units BEGIN
    INSERT INTO units_fts(units_fts, rowid, source, target) VALUES ('delete', old.id, old.source, coalesce(old.target, ''));
    INSERT INTO units_fts(rowid, source, target) VALUES (new.id, new.source, coalesce(new.target, ''));
END;

CREATE TABLE IF NOT EXISTS history (
    id       INTEGER PRIMARY KEY,
    unit_id  INTEGER NOT NULL,
    target   TEXT,
    origin   TEXT,
    at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_history_unit ON history(unit_id);

CREATE TABLE IF NOT EXISTS glossary (
    id             INTEGER PRIMARY KEY,
    term           TEXT NOT NULL UNIQUE,
    translation    TEXT,
    type           TEXT,          -- character, location, organization, deity, creature, item, spell, mechanic, other
    gender         TEXT,          -- masculine, feminine, neuter (of the target-language noun / person)
    note           TEXT,
    status         TEXT NOT NULL DEFAULT 'candidate',  -- candidate, proposed, approved, rejected
    case_sensitive INTEGER NOT NULL DEFAULT 0,
    keep_original  INTEGER NOT NULL DEFAULT 0,
    freq           INTEGER NOT NULL DEFAULT 0,
    examples       TEXT,          -- JSON list of source snippets
    origin         TEXT,          -- bootstrap, agent:..., human
    updated_at     TEXT
);
CREATE INDEX IF NOT EXISTS ix_glossary_status ON glossary(status);

CREATE TABLE IF NOT EXISTS tasks (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,      -- translate, review, glossary
    status       TEXT NOT NULL,      -- open, submitted, released
    agent        TEXT,
    filter       TEXT,
    unit_count   INTEGER NOT NULL DEFAULT 0,
    path         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    finished_at  TEXT,
    report       TEXT
);

CREATE TABLE IF NOT EXISTS task_items (
    task_id  TEXT NOT NULL,
    n        INTEGER NOT NULL,
    ref_id   INTEGER NOT NULL,    -- units.id, or glossary.id for glossary tasks
    PRIMARY KEY (task_id, n)
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS usage (
    day         TEXT NOT NULL,
    engine      TEXT NOT NULL,
    model       TEXT NOT NULL,
    calls       INTEGER NOT NULL DEFAULT 0,
    tokens_in   INTEGER NOT NULL DEFAULT 0,
    cached_in   INTEGER NOT NULL DEFAULT 0,
    tokens_out  INTEGER NOT NULL DEFAULT 0,
    saved       INTEGER NOT NULL DEFAULT 0,   -- strings saved by batches this model worked on
    failures    INTEGER NOT NULL DEFAULT 0,
    quota_hits  INTEGER NOT NULL DEFAULT 0,
    seconds     REAL NOT NULL DEFAULT 0,      -- time spent waiting for the model
    PRIMARY KEY (day, engine, model)
);
"""


def get_export_file_state(conn: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``(written_files, pending_files)`` from the normalized ``export_file_state`` table."""
    files: dict[str, str] = {}
    pending: dict[str, str] = {}
    try:
        for row in conn.execute("SELECT path, written_sha1, pending_sha1 FROM export_file_state"):
            if row["written_sha1"]:
                files[row["path"]] = row["written_sha1"]
            if row["pending_sha1"]:
                pending[row["path"]] = row["pending_sha1"]
    except sqlite3.OperationalError:
        pass
    return files, pending


def seed_export_file_state(conn: sqlite3.Connection, files: dict[str, str], pending: dict[str, str]) -> None:
    """Replace ``export_file_state`` contents with the given written and pending maps."""
    stamp = now()
    rows = [
        (path, files.get(path), pending.get(path), stamp)
        for path in dict.fromkeys((*files, *pending))
    ]
    def _apply() -> None:
        conn.execute("DELETE FROM export_file_state")
        if rows:
            conn.executemany(
                "INSERT INTO export_file_state(path, written_sha1, pending_sha1, updated_at) VALUES (?,?,?,?)",
                rows,
            )
    if conn.in_transaction:
        _apply()
    else:
        with Tx(conn):
            _apply()


def set_export_file_pending(conn: sqlite3.Connection, path: str, sha1: str) -> None:
    """Record a write-ahead pending SHA-1 for ``path`` in O(1), preserving any prior ``written_sha1``."""
    conn.execute(
        "INSERT INTO export_file_state(path, written_sha1, pending_sha1, updated_at) "
        "VALUES (?, NULL, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET pending_sha1=excluded.pending_sha1, updated_at=excluded.updated_at",
        (path, sha1, now()),
    )


def clear_export_file_pending(conn: sqlite3.Connection, path: str) -> None:
    """Clear only the pending SHA-1 for ``path`` in O(1), deleting the row if it has no written SHA-1."""
    stamp = now()
    def _apply() -> None:
        conn.execute(
            "UPDATE export_file_state SET pending_sha1=NULL, updated_at=? WHERE path=?",
            (stamp, path),
        )
        conn.execute(
            "DELETE FROM export_file_state WHERE path=? AND written_sha1 IS NULL AND pending_sha1 IS NULL",
            (path,),
        )
    if conn.in_transaction:
        _apply()
    else:
        with Tx(conn):
            _apply()


def commit_export_file(conn: sqlite3.Connection, path: str, sha1: str) -> None:
    """Commit ``written_sha1`` and clear ``pending_sha1`` for ``path`` in O(1)."""
    conn.execute(
        "INSERT INTO export_file_state(path, written_sha1, pending_sha1, updated_at) "
        "VALUES (?, ?, NULL, ?) "
        "ON CONFLICT(path) DO UPDATE SET written_sha1=excluded.written_sha1, pending_sha1=NULL, updated_at=excluded.updated_at",
        (path, sha1, now()),
    )


def delete_export_file(conn: sqlite3.Connection, path: str) -> None:
    """Delete one file's checkpoint row from ``export_file_state``."""
    try:
        conn.execute("DELETE FROM export_file_state WHERE path=?", (path,))
    except sqlite3.OperationalError:
        pass


def clear_export_file_state(conn: sqlite3.Connection) -> None:
    """Remove all rows from ``export_file_state``."""
    try:
        conn.execute("DELETE FROM export_file_state")
    except sqlite3.OperationalError:
        pass


def get_meta(conn: sqlite3.Connection, key: str, default=None):
    import json

    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    val = json.loads(row[0]) if row else default
    if key == "game_export" and isinstance(val, dict) and val.get("in_progress"):
        files, pending = get_export_file_state(conn)
        if files or pending or (not val.get("files") and not val.get("pending")):
            val = dict(val)
            val["files"] = files
            val["pending"] = pending
    return val


def set_meta(conn: sqlite3.Connection, key: str, value) -> None:
    import json

    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))
    if key == "schema_version":
        pk = _conn_path_key(conn)
        if pk:
            with _POOL_LOCK:
                _INITIALIZED.discard(pk)


def add_usage(conn: sqlite3.Connection, engine: str, model: str, **counts) -> None:
    cols = ("calls", "tokens_in", "tokens_out", "cached_in", "cost_usd", "unpriced_tokens", "saved", "failures", "quota_hits", "seconds")
    vals = [counts.get(c, 0) for c in cols]
    conn.execute(
        f"INSERT INTO usage(day, engine, model, {', '.join(cols)}) VALUES (date('now','localtime'), ?, ?, {', '.join('?' * len(cols))}) "
        f"ON CONFLICT(day, engine, model) DO UPDATE SET " + ", ".join(f"{c}={c}+excluded.{c}" for c in cols),
        (engine, model or "default", *vals))


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


POOL_MAX_IDLE = 4          # max idle warm connections retained per project database
POOL_IDLE_TTL = 300.0      # seconds before an idle pooled connection is evicted

_POOL_LOCK = threading.Lock()
_POOLS: dict[str, deque[tuple[sqlite3.Connection, float]]] = {}
_POOL_GEN: dict[str, int] = {}
_CHECKED_OUT: dict[int, tuple[str, int]] = {}
_INITIALIZED: set[str] = set()
_PATH_CACHE: dict[str, str] = {}
_DB_WRITE_GEN: dict[str, int] = {}
# Maps id(conn) -> [pool_key, last_total_changes, last_data_version]
_CONN_STATE: dict[int, list] = {}
_POOL_CLOSE_HOOKS: list[Callable[[str | None], None]] = []


def register_pool_close_hook(fn: Callable[[str | None], None]) -> None:
    """Register a callback invoked with ``pool_key`` (or ``None`` on ``close_all_pools``) when pools close."""
    with _POOL_LOCK:
        if fn not in _POOL_CLOSE_HOOKS:
            _POOL_CLOSE_HOOKS.append(fn)


def _notify_pool_close(key: str | None) -> None:
    with _POOL_LOCK:
        hooks = list(_POOL_CLOSE_HOOKS)
    for fn in hooks:
        try:
            fn(key)
        except Exception:
            pass


def pool_key(path: str | Path) -> str | None:
    """Return the normalized pool key for a file-backed SQLite path, or None for in-memory DBs."""
    return _pool_key(path)


def _note_conn_changes(conn: sqlite3.Connection) -> None:
    """If ``conn.total_changes`` increased since last observed, bump the per-database write generation."""
    try:
        tc = conn.total_changes
    except sqlite3.Error:
        return
    with _POOL_LOCK:
        state = _CONN_STATE.get(id(conn))
        if state is not None and tc > state[1]:
            state[1] = tc
            key = state[0]
            _DB_WRITE_GEN[key] = _DB_WRITE_GEN.get(key, 0) + 1


def change_token(conn: sqlite3.Connection) -> int | tuple[int, int]:
    """Return a lightweight change token that advances on any in-process or external database write."""
    try:
        tc = conn.total_changes
    except sqlite3.Error:
        tc = 0
    try:
        row = conn.execute("PRAGMA data_version").fetchone()
        dv = int(row[0]) if row else 0
    except sqlite3.Error:
        dv = 0
    with _POOL_LOCK:
        state = _CONN_STATE.get(id(conn))
        if state is not None:
            key, last_tc, last_dv = state
            bumped = False
            if tc > last_tc:
                state[1] = tc
                bumped = True
            if last_dv is None:
                state[2] = dv
            elif dv != last_dv:
                state[2] = dv
                bumped = True
            if bumped:
                _DB_WRITE_GEN[key] = _DB_WRITE_GEN.get(key, 0) + 1
            return _DB_WRITE_GEN.get(key, 0)
    return (tc, dv)


def _pool_key(path: str | Path) -> str | None:
    s = str(path)
    if not s or s == ":memory:" or s.startswith("file::memory:"):
        return None
    cached = _PATH_CACHE.get(s)
    if cached is not None:
        return cached
    resolved = str(Path(s).resolve())
    with _POOL_LOCK:
        if len(_PATH_CACHE) > 256:
            _PATH_CACHE.clear()
        _PATH_CACHE[s] = resolved
    return resolved


def _conn_path_key(conn: sqlite3.Connection) -> str | None:
    try:
        for row in conn.execute("PRAGMA database_list"):
            if row[1] == "main":
                return _pool_key(row[2]) if row[2] else None
    except sqlite3.Error:
        pass
    return None


def _safe_close(conn: sqlite3.Connection) -> None:
    try:
        conn.close()
    except sqlite3.Error:
        pass


def _evict_expired_locked(key: str, now_mono: float) -> list[sqlite3.Connection]:
    idle = _POOLS.get(key)
    if not idle:
        return []
    expired: list[sqlite3.Connection] = []
    while idle and (now_mono - idle[0][1]) > POOL_IDLE_TTL:
        conn, _ = idle.popleft()
        _CONN_STATE.pop(id(conn), None)
        expired.append(conn)
    if not idle:
        _POOLS.pop(key, None)
    return expired


def _canonical_plural_forms(plural_forms: str | dict[str, str] | None) -> list[list[str]]:
    if not plural_forms:
        return []
    if isinstance(plural_forms, str):
        import json
        try:
            parsed = json.loads(plural_forms)
        except ValueError:
            return []
        if not isinstance(parsed, dict):
            return []
        items = parsed.items()
    elif isinstance(plural_forms, dict):
        items = plural_forms.items()
    else:
        return []
    cleaned = sorted(
        (str(k), str(v).strip())
        for k, v in items
        if v is not None and str(v).strip()
    )
    return [[k, v] for k, v in cleaned]


def target_hash(
    text: str | None,
    plural_forms: str | dict[str, str] | None = None,
    target_f: str | None = None,
) -> str:
    """Stable SHA-256 hash of trimmed translation payload, used to bind warning dismissals to a translation.

    Non-plural, non-feminine translations keep the legacy single-target SHA-256 hash for backward compatibility.
    Plural or feminine translations hash a canonicalized ``(target, plural_forms, target_f)`` payload.
    """
    if not text:
        return ""
    norm_forms = _canonical_plural_forms(plural_forms)
    norm_f = (target_f or "").strip()
    if not norm_forms and not norm_f:
        return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
    import json
    payload = "\x00v2:" + json.dumps([text.strip(), norm_forms, norm_f], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def active_dismissed_codes_batch(
    conn: sqlite3.Connection,
    unit_targets: Iterable[tuple[int, str | None] | tuple[int, str | None, str | dict[str, str] | None, str | None]],
) -> dict[int, set[str]]:
    """Return active dismissed warning codes per unit_id matching each unit's translation hash."""
    want: dict[int, str] = {}
    for entry in unit_targets:
        if len(entry) == 2:
            unit_id, target = entry
            th = target_hash(target)
        else:
            unit_id, target, plural_forms, target_f = entry
            th = target_hash(target, plural_forms, target_f)
        if th:
            want[int(unit_id)] = th
    if not want:
        return {}
    out: dict[int, set[str]] = {}
    ids = list(want.keys())
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        placeholders = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"SELECT unit_id, code, target_hash FROM dismissed_flags WHERE unit_id IN ({placeholders})",
            chunk,
        ):
            uid = r[0]
            if r[2] == want.get(uid):
                out.setdefault(uid, set()).add(r[1])
    return out


def connect(path: str | Path) -> sqlite3.Connection:
    from .langs import fold

    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.create_function("fold", 1, lambda s: fold(s) if s else "", deterministic=True)
    conn.create_function("target_hash", 1, target_hash, deterministic=True)
    conn.create_function("target_hash", 3, target_hash, deterministic=True)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA cache_size=-65536")
    conn.execute("PRAGMA temp_store=MEMORY")
    try:
        conn.execute("PRAGMA mmap_size=268435456")
    except sqlite3.Error:
        pass
    return conn


class SchemaError(Exception):
    """The database was written by a newer Localie than this one."""


def _add_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


STUCK_AFTER = 3  # failed batches after which the runner leaves a string to a person

RISK_BAND_EXPR = (
    "CASE WHEN risk >= 70 THEN 0 WHEN risk >= 40 THEN 1 WHEN risk >= 1 THEN 2 ELSE 3 END"
)


def _risk(conn: sqlite3.Connection) -> None:
    _add_column(conn, "units", "risk", "INTEGER NOT NULL DEFAULT 0")   # 0-100: how likely the translation is wrong
    conn.execute("CREATE INDEX IF NOT EXISTS ix_units_risk ON units(status, risk)")


def _unit_flags(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS unit_flags ("
        "unit_id INTEGER NOT NULL, "
        "code TEXT NOT NULL, "
        "PRIMARY KEY (code, unit_id))"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_unit_flags_unit ON unit_flags(unit_id)")
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS units_flags_ai AFTER INSERT ON units "
        "WHEN new.flags IS NOT NULL AND json_valid(new.flags) AND json_type(new.flags) = 'array' "
        "BEGIN "
        "INSERT OR IGNORE INTO unit_flags(unit_id, code) "
        "SELECT new.id, json_extract(value, '$.code') "
        "FROM json_each(new.flags) "
        "WHERE type = 'object' AND json_type(value, '$.code') = 'text' AND json_extract(value, '$.code') != ''; "
        "END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS units_flags_ad AFTER DELETE ON units "
        "BEGIN "
        "DELETE FROM unit_flags WHERE unit_id = old.id; "
        "END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS units_flags_bu_del BEFORE UPDATE OF flags ON units "
        "WHEN old.flags IS NOT NULL "
        "BEGIN "
        "DELETE FROM unit_flags WHERE unit_id = old.id; "
        "END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS units_flags_au_ins AFTER UPDATE OF flags ON units "
        "WHEN new.flags IS NOT NULL AND json_valid(new.flags) AND json_type(new.flags) = 'array' "
        "BEGIN "
        "INSERT OR IGNORE INTO unit_flags(unit_id, code) "
        "SELECT new.id, json_extract(value, '$.code') "
        "FROM json_each(new.flags) "
        "WHERE type = 'object' AND json_type(value, '$.code') = 'text' AND json_extract(value, '$.code') != ''; "
        "END"
    )
    conn.execute("DELETE FROM unit_flags")
    conn.execute(
        "INSERT OR IGNORE INTO unit_flags(unit_id, code) "
        "SELECT u.id, json_extract(j.value, '$.code') "
        "FROM units u, json_each(CASE WHEN u.flags IS NOT NULL AND json_valid(u.flags) "
        "AND json_type(u.flags) = 'array' THEN u.flags ELSE '[]' END) j "
        "WHERE u.flags IS NOT NULL AND u.flags != '[]' "
        "AND json_valid(u.flags) AND json_type(u.flags) = 'array' "
        "AND j.type = 'object' AND json_type(j.value, '$.code') = 'text' "
        "AND json_extract(j.value, '$.code') != ''"
    )


def _indexes_and_fts_guard(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE INDEX IF NOT EXISTS ix_glossary_term_lower ON glossary(lower(term))")
    conn.execute("DROP TRIGGER IF EXISTS units_au")
    conn.execute(
        "CREATE TRIGGER units_au AFTER UPDATE OF source, target ON units "
        "WHEN old.source IS NOT new.source OR old.target IS NOT new.target BEGIN "
        "INSERT INTO units_fts(units_fts, rowid, source, target) "
        "VALUES ('delete', old.id, old.source, coalesce(old.target, '')); "
        "INSERT INTO units_fts(rowid, source, target) "
        "VALUES (new.id, new.source, coalesce(new.target, '')); "
        "END"
    )


def _claim_indexes(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_claimed_hash "
        "ON units(source_hash) WHERE task_id IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_attempts_hash "
        "ON units(attempts, source_hash) WHERE attempts > 0"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_new_nogrp "
        "ON units(kind, ord, id) "
        "WHERE status = 'new' AND task_id IS NULL AND grp IS NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_new_grp "
        "ON units(status, grp, ord, id) "
        "WHERE status = 'new' AND task_id IS NULL AND grp IS NOT NULL"
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS ix_units_review_nogrp "
        f"ON units(({RISK_BAND_EXPR}), kind, ord, id) "
        f"WHERE status = 'translated' AND task_id IS NULL AND coalesce(origin, '') != 'human' AND grp IS NULL"
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS ix_units_review_grp "
        f"ON units(({RISK_BAND_EXPR}), grp, ord, id) "
        f"WHERE status = 'translated' AND task_id IS NULL AND coalesce(origin, '') != 'human' AND grp IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_review_risk "
        "ON units(status, risk, origin) "
        "WHERE status = 'translated' AND coalesce(origin, '') != 'human'"
    )


_FTS_TOKEN = re.compile(r"[^\W_]+")


def fts_query(q: str, columns: tuple[str, ...]) -> str | None:
    """Build a column-scoped FTS5 prefix MATCH expression from user input.
    Returns None when the query is too short (<2 chars) or has no indexable word tokens,
    signaling the caller to fall back to folded LIKE filtering."""
    from .langs import fold

    folded = fold((q or "").strip())
    if len(folded) < 2:
        return None
    tokens = _FTS_TOKEN.findall(folded)
    if not tokens:
        return None
    expr = " AND ".join(f'"{t}"*' for t in tokens)
    if len(columns) == 1:
        return f"{columns[0]} : ({expr})"
    return "{" + " ".join(columns) + "} : (" + expr + ")"


def _units_fts_has_plural(conn: sqlite3.Connection) -> bool:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(units_fts)")}
    return "source_plural" in cols


def create_units_fts_triggers(conn: sqlite3.Connection) -> None:
    if _units_fts_has_plural(conn):
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS units_ai AFTER INSERT ON units BEGIN
                INSERT INTO units_fts(rowid, source, source_plural, target, ref)
                VALUES (new.id, fold(new.source), fold(coalesce(new.source_plural, '')),
                        fold(coalesce(new.target, '')), fold(coalesce(new.ref, '')));
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS units_ad AFTER DELETE ON units BEGIN
                DELETE FROM units_fts WHERE rowid = old.id;
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS units_au AFTER UPDATE OF source, source_plural, target, ref ON units
            WHEN old.source IS NOT new.source OR old.target IS NOT new.target
                 OR old.ref IS NOT new.ref OR old.source_plural IS NOT new.source_plural BEGIN
                DELETE FROM units_fts WHERE rowid = old.id;
                INSERT INTO units_fts(rowid, source, source_plural, target, ref)
                VALUES (new.id, fold(new.source), fold(coalesce(new.source_plural, '')),
                        fold(coalesce(new.target, '')), fold(coalesce(new.ref, '')));
            END
        """)
        return
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS units_ai AFTER INSERT ON units BEGIN
            INSERT INTO units_fts(rowid, source, target, ref)
            VALUES (new.id, fold(new.source), fold(coalesce(new.target, '')), fold(coalesce(new.ref, '')));
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS units_ad AFTER DELETE ON units BEGIN
            DELETE FROM units_fts WHERE rowid = old.id;
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS units_au AFTER UPDATE OF source, target, ref ON units
        WHEN old.source IS NOT new.source OR old.target IS NOT new.target OR old.ref IS NOT new.ref BEGIN
            DELETE FROM units_fts WHERE rowid = old.id;
            INSERT INTO units_fts(rowid, source, target, ref)
            VALUES (new.id, fold(new.source), fold(coalesce(new.target, '')), fold(coalesce(new.ref, '')));
        END
    """)


def rebuild_units_fts(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM units_fts")
    if _units_fts_has_plural(conn):
        conn.execute(
            "INSERT INTO units_fts(rowid, source, source_plural, target, ref) "
            "SELECT id, fold(source), fold(coalesce(source_plural, '')), fold(coalesce(target, '')), fold(coalesce(ref, '')) FROM units"
        )
    else:
        conn.execute(
            "INSERT INTO units_fts(rowid, source, target, ref) "
            "SELECT id, fold(source), fold(coalesce(target, '')), fold(coalesce(ref, '')) FROM units"
        )


def create_glossary_fts_triggers(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS glossary_ai AFTER INSERT ON glossary BEGIN
            INSERT INTO glossary_fts(rowid, term, translation, note)
            VALUES (new.id, fold(new.term), fold(coalesce(new.translation, '')), fold(coalesce(new.note, '')));
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS glossary_ad AFTER DELETE ON glossary BEGIN
            DELETE FROM glossary_fts WHERE rowid = old.id;
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS glossary_au AFTER UPDATE OF term, translation, note ON glossary BEGIN
            DELETE FROM glossary_fts WHERE rowid = old.id;
            INSERT INTO glossary_fts(rowid, term, translation, note)
            VALUES (new.id, fold(new.term), fold(coalesce(new.translation, '')), fold(coalesce(new.note, '')));
        END
    """)


def rebuild_glossary_fts(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM glossary_fts")
    conn.execute(
        "INSERT INTO glossary_fts(rowid, term, translation, note) "
        "SELECT id, fold(term), fold(coalesce(translation, '')), fold(coalesce(note, '')) FROM glossary"
    )


def _folded_fts(conn: sqlite3.Connection) -> None:
    def _apply() -> None:
        conn.execute("DROP TRIGGER IF EXISTS units_ai")
        conn.execute("DROP TRIGGER IF EXISTS units_ad")
        conn.execute("DROP TRIGGER IF EXISTS units_au")
        conn.execute("DROP TABLE IF EXISTS units_fts")
        conn.execute(
            "CREATE VIRTUAL TABLE units_fts USING fts5("
            "source, target, ref, tokenize='unicode61 remove_diacritics 2')"
        )
        create_units_fts_triggers(conn)
        rebuild_units_fts(conn)

        conn.execute("DROP TRIGGER IF EXISTS glossary_ai")
        conn.execute("DROP TRIGGER IF EXISTS glossary_ad")
        conn.execute("DROP TRIGGER IF EXISTS glossary_au")
        conn.execute("DROP TABLE IF EXISTS glossary_fts")
        conn.execute(
            "CREATE VIRTUAL TABLE glossary_fts USING fts5("
            "term, translation, note, tokenize='unicode61 remove_diacritics 2')"
        )
        create_glossary_fts_triggers(conn)
        rebuild_glossary_fts(conn)

        conn.execute("CREATE INDEX IF NOT EXISTS ix_units_risk_id ON units(risk DESC, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_glossary_freq ON glossary(freq DESC, term, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_glossary_term ON glossary(term COLLATE NOCASE, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_glossary_updated ON glossary(updated_at DESC, id)")

    if conn.in_transaction:
        _apply()
    else:
        with Tx(conn):
            _apply()


def _usage_cost(conn: sqlite3.Connection) -> None:
    _add_column(conn, "usage", "cached_in", "INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "usage", "cost_usd", "REAL NOT NULL DEFAULT 0")


def _usage_unpriced(conn: sqlite3.Connection) -> None:
    _add_column(conn, "usage", "unpriced_tokens", "INTEGER NOT NULL DEFAULT 0")


def _dismissed_flags(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dismissed_flags ("
        "unit_id INTEGER NOT NULL, "
        "code TEXT NOT NULL, "
        "target_hash TEXT NOT NULL, "
        "created_at TEXT NOT NULL, "
        "PRIMARY KEY (unit_id, code, target_hash))"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_dismissed_flags_code ON dismissed_flags(code, unit_id)")
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS dismissed_flags_ad AFTER DELETE ON units "
        "BEGIN "
        "DELETE FROM dismissed_flags WHERE unit_id = old.id; "
        "END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS dismissed_flags_au_clear AFTER UPDATE OF status, target, source_hash ON units "
        "WHEN new.status IN ('new', 'skip', 'obsolete') OR new.target IS NULL OR new.source_hash IS NOT old.source_hash "
        "BEGIN "
        "DELETE FROM dismissed_flags WHERE unit_id = new.id; "
        "END"
    )


def _history_metadata(conn: sqlite3.Connection) -> None:
    _add_column(conn, "history", "target_f", "TEXT")
    _add_column(conn, "history", "status", "TEXT")
    _add_column(conn, "history", "batch_id", "TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_history_batch ON history(batch_id)")


def _facets_and_saved_filters(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS saved_filters ("
        "id INTEGER PRIMARY KEY, "
        "name TEXT NOT NULL UNIQUE, "
        "filters TEXT NOT NULL, "
        "created_at TEXT NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_units_speaker ON units(speaker)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_units_origin ON units(origin)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_units_updated ON units(updated_at DESC, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_units_has_note ON units(id) WHERE note IS NOT NULL AND note != ''")


def _export_file_state(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS export_file_state ("
        "path         TEXT PRIMARY KEY, "
        "written_sha1 TEXT, "
        "pending_sha1 TEXT, "
        "updated_at   TEXT NOT NULL)"
    )


def _source_diff_columns(conn: sqlite3.Connection) -> None:
    _add_column(conn, "units", "previous_source", "TEXT")
    _add_column(conn, "units", "source_changed_at", "TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_source_changed ON units(id) WHERE previous_source IS NOT NULL"
    )


def _plural_columns(conn: sqlite3.Connection) -> None:
    _add_column(conn, "units", "source_plural", "TEXT")
    _add_column(conn, "units", "plural_forms", "TEXT")
    _add_column(conn, "history", "plural_forms", "TEXT")


def _dismissed_flags_target_clear(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TRIGGER IF EXISTS dismissed_flags_au_clear")
    conn.execute(
        "CREATE TRIGGER dismissed_flags_au_clear AFTER UPDATE OF status, target, source_hash ON units "
        "WHEN new.status IN ('new', 'skip', 'obsolete') OR new.target IS NULL OR old.target IS NOT new.target "
        "OR new.source_hash IS NOT old.source_hash "
        "BEGIN "
        "DELETE FROM dismissed_flags "
        "WHERE unit_id = new.id "
        "AND (new.status IN ('new', 'skip', 'obsolete') OR new.target IS NULL "
        "OR new.source_hash IS NOT old.source_hash OR target_hash != target_hash(new.target)); "
        "END"
    )
    conn.execute(
        "DELETE FROM dismissed_flags WHERE NOT EXISTS ("
        "SELECT 1 FROM units u WHERE u.id = dismissed_flags.unit_id "
        "AND u.status IN ('translated','checked','reviewed') AND u.target IS NOT NULL "
        "AND dismissed_flags.target_hash = target_hash(u.target))"
    )


def _plural_target_sync(conn: sqlite3.Connection) -> None:
    """Whatever writes only ``target`` of a string with plural forms (replace, glossary changes, a copied
    text) also changes the main form, so an export never writes an older text than the one shown."""
    conn.execute("DROP TRIGGER IF EXISTS units_plural_au")
    conn.execute(
        "CREATE TRIGGER units_plural_au AFTER UPDATE OF target ON units "
        "WHEN new.plural_forms IS NOT NULL AND new.plural_forms IS old.plural_forms AND new.target IS NOT old.target "
        "BEGIN UPDATE units SET plural_forms = CASE WHEN new.target IS NULL THEN NULL "
        "ELSE json_set(new.plural_forms, CASE WHEN json_extract(new.plural_forms, '$.one') IS NOT NULL "
        "THEN '$.one' ELSE '$.other' END, new.target) END WHERE id = new.id; END")


def _glossary_attempts_and_flags(conn: sqlite3.Connection) -> None:
    _add_column(conn, "glossary", "attempts", "INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "glossary", "flags", "TEXT")


def _unit_labels(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS unit_labels ("
        "unit_id    INTEGER NOT NULL, "
        "label      TEXT NOT NULL, "
        "created_at TEXT NOT NULL, "
        "PRIMARY KEY (unit_id, label))"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_unit_labels_label ON unit_labels(label, unit_id)")
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS unit_labels_ad AFTER DELETE ON units "
        "BEGIN "
        "DELETE FROM unit_labels WHERE unit_id = old.id; "
        "END"
    )


def _review_index_with_attempts(conn: sqlite3.Connection) -> None:
    # the review floor also looks at the attempts: without them in the index SQLite reads every row
    conn.execute("DROP INDEX IF EXISTS ix_units_review_risk")
    conn.execute(
        "CREATE INDEX ix_units_review_risk ON units(status, risk, origin, attempts) "
        "WHERE status = 'translated' AND coalesce(origin, '') != 'human'"
    )


def _unit_words_expr(prefix: str = "") -> str:
    status = f"{prefix}status"
    source = f"{prefix}source"
    return (
        f"CASE WHEN {status} NOT IN ('skip','obsolete') "
        f"THEN length({source}) - length(replace({source}, ' ', '')) + 1 ELSE 0 END"
    )


def _unit_flagged_expr(prefix: str = "") -> str:
    flags = f"{prefix}flags"
    return (
        f"CASE WHEN {flags} IS NOT NULL AND {flags} != '[]' "
        f"AND json_valid({flags}) AND json_type({flags}) = 'array' "
        f"AND EXISTS ("
        f"SELECT 1 FROM json_each({flags}) "
        f"WHERE type = 'object' AND json_type(value, '$.code') = 'text' "
        f"AND json_extract(value, '$.code') != ''"
        f") THEN 1 ELSE 0 END"
    )


def _unit_stuck_expr(prefix: str = "") -> str:
    return f"CASE WHEN {prefix}status = 'new' AND {prefix}attempts >= {STUCK_AFTER} THEN 1 ELSE 0 END"


def create_unit_stats_triggers(conn: sqlite3.Connection) -> None:
    new_words = _unit_words_expr("new.")
    old_words = _unit_words_expr("old.")
    new_flagged = _unit_flagged_expr("new.")
    old_flagged = _unit_flagged_expr("old.")
    new_stuck = _unit_stuck_expr("new.")
    old_stuck = _unit_stuck_expr("old.")

    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS units_stats_ai AFTER INSERT ON units BEGIN "
        "INSERT INTO unit_stats(kind, status, n, chars, words, flagged, stuck) "
        f"VALUES (new.kind, new.status, 1, length(new.source), {new_words}, {new_flagged}, {new_stuck}) "
        "ON CONFLICT(kind, status) DO UPDATE SET "
        "n = n + 1, "
        "chars = chars + excluded.chars, "
        "words = words + excluded.words, "
        "flagged = flagged + excluded.flagged, "
        "stuck = stuck + excluded.stuck; "
        "END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS units_stats_ad AFTER DELETE ON units BEGIN "
        "UPDATE unit_stats SET "
        "n = n - 1, "
        "chars = chars - length(old.source), "
        f"words = words - ({old_words}), "
        f"flagged = flagged - ({old_flagged}), "
        f"stuck = stuck - ({old_stuck}) "
        "WHERE kind = old.kind AND status = old.status; "
        "DELETE FROM unit_stats WHERE kind = old.kind AND status = old.status AND n <= 0; "
        "END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS units_stats_au "
        "AFTER UPDATE OF kind, status, source, flags, attempts ON units "
        "WHEN old.kind IS NOT new.kind OR old.status IS NOT new.status "
        "OR old.source IS NOT new.source OR old.flags IS NOT new.flags "
        "OR old.attempts IS NOT new.attempts BEGIN "
        "UPDATE unit_stats SET "
        "n = n - 1, "
        "chars = chars - length(old.source), "
        f"words = words - ({old_words}), "
        f"flagged = flagged - ({old_flagged}), "
        f"stuck = stuck - ({old_stuck}) "
        "WHERE kind = old.kind AND status = old.status; "
        "DELETE FROM unit_stats WHERE kind = old.kind AND status = old.status AND n <= 0; "
        "INSERT INTO unit_stats(kind, status, n, chars, words, flagged, stuck) "
        f"VALUES (new.kind, new.status, 1, length(new.source), {new_words}, {new_flagged}, {new_stuck}) "
        "ON CONFLICT(kind, status) DO UPDATE SET "
        "n = n + 1, "
        "chars = chars + excluded.chars, "
        "words = words + excluded.words, "
        "flagged = flagged + excluded.flagged, "
        "stuck = stuck + excluded.stuck; "
        "END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS units_pending_ai AFTER INSERT ON units "
        "WHEN new.status IN ('new', 'claimed') BEGIN "
        "UPDATE unit_stats_meta SET unique_left = unique_left + ("
        "CASE WHEN EXISTS (SELECT 1 FROM unit_pending_hashes WHERE source_hash = new.source_hash) "
        "THEN 0 ELSE 1 END"
        ") WHERE id = 1; "
        "INSERT INTO unit_pending_hashes(source_hash, n) VALUES (new.source_hash, 1) "
        "ON CONFLICT(source_hash) DO UPDATE SET n = n + 1; "
        "END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS units_pending_ad AFTER DELETE ON units "
        "WHEN old.status IN ('new', 'claimed') BEGIN "
        "UPDATE unit_pending_hashes SET n = n - 1 WHERE source_hash = old.source_hash; "
        "UPDATE unit_stats_meta SET unique_left = unique_left - ("
        "CASE WHEN EXISTS (SELECT 1 FROM unit_pending_hashes WHERE source_hash = old.source_hash AND n <= 0) "
        "THEN 1 ELSE 0 END"
        ") WHERE id = 1; "
        "DELETE FROM unit_pending_hashes WHERE source_hash = old.source_hash AND n <= 0; "
        "END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS units_pending_au_rem "
        "AFTER UPDATE OF status, source_hash ON units "
        "WHEN old.status IN ('new', 'claimed') "
        "AND (new.status NOT IN ('new', 'claimed') OR old.source_hash IS NOT new.source_hash) BEGIN "
        "UPDATE unit_pending_hashes SET n = n - 1 WHERE source_hash = old.source_hash; "
        "UPDATE unit_stats_meta SET unique_left = unique_left - ("
        "CASE WHEN EXISTS (SELECT 1 FROM unit_pending_hashes WHERE source_hash = old.source_hash AND n <= 0) "
        "THEN 1 ELSE 0 END"
        ") WHERE id = 1; "
        "DELETE FROM unit_pending_hashes WHERE source_hash = old.source_hash AND n <= 0; "
        "END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS units_pending_au_add "
        "AFTER UPDATE OF status, source_hash ON units "
        "WHEN new.status IN ('new', 'claimed') "
        "AND (old.status NOT IN ('new', 'claimed') OR old.source_hash IS NOT new.source_hash) BEGIN "
        "UPDATE unit_stats_meta SET unique_left = unique_left + ("
        "CASE WHEN EXISTS (SELECT 1 FROM unit_pending_hashes WHERE source_hash = new.source_hash) "
        "THEN 0 ELSE 1 END"
        ") WHERE id = 1; "
        "INSERT INTO unit_pending_hashes(source_hash, n) VALUES (new.source_hash, 1) "
        "ON CONFLICT(source_hash) DO UPDATE SET n = n + 1; "
        "END"
    )


def rebuild_unit_stats(conn: sqlite3.Connection) -> None:
    def _apply() -> None:
        conn.execute("DELETE FROM unit_stats")
        conn.execute(
            "INSERT INTO unit_stats(kind, status, n, chars, words, flagged, stuck) "
            "SELECT kind, status, count(*), sum(length(source)), "
            f"sum({_unit_words_expr()}), "
            f"sum({_unit_flagged_expr()}), "
            f"sum({_unit_stuck_expr()}) "
            "FROM units GROUP BY kind, status"
        )
        conn.execute("DELETE FROM unit_pending_hashes")
        conn.execute(
            "INSERT INTO unit_pending_hashes(source_hash, n) "
            "SELECT source_hash, count(*) FROM units "
            "WHERE status IN ('new', 'claimed') GROUP BY source_hash"
        )
        conn.execute(
            "INSERT OR REPLACE INTO unit_stats_meta(id, unique_left) "
            "VALUES (1, (SELECT count(*) FROM unit_pending_hashes))"
        )

    if conn.in_transaction:
        _apply()
    else:
        with Tx(conn):
            _apply()


def _plural_fts_and_dismissals(conn: sqlite3.Connection) -> None:
    """Index ``source_plural`` in ``units_fts`` and bind ``dismissed_flags`` triggers and hashes
    to ``(target, plural_forms, target_f)``."""
    def _apply() -> None:
        conn.execute("DROP TRIGGER IF EXISTS units_ai")
        conn.execute("DROP TRIGGER IF EXISTS units_ad")
        conn.execute("DROP TRIGGER IF EXISTS units_au")
        conn.execute("DROP TABLE IF EXISTS units_fts")
        conn.execute(
            "CREATE VIRTUAL TABLE units_fts USING fts5("
            "source, source_plural, target, ref, tokenize='unicode61 remove_diacritics 2')"
        )
        create_units_fts_triggers(conn)
        rebuild_units_fts(conn)

        conn.execute("DROP TRIGGER IF EXISTS dismissed_flags_au_clear")
        conn.execute(
            "CREATE TRIGGER dismissed_flags_au_clear "
            "AFTER UPDATE OF status, target, plural_forms, target_f, source_hash ON units "
            "WHEN new.status IN ('new', 'skip', 'obsolete') OR new.target IS NULL "
            "OR old.target IS NOT new.target OR old.plural_forms IS NOT new.plural_forms "
            "OR old.target_f IS NOT new.target_f OR new.source_hash IS NOT old.source_hash "
            "BEGIN "
            "DELETE FROM dismissed_flags "
            "WHERE unit_id = new.id "
            "AND (new.status IN ('new', 'skip', 'obsolete') OR new.target IS NULL "
            "OR new.source_hash IS NOT old.source_hash "
            "OR target_hash != target_hash(new.target, new.plural_forms, new.target_f)); "
            "END"
        )
        conn.execute(
            "DELETE FROM dismissed_flags WHERE NOT EXISTS ("
            "SELECT 1 FROM units u WHERE u.id = dismissed_flags.unit_id "
            "AND u.status IN ('translated','checked','reviewed') AND u.target IS NOT NULL "
            "AND dismissed_flags.target_hash = target_hash(u.target, u.plural_forms, u.target_f))"
        )

    if conn.in_transaction:
        _apply()
    else:
        with Tx(conn):
            _apply()


def _unit_stats(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS unit_stats ("
        "kind    TEXT NOT NULL, "
        "status  TEXT NOT NULL, "
        "n       INTEGER NOT NULL DEFAULT 0, "
        "chars   INTEGER NOT NULL DEFAULT 0, "
        "words   INTEGER NOT NULL DEFAULT 0, "
        "flagged INTEGER NOT NULL DEFAULT 0, "
        "stuck   INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (kind, status))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS unit_pending_hashes ("
        "source_hash TEXT PRIMARY KEY, "
        "n           INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS unit_stats_meta ("
        "id          INTEGER PRIMARY KEY CHECK (id = 1), "
        "unique_left INTEGER NOT NULL DEFAULT 0)"
    )
    create_unit_stats_triggers(conn)
    rebuild_unit_stats(conn)


SECTION_KEY_EXPR = (
    "CASE WHEN grp IS NOT NULL AND grp != '' THEN grp "
    "WHEN instr(uid, ':') > 0 THEN 'file:' || substr(uid, 1, instr(uid, ':') - 1) "
    "ELSE 'file:' || uid END"
)


def _section_covering_index(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS ix_units_section_cov "
        f"ON units(({SECTION_KEY_EXPR}), status, kind, task_id, grp, uid) "
        f"WHERE status != 'obsolete'"
    )


def _facet_and_sort_indexes(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_facet_grp "
        "ON units(grp, status) WHERE grp IS NOT NULL AND grp != ''"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_facet_speaker "
        "ON units(speaker, status) WHERE speaker IS NOT NULL AND speaker != ''"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_facet_origin "
        "ON units(origin, status) WHERE origin IS NOT NULL AND origin != ''"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_updated_asc "
        "ON units(updated_at ASC, id ASC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_updated_empty "
        "ON units(id ASC) WHERE updated_at IS NULL OR updated_at = ''"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_units_grp_ord "
        "ON units((grp IS NULL OR grp = '') ASC, coalesce(grp, '') ASC, (ord IS NULL) ASC, coalesce(ord, 0) ASC, id ASC)"
    )


# Step n takes a database from version n-1 to n. SCHEMA above stays as it is from now on: a new database is
# created from it and walks the same steps as an old one. Every step can run twice without harm (databases
# made before versions were recorded already have the columns of steps 1-3).
MIGRATIONS = [
    lambda conn: _add_column(conn, "units", "attempts", "INTEGER NOT NULL DEFAULT 0"),
    lambda conn: _add_column(conn, "units", "context", "TEXT"),
    lambda conn: _add_column(conn, "glossary", "sense", "TEXT"),   # the sense in which an ambiguous word is this term
    _risk,
    _unit_flags,
    lambda conn: _add_column(conn, "usage", "cached_in", "INTEGER NOT NULL DEFAULT 0"),
    _indexes_and_fts_guard,
    _claim_indexes,
    _folded_fts,
    _usage_cost,
    _usage_unpriced,
    _dismissed_flags,
    _history_metadata,
    _facets_and_saved_filters,
    _export_file_state,
    _source_diff_columns,
    _plural_columns,
    _dismissed_flags_target_clear,
    _glossary_attempts_and_flags,
    _unit_labels,
    _review_index_with_attempts,
    _plural_target_sync,
    _unit_stats,
    _section_covering_index,
    _facet_and_sort_indexes,
    _plural_fts_and_dismissals,
]
SCHEMA_VERSION = len(MIGRATIONS)


def schema_version(conn: sqlite3.Connection) -> int:
    return int(get_meta(conn, "schema_version", 0) or 0)


def init(conn: sqlite3.Connection, *, force_ddl: bool = False, _path_key: str | None = None) -> None:
    key = _path_key if _path_key is not None else _conn_path_key(conn)
    if not force_ddl:
        try:
            have = schema_version(conn)
        except sqlite3.OperationalError:
            have = None
        if have is not None:
            if have > SCHEMA_VERSION:
                raise SchemaError(f"this project was last opened by a newer Localie (data version {have}; this one "
                                  f"reads up to {SCHEMA_VERSION}) — update Localie to open it")
            if have == SCHEMA_VERSION:
                if key:
                    with _POOL_LOCK:
                        _INITIALIZED.add(key)
                return
    conn.executescript(SCHEMA)
    have = schema_version(conn)
    if have > SCHEMA_VERSION:
        raise SchemaError(f"this project was last opened by a newer Localie (data version {have}; this one "
                          f"reads up to {SCHEMA_VERSION}) — update Localie to open it")
    if have < SCHEMA_VERSION:
        with Tx(conn):
            for step in MIGRATIONS[have:]:
                step(conn)
            set_meta(conn, "schema_version", SCHEMA_VERSION)
    if key:
        with _POOL_LOCK:
            _INITIALIZED.add(key)


def acquire(path: str | Path, *, initialize: bool = True) -> sqlite3.Connection:
    """Borrow a warm SQLite connection from the per-database pool (or open a new one)."""
    key = _pool_key(path)
    if key is None:
        conn = connect(path)
        if initialize:
            try:
                init(conn, _path_key="")
            except BaseException:
                _safe_close(conn)
                raise
        return conn

    now_mono = time.monotonic()
    while True:
        to_close: list[sqlite3.Connection] = []
        conn: sqlite3.Connection | None = None
        with _POOL_LOCK:
            to_close = _evict_expired_locked(key, now_mono)
            gen = _POOL_GEN.get(key, 0)
            idle = _POOLS.get(key)
            if idle:
                conn, _ = idle.pop()  # LIFO keeps the warmest page cache hot
                if not idle:
                    _POOLS.pop(key, None)
            already_init = key in _INITIALIZED
        for stale in to_close:
            _safe_close(stale)

        if conn is not None:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                with _POOL_LOCK:
                    _CONN_STATE.pop(id(conn), None)
                _safe_close(conn)
                continue
            if initialize and not already_init:
                try:
                    init(conn, _path_key=key)
                except BaseException:
                    with _POOL_LOCK:
                        _CONN_STATE.pop(id(conn), None)
                    _safe_close(conn)
                    raise
            with _POOL_LOCK:
                _CHECKED_OUT[id(conn)] = (key, gen)
            return conn

        conn = connect(path)
        if initialize and not already_init:
            try:
                init(conn, _path_key=key)
            except BaseException:
                _safe_close(conn)
                raise
        tc = conn.total_changes
        with _POOL_LOCK:
            _CHECKED_OUT[id(conn)] = (key, gen)
            _CONN_STATE[id(conn)] = [key, tc, None]
            _DB_WRITE_GEN[key] = _DB_WRITE_GEN.get(key, 0) + 1
        return conn


def release(conn: sqlite3.Connection) -> None:
    """Return a borrowed connection to the pool, rolling back open transactions or discarding broken handles."""
    with _POOL_LOCK:
        meta = _CHECKED_OUT.pop(id(conn), None)

    healthy = True
    tc: int | None = None
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        tc = conn.total_changes
    except sqlite3.Error:
        healthy = False

    if not healthy or meta is None:
        with _POOL_LOCK:
            _CONN_STATE.pop(id(conn), None)
        _safe_close(conn)
        return
    key, gen = meta
    now_mono = time.monotonic()
    to_close: list[sqlite3.Connection] = []
    keep = False
    with _POOL_LOCK:
        state = _CONN_STATE.get(id(conn))
        if state is not None and tc is not None and tc > state[1]:
            state[1] = tc
            _DB_WRITE_GEN[key] = _DB_WRITE_GEN.get(key, 0) + 1
        to_close = _evict_expired_locked(key, now_mono)
        if gen == _POOL_GEN.get(key, 0):
            idle = _POOLS.setdefault(key, deque())
            if len(idle) < POOL_MAX_IDLE:
                idle.append((conn, now_mono))
                keep = True
        if not keep:
            _CONN_STATE.pop(id(conn), None)
    for stale in to_close:
        _safe_close(stale)
    if not keep:
        _safe_close(conn)


@contextmanager
def pooled(path: str | Path, *, initialize: bool = True):
    """Context manager that borrows a pooled connection and returns it on exit."""
    conn = acquire(path, initialize=initialize)
    try:
        yield conn
    finally:
        release(conn)


def close_pool(path: str | Path) -> int:
    """Drain and close all idle pooled connections for one database path."""
    key = _pool_key(path)
    if key is None:
        return 0
    with _POOL_LOCK:
        _POOL_GEN[key] = _POOL_GEN.get(key, 0) + 1
        _DB_WRITE_GEN.pop(key, None)
        _INITIALIZED.discard(key)
        for raw in [k for k, v in _PATH_CACHE.items() if v == key]:
            _PATH_CACHE.pop(raw, None)
        idle = _POOLS.pop(key, None)
        if idle:
            for conn, _ in idle:
                _CONN_STATE.pop(id(conn), None)
    _notify_pool_close(key)
    if not idle:
        return 0
    for conn, _ in idle:
        _safe_close(conn)
    return len(idle)


def close_all_pools() -> int:
    """Drain and close all idle pooled connections across all database paths."""
    with _POOL_LOCK:
        keys = set(_POOLS.keys()) | {k for k, _ in _CHECKED_OUT.values()}
        for k in keys:
            _POOL_GEN[k] = _POOL_GEN.get(k, 0) + 1
        _DB_WRITE_GEN.clear()
        _INITIALIZED.clear()
        _PATH_CACHE.clear()
        all_idle = list(_POOLS.values())
        _POOLS.clear()
        for idle in all_idle:
            for conn, _ in idle:
                _CONN_STATE.pop(id(conn), None)
    _notify_pool_close(None)
    closed = 0
    for idle in all_idle:
        for conn, _ in idle:
            _safe_close(conn)
            closed += 1
    return closed


atexit.register(close_all_pools)


class Tx:
    """``with Tx(conn):`` -> BEGIN IMMEDIATE ... COMMIT/ROLLBACK (autocommit connection)."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, *_):
        if exc_type:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
        elif self.conn.in_transaction:
            self.conn.execute("COMMIT")
            _note_conn_changes(self.conn)
        return False


LABEL_MAX_LEN = 48
_LABEL_WS_RE = re.compile(r"\s+")


def normalize_label(raw: str) -> str:
    """Trim whitespace, collapse internal spaces, reject commas, and enforce the 48-char limit."""
    if not isinstance(raw, str):
        raise ValueError("label must be a string")
    if "," in raw:
        raise ValueError("label cannot contain commas")
    label = _LABEL_WS_RE.sub(" ", raw.strip())
    if not label:
        raise ValueError("label cannot be empty")
    if len(label) > LABEL_MAX_LEN:
        raise ValueError(f"label exceeds maximum length of {LABEL_MAX_LEN} characters")
    return label


def normalize_labels(raw_labels) -> list[str]:
    """Normalize and deduplicate an iterable of label strings."""
    if isinstance(raw_labels, str):
        items = [raw_labels]
    elif isinstance(raw_labels, (list, tuple, set)):
        items = list(raw_labels)
    else:
        raise ValueError("labels must be a list of strings")
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        norm = normalize_label(item)
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def load_unit_labels(conn: sqlite3.Connection, unit_ids: list[int]) -> dict[int, list[str]]:
    """Batch-load sorted label lists for the given unit IDs."""
    if not unit_ids:
        return {}
    result: dict[int, list[str]] = {}
    unique_ids = list(dict.fromkeys(unit_ids))
    for i in range(0, len(unique_ids), 500):
        chunk = unique_ids[i:i + 500]
        placeholders = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"SELECT unit_id, label FROM unit_labels WHERE unit_id IN ({placeholders}) ORDER BY unit_id, label ASC",
            chunk,
        ):
            result.setdefault(row["unit_id"], []).append(row["label"])
    return result


def add_unit_labels(
    conn: sqlite3.Connection,
    unit_ids: list[int],
    labels: list[str],
    stamp: str | None = None,
) -> tuple[int, int]:
    """Attach normalized labels to unit_ids inside caller's transaction. Returns (units_changed, rows_added)."""
    if not unit_ids or not labels:
        return 0, 0
    ts = stamp or now()
    existing = load_unit_labels(conn, unit_ids)
    to_insert: list[tuple[int, str, str]] = []
    changed_units: set[int] = set()
    for uid in dict.fromkeys(unit_ids):
        have = set(existing.get(uid, ()))
        for lbl in labels:
            if lbl not in have:
                to_insert.append((uid, lbl, ts))
                changed_units.add(uid)
                have.add(lbl)
    if to_insert:
        conn.executemany(
            "INSERT OR IGNORE INTO unit_labels(unit_id, label, created_at) VALUES (?, ?, ?)",
            to_insert,
        )
    return len(changed_units), len(to_insert)


def remove_unit_labels(
    conn: sqlite3.Connection,
    unit_ids: list[int],
    labels: list[str],
) -> tuple[int, int]:
    """Remove normalized labels from unit_ids inside caller's transaction. Returns (units_changed, rows_removed)."""
    if not unit_ids or not labels:
        return 0, 0
    existing = load_unit_labels(conn, unit_ids)
    label_set = set(labels)
    to_delete: list[tuple[int, str]] = []
    changed_units: set[int] = set()
    for uid in dict.fromkeys(unit_ids):
        for lbl in existing.get(uid, ()):
            if lbl in label_set:
                to_delete.append((uid, lbl))
                changed_units.add(uid)
    if to_delete:
        conn.executemany(
            "DELETE FROM unit_labels WHERE unit_id = ? AND label = ?",
            to_delete,
        )
    return len(changed_units), len(to_delete)


def set_unit_labels(
    conn: sqlite3.Connection,
    unit_id: int,
    labels: list[str],
    stamp: str | None = None,
) -> list[str]:
    """Replace all labels on a single unit inside caller's transaction. Returns sorted label list."""
    norm = normalize_labels(labels)
    ts = stamp or now()
    if norm:
        placeholders = ",".join("?" * len(norm))
        conn.execute(
            f"DELETE FROM unit_labels WHERE unit_id = ? AND label NOT IN ({placeholders})",
            (unit_id, *norm),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO unit_labels(unit_id, label, created_at) VALUES (?, ?, ?)",
            [(unit_id, lbl, ts) for lbl in norm],
        )
    else:
        conn.execute("DELETE FROM unit_labels WHERE unit_id = ?", (unit_id,))
    return sorted(norm)
