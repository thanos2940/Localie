"""Tests for GUI backend endpoints: default model, live models, project delete/restore, and SSE events."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from localie.core import gamefolder, project as proj_mod
from localie.server import app as server
from localie.server import runner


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


def _make_generic_project(tmp_path: Path, monkeypatch, name: str = "Test Game", model: str = "gemini-3.8-flash-low"):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    loc_file = game_dir / "strings.json"
    loc_file.write_text('{"hello": "Hello world"}', encoding="utf-8")

    resources = [{
        "path": "strings.json",
        "format": "json",
        "language": "en",
        "install": "replace",
        "strings": 1,
    }]
    res = gamefolder.create_project(
        name=name,
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=resources,
        title=name,
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res["slug"]
    with server.opened(slug) as p:
        p.update_settings({"antigravity_model": model})
    return slug, projects_dir / slug, game_dir, loc_file


def test_default_antigravity_model():
    assert proj_mod.DEFAULT_SETTINGS["antigravity_model"] == "gemini-4-hydrogen-low"
    assert "gemini-3.8-flash-low" in proj_mod.LEGACY_ANTIGRAVITY_MODELS
    assert "gemini-hydrogen-low" in proj_mod.LEGACY_ANTIGRAVITY_MODELS


def test_antigravity_models_parsing_and_cache(monkeypatch):
    monkeypatch.setattr(runner, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner, "engine_command", lambda eng: ["agy"] if eng == "antigravity" else None)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
                "claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)\n"
                "\n"
                "invalid line without tab\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    models = runner.antigravity_models()
    assert models == [
        {"id": "gemini-4-hydrogen-low", "name": "Gemini 4 Hydrogen (Low)"},
        {"id": "claude-sonnet-5-5-low", "name": "Claude Sonnet 5.5 (Low)"},
    ]
    assert len(calls) == 1

    # Cached on second call without force=True
    assert runner.antigravity_models() == models
    assert len(calls) == 1

    # Refreshed when force=True
    assert runner.antigravity_models(force=True) == models
    assert len(calls) == 2

    # Missing CLI returns []
    monkeypatch.setattr(runner, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    assert runner.antigravity_models(force=True) == []


def test_projects_detail_and_migrate_model(tmp_path: Path, monkeypatch):
    slug, folder, game_dir, _ = _make_generic_project(tmp_path, monkeypatch, model="gemini-3.8-flash-low")
    try:
        status, body = _call("GET", "/api/projects", headers=AUTH)
        assert status == 200
        items = json.loads(body)
        assert len(items) == 1
        item = items[0]
        assert item["slug"] == slug
        assert item["total"] == 1
        assert "by_status" in item
        assert item["game_dir"] == str(game_dir)
        assert item["antigravity_model"] == "gemini-3.8-flash-low"
        assert item["runner"]["running"] is False

        status, body = _call("GET", f"/api/p/{slug}", headers=AUTH)
        assert status == 200
        detail = json.loads(body)
        assert detail["legacy_model"] == "gemini-3.8-flash-low"
        assert detail["default_models"]["antigravity"] == "gemini-4-hydrogen-low"
        assert detail["pipeline"]["context_ready"] is True
        assert detail["pipeline"]["exported"] is False

        # Migrate model
        status, body = _call(
            "POST",
            f"/api/p/{slug}/migrate-model",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({}).encode("utf-8"),
        )
        assert status == 200
        updated = json.loads(body)
        assert updated["antigravity_model"] == "gemini-4-hydrogen-low"

        status, body = _call("GET", f"/api/p/{slug}", headers=AUTH)
        assert status == 200
        assert json.loads(body)["legacy_model"] is None
    finally:
        runner.drop(slug)


def test_delete_project_plain_and_restore(tmp_path: Path, monkeypatch):
    # Plain delete
    slug1, folder1, _, _ = _make_generic_project(tmp_path / "p1", monkeypatch, name="Plain Del")
    status, body = _call("DELETE", f"/api/p/{slug1}", headers=AUTH)
    assert status == 200
    data = json.loads(body)
    assert data == {"ok": True, "deleted": slug1, "restored": None}
    assert not folder1.exists()

    # Delete with restore=True restores .localie-original
    slug2, folder2, _, loc_file = _make_generic_project(tmp_path / "p2", monkeypatch, name="Restore Del")
    backup = loc_file.with_name(loc_file.name + ".localie-original")
    backup.write_text('{"hello": "Original English"}', encoding="utf-8")
    loc_file.write_text('{"hello": "Translated Greek"}', encoding="utf-8")

    status, body = _call("DELETE", f"/api/p/{slug2}", query="restore=true", headers=AUTH)
    assert status == 200
    data = json.loads(body)
    assert data["ok"] is True
    assert data["deleted"] == slug2
    assert data["restored"] is not None
    assert not folder2.exists()
    assert loc_file.read_text(encoding="utf-8") == '{"hello": "Original English"}'


def test_sse_events_stream(tmp_path: Path, monkeypatch):
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, name="SSE Game")
    try:
        status, body = _call("GET", "/api/events", query=f"slug={slug}&limit=1", headers=AUTH)
        assert status == 200
        text = body.decode("utf-8")
        assert "event: state\n" in text
        data_line = next(line for line in text.splitlines() if line.startswith("data: "))
        payload = json.loads(data_line[6:])
        assert payload["slug"] == slug
        assert "runner" in payload
        assert "stats" in payload
        assert "active_runners" in payload
    finally:
        runner.drop(slug)


async def _call_async(method: str, path: str, query: str = "", headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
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
    sent_request = False
    disconnect = asyncio.Event()

    async def receive():
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            disconnect.set()

    await server.app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def test_sse_events_nonblocking_worker_thread(tmp_path: Path, monkeypatch):
    import threading

    slug, folder, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Nonblock SSE")
    proj_mod.clear_caches(folder)
    orig_count = proj_mod.Project._count
    started = threading.Event()
    release = threading.Event()
    count_thread_ids: list[int] = []

    def slow_count(self):
        count_thread_ids.append(threading.get_ident())
        started.set()
        release.wait(timeout=5.0)
        return orig_count(self)

    monkeypatch.setattr(proj_mod.Project, "_count", slow_count)

    async def scenario():
        loop_tid = threading.get_ident()
        sse_task = asyncio.create_task(_call_async("GET", "/api/events", query=f"slug={slug}&limit=1", headers=AUTH))
        # Wait until _count is running in the worker thread
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set(), "_count was never invoked by /api/events"

        # A concurrent HTTP request on the same event loop must complete while _count is blocked
        concurrent_status, _ = await asyncio.wait_for(
            _call_async("GET", "/api/models", headers=AUTH),
            timeout=1.0,
        )
        assert concurrent_status == 200
        assert count_thread_ids and count_thread_ids[0] != loop_tid

        release.set()
        sse_status, sse_body = await asyncio.wait_for(sse_task, timeout=2.0)
        assert sse_status == 200
        assert b"event: state\n" in sse_body

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        runner.drop(slug)


def test_sse_incremental_logs_and_idle_skip(tmp_path: Path, monkeypatch):
    slug, folder, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Incremental Logs")
    r = runner.get(folder)
    r.log("init 1")
    r.log("init 2")

    real_sleep = asyncio.sleep
    sleep_calls = 0

    async def fast_sleep(_delay: float):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 3:
            # After 2 idle ticks without changes, append a new log line
            r.log("later 3")
        await real_sleep(0)

    dumps_calls = 0
    real_dumps = server.json.dumps

    def counting_dumps(*args, **kwargs):
        nonlocal dumps_calls
        dumps_calls += 1
        return real_dumps(*args, **kwargs)

    monkeypatch.setattr(server.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(server.json, "dumps", counting_dumps)

    try:
        status, body = asyncio.run(_call_async("GET", "/api/events", query=f"slug={slug}&limit=2", headers=AUTH))
        assert status == 200
        payloads = [
            json.loads(line[6:])
            for line in body.decode("utf-8").splitlines()
            if line.startswith("data: ")
        ]
        assert len(payloads) == 2
        first_logs = [e["text"] for e in payloads[0]["runner"]["log"]]
        second_logs = [e["text"] for e in payloads[1]["runner"]["log"]]
        assert first_logs == ["init 1", "init 2"]
        assert second_logs == ["later 3"]
        # Idle ticks must skip json.dumps serialization (only the 2 emitted events should serialize)
        assert dumps_calls == 2

        # Initial `since` query parameter also slices initial log delivery
        since_seq = payloads[0]["runner"]["log"][-1]["seq"]
        status2, body2 = _call("GET", "/api/events", query=f"slug={slug}&since={since_seq}&limit=1", headers=AUTH)
        assert status2 == 200
        payload2 = json.loads(next(line[6:] for line in body2.decode("utf-8").splitlines() if line.startswith("data: ")))
        assert [e["text"] for e in payload2["runner"]["log"]] == ["later 3"]
    finally:
        runner.drop(slug)


def test_stats_single_pass_parity_and_write_invalidated_cache(tmp_path: Path, monkeypatch):
    import threading
    import time

    slug, folder, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Stats Parity")

    def reference_count(conn) -> dict:
        by_status = {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM units GROUP BY status")}
        by_kind: dict[str, dict] = {}
        for kind, status, n, chars in conn.execute(
                "SELECT kind, status, count(*), sum(length(source)) FROM units GROUP BY kind, status"):
            k = by_kind.setdefault(kind, {"total": 0, "chars": 0})
            k[status] = n
            k["total"] += n
            k["chars"] += chars or 0
        total = sum(v for k, v in by_status.items() if k != "obsolete")
        active = total - by_status.get("skip", 0)
        done = sum(by_status.get(s, 0) for s in proj_mod.TRANSLATED)
        words = conn.execute(
            "SELECT sum(length(source) - length(replace(source, ' ', '')) + 1) FROM units "
            "WHERE status NOT IN ('skip','obsolete')").fetchone()[0] or 0
        unique_left = conn.execute(
            "SELECT count(DISTINCT source_hash) FROM units WHERE status IN ('new','claimed')").fetchone()[0]
        gloss = {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM glossary GROUP BY status")}
        tasks = {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM tasks GROUP BY status")}
        flagged = conn.execute("SELECT count(*) FROM units WHERE flags IS NOT NULL AND flags != '[]'").fetchone()[0]
        stuck = conn.execute(
            f"SELECT count(*) FROM units WHERE status='new' AND attempts >= {proj_mod.STUCK_AFTER}"
        ).fetchone()[0]
        return {"total": total, "active": active, "done": done, "by_status": by_status, "by_kind": by_kind,
                "words": words, "unique_left": unique_left, "glossary": gloss, "tasks": tasks, "flagged": flagged,
                "stuck": stuck, "percent": round(100 * done / active, 2) if active else 0.0}

    with server.opened(slug) as p:
        p.conn.execute("DELETE FROM units")
        rows = [
            ("u1", "Hello brave world", "h1", "dialogue", "new", None, 0),
            ("u2", "Hello brave world", "h1", "dialogue", "claimed", "[]", 2),
            ("u3", "Stuck line here", "h2", "dialogue", "new", '["length"]', proj_mod.STUCK_AFTER),
            ("u4", "Translated line", "h3", "name", "translated", '["tag"]', proj_mod.STUCK_AFTER + 1),
            ("u5", "Checked line", "h4", "description", "checked", None, 0),
            ("u6", "Reviewed line", "h5", "description", "reviewed", "[]", 0),
            ("u7", "Skip me", "h6", "dev", "skip", None, 0),
            ("u8", "Old string", "h7", "dialogue", "obsolete", '["old"]', 5),
        ]
        p.conn.executemany(
            "INSERT INTO units(uid, source, source_hash, kind, status, flags, attempts) VALUES (?,?,?,?,?,?,?)",
            rows,
        )
        p.conn.executemany(
            "INSERT INTO glossary(term, status) VALUES (?,?)",
            [("Hero", "approved"), ("Sword", "proposed"), ("Shield", "candidate")],
        )
        p.conn.executemany(
            "INSERT INTO tasks(id, kind, status, path, created_at) VALUES (?,?,?,?,?)",
            [("t1", "translate", "open", "work/t1", "2026-01-01"), ("t2", "review", "submitted", "work/t2", "2026-01-01")],
        )
        assert p._count() == reference_count(p.conn)

    # Verify GET /api/p/{slug} uses the cache when DB is unchanged, and invalidates immediately on DB write
    proj_mod.clear_caches(folder)
    orig_count = proj_mod.Project._count
    count_calls = 0

    def tracked_count(self):
        nonlocal count_calls
        count_calls += 1
        return orig_count(self)

    monkeypatch.setattr(proj_mod.Project, "_count", tracked_count)

    try:
        st1, b1 = _call("GET", f"/api/p/{slug}", headers=AUTH)
        st2, b2 = _call("GET", f"/api/p/{slug}", headers=AUTH)
        assert st1 == 200 and st2 == 200
        assert json.loads(b1)["stats"] == json.loads(b2)["stats"]
        assert count_calls == 1

        # Mutate a unit in the DB -> next GET /api/p/{slug} must invalidate and reflect updated counts
        with server.opened(slug) as p:
            p.conn.execute("UPDATE units SET status='translated', flags='[\"qa\"]' WHERE uid='u1'")
            expected_after = reference_count(p.conn)

        st3, b3 = _call("GET", f"/api/p/{slug}", headers=AUTH)
        assert st3 == 200
        assert json.loads(b3)["stats"] == expected_after
        assert count_calls == 2

        # Verify single-flight concurrency: 5 simultaneous callers trigger only 1 _count()
        proj_mod.clear_caches(folder)
        sf_calls = 0

        def slow_tracked_count(self):
            nonlocal sf_calls
            sf_calls += 1
            time.sleep(0.05)
            return orig_count(self)

        monkeypatch.setattr(proj_mod.Project, "_count", slow_tracked_count)
        barrier = threading.Barrier(5)
        results: list[dict] = []

        def worker():
            with server.opened(slug) as p:
                barrier.wait()
                results.append(p.stats())

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert len(results) == 5
        assert all(r == expected_after for r in results)
        assert sf_calls == 1
    finally:
        runner.drop(slug)

