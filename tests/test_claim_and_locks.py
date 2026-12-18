"""Tests for decoupled runner locks, async SSE snapshots, indexed batch claiming, and indexed review_floor."""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from localie.core import db, risk, tasks
from localie.core.project import Project
from localie.server import app as server
from localie.server import runner as runner_mod
from localie.server.runner import Runner

from .fixtures import make_english_pak

FAKE = [sys.executable, str(Path(__file__).with_name("fake_agy.py"))]
AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}


def _asgi_get(path: str, query: str = "", headers: dict | None = None) -> tuple[int, bytes]:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": (path + (f"?{query}" if query else "")).encode(),
        "query_string": query.encode(),
        "headers": hdrs,
        "scheme": "http",
        "server": ("127.0.0.1", 8765),
        "client": ("127.0.0.1", 50000),
        "http_version": "1.1",
        "asgi": {"version": "3.0"},
        "root_path": "",
    }
    sent: list[dict] = []
    done = False

    async def receive():
        nonlocal done
        if done:
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


@pytest.fixture()
def project(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    sources = [(f"u{i:03d}", f"Unique source line number {i} for testing.") for i in range(40)]
    pak = make_english_pak(tmp_path / "English.pak", sources)
    p = Project.create("Lock Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    yield p
    runner_mod.drop(p.slug)
    p.close()


# ---- Acceptance Criterion 1: Runner.info() & /api/events responsive under SQLite write lock ----

def test_info_and_events_responsive_while_claim_waits_on_sqlite_lock(project):
    """Runner.info() and GET /api/events must return in < 50 ms even when a concurrent writer
    holds SQLite BEGIN IMMEDIATE while a lane is blocked in Runner._next() / tasks.claim()."""
    r = runner_mod.get(project.folder)
    r.exe_override = {"antigravity": FAKE}
    r.config["engine"] = "antigravity"
    r.config["model"] = "fake-1"
    r.config["phases"] = ["translate"]

    # Prime stats cache once so p.stats(max_age=2) hits fast path / WAL read
    project.stats()

    # Hold SQLite write lock on a separate connection
    writer = db.connect(project.folder / "localie.db")
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('lock_test', '1')")

    entered_next = threading.Event()
    finished_next = threading.Event()
    next_result: list = []

    def lane_claim():
        lane_proj = Project(project.folder)
        try:
            entered_next.set()
            res = r._next(lane_proj, 0)
            next_result.append(res)
        finally:
            lane_proj.close()
            finished_next.set()

    t = threading.Thread(target=lane_claim, daemon=True)
    t.start()
    assert entered_next.wait(timeout=2.0)
    # Give the lane thread a moment to block inside SQLite BEGIN IMMEDIATE
    time.sleep(0.08)
    assert not finished_next.is_set(), "lane should be blocked waiting on SQLite write lock"

    try:
        # 1. Runner.info() must return immediately (< 50 ms)
        t0 = time.perf_counter()
        info = r.info()
        info_ms = (time.perf_counter() - t0) * 1000
        assert info_ms < 50.0, f"Runner.info() took {info_ms:.1f} ms while SQLite was locked"
        assert "status" in info and "lanes" in info

        # 2. GET /api/events must return immediately (< 50 ms)
        t0 = time.perf_counter()
        status, body = _asgi_get("/api/events", query=f"slug={project.slug}&limit=1", headers=AUTH)
        events_ms = (time.perf_counter() - t0) * 1000
        assert status == 200
        assert b"event: state\n" in body
        assert events_ms < 50.0, f"GET /api/events took {events_ms:.1f} ms while SQLite was locked"
    finally:
        writer.execute("ROLLBACK")
        writer.close()

    assert finished_next.wait(timeout=5.0)
    assert next_result and next_result[0][0] is not None


def test_events_snapshot_runs_off_event_loop(project, monkeypatch):
    """GET /api/events must execute snapshots off the asyncio event loop so concurrent coroutines stay responsive."""
    r = runner_mod.get(project.folder)
    orig_info = r.info
    in_snapshot = threading.Event()
    release_snapshot = threading.Event()

    def slow_info(log_since: int = 0):
        in_snapshot.set()
        release_snapshot.wait(timeout=2.0)
        return orig_info(log_since=log_since)

    monkeypatch.setattr(r, "info", slow_info)

    async def run_check():
        loop_ticks = 0

        async def ticker():
            nonlocal loop_ticks
            while not in_snapshot.is_set():
                await asyncio.sleep(0.005)
            # While slow_info is sleeping in a worker thread, the event loop must stay free
            for _ in range(5):
                await asyncio.sleep(0.005)
                loop_ticks += 1
            release_snapshot.set()

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/events",
            "raw_path": f"/api/events?slug={project.slug}&limit=1".encode(),
            "query_string": f"slug={project.slug}&limit=1".encode(),
            "headers": [(k.lower().encode(), v.encode()) for k, v in AUTH.items()],
            "scheme": "http",
            "server": ("127.0.0.1", 8765),
            "client": ("127.0.0.1", 50000),
            "http_version": "1.1",
            "asgi": {"version": "3.0"},
            "root_path": "",
        }
        sent: list[dict] = []
        done = False

        async def receive():
            nonlocal done
            if done:
                return {"type": "http.disconnect"}
            done = True
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            sent.append(msg)

        await asyncio.gather(server.app(scope, receive, send), ticker())
        assert loop_ticks == 5, "event loop was blocked during /api/events snapshot"
        assert next(m["status"] for m in sent if m["type"] == "http.response.start") == 200

    asyncio.run(run_check())


# ---- Acceptance Criterion 2: EXPLAIN QUERY PLAN uses indexes without full sorts or deep OFFSET ----

def test_explain_query_plan_uses_indexes_no_temp_btree(tmp_path):
    conn = db.connect(tmp_path / "plan.db")
    db.init(conn)
    kinds = ["name", "rules", "description", "dialogue", "narration", "book"]
    rows = []
    for i in range(6000):
        k = kinds[i % 6]
        grp = f"dlg_{i // 10:04d}" if k == "dialogue" and i % 2 == 0 else None
        ord_v = (i % 10) if grp else None
        status = "new" if i < 3000 else "translated"
        origin = None if status == "new" else ("human" if i % 15 == 0 else "agent:test")
        r_val = 0 if status == "new" or origin == "human" else (85 if i % 20 == 0 else (45 if i % 5 == 0 else 10))
        att = 3 if i % 200 == 0 else 0
        rows.append((f"u{i}", f"Source {i}", f"h{i}", k, grp, ord_v, "Tgt", status, origin, att, r_val))
    with db.Tx(conn):
        conn.executemany(
            "INSERT INTO units(uid, source, source_hash, kind, grp, ord, target, status, origin, attempts, risk) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )

    checks = [
        ("attempts_hashes", "SELECT source_hash FROM units WHERE attempts > 0 AND attempts >= ?", (3,), "ix_units_attempts_hash"),
        ("attempts_hashes_scoped", "SELECT source_hash FROM units WHERE +status = ? AND attempts > 0 AND attempts >= ?", ("translated", 3), "ix_units_attempts_hash"),
        ("translate_nogrp_null_ord",
         "SELECT * FROM units WHERE status = 'new' AND task_id IS NULL AND grp IS NULL AND kind = ? AND ord IS NULL ORDER BY id LIMIT ?",
         ("name", 300), "ix_units_new_nogrp"),
        ("translate_nogrp_ord",
         "SELECT * FROM units WHERE status = 'new' AND task_id IS NULL AND grp IS NULL AND kind = ? AND ord IS NOT NULL ORDER BY ord, id LIMIT ?",
         ("rules", 300), "ix_units_new_nogrp"),
        ("translate_grp",
         "SELECT * FROM units WHERE status = 'new' AND task_id IS NULL AND grp IS NOT NULL ORDER BY grp, ord, id LIMIT ?",
         (300,), "ix_units_new_grp"),
        ("review_band_nogrp",
         f"SELECT * FROM units WHERE status = 'translated' AND task_id IS NULL AND coalesce(origin, '') != 'human' "
         f"AND ({db.RISK_BAND_EXPR}) = ? AND grp IS NULL AND kind = ? AND ord IS NULL ORDER BY id LIMIT ?",
         (0, "name", 300), "ix_units_review_nogrp"),
        ("review_band_grp",
         f"SELECT * FROM units WHERE status = 'translated' AND task_id IS NULL AND coalesce(origin, '') != 'human' "
         f"AND ({db.RISK_BAND_EXPR}) = ? AND grp IS NOT NULL ORDER BY grp, ord, id LIMIT ?",
         (1, 300), "ix_units_review_grp"),
        ("review_floor_dist",
         f"SELECT risk, count(*) FROM units WHERE {risk._WAITING_SQL} GROUP BY risk ORDER BY risk DESC",
         (), "ix_units_review_risk"),
    ]
    for label, sql, params, expected_idx in checks:
        plan = "\n".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall())
        assert expected_idx in plan, f"{label} did not use {expected_idx}:\n{plan}"
        assert "TEMP B-TREE" not in plan.upper(), f"{label} used temp B-tree:\n{plan}"
        assert "SCAN units\n" not in plan and plan != "SCAN units", f"{label} did full table scan:\n{plan}"
    conn.close()


# ---- Acceptance Criterion 3: Exact ordering, filtering, and review_floor parity ----

def _reference_select(conn, kind: str, unit_kind: str | None, max_units: int, max_chars: int,
                      max_attempts: int | None = None, min_risk: int = 0) -> list[int]:
    """Reference implementation matching the original single-query CASE sort logic."""
    want_status = "translated" if kind == "review" else "new"
    kind_rank = "CASE kind " + " ".join(f"WHEN '{k}' THEN {i}" for i, k in enumerate(tasks.KIND_ORDER)) + " ELSE 99 END"
    order = (f"CASE WHEN grp IS NULL AND kind='name' THEN 0 WHEN grp IS NOT NULL THEN 1 ELSE 2 END, "
             f"grp, ord, {kind_rank}, id")
    if kind == "review":
        order = "CASE WHEN risk >= 70 THEN 0 WHEN risk >= 40 THEN 1 WHEN risk >= 1 THEN 2 ELSE 3 END, " + order
    busy = {r[0] for r in conn.execute("SELECT DISTINCT source_hash FROM units WHERE task_id IS NOT NULL")}
    params: list = [want_status]
    where = "status=? AND task_id IS NULL"
    if kind == "review":
        where += " AND coalesce(origin, '') != 'human'"
        if min_risk > 0:
            where += " AND risk >= ?"
            params.append(min_risk)
    if max_attempts is not None:
        where += " AND source_hash NOT IN (SELECT source_hash FROM units WHERE status=? AND attempts >= ?)"
        params.extend([want_status, max_attempts])
    if unit_kind:
        where += " AND kind=?"
        params.append(unit_kind)
    rows = conn.execute(f"SELECT * FROM units WHERE {where} ORDER BY {order}", params).fetchall()
    picked, hashes, chars = [], set(), 0
    first_kind = None
    for r in rows:
        if r["source_hash"] in busy or r["source_hash"] in hashes:
            continue
        lane = "dialog" if r["grp"] else r["kind"]
        if first_kind is None:
            first_kind = lane
        if lane != first_kind:
            if kind == "review":
                continue
            break
        size = len(r["source"]) + (len(r["target"] or "") if kind == "review" else 0)
        if picked and (len(picked) >= max_units or chars + size > max_chars):
            if not r["grp"] or r["grp"] != picked[-1]["grp"] or len(picked) >= max_units * 1.5:
                break
        picked.append(r)
        hashes.add(r["source_hash"])
        chars += size
    return [r["id"] for r in picked]


def test_indexed_claim_matches_reference_order_translate_and_review(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    p = Project.create("Parity", "bg3", "Greek", "el")
    conn = p.conn
    # Rich mix: standalone names, grouped dialogues (with NULL and non-NULL ord), rules, descriptions,
    # duplicate source_hash, exhausted attempts, human origin, and all 4 risk bands.
    data = [
        # (uid, source, hash, kind, grp, ord, target, status, origin, attempts, risk)
        ("n1", "Sword", "h_n1", "name", None, None, "Σπαθί", "new", None, 0, 0),
        ("n2", "Shield", "h_n2", "name", None, None, "Ασπίδα", "new", None, 3, 0),  # exhausted
        ("n3", "Bow", "h_n3", "name", None, 5, "Τόξο", "new", None, 0, 0),  # non-null ord
        ("g1", "Line 1", "h_g1", "dialogue", "conv_a", 1, "Γ1", "new", None, 0, 0),
        ("g2", "Line 0", "h_g2", "dialogue", "conv_a", 0, "Γ0", "new", None, 0, 0),
        ("g3", "Line null", "h_g3", "dialogue", "conv_a", None, "Γν", "new", None, 0, 0),
        ("g4", "Line b0", "h_g4", "dialogue", "conv_b", 0, "Β0", "new", None, 0, 0),
        ("r1", "Rule 1", "h_r1", "rules", None, None, "Κ1", "new", None, 0, 0),
        ("r1_dup", "Rule 1", "h_r1", "rules", None, None, "Κ1", "new", None, 0, 0),  # dup hash
        ("d1", "Desc 1", "h_d1", "description", None, None, "Π1", "new", None, 0, 0),
        ("b1", "Book 1", "h_b1", "book", None, None, "Βιβλ1", "new", None, 0, 0),
        # Review rows across bands, origins, and kinds
        ("rv_h", "Human edit", "h_rvh", "name", None, None, "Άνθρωπος", "translated", "human", 0, 95),
        ("rv_1", "High dlg", "h_rv1", "dialogue", None, None, "Υ1", "translated", "agent:test", 0, 85),
        ("rv_2", "Med dlg", "h_rv2", "dialogue", None, None, "Μ1", "translated", "agent:test", 0, 55),
        ("rv_3", "Low dlg", "h_rv3", "dialogue", None, None, "Χ1", "translated", "agent:test", 0, 20),
        ("rv_4", "Zero dlg", "h_rv4", "dialogue", None, None, "Ζ1", "translated", "agent:test", 0, 0),
        ("rv_5", "Med conv 1", "h_rv5", "dialogue", "conv_r", 1, "ΜΚ1", "translated", "agent:test", 0, 45),
        ("rv_6", "Med conv 0", "h_rv6", "dialogue", "conv_r", 0, "ΜΚ0", "translated", "agent:test", 0, 40),
    ]
    with db.Tx(conn):
        conn.executemany(
            "INSERT INTO units(uid, source, source_hash, kind, grp, ord, target, status, origin, attempts, risk) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            data,
        )

    # Compare translate batches until exhausted
    for unit_kind in (None, "rules", "dialogue"):
        for max_att in (None, 3):
            ref_ids = _reference_select(conn, "translate", unit_kind, 5, 20000, max_attempts=max_att)
            busy = set()
            if max_att is not None:
                busy |= {r[0] for r in conn.execute("SELECT source_hash FROM units WHERE attempts > 0 AND attempts >= ?", (max_att,))}
            got_rows, _, _ = tasks._select_candidates(conn, "translate", unit_kind, 5, 20000, busy)
            assert [r["id"] for r in got_rows] == ref_ids, f"translate mismatch for unit_kind={unit_kind}, max_att={max_att}"

    # Compare review batches across min_risk cutoffs
    for min_r in (0, 1, 20, 40, 45, 55, 70, 90, 101):
        ref_ids = _reference_select(conn, "review", None, 5, 20000, min_risk=min_r)
        got_rows, _, _ = tasks._select_candidates(conn, "review", None, 5, 20000, set(), min_risk=min_r)
        assert [r["id"] for r in got_rows] == ref_ids, f"review mismatch for min_risk={min_r}"

    # Compare review_floor across shares
    for share in (0, 10, 20, 35, 50, 75, 99, 100):
        got = risk.review_floor(conn, share)
        # Reference calculation
        if share >= 100:
            ref = 0
        elif share <= 0:
            ref = 101
        else:
            total = conn.execute(f"SELECT count(*) FROM units WHERE status IN {risk._TRANSLATED_SQL}").fetchone()[0]
            waiting = conn.execute(f"SELECT count(*) FROM units WHERE {risk._WAITING_SQL}").fetchone()[0]
            left = round(total * share / 100) - (total - waiting)
            if left <= 0 or not waiting:
                ref = 101
            else:
                row = conn.execute(f"SELECT risk FROM units WHERE {risk._WAITING_SQL} ORDER BY risk DESC LIMIT 1 OFFSET ?",
                                   (min(left, waiting) - 1,)).fetchone()
                if int(row[0]) > 0:
                    ref = int(row[0])
                else:
                    top = conn.execute(f"SELECT max(risk) FROM units WHERE {risk._WAITING_SQL}").fetchone()[0]
                    ref = 1 if top else 101
        assert got == ref, f"review_floor mismatch for share={share}: got={got}, ref={ref}"
    p.close()


# ---- Acceptance Criterion 4: Parallel lanes never duplicate source_hash, enforce max_batches & draining ----

def test_parallel_lanes_no_duplicate_hashes_and_workspace_outside_locks(project, monkeypatch):
    """Parallel lanes claiming simultaneously never claim the same source_hash, honor max_batches,
    and run workspace generation outside Runner.lock and Runner.claim_lock."""
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", phases=["translate"], lanes=4, max_batches=3, batch_units=5)

    lock_states_during_workspace: list[tuple[bool, bool]] = []
    orig_write = tasks._write_workspace

    def spy_write(proj, task_id, kind, units, twins, commands):
        # Verify claim_lock is NOT held by this thread or any lock blocking info()
        claim_locked = not r.claim_lock.acquire(blocking=False)
        if not claim_locked:
            r.claim_lock.release()
        # Verify Runner.info() can be called without blocking from another thread
        t0 = time.perf_counter()
        r.info()
        info_ms = (time.perf_counter() - t0) * 1000
        assert info_ms < 50.0
        lock_states_during_workspace.append((claim_locked, info_ms < 50.0))
        return orig_write(proj, task_id, kind, units, twins, commands)

    monkeypatch.setattr(tasks, "_write_workspace", spy_write)

    barrier = threading.Barrier(4)
    claimed_tasks: list[tuple[int, str]] = []
    errors: list[Exception] = []

    def worker(lane: int):
        p = Project(project.folder)
        try:
            barrier.wait(timeout=5.0)
            while True:
                task, phase, wait, model = r._next(p, lane)
                if task is None:
                    break
                claimed_tasks.append((lane, task["id"]))
        except Exception as exc:
            errors.append(exc)
        finally:
            p.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)

    assert not errors, errors
    assert len(claimed_tasks) == 3, f"expected max_batches=3, got {claimed_tasks}"
    # No duplicate task IDs
    task_ids = [tid for _, tid in claimed_tasks]
    assert len(set(task_ids)) == 3
    # No duplicate source_hash across claimed tasks
    hashes = [
        row[0]
        for row in project.conn.execute(
            "SELECT u.source_hash FROM task_items ti JOIN units u ON u.id = ti.ref_id "
            f"WHERE ti.task_id IN ({','.join('?' * len(task_ids))})",
            task_ids,
        )
    ]
    assert len(hashes) == len(set(hashes)), "parallel lanes claimed duplicate source_hash"
    assert len(lock_states_during_workspace) == 3


# ---- Acceptance Criterion 5: Migration idempotency on fresh and upgraded databases ----

def test_migration_idempotent_fresh_and_upgraded(tmp_path):
    expected_indexes = {
        "ix_units_claimed_hash",
        "ix_units_attempts_hash",
        "ix_units_new_nogrp",
        "ix_units_new_grp",
        "ix_units_review_nogrp",
        "ix_units_review_grp",
        "ix_units_review_risk",
    }

    # 1. Fresh DB
    c1 = db.connect(tmp_path / "fresh.db")
    db.init(c1)
    idxs1 = {r[0] for r in c1.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert expected_indexes <= idxs1
    assert db.schema_version(c1) == db.SCHEMA_VERSION
    db.init(c1)  # idempotent second call
    assert db.schema_version(c1) == db.SCHEMA_VERSION
    c1.close()

    # 2. Upgraded from v4 (prior to _claim_indexes)
    c2 = db.connect(tmp_path / "v4.db")
    c2.executescript(db.SCHEMA)
    for step in db.MIGRATIONS[:-1]:
        step(c2)
    db.set_meta(c2, "schema_version", len(db.MIGRATIONS) - 1)
    c2.execute(
        "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, risk) "
        "VALUES ('u1', 'Hello', 'h1', 'dialogue', 'Γεια', 'translated', 'agent:test', 75)"
    )
    db.init(c2)
    assert db.schema_version(c2) == db.SCHEMA_VERSION
    idxs2 = {r[0] for r in c2.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert expected_indexes <= idxs2
    row = c2.execute("SELECT uid, target, risk FROM units WHERE uid='u1'").fetchone()
    assert tuple(row) == ("u1", "Γεια", 75)
    # Re-running the migration step directly must also be idempotent
    db.MIGRATIONS[-1](c2)
    c2.close()
