"""Tests for the normalized trigger-maintained unit_flags lookup table."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from localie.core import db, gamefolder, markup, project as proj_mod, qa, tasks
from localie.server import app as server, runner


def _call(method: str, path: str, query: str = "", headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": method,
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
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}


def _make_project(tmp_path: Path, monkeypatch, strings: dict[str, str]):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text(json.dumps(strings), encoding="utf-8")

    res = gamefolder.create_project(
        name="Flags Test",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "path": "strings.json",
            "format": "json",
            "language": "en",
            "install": "replace",
            "strings": len(strings),
        }],
        title="Flags Test",
        engine={"id": "unknown", "name": "Unknown"},
    )
    return res["slug"]


def _unit_flags_rows(conn) -> set[tuple[int, str]]:
    return {(r[0], r[1]) for r in conn.execute("SELECT unit_id, code FROM unit_flags")}


def _plan_lines(conn, sql: str, params=()) -> list[str]:
    return [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]


def test_migration_creates_schema_backfills_and_is_idempotent(tmp_path):
    conn = db.connect(tmp_path / "legacy.db")
    try:
        conn.executescript(db.SCHEMA)
        # Apply all migrations prior to _unit_flags
        for step in db.MIGRATIONS[:-1]:
            step(conn)
        db.set_meta(conn, "schema_version", len(db.MIGRATIONS) - 1)

        # Seed rows before migration: normal JSON, compact JSON, duplicate codes, empty, NULL, malformed JSON, non-array
        cur = conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, flags) VALUES ('u1', 'a', 'h1', 'dialogue', ?)",
            (json.dumps([{"code": "length", "msg": "x"}, {"code": "length", "msg": "y"}, {"code": "markup", "msg": "z"}]),),
        )
        u1 = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, flags) VALUES ('u2', 'b', 'h2', 'dialogue', ?)",
            (json.dumps([{"code": "shifted", "msg": "s"}], separators=(",", ":")),),
        )
        u2 = cur.lastrowid
        conn.execute("INSERT INTO units(uid, source, source_hash, kind, flags) VALUES ('u3', 'c', 'h3', 'dialogue', '[]')")
        conn.execute("INSERT INTO units(uid, source, source_hash, kind, flags) VALUES ('u4', 'd', 'h4', 'dialogue', NULL)")
        conn.execute("INSERT INTO units(uid, source, source_hash, kind, flags) VALUES ('u5', 'e', 'h5', 'dialogue', 'not json')")
        conn.execute("INSERT INTO units(uid, source, source_hash, kind, flags) VALUES ('u6', 'f', 'h6', 'dialogue', '{}')")

        # Upgrade via db.init()
        db.init(conn)
        assert db.schema_version(conn) == db.SCHEMA_VERSION

        # Verify table, primary key (code, unit_id), secondary index (unit_id), and triggers exist
        pk_cols = [
            r["name"]
            for r in sorted(
                (r for r in conn.execute("PRAGMA table_info(unit_flags)") if r["pk"] > 0),
                key=lambda r: r["pk"],
            )
        ]
        assert pk_cols == ["code", "unit_id"]

        indexes = {r["name"] for r in conn.execute("PRAGMA index_list(unit_flags)")}
        assert "ix_unit_flags_unit" in indexes
        ix_cols = [r["name"] for r in conn.execute("PRAGMA index_info(ix_unit_flags_unit)")]
        assert ix_cols == ["unit_id"]

        triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='units'")}
        assert {"units_flags_ai", "units_flags_ad", "units_flags_bu_del", "units_flags_au_ins"} <= triggers

        expected = {(u1, "length"), (u1, "markup"), (u2, "shifted")}
        assert _unit_flags_rows(conn) == expected

        # Re-running migration step directly and db.init() is idempotent
        db._unit_flags(conn)
        db.init(conn)
        assert _unit_flags_rows(conn) == expected
    finally:
        conn.close()


def test_triggers_handle_insert_update_delete_and_malformed_json(tmp_path):
    conn = db.connect(tmp_path / "trig.db")
    try:
        db.init(conn)

        # Insert valid, compact, duplicate codes, and malformed JSON
        u1 = conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, flags) VALUES ('u1', 'a', 'h1', 'dialogue', ?)",
            (json.dumps([{"code": "length"}, {"code": "length"}, {"code": "markup"}]),),
        ).lastrowid
        u2 = conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, flags) VALUES ('u2', 'b', 'h2', 'dialogue', 'not json')"
        ).lastrowid
        u3 = conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, flags) VALUES ('u3', 'c', 'h3', 'dialogue', '{}')"
        ).lastrowid
        assert _unit_flags_rows(conn) == {(u1, "length"), (u1, "markup")}

        # Update u1 to different flags
        conn.execute("UPDATE units SET flags=? WHERE id=?", (json.dumps([{"code": "shifted"}]), u1))
        assert _unit_flags_rows(conn) == {(u1, "shifted")}

        # Update u1 to malformed JSON clears its unit_flags without raising
        conn.execute("UPDATE units SET flags='not json' WHERE id=?", (u1,))
        assert _unit_flags_rows(conn) == set()

        # Update u2 from malformed JSON to valid JSON
        conn.execute(
            "UPDATE units SET flags=? WHERE id=?",
            (json.dumps([{"code": "format"}], separators=(",", ":")), u2),
        )
        assert _unit_flags_rows(conn) == {(u2, "format")}

        # Update u3 to array containing non-object or missing code entries
        conn.execute("UPDATE units SET flags=? WHERE id=?", (json.dumps(["x", {}, {"code": ""}, {"code": "kept"}]), u3))
        assert _unit_flags_rows(conn) == {(u2, "format"), (u3, "kept")}

        # Update u2 to NULL and u3 to []
        conn.execute("UPDATE units SET flags=NULL WHERE id=?", (u2,))
        conn.execute("UPDATE units SET flags='[]' WHERE id=?", (u3,))
        assert _unit_flags_rows(conn) == set()

        # Re-flag u1 then delete the unit row
        conn.execute("UPDATE units SET flags=? WHERE id=?", (json.dumps([{"code": "empty"}]), u1))
        assert _unit_flags_rows(conn) == {(u1, "empty")}
        conn.execute("DELETE FROM units WHERE id=?", (u1,))
        assert _unit_flags_rows(conn) == set()
    finally:
        conn.close()


def test_explain_query_plan_uses_unit_flags_indexes(tmp_path):
    conn = db.connect(tmp_path / "plan.db")
    try:
        db.init(conn)

        plans = [
            _plan_lines(
                conn,
                "SELECT count(*) FROM units WHERE status != 'obsolete' AND id IN (SELECT unit_id FROM unit_flags WHERE code = ?)",
                ("length",),
            ),
            _plan_lines(
                conn,
                "SELECT id, uid, kind, status, source, target, ref, flags, origin, task_id, risk "
                "FROM units WHERE status != 'obsolete' AND id IN (SELECT unit_id FROM unit_flags WHERE code = ?) "
                "ORDER BY id LIMIT 50 OFFSET 0",
                ("length",),
            ),
            _plan_lines(
                conn,
                "SELECT count(*) FROM units WHERE status != 'obsolete' AND id IN (SELECT unit_id FROM unit_flags)",
            ),
            _plan_lines(
                conn,
                "SELECT id, uid, kind, status, source, target, ref, flags, origin, task_id, risk "
                "FROM units WHERE status != 'obsolete' AND id IN (SELECT unit_id FROM unit_flags) "
                "ORDER BY id LIMIT 50 OFFSET 0",
            ),
            _plan_lines(
                conn,
                "SELECT DISTINCT unit_id FROM unit_flags WHERE code IN (?, ?)",
                ("shifted", "markup"),
            ),
            _plan_lines(
                conn,
                "SELECT count(DISTINCT unit_id) FROM unit_flags",
            ),
        ]
        for lines in plans:
            joined = " | ".join(lines)
            assert "unit_flags" in joined, f"Expected unit_flags in query plan: {joined}"
            assert "SCAN units" not in joined, f"Unexpected full table scan on units: {joined}"
    finally:
        conn.close()


def test_compact_vs_default_json_and_api_obsolete_filtering(tmp_path, monkeypatch):
    slug = _make_project(tmp_path, monkeypatch, {
        "k1": "First line.",
        "k2": "Second line.",
        "k3": "Third line.",
        "k4": "Fourth line.",
    })
    try:
        with server.opened(slug) as p:
            rows = p.conn.execute("SELECT id, uid FROM units ORDER BY id").fetchall()
            u1, u2, u3, u4 = [r["id"] for r in rows]
            # u1 uses default json.dumps spacing; u2 uses compact JSON; u3 is obsolete with flag; u4 is unflagged
            p.conn.execute(
                "UPDATE units SET status='translated', target='Πρώτη.', origin='agent:test', flags=? WHERE id=?",
                (json.dumps([markup.issue(markup.WARNING, "length", "too long"),
                             markup.issue(markup.ERROR, "markup", "bad tag")]), u1),
            )
            p.conn.execute(
                "UPDATE units SET status='translated', target='Δεύτερη.', origin='agent:test', flags=? WHERE id=?",
                (json.dumps([markup.issue(markup.WARNING, "length", "too long")], separators=(",", ":")), u2),
            )
            p.conn.execute(
                "UPDATE units SET status='obsolete', target='Τρίτη.', origin='agent:test', flags=? WHERE id=?",
                (json.dumps([markup.issue(markup.WARNING, "length", "too long")], separators=(",", ":")), u3),
            )
            assert p.stats()["flagged"] == 3

        # Filter by code=length returns u1 and u2 (excluding obsolete u3) with full flags payload
        status, body = _call("GET", f"/api/p/{slug}/units", query="code=length", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["total"] == 2
        assert [r["id"] for r in data["rows"]] == [u1, u2]
        assert [f["code"] for f in data["rows"][0]["flags"]] == ["length", "markup"]
        assert [f["code"] for f in data["rows"][1]["flags"]] == ["length"]

        # Filter by flagged=1 returns u1 and u2 (excluding obsolete u3 and unflagged u4)
        status, body = _call("GET", f"/api/p/{slug}/units", query="flagged=1", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["total"] == 2
        assert [r["id"] for r in data["rows"]] == [u1, u2]

        # Filter by flagged=1&code=markup returns only u1
        status, body = _call("GET", f"/api/p/{slug}/units", query="flagged=1&code=markup", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["total"] == 1
        assert [r["id"] for r in data["rows"]] == [u1]
    finally:
        runner.drop(slug)


def test_sync_across_qa_save_unit_submit_and_gamefolder(tmp_path, monkeypatch):
    slug = _make_project(tmp_path, monkeypatch, {
        "k1": "Hello world!",
        "k2": "Goodbye {0}!",
        "k3": "Stay safe.",
    })
    try:
        with server.opened(slug) as p:
            # 1. tasks.submit() writes flags (warnings) and triggers keep unit_flags in sync
            info = tasks.claim(p)
            manifest = tasks._manifest(Path(info["path"]))
            sources = manifest["sources"]
            # Translate k1 with a length warning and k2/k3 cleanly
            lines = {}
            for n_str, src in sources.items():
                n = int(n_str)
                if "Hello" in src:
                    # Extra long translation to trigger length warning without blocking errors
                    lines[n] = {"text": "Γεια σου κόσμε! " * 12}
                elif "Goodbye" in src:
                    lines[n] = {"text": "Αντίο {0}!"}
                else:
                    lines[n] = {"text": "Μείνε ασφαλής."}
            tasks.apply_lines(info["path"], "translate", lines)
            tasks.submit(p, info["id"])

            u1 = p.conn.execute("SELECT id, uid, flags FROM units WHERE source='Hello world!'").fetchone()
            u2 = p.conn.execute("SELECT id, uid, flags FROM units WHERE source='Goodbye {0}!'").fetchone()
            assert u1["flags"] is not None
            assert any(f["code"] == "length" for f in json.loads(u1["flags"]))
            assert (u1["id"], "length") in _unit_flags_rows(p.conn)
            assert p.stats()["flagged"] >= 1

            # 2. gamefolder._flag_not_stored() adds 'format' flag
            gamefolder._flag_not_stored(p, {u2["uid"]: "bad"})
            assert (u2["id"], "format") in _unit_flags_rows(p.conn)

            # 3. qa.run() recomputes flags and syncs unit_flags
            # Drop the {0} placeholder on u2 so qa.run() flags it with 'markup'
            p.conn.execute("UPDATE units SET target='Αντίο!' WHERE id=?", (u2["id"],))
            qa.run(p)
            assert (u2["id"], "markup") in _unit_flags_rows(p.conn)

            # 4. qa.send_back() requeues u2 and clears its unit_flags
            res = qa.send_back(p, ["markup"])
            assert res["count"] == 1
            assert not any(uid == u2["id"] for uid, _ in _unit_flags_rows(p.conn))

        # 5. save_unit() via PUT /api/p/{slug}/units/{id} updates and clears unit_flags
        status, body = _call(
            "PUT",
            f"/api/p/{slug}/units/{u1['id']}",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"target": "Γεια σου κόσμε!"}).encode("utf-8"),
        )
        assert status == 200
        assert json.loads(body)["ok"] is True

        with server.opened(slug) as p:
            assert not any(uid == u1["id"] for uid, _ in _unit_flags_rows(p.conn))
            assert p.stats()["flagged"] == 0
    finally:
        runner.drop(slug)
