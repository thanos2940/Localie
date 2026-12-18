"""Tests for SQLite job persistence, GET /api/jobs, cancellation, structured progress, SSE cursor, CLI fixes, and pyproject.toml."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from localie import cli, paths
from localie.core import db, gamefiles, gamefolder, glossary, project as proj_mod
from localie.server import app as server
from localie.server import jobs, runner

AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}
ALL_JOB_TYPES = ("scan", "qa", "build", "clean", "import", "export", "context", "rescan", "glossary", "fonts")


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
            await asyncio.sleep(3600)
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def _wait_job(job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        j = jobs.get(job_id)
        if j and j["status"] != "running":
            return j
        time.sleep(0.02)
    return jobs.get(job_id) or {}


@pytest.fixture(autouse=True)
def _close_jobs_conn():
    yield
    jobs.close()
    db.close_all_pools()


def _use_tmp_jobs(tmp_path: Path, monkeypatch) -> Path:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(jobs, "DB_PATH", None)
    jobs.init()
    return projects_dir


def _make_generic_project(tmp_path: Path, monkeypatch, name: str = "Sample Game"):
    projects_dir = _use_tmp_jobs(tmp_path, monkeypatch)
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "a.json").write_text('{"k1": "Hello", "k2": "World"}', encoding="utf-8")
    (game_dir / "b.json").write_text('{"k3": "Quest", "k4": "Sword"}', encoding="utf-8")
    resources = [
        {"path": "a.json", "format": "json", "language": "en", "install": "replace", "strings": 2},
        {"path": "b.json", "format": "json", "language": "en", "install": "replace", "strings": 2},
    ]
    res = gamefolder.create_project(
        name=name,
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=resources,
        title=name,
        engine={"id": "unknown", "name": "Unknown"},
    )
    return res["slug"], projects_dir / res["slug"], game_dir


def test_all_ten_job_types_persist_report_structured_progress_and_cancel(tmp_path: Path, monkeypatch):
    projects_dir = _use_tmp_jobs(tmp_path, monkeypatch)

    # 1. Verify all 10 types are in CANCELLABLE and respond to cancel endpoint
    for label in ALL_JOB_TYPES:
        assert label in jobs.CANCELLABLE
        started = threading.Event()
        release = threading.Event()

        def work(progress, _s=started, _r=release, _label=label):
            progress("Starting…")  # backward-compatible plain string
            progress(f"Step 1 of {_label}", stage="working", current=1, total=4)
            _s.set()
            _r.wait(timeout=3.0)
            progress("Step 2", stage="working", current=2, total=4)
            return {"ok": True}

        jid = jobs.start(label, work)
        assert started.wait(timeout=3.0)

        # Visible in GET /api/jobs with structured fields
        status, body = _call("GET", "/api/jobs", query="status=running", headers=AUTH)
        assert status == 200
        running = json.loads(body)
        rec = next((x for x in running if x["id"] == jid), None)
        assert rec is not None
        assert rec["label"] == label
        assert rec["can_cancel"] is True
        assert rec["stage"] == "working"
        assert rec["current"] == 1
        assert rec["total"] == 4
        assert rec["percent"] == 25.0
        assert rec["messages"][0] == "Starting…"

        # Cancel via API
        status, body = _call("POST", f"/api/jobs/{jid}/cancel", headers=AUTH)
        assert status == 200
        assert json.loads(body)["ok"] is True
        release.set()

        final = _wait_job(jid)
        assert final["status"] == "cancelled"
        assert final["finished_at"] is not None

    # Persisted in SQLite under PROJECTS_DIR/jobs.db
    db_file = projects_dir / "jobs.db"
    assert db_file.is_file()
    conn = sqlite3.connect(db_file)
    count = conn.execute("SELECT count(*) FROM jobs").fetchone()[0]
    conn.close()
    assert count == len(ALL_JOB_TYPES)


def test_jobs_list_ordering_filtering_restart_and_pruning(tmp_path: Path, monkeypatch):
    projects_dir = _use_tmp_jobs(tmp_path, monkeypatch)

    # Completed job
    j_done = jobs.start("qa", lambda p: (p("Checking", percent=50, stage="qa"), {"ok": True})[1])
    assert _wait_job(j_done)["status"] == "done"

    # Failed job
    def _fail(p):
        p("About to fail")
        raise RuntimeError("boom")

    j_err = jobs.start("build", _fail)
    assert _wait_job(j_err)["status"] == "error"

    # Simulate a leftover running job from before a server restart
    db_file = projects_dir / "jobs.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        "INSERT INTO jobs (id, label, status, messages, started_at, updated_at, can_cancel, percent, stage) "
        "VALUES ('stale001', 'import', 'running', '[\"Importing…\"]', '2026-01-01T00:00:00+00:00', "
        "'2026-01-01T00:00:00+00:00', 1, 40.0, 'syncing')"
    )
    # Also insert an old finished job for retention pruning test
    conn.execute(
        "INSERT INTO jobs (id, label, status, messages, started_at, finished_at, updated_at, can_cancel) "
        "VALUES ('old00001', 'scan', 'done', '[]', '2020-01-01T00:00:00+00:00', "
        "'2020-01-01T00:01:00+00:00', '2020-01-01T00:01:00+00:00', 1)"
    )
    conn.commit()
    conn.close()

    # Simulate server restart
    summary = jobs.init()
    assert summary["interrupted"] == 1
    assert summary["pruned"] == 1

    # Old job was pruned, interrupted/done/error remain queryable
    assert jobs.get("old00001") is None
    interrupted = jobs.get("stale001")
    assert interrupted is not None
    assert interrupted["status"] == "interrupted"
    assert interrupted["finished_at"] is not None

    # GET /api/jobs returns newest first
    status, body = _call("GET", "/api/jobs", headers=AUTH)
    assert status == 200
    items = json.loads(body)
    ids = [x["id"] for x in items]
    assert ids == [j_err, j_done, "stale001"]

    # Status filtering
    status, body = _call("GET", "/api/jobs", query="status=interrupted", headers=AUTH)
    assert status == 200
    assert [x["id"] for x in json.loads(body)] == ["stale001"]

    status, body = _call("GET", "/api/jobs", query="status=done,error", headers=AUTH)
    assert status == 200
    assert [x["id"] for x in json.loads(body)] == [j_err, j_done]


def test_cancellation_safety_for_import_rescan_export_and_glossary(tmp_path: Path, monkeypatch):
    slug, folder, game_dir = _make_generic_project(tmp_path, monkeypatch)

    # 1. create_project cancelled midway cleans up the partial project folder
    calls = 0

    def cancel_on_second(msg, **kw):
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise jobs.Cancelled()

    with pytest.raises(jobs.Cancelled):
        gamefolder.create_project(
            name="Aborted Game",
            target_lang="Greek",
            target_code="el",
            game_dir=str(game_dir),
            resources=[
                {"path": "a.json", "format": "json", "language": "en", "install": "replace", "strings": 2},
                {"path": "b.json", "format": "json", "language": "en", "install": "replace", "strings": 2},
            ],
            title="Aborted Game",
            engine={"id": "unknown", "name": "Unknown"},
            progress=cancel_on_second,
        )
    aborted_folder = folder.parent / "aborted-game"
    assert not aborted_folder.exists()
    aborted_db_key = db._pool_key(aborted_folder / "localie.db")
    assert aborted_db_key not in db._POOLS

    # 2. refresh (rescan) cancelled midway leaves manifest and originals untouched
    (game_dir / "a.json").write_text('{"k1": "Changed", "k2": "World"}', encoding="utf-8")
    manifest_before = (folder / "source" / "manifest.json").read_text(encoding="utf-8")
    with server.opened(slug) as p:
        seen = 0

        def cancel_second_res(msg, **kw):
            nonlocal seen
            seen += 1
            if seen >= 2:
                raise jobs.Cancelled()

        with pytest.raises(jobs.Cancelled):
            gamefolder.refresh(p, progress=cancel_second_res)
    assert (folder / "source" / "manifest.json").read_text(encoding="utf-8") == manifest_before

    # 3. glossary.bootstrap cancelled leaves glossary empty
    with server.opened(slug) as p:
        with pytest.raises(jobs.Cancelled):
            glossary.bootstrap(p.conn, progress=lambda m: (_ for _ in ()).throw(jobs.Cancelled()))
        assert p.conn.execute("SELECT count(*) FROM glossary").fetchone()[0] == 0


def test_sse_events_respects_since_cursor(tmp_path: Path, monkeypatch):
    slug, folder, _ = _make_generic_project(tmp_path, monkeypatch, name="SSE Test")
    try:
        r = runner.get(folder)
        r.log("First entry", "info")
        r.log("Second entry", "info")
        r.log("Third entry", "info")
        all_entries = r.info(log_since=0)["log"]
        assert len(all_entries) >= 3
        cutoff_seq = all_entries[-2]["seq"]

        status, body = _call("GET", "/api/events", query=f"slug={slug}&since={cutoff_seq}&limit=1", headers=AUTH)
        assert status == 200
        data_line = next(line for line in body.decode("utf-8").splitlines() if line.startswith("data:"))
        payload = json.loads(data_line[5:].strip())
        logs = payload["runner"]["log"]
        assert len(logs) == 1
        assert all(entry["seq"] > cutoff_seq for entry in logs)
        assert logs[0]["text"] == "Third entry"
    finally:
        runner.drop(slug)


def test_cli_clean_and_export_and_pyproject_dependencies(tmp_path: Path, monkeypatch, capsys):
    slug, folder, _ = _make_generic_project(tmp_path, monkeypatch, name="CLI Test")
    try:
        # cmd_clean does not raise NameError: runner
        cli.cmd_clean(SimpleNamespace(project=slug, no_compact=True))
        out = capsys.readouterr().out
        assert "CLI Test" in out

        # cmd_export on generic game prints file count instead of KeyError: 'path'
        cli.cmd_export(SimpleNamespace(project=slug, fallback="source"))
        out = capsys.readouterr().out
        assert "file(s)" in out

        # cmd_export with BG3-style path still prints the path
        monkeypatch.setattr(
            gamefiles,
            "export_to_game",
            lambda p, fallback=None, progress=None: {"counts": {"translated": 12}, "path": "/tmp/English.pak"},
        )
        cli.cmd_export(SimpleNamespace(project=slug, fallback="source"))
        out = capsys.readouterr().out
        assert "/tmp/English.pak" in out
    finally:
        runner.drop(slug)

    # pyproject.toml has dependencies under [project], not [project.urls]
    pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    deps = data["project"].get("dependencies")
    assert isinstance(deps, list)
    assert any(d.startswith("fastapi") for d in deps)
    assert any(d.startswith("uvicorn") for d in deps)
    assert any(d.startswith("lz4") for d in deps)
    assert "dependencies" not in data["project"].get("urls", {})
