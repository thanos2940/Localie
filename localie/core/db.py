"""SQLite storage for one localization project (one game, one target language)."""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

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
    tokens_out  INTEGER NOT NULL DEFAULT 0,
    saved       INTEGER NOT NULL DEFAULT 0,   -- strings saved by batches this model worked on
    failures    INTEGER NOT NULL DEFAULT 0,
    quota_hits  INTEGER NOT NULL DEFAULT 0,
    seconds     REAL NOT NULL DEFAULT 0,      -- time spent waiting for the model
    PRIMARY KEY (day, engine, model)
);
"""


def get_meta(conn: sqlite3.Connection, key: str, default=None):
    import json

    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_meta(conn: sqlite3.Connection, key: str, value) -> None:
    import json

    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))


def add_usage(conn: sqlite3.Connection, engine: str, model: str, **counts) -> None:
    cols = ("calls", "tokens_in", "tokens_out", "saved", "failures", "quota_hits", "seconds")
    vals = [counts.get(c, 0) for c in cols]
    conn.execute(
        f"INSERT INTO usage(day, engine, model, {', '.join(cols)}) VALUES (date('now','localtime'), ?, ?, {', '.join('?' * len(cols))}) "
        f"ON CONFLICT(day, engine, model) DO UPDATE SET " + ", ".join(f"{c}={c}+excluded.{c}" for c in cols),
        (engine, model or "default", *vals))


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | Path) -> sqlite3.Connection:
    from .langs import fold

    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.create_function("fold", 1, lambda s: fold(s) if s else "", deterministic=True)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


class SchemaError(Exception):
    """The database was written by a newer Localie than this one."""


def _add_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


_TAG_RE = re.compile(r"<[^>]+>")
_RID_RE = re.compile(r"^r\d+:")
DEFAULT_SHORT_TWIN_WORDS = 4


def compute_context_key(
    source: str,
    kind: str,
    uid: str = "",
    context: str | None = None,
    max_words: int = DEFAULT_SHORT_TWIN_WORDS,
) -> str:
    """Context key for twin scoping: ``<kind>:<slot>`` for short strings, ``''`` for longer ones."""
    if max_words <= 0:
        return ""
    words = _TAG_RE.sub(" ", source or "").split()
    if len(words) > max_words:
        return ""
    from ..formats.base import informative_key_token

    raw_uid = _RID_RE.sub("", uid or "")
    slot = informative_key_token(raw_uid) or informative_key_token(context or "") or "-"
    return f"{kind}:{slot}"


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


def _context_key(conn: sqlite3.Connection) -> None:
    _add_column(conn, "units", "context_key", "TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "units", "copied_from", "INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_units_hash_ctx ON units(source_hash, context_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_units_copied_from ON units(copied_from)")
    updates = []
    for r in conn.execute("SELECT id, uid, source, kind, context, context_key FROM units"):
        ck = compute_context_key(r["source"], r["kind"], r["uid"], r["context"])
        if ck != (r["context_key"] or ""):
            updates.append((ck, r["id"]))
    if updates:
        conn.executemany("UPDATE units SET context_key=? WHERE id=?", updates)


# Step n takes a database from version n-1 to n. SCHEMA above stays as it is from now on: a new database is
# created from it and walks the same steps as an old one. Every step can run twice without harm (databases
# made before versions were recorded already have the columns of steps 1-3).
MIGRATIONS = [
    lambda conn: _add_column(conn, "units", "attempts", "INTEGER NOT NULL DEFAULT 0"),
    lambda conn: _add_column(conn, "units", "context", "TEXT"),
    lambda conn: _add_column(conn, "glossary", "sense", "TEXT"),   # the sense in which an ambiguous word is this term
    _risk,
    _unit_flags,
    _context_key,
]
SCHEMA_VERSION = len(MIGRATIONS)


def schema_version(conn: sqlite3.Connection) -> int:
    return int(get_meta(conn, "schema_version", 0) or 0)


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    have = schema_version(conn)
    if have > SCHEMA_VERSION:
        raise SchemaError(f"this project was last opened by a newer Localie (data version {have}; this one "
                          f"reads up to {SCHEMA_VERSION}) — update Localie to open it")
    if have == SCHEMA_VERSION:
        return
    with Tx(conn):
        for step in MIGRATIONS[have:]:
            step(conn)
        set_meta(conn, "schema_version", SCHEMA_VERSION)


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
        return False
