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
    assert {"cached_in", "cost_usd"} <= columns(conn, "usage")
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


def test_usage_cached_in_migration_and_summary(tmp_path):
    from localie.server.runner import usage_summary

    # Simulate a pre-migration database whose usage table lacks cached_in.
    conn = db.connect(tmp_path / "pre_cached.db")
    old_schema = db.SCHEMA.replace("    cached_in   INTEGER NOT NULL DEFAULT 0,\n", "")
    conn.executescript(old_schema)
    for step in db.MIGRATIONS[:5]:
        step(conn)
    conn.execute("INSERT INTO usage(day, engine, model, calls, tokens_in, tokens_out, saved) "
                 "VALUES (date('now','localtime'), 'api', 'api:anthropic:claude', 1, 500, 100, 10)")
    db.set_meta(conn, "schema_version", 5)  # right before the cached_in migration (step 6)
    assert "cached_in" not in columns(conn, "usage")

    db.init(conn)
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert "cached_in" in columns(conn, "usage")
    row = conn.execute("SELECT cached_in FROM usage WHERE model='api:anthropic:claude'").fetchone()
    assert row["cached_in"] == 0

    db.add_usage(conn, "api", "api:anthropic:claude", calls=1, tokens_in=500, cached_in=320, tokens_out=80, saved=10)
    db.add_usage(conn, "api", "api:gemini:flash", calls=1, tokens_in=400, cached_in=180, tokens_out=70, saved=10)

    class _DummyProject:
        def __init__(self, c):
            self.conn = c

    summary = usage_summary(_DummyProject(conn))
    assert summary["week"]["tokens_in"] == 1400
    assert summary["week"]["cached_in"] == 500
    by_model = {r["model"]: r for r in summary["today"]}
    assert by_model["api:anthropic:claude"]["cached_in"] == 320
    assert by_model["api:gemini:flash"]["cached_in"] == 180
def test_lowercase_glossary_index_and_fts_update_guard(tmp_path):
    conn = db.connect(tmp_path / "idx.db")
    db.init(conn)

    indexes = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "ix_glossary_term_lower" in indexes
    plan = " ".join(
        r["detail"]
        for r in conn.execute("EXPLAIN QUERY PLAN SELECT * FROM glossary WHERE lower(term) = ?", ("shadowheart",))
    )
    assert "ix_glossary_term_lower" in plan

    trigger_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='units_au'"
    ).fetchone()["sql"]
    assert "old.source IS NOT new.source OR old.target IS NOT new.target" in trigger_sql

    conn.execute(
        "INSERT INTO units(uid, source, source_hash, kind, target) VALUES ('u1', 'Hello world', 'h1', 'dialogue', 'Γεια')"
    )
    conn.execute(
        "INSERT INTO units(uid, source, source_hash, kind, target) VALUES ('u2', 'Null target', 'h2', 'dialogue', NULL)"
    )
    assert [r[0] for r in conn.execute("SELECT rowid FROM units_fts WHERE units_fts MATCH 'Γεια'")] == [1]

    # No-op updates on target must not fire units_au (only 1 change, not 1 + 2 FTS writes).
    before = conn.total_changes
    conn.execute("UPDATE units SET target='Γεια' WHERE uid='u1'")
    assert conn.total_changes - before == 1

    before = conn.total_changes
    conn.execute("UPDATE units SET target=NULL WHERE uid='u2'")
    assert conn.total_changes - before == 1

    # Real target changes still fire units_au and keep FTS5 in sync.
    before = conn.total_changes
    conn.execute("UPDATE units SET target='Καλημέρα' WHERE uid='u1'")
    assert conn.total_changes - before > 1
    assert conn.execute("SELECT rowid FROM units_fts WHERE units_fts MATCH 'Γεια'").fetchall() == []
    assert [r[0] for r in conn.execute("SELECT rowid FROM units_fts WHERE units_fts MATCH ?", (db.fts_query("Καλημέρα", ("target",)),))] == [1]

    before = conn.total_changes
    conn.execute("UPDATE units SET target='Κείμενο' WHERE uid='u2'")
    assert conn.total_changes - before > 1
    assert [r[0] for r in conn.execute("SELECT rowid FROM units_fts WHERE units_fts MATCH ?", (db.fts_query("Κείμενο", ("target",)),))] == [2]

    # Running the migration step again is idempotent.
    db._indexes_and_fts_guard(conn)
    assert "ix_glossary_term_lower" in {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    conn.close()
