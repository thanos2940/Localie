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
    assert {"target_f", "status", "batch_id"} <= columns(conn, "history")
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
    assert {"target_f", "status", "batch_id"} <= columns(conn, "history")
    row = conn.execute("SELECT calls, tokens_in, tokens_out, cached_in, cost_usd FROM usage").fetchone()
    assert tuple(row) == (2, 1000, 200, 0, 0.0)


def test_add_usage_accumulates_cached_in_and_cost_usd(tmp_path):
    conn = db.connect(tmp_path / "u.db")
    db.init(conn)
    db.add_usage(conn, "api", "api:gemini:gemini-2.5-flash", calls=1, tokens_in=500, tokens_out=100, cached_in=200, cost_usd=0.0012)
    db.add_usage(conn, "api", "api:gemini:gemini-2.5-flash", calls=1, tokens_in=300, tokens_out=50, cached_in=400, cost_usd=0.0008)
    row = conn.execute(
        "SELECT calls, tokens_in, tokens_out, cached_in, cost_usd, unpriced_tokens FROM usage WHERE engine='api'"
    ).fetchone()
    assert row["calls"] == 2
    assert row["tokens_in"] == 800
    assert row["tokens_out"] == 150
    assert row["cached_in"] == 600
    assert row["cost_usd"] == pytest.approx(0.0020)
    assert row["unpriced_tokens"] == 0


def test_usage_unpriced_tokens_migration_and_accumulation(tmp_path):
    conn = db.connect(tmp_path / "pre_unpriced.db")
    conn.executescript(db.SCHEMA)
    for step in db.MIGRATIONS[:10]:
        step(conn)
    db.set_meta(conn, "schema_version", 10)
    conn.execute(
        "INSERT INTO usage(day, engine, model, calls, tokens_in, tokens_out, cached_in, cost_usd, saved) "
        "VALUES (date('now','localtime'), 'api', 'api:openai:deepseek-chat', 1, 500, 100, 0, 0.0, 5)"
    )
    assert "unpriced_tokens" not in columns(conn, "usage")

    db.init(conn)
    db.init(conn)  # idempotent
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert "unpriced_tokens" in columns(conn, "usage")
    row = conn.execute("SELECT unpriced_tokens FROM usage WHERE model='api:openai:deepseek-chat'").fetchone()
    assert row["unpriced_tokens"] == 0

    db.add_usage(conn, "api", "api:openai:deepseek-chat", calls=1, tokens_in=400, cached_in=100, tokens_out=50, unpriced_tokens=550)
    db.add_usage(conn, "api", "api:openai:deepseek-chat", calls=1, tokens_in=200, cached_in=0, tokens_out=50, unpriced_tokens=250)
    row2 = conn.execute("SELECT calls, unpriced_tokens FROM usage WHERE model='api:openai:deepseek-chat'").fetchone()
    assert row2["calls"] == 3
    assert row2["unpriced_tokens"] == 800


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


def test_dismissed_flags_target_clear_migration_and_trigger(tmp_path):
    conn = db.connect(tmp_path / "pre_dismiss_clear.db")
    try:
        conn.executescript(db.SCHEMA)
        for step in db.MIGRATIONS[:16]:
            step(conn)
        db.set_meta(conn, "schema_version", 16)

        stamp = db.now()
        with db.Tx(conn):
            conn.execute(
                "INSERT INTO units(uid, source, source_hash, kind, target, status) "
                "VALUES ('u_valid', 'Source 1', 'sh1', 'dialogue', 'Τρέχουσα μετάφραση', 'translated')"
            )
            conn.execute(
                "INSERT INTO units(uid, source, source_hash, kind, target, status) "
                "VALUES ('u_stale_hash', 'Source 2', 'sh2', 'dialogue', 'Νέα μετάφραση', 'translated')"
            )
            conn.execute(
                "INSERT INTO units(uid, source, source_hash, kind, target, status) "
                "VALUES ('u_new_status', 'Source 3', 'sh3', 'dialogue', 'Παλιά μετάφραση', 'new')"
            )
            u_valid = conn.execute("SELECT id FROM units WHERE uid='u_valid'").fetchone()[0]
            u_stale = conn.execute("SELECT id FROM units WHERE uid='u_stale_hash'").fetchone()[0]
            u_new = conn.execute("SELECT id FROM units WHERE uid='u_new_status'").fetchone()[0]

            # Valid dismissal (matches current target hash + translated status)
            conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (u_valid, "latin", db.target_hash("Τρέχουσα μετάφραση"), stamp),
            )
            # Stale dismissal (different target hash on translated unit)
            conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (u_stale, "glossary", db.target_hash("Παλιά μετάφραση"), stamp),
            )
            # Stale dismissal on non-translated unit
            conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (u_new, "latin", db.target_hash("Παλιά μετάφραση"), stamp),
            )
            # Orphan dismissal (missing unit)
            conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (999999, "latin", db.target_hash("ghost"), stamp),
            )

        # Upgrade pre-migration DB
        db.init(conn)
        assert db.schema_version(conn) == db.SCHEMA_VERSION
        db.init(conn)  # idempotent

        # Only the valid hash-matching dismissal survives migration cleanup
        rows = conn.execute("SELECT unit_id, code FROM dismissed_flags").fetchall()
        assert [(r["unit_id"], r["code"]) for r in rows] == [(u_valid, "latin")]

        # Trigger SQL includes old.target IS NOT new.target guard
        trigger_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='dismissed_flags_au_clear'"
        ).fetchone()["sql"]
        assert "old.target IS NOT new.target" in trigger_sql

        # No-op target update does not delete valid dismissal
        conn.execute("UPDATE units SET target='Τρέχουσα μετάφραση' WHERE id=?", (u_valid,))
        assert conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_valid,)).fetchone()[0] == 1

        # Whitespace-only target change preserves identical target_hash dismissal
        conn.execute("UPDATE units SET target='  Τρέχουσα μετάφραση  ' WHERE id=?", (u_valid,))
        assert conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_valid,)).fetchone()[0] == 1

        # Real non-null target rewrite deletes stale dismissal immediately
        conn.execute("UPDATE units SET target='Άλλη μετάφραση' WHERE id=?", (u_valid,))
        assert conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_valid,)).fetchone()[0] == 0

        # Reverting back to the previous target does not reactivate the old dismissal
        conn.execute("UPDATE units SET target='Τρέχουσα μετάφραση' WHERE id=?", (u_valid,))
        assert conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_valid,)).fetchone()[0] == 0
    finally:
        conn.close()


def test_unit_stats_migration_idempotency_and_triggers(tmp_path):
    # Empty database seeds unit_stats_meta(id=1, unique_left=0)
    empty = db.connect(tmp_path / "empty_stats.db")
    try:
        db.init(empty)
        assert empty.execute("SELECT unique_left FROM unit_stats_meta WHERE id = 1").fetchone()[0] == 0
        assert empty.execute("SELECT count(*) FROM unit_stats").fetchone()[0] == 0
        assert empty.execute("SELECT count(*) FROM unit_pending_hashes").fetchone()[0] == 0
    finally:
        empty.close()

    # Pre-v23 database migration and idempotency
    conn = db.connect(tmp_path / "pre_stats.db")
    try:
        conn.executescript(db.SCHEMA)
        pre_version = len(db.MIGRATIONS) - 1
        for step in db.MIGRATIONS[:pre_version]:
            step(conn)
        db.set_meta(conn, "schema_version", pre_version)

        with db.Tx(conn):
            conn.executemany(
                "INSERT INTO units(uid, source, source_hash, kind, status, flags, attempts) VALUES (?,?,?,?,?,?,?)",
                [
                    ("u1", "Hello brave world", "h1", "dialogue", "new", None, 0),
                    ("u2", "Hello brave world", "h1", "dialogue", "claimed", "[]", db.STUCK_AFTER - 1),
                    ("u3", "Stuck line", "h2", "dialogue", "new", '[{"code":"length"}]', db.STUCK_AFTER),
                    ("u4", "Legacy string flags", "h3", "name", "new", '["legacy_flag"]', 0),
                    ("u5", "Translated text", "h4", "name", "translated", '[{"code":"tag"},{"code":"latin"}]', db.STUCK_AFTER),
                    ("u6", "Skip dev", "h5", "dev", "skip", None, 0),
                    ("u7", "Obsolete row", "h6", "dialogue", "obsolete", '[{"code":"old"}]', db.STUCK_AFTER + 2),
                ],
            )

        def _check_parity():
            expected_stats = {
                (r[0], r[1]): (r[2], r[3], r[4], r[5], r[6])
                for r in conn.execute(
                    "SELECT kind, status, count(*), sum(length(source)), "
                    "sum(CASE WHEN status NOT IN ('skip','obsolete') "
                    "THEN length(source) - length(replace(source, ' ', '')) + 1 ELSE 0 END), "
                    "sum(CASE WHEN id IN (SELECT unit_id FROM unit_flags) THEN 1 ELSE 0 END), "
                    f"sum(CASE WHEN status = 'new' AND attempts >= {db.STUCK_AFTER} THEN 1 ELSE 0 END) "
                    "FROM units GROUP BY kind, status"
                )
            }
            actual_stats = {
                (r[0], r[1]): (r[2], r[3], r[4], r[5], r[6])
                for r in conn.execute("SELECT kind, status, n, chars, words, flagged, stuck FROM unit_stats")
            }
            assert actual_stats == expected_stats
            assert all(v[0] > 0 for v in actual_stats.values())

            expected_pending = {
                r[0]: r[1]
                for r in conn.execute(
                    "SELECT source_hash, count(*) FROM units WHERE status IN ('new','claimed') GROUP BY source_hash"
                )
            }
            actual_pending = {
                r[0]: r[1] for r in conn.execute("SELECT source_hash, n FROM unit_pending_hashes")
            }
            assert actual_pending == expected_pending
            assert all(v > 0 for v in actual_pending.values())
            unique_left = conn.execute("SELECT unique_left FROM unit_stats_meta WHERE id = 1").fetchone()[0]
            assert unique_left == len(expected_pending)

        db.init(conn)
        assert db.schema_version(conn) == db.SCHEMA_VERSION
        _check_parity()

        # Idempotent re-run
        db.init(conn)
        db._unit_stats(conn)
        _check_parity()

        # Target-only update must not fire stats triggers (only 1 change + FTS)
        conn.execute("UPDATE units SET target='Γεια' WHERE uid='u1'")
        before = conn.total_changes
        conn.execute("UPDATE units SET target='Γεια' WHERE uid='u1'")
        assert conn.total_changes - before == 1
        _check_parity()

        # Mutations: status, kind, source, source_hash, flags, attempts, and delete
        conn.execute("UPDATE units SET status='claimed' WHERE uid='u1'")
        _check_parity()
        conn.execute("UPDATE units SET status='translated' WHERE uid='u1'")
        _check_parity()
        conn.execute("UPDATE units SET status='translated' WHERE uid='u2'")
        _check_parity()
        conn.execute("UPDATE units SET status='new', source='Updated text here', source_hash='h_new' WHERE uid='u2'")
        _check_parity()
        conn.execute("UPDATE units SET source='Changed again', source_hash='h_new2' WHERE uid='u2'")
        _check_parity()
        conn.execute("UPDATE units SET kind='description', flags='[{\"code\":\"markup\"}]', attempts=? WHERE uid='u4'", (db.STUCK_AFTER,))
        _check_parity()
        conn.execute("UPDATE units SET attempts=? WHERE uid='u3'", (db.STUCK_AFTER - 1,))
        _check_parity()
        conn.execute("UPDATE units SET flags='[\"legacy_only\"]' WHERE uid='u4'")
        _check_parity()
        conn.execute("DELETE FROM units WHERE uid IN ('u6', 'u7', 'u4')")
        _check_parity()
        conn.execute("DELETE FROM units")
        _check_parity()
        assert conn.execute("SELECT unique_left FROM unit_stats_meta WHERE id = 1").fetchone()[0] == 0
    finally:
        conn.close()


def test_section_covering_index_migration_and_query_plan(tmp_path):
    from localie.core.project import SKIP_KINDS

    conn = db.connect(tmp_path / "sec_idx.db")
    try:
        conn.executescript(db.SCHEMA)
        pre_ver = db.MIGRATIONS.index(db._section_covering_index)
        for step in db.MIGRATIONS[:pre_ver]:
            step(conn)
        db.set_meta(conn, "schema_version", pre_ver)
        assert "ix_units_section_cov" not in {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }

        db.init(conn)
        db.init(conn)  # idempotent
        assert db.schema_version(conn) == db.SCHEMA_VERSION
        indexes = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "ix_units_section_cov" in indexes

        skip_ph = ",".join("?" * len(SKIP_KINDS))
        count_plan = " ".join(
            r["detail"]
            for r in conn.execute(
                f"EXPLAIN QUERY PLAN SELECT ({db.SECTION_KEY_EXPR}) AS section, "
                f"COUNT(*) AS total, "
                f"SUM(CASE WHEN status = 'skip' THEN 1 ELSE 0 END) AS skipped, "
                f"SUM(CASE WHEN status IN ('new', 'claimed') THEN 1 ELSE 0 END) AS todo "
                f"FROM units "
                f"WHERE status != 'obsolete' AND kind NOT IN ({skip_ph}) "
                f"GROUP BY ({db.SECTION_KEY_EXPR}) "
                f"HAVING COUNT(*) >= ? ORDER BY total DESC, section ASC LIMIT ?",
                (*SKIP_KINDS, 5, 400),
            )
        )
        assert "COVERING INDEX ix_units_section_cov" in count_plan

        skip_plan = " ".join(
            r["detail"]
            for r in conn.execute(
                f"EXPLAIN QUERY PLAN SELECT id FROM units "
                f"WHERE status != 'obsolete' "
                f"AND ({db.SECTION_KEY_EXPR}) IN (?, ?) "
                f"AND status = ? AND kind NOT IN ({skip_ph}) AND task_id IS NULL",
                ("grp_a", "file:r01", "new", *SKIP_KINDS),
            )
        )
        assert "COVERING INDEX ix_units_section_cov" in skip_plan
    finally:
        conn.close()


