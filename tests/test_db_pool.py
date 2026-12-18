"""Tests for SQLite connection pooling, lazy schema init, tuned pragmas, and pool draining."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from localie.core import db, gamefolder, project as proj_mod
from localie.server import app as server
from localie.server import runner


@pytest.fixture(autouse=True)
def _clean_pools():
    db.close_all_pools()
    yield
    db.close_all_pools()


def test_connect_sets_tuned_pragmas(tmp_path: Path):
    conn = db.connect(tmp_path / "pragmas.db")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -65536
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
        mmap_val = conn.execute("PRAGMA mmap_size").fetchone()[0]
        assert isinstance(mmap_val, int) and mmap_val >= 0
    finally:
        conn.close()


def test_connect_ignores_mmap_size_error(tmp_path: Path, monkeypatch):
    real_connect = sqlite3.connect

    class _NoMmapConn(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if isinstance(sql, str) and "mmap_size" in sql.lower():
                raise sqlite3.OperationalError("mmap not supported")
            return super().execute(sql, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: real_connect(*a, factory=_NoMmapConn, **kw))
    conn = db.connect(tmp_path / "nommap.db")
    try:
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -65536
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2
    finally:
        conn.close()


def test_init_and_acquire_skip_ddl_when_already_initialized(tmp_path: Path):
    db_path = tmp_path / "lazy.db"
    # First checkout initializes the schema
    with db.pooled(db_path) as conn:
        assert db.schema_version(conn) == db.SCHEMA_VERSION

    # Direct db.init() on a fresh connection runs zero CREATE statements
    raw = db.connect(db_path)
    try:
        traced: list[str] = []
        raw.set_trace_callback(traced.append)
        db.init(raw)
        ddl = [s for s in traced if any(k in s.upper() for k in ("CREATE TABLE", "CREATE INDEX", "CREATE TRIGGER"))]
        assert ddl == []
    finally:
        raw.close()

    # Subsequent pooled checkout runs zero SQL statements at all during acquire()
    with db.pooled(db_path) as conn:
        traced_pool: list[str] = []
        conn.set_trace_callback(traced_pool.append)
    with db.pooled(db_path) as conn2:
        conn2.set_trace_callback(None)
        assert conn2 is conn
        assert traced_pool == []


def test_pool_reuses_handle_and_caps_idle_connections(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "cap.db"
    monkeypatch.setattr(db, "POOL_MAX_IDLE", 2)

    # Check out 4 concurrent connections
    conns = [db.acquire(db_path) for _ in range(4)]
    assert len({id(c) for c in conns}) == 4

    # Release all 4; only 2 should stay idle, the other 2 must be closed
    for c in conns:
        db.release(c)

    key = str(db_path.resolve())
    assert len(db._POOLS[key]) == 2
    # The first two released were kept; the last two exceeded cap and were closed
    for overflow in conns[2:]:
        with pytest.raises(sqlite3.ProgrammingError):
            overflow.execute("SELECT 1")

    # Next checkout reuses one of the warm idle handles (LIFO)
    reused = db.acquire(db_path)
    assert reused is conns[1]
    db.release(reused)


def test_pool_evicts_expired_idle_connections(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "ttl.db"
    monkeypatch.setattr(db, "POOL_IDLE_TTL", 0.05)

    c1 = db.acquire(db_path)
    db.release(c1)
    time.sleep(0.08)

    c2 = db.acquire(db_path)
    assert c2 is not c1
    with pytest.raises(sqlite3.ProgrammingError):
        c1.execute("SELECT 1")
    db.release(c2)


def test_release_rolls_back_uncommitted_transaction_and_discards_broken(tmp_path: Path):
    db_path = tmp_path / "tx.db"
    with db.pooled(db_path) as conn:
        conn.execute("INSERT INTO meta(key, value) VALUES ('k', '\"v\"')")

    # Simulate an uncommitted transaction left open when returning to the pool
    c = db.acquire(db_path)
    c.execute("BEGIN IMMEDIATE")
    c.execute("UPDATE meta SET value = '\"dirty\"' WHERE key = 'k'")
    assert c.in_transaction
    db.release(c)

    # Next borrower gets the same handle cleanly with no open transaction and rolled-back state
    c2 = db.acquire(db_path)
    assert c2 is c
    assert not c2.in_transaction
    assert db.get_meta(c2, "k") == "v"

    # Simulate a broken/closed connection returned to the pool
    c2.close()
    db.release(c2)

    # Pool must discard the broken handle and open a fresh working one
    c3 = db.acquire(db_path)
    assert c3 is not c2
    assert db.get_meta(c3, "k") == "v"
    db.release(c3)


def test_bulk_import_restores_units_ai_trigger(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)

    p = proj_mod.Project.create("Bulk Test", "bg3", "Greek", "el")
    try:
        # Prepare >5000 synthetic entries to trigger bulk import path
        entries = [SimpleNamespace(uid=f"u{i}", version=1, text=f"Hero line number {i}") for i in range(5005)]
        monkeypatch.setattr(p.adapter, "extract", lambda path: entries)

        # Ensure schema is already at current version before bulk import
        assert db.schema_version(p.conn) == db.SCHEMA_VERSION

        res = p.import_source(path="dummy.pak")
        assert res["added"] == 5005

        # units_ai trigger must have been restored
        trig = p.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name='units_ai'"
        ).fetchone()
        assert trig is not None

        # Inserting a new unit must automatically update units_fts via units_ai
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, status, updated_at) "
                "VALUES ('u_extra', 1, 'UniquePhoenixToken', 'hash123', 'dialogue', 'new', '2026-01-01')"
            )
        hits = p.conn.execute(
            "SELECT count(*) FROM units_fts WHERE units_fts MATCH 'UniquePhoenixToken'"
        ).fetchone()[0]
        assert hits == 1
    finally:
        p.close()


def test_runner_and_opened_reuse_pooled_connection(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    p = proj_mod.Project.create("Pool Reuse", "bg3", "Greek", "el")
    slug = p.slug
    first_conn = p.conn
    p.close()

    # opened() reuses the pooled connection
    with server.opened(slug) as p2:
        assert p2.conn is first_conn
        assert not p2.conn.in_transaction

    # Runner._load(), _save(), _usage() reuse the pooled connection and leave no open transactions
    r = runner.Runner(projects_dir / slug)
    r._save()
    r._usage("claude", "sonnet", calls=1, saved=5)
    with r._conn() as rc:
        assert rc is first_conn
        assert not rc.in_transaction
        row = rc.execute("SELECT calls, saved FROM usage WHERE engine='claude' AND model='sonnet'").fetchone()
        assert tuple(row) == (1, 5)


def test_delete_project_drains_pool_and_closes_inflight(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    p = proj_mod.Project.create("Delete Drain", "bg3", "Greek", "el")
    folder = p.folder
    db_path = folder / "localie.db"
    idle_conn = p.conn
    p.close()  # returned to idle pool

    # Also hold an in-flight connection when close_pool is called
    inflight = db.acquire(db_path)
    # Put another one into idle
    extra = db.acquire(db_path)
    db.release(extra)
    assert str(db_path.resolve()) in db._POOLS

    # Release inflight after drain to verify stale-generation connections are closed, not re-pooled
    closed = db.close_pool(db_path)
    assert closed == 1
    with pytest.raises(sqlite3.ProgrammingError):
        extra.execute("SELECT 1")

    db.release(inflight)
    assert str(db_path.resolve()) not in db._POOLS
    with pytest.raises(sqlite3.ProgrammingError):
        inflight.execute("SELECT 1")

    # Now re-open and delete via delete_project()
    with server.opened(p.slug) as p2:
        c_del = p2.conn
        c_del.execute("SELECT 1").fetchone()
    proj_mod.delete_project(folder)
    assert not folder.exists()
    assert str(db_path.resolve()) not in db._POOLS
    assert str(db_path.resolve()) not in db._INITIALIZED
    with pytest.raises(sqlite3.ProgrammingError):
        c_del.execute("SELECT 1")


def test_lifespan_shutdown_drains_all_pools(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runner, "autostart", lambda: [])
    monkeypatch.setattr(runner, "stop_all", lambda: None)

    db_path = tmp_path / "life.db"
    with db.pooled(db_path) as conn:
        conn.execute("SELECT 1").fetchone()
    assert str(db_path.resolve()) in db._POOLS

    async def _run_lifespan():
        async with server.lifespan(server.app):
            pass

    asyncio.run(_run_lifespan())
    assert db._POOLS == {}
    assert db._INITIALIZED == set()
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_pool_thread_safety(tmp_path: Path):
    db_path = tmp_path / "threads.db"
    with db.pooled(db_path) as conn:
        db.set_meta(conn, "counter", 0)

    errors: list[Exception] = []

    def worker(tid: int):
        try:
            for i in range(25):
                with db.pooled(db_path) as c:
                    c.execute("SELECT value FROM meta WHERE key='counter'").fetchone()
                    if i % 5 == 0:
                        with db.Tx(c):
                            db.set_meta(c, f"t{tid}", i)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    key = str(db_path.resolve())
    assert len(db._POOLS.get(key, ())) <= db.POOL_MAX_IDLE


def test_set_meta_schema_version_invalidates_initialized_cache(tmp_path: Path):
    db_path = tmp_path / "future.db"
    conn = db.connect(db_path)
    try:
        db.init(conn)
        assert str(db_path.resolve()) in db._INITIALIZED
        db.set_meta(conn, "schema_version", db.SCHEMA_VERSION + 5)
        assert str(db_path.resolve()) not in db._INITIALIZED
    finally:
        conn.close()

    with pytest.raises(db.SchemaError, match="newer Localie"):
        with db.pooled(db_path):
            pass

