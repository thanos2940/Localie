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
    assert {"attempts", "context", "risk"} <= columns(conn, "units")
    assert "sense" in columns(conn, "glossary")
    assert {"cached_in", "cost_usd"} <= columns(conn, "usage")
    db.init(conn)                                    # opening again changes nothing
    assert db.schema_version(conn) == db.SCHEMA_VERSION


def test_a_database_from_before_versions_is_upgraded(tmp_path):
    conn = db.connect(tmp_path / "old.db")
    conn.executescript(db.SCHEMA)                    # no version recorded, no later columns
    conn.execute("ALTER TABLE glossary ADD COLUMN sense TEXT")                         # one is already there
    conn.execute("INSERT INTO units(uid, source, source_hash, kind) VALUES ('u1', 'Hello', 'h', 'name')")
    conn.execute(
        "INSERT INTO usage(day, engine, model, calls, tokens_in, tokens_out, saved) "
        "VALUES ('2026-01-01', 'api', 'api:gemini:gemini-2.5-flash', 2, 1000, 200, 10)"
    )
    db.init(conn)
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert tuple(conn.execute("SELECT risk, attempts FROM units").fetchone()) == (0, 0)
    assert {"cached_in", "cost_usd"} <= columns(conn, "usage")
    row = conn.execute("SELECT calls, tokens_in, tokens_out, cached_in, cost_usd FROM usage").fetchone()
    assert tuple(row) == (2, 1000, 200, 0, 0.0)


def test_add_usage_accumulates_cached_in_and_cost_usd(tmp_path):
    conn = db.connect(tmp_path / "u.db")
    db.init(conn)
    db.add_usage(conn, "api", "api:gemini:gemini-2.5-flash", calls=1, tokens_in=500, tokens_out=100, cached_in=200, cost_usd=0.0012)
    db.add_usage(conn, "api", "api:gemini:gemini-2.5-flash", calls=1, tokens_in=300, tokens_out=50, cached_in=400, cost_usd=0.0008)
    row = conn.execute(
        "SELECT calls, tokens_in, tokens_out, cached_in, cost_usd FROM usage WHERE engine='api'"
    ).fetchone()
    assert row["calls"] == 2
    assert row["tokens_in"] == 800
    assert row["tokens_out"] == 150
    assert row["cached_in"] == 600
    assert row["cost_usd"] == pytest.approx(0.0020)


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
