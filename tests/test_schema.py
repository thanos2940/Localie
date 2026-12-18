"""Schema versions: old databases are brought up to date, newer ones are refused."""
from __future__ import annotations

import pytest

from localie.core import db


def columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def test_a_new_database_is_at_the_current_version(tmp_path):
    conn = db.connect(tmp_path / "a.db")
    db.init(conn)
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert {"attempts", "context", "risk", "context_key", "copied_from"} <= columns(conn, "units")
    assert "sense" in columns(conn, "glossary")
    db.init(conn)                                    # opening again changes nothing
    assert db.schema_version(conn) == db.SCHEMA_VERSION


def test_v4_database_migrates_and_backfills_context_key(tmp_path):
    conn = db.connect(tmp_path / "v4.db")
    conn.executescript(db.SCHEMA)
    for step in db.MIGRATIONS[:4]:
        step(conn)
    db.set_meta(conn, "schema_version", 4)
    conn.execute(
        "INSERT INTO units(uid, source, source_hash, kind, context) VALUES (?, ?, ?, ?, ?)",
        ("1:menu.open", "Open", "h_open", "name", None),
    )
    conn.execute(
        "INSERT INTO units(uid, source, source_hash, kind, context) VALUES (?, ?, ?, ?, ?)",
        ("h0001", "Open", "h_open", "dialogue", None),
    )
    conn.execute(
        "INSERT INTO units(uid, source, source_hash, kind, context) VALUES (?, ?, ?, ?, ?)",
        ("h0002", "Open the heavy iron chest right now.", "h_long", "dialogue", "menu.open"),
    )
    assert "context_key" not in columns(conn, "units")
    assert "copied_from" not in columns(conn, "units")

    db.init(conn)
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert {"context_key", "copied_from"} <= columns(conn, "units")
    indexes = {r[1] for r in conn.execute("PRAGMA index_list(units)")}
    assert {"ix_units_hash_ctx", "ix_units_copied_from"} <= indexes

    rows = {r["uid"]: dict(r) for r in conn.execute("SELECT uid, context_key, copied_from FROM units")}
    assert rows["1:menu.open"]["context_key"] == "name:menu"
    assert rows["1:menu.open"]["copied_from"] is None
    assert rows["h0001"]["context_key"] == "dialogue:-"
    assert rows["h0002"]["context_key"] == ""

    # Running migration again is idempotent
    db.init(conn)
    assert db.schema_version(conn) == db.SCHEMA_VERSION


def test_a_database_from_before_versions_is_upgraded(tmp_path):
    conn = db.connect(tmp_path / "old.db")
    conn.executescript(db.SCHEMA)                    # no version recorded, no later columns
    conn.execute("ALTER TABLE glossary ADD COLUMN sense TEXT")                         # one is already there
    conn.execute("INSERT INTO units(uid, source, source_hash, kind) VALUES ('u1', 'Hello', 'h', 'name')")
    db.init(conn)
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert tuple(conn.execute("SELECT risk, attempts FROM units").fetchone()) == (0, 0)


def test_a_newer_database_is_refused(tmp_path):
    conn = db.connect(tmp_path / "new.db")
    db.init(conn)
    db.set_meta(conn, "schema_version", db.SCHEMA_VERSION + 1)
    with pytest.raises(db.SchemaError, match="newer Localie"):
        db.init(conn)


def test_failed_migration_rolls_back_atomically(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "fail.db")
    try:
        conn.executescript(db.SCHEMA)
        assert db.schema_version(conn) == 0

        def step_one(c):
            db._add_column(c, "units", "temp_mig_col", "TEXT")

        def step_two(_c):
            raise RuntimeError("simulated disk full during migration")

        monkeypatch.setattr(db, "MIGRATIONS", [step_one, step_two])
        monkeypatch.setattr(db, "SCHEMA_VERSION", 2)

        with pytest.raises(RuntimeError, match="simulated disk full"):
            db.init(conn)

        assert db.schema_version(conn) == 0
        assert "temp_mig_col" not in columns(conn, "units")
        assert not conn.in_transaction
    finally:
        conn.close()


def test_tx_exit_does_not_mask_sqlite_auto_abort(tmp_path):
    import sqlite3

    conn = db.connect(tmp_path / "abort.db")
    try:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, k TEXT UNIQUE ON CONFLICT ROLLBACK)")
        conn.execute("INSERT INTO t(k) VALUES ('dup')")

        with pytest.raises(sqlite3.IntegrityError):
            with db.Tx(conn):
                conn.execute("INSERT INTO t(k) VALUES ('ok')")
                conn.execute("INSERT INTO t(k) VALUES ('dup')")  # SQLite auto-aborts the transaction

        assert not conn.in_transaction
        assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 1
    finally:
        conn.close()
