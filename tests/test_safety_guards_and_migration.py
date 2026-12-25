"""Tests for fail-closed project deletion, decoupled storage cleanup, relative source_path, and safe move-data."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from localie import cli, paths as paths_mod
from localie.adapters.generic import GenericAdapter
from localie.core import (
    build as build_mod,
    db,
    gamefiles,
    gamefolder,
    project as proj_mod,
    tm as tm_mod,
    workspace_glossary as wg_mod,
)
from localie.server import app as app_mod

AUTH = {"host": "127.0.0.1:8765", "x-localie-token": app_mod.API_TOKEN}


def _call(method: str, path: str, query: str = "", headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": query.encode("latin-1"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8765),
    }
    sent = False
    status = 500
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    asyncio.run(app_mod.app(scope, receive, send))
    return status, b"".join(chunks)


def _setup_projects_dir(tmp_path: Path, monkeypatch) -> Path:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(app_mod, "PROJECTS_DIR", projects_dir)
    return projects_dir


def _make_generic_game(tmp_path: Path) -> tuple[Path, list[dict]]:
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text(
        json.dumps({"hello": "Hello, world!", "bye": "Farewell, traveler."}, indent=2),
        encoding="utf-8",
    )
    resources = [
        {
            "path": "strings.json",
            "format": "json",
            "install": "replace",
            "strings": 2,
            "options": {},
        }
    ]
    return game_dir, resources


# ---- Fail-closed DELETE /api/p/{slug} -----------------------------------------------------------

@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: FileNotFoundError("no backup of the original next to the game's file"),
        lambda: ValueError("game folder is not configured"),
        lambda: gamefiles.GameLocked("English.pak is in use — close the game first."),
        lambda: gamefiles.GameBusy("Cannot run restore: another game file operation is already running for this project."),
        lambda: sqlite3.DatabaseError("database disk image is malformed"),
        lambda: OSError("I/O error reading backup"),
        lambda: RuntimeError("unexpected restore failure"),
    ],
)
def test_delete_project_aborts_with_409_when_restore_fails(tmp_path: Path, monkeypatch, caplog, exc_factory):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Guard Game", "Greek", "el", str(game_dir), resources, "Guard Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug
    assert (proj_dir / "project.json").is_file()

    def _boom(_p, **_kw):
        raise exc_factory()

    monkeypatch.setattr(gamefiles, "restore_original", _boom)

    with caplog.at_level(logging.ERROR, logger="localie.server.app"):
        status, raw = _call("DELETE", f"/api/p/{slug}", query="restore=1", headers=AUTH)
    assert status == 409
    payload = json.loads(raw)
    assert payload["code"] == "restore_failed"
    assert payload["can_force_delete"] is True
    assert payload["error"]
    assert payload["detail"] == payload["error"]
    assert "Traceback" not in payload["error"]
    assert any(slug in rec.getMessage() for rec in caplog.records)
    assert (proj_dir / "project.json").is_file()
    assert proj_dir.is_dir()


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: gamefiles.GameLocked("locked by game"),
        lambda: sqlite3.DatabaseError("database disk image is malformed"),
        lambda: RuntimeError("unexpected restore failure"),
    ],
)
def test_delete_project_force_delete_without_restore_override(tmp_path: Path, monkeypatch, exc_factory):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Force Delete Game", "Greek", "el", str(game_dir), resources, "Force Delete Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    monkeypatch.setattr(
        gamefiles,
        "restore_original",
        lambda _p, **_kw: (_ for _ in ()).throw(exc_factory()),
    )

    # First attempt without override -> 409, intact
    status, raw = _call("DELETE", f"/api/p/{slug}", query="restore=1", headers=AUTH)
    assert status == 409
    assert json.loads(raw)["code"] == "restore_failed"
    assert (proj_dir / "project.json").is_file()

    # Explicit override -> 200, deleted
    body = json.dumps({"restore": True, "force_delete_without_restore": True}).encode("utf-8")
    status, raw = _call(
        "DELETE",
        f"/api/p/{slug}",
        query="restore=1&force_delete_without_restore=1",
        headers={**AUTH, "content-type": "application/json"},
        body=body,
    )
    assert status == 200
    assert json.loads(raw) == {"ok": True, "deleted": slug, "restored": None}
    assert not proj_dir.exists()


def test_core_js_delete_guard_only_prompts_force_delete_on_restore_failed():
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    core_js = (Path(__file__).resolve().parent.parent / "localie" / "server" / "static" / "js" / "core.js").as_uri()
    script = f"""
const dialogs = [];
let autoConfirm = true;

class FakeEl {{
  constructor(tag) {{
    this.tag = tag;
    this.attrs = {{}};
    this.className = '';
    this.style = {{}};
    this.kids = [];
    this.listeners = {{}};
    this.open = false;
    this.isConnected = true;
    this.offsetParent = {{}};
  }}
  setAttribute(k, v) {{ this.attrs[k] = v; }}
  hasAttribute(k) {{ return k in this.attrs; }}
  append(...items) {{ this.kids.push(...items); }}
  addEventListener(ev, fn) {{ (this.listeners[ev] ||= []).push(fn); }}
  querySelectorAll() {{ return []; }}
  focus() {{}}
  remove() {{ this.isConnected = false; }}
  showModal() {{
    this.open = true;
    dialogs.push(this);
    const buttons = [];
    const walk = (n) => {{
      if (!n || typeof n !== 'object') return;
      if (n.tag === 'button') buttons.push(n);
      for (const k of (n.kids || [])) walk(k);
    }};
    walk(this);
    const confirmBtn = buttons.find((b) => b.kids.includes('Delete without restoring'));
    const cancelBtn = buttons.find((b) => b.kids.includes('Cancel'));
    const target = autoConfirm ? confirmBtn : cancelBtn;
    if (target) {{
      for (const fn of (target.listeners.click || [])) fn();
    }}
  }}
  close() {{
    this.open = false;
    for (const fn of (this.listeners.close || [])) fn();
  }}
}}

globalThis.Node = FakeEl;
globalThis.HTMLElement = FakeEl;
globalThis.document = {{
  activeElement: null,
  body: new FakeEl('body'),
  querySelector: () => null,
  createElement: (tag) => new FakeEl(tag),
  createTextNode: (t) => String(t),
  createDocumentFragment: () => new FakeEl('#frag'),
}};
globalThis.localStorage = {{ getItem: () => null, setItem() {{}} }};

const fetchCalls = [];
let nextResponses = [];
globalThis.fetch = async (url, opts) => {{
  fetchCalls.push({{ url, opts }});
  const next = nextResponses.shift();
  return {{
    ok: next.status >= 200 && next.status < 300,
    status: next.status,
    statusText: next.statusText || '',
    json: async () => next.body,
  }};
}};

const {{ deleteProjectWithRestoreGuard }} = await import({json.dumps(core_js)});

// 1. Non-restore 409 codes must NOT open the force-delete dialog and must rethrow the error message
for (const [code, msg] of [
  ['jobs_running', 'active background jobs still running'],
  ['delete_in_progress', 'project is already being deleted'],
  ['file_in_use', 'file is still in use'],
]) {{
  dialogs.length = 0;
  fetchCalls.length = 0;
  nextResponses = [{{ status: 409, body: {{ error: msg, detail: msg, code }} }}];
  let caught = null;
  try {{
    await deleteProjectWithRestoreGuard('demo', 'Demo', true);
  }} catch (e) {{
    caught = e;
  }}
  if (!caught) throw new Error('Expected error for ' + code);
  if (caught.status !== 409 || caught.code !== code || caught.message !== msg) {{
    throw new Error('Unexpected error for ' + code + ': ' + JSON.stringify({{ status: caught.status, code: caught.code, message: caught.message }}));
  }}
  if (dialogs.length !== 0) {{
    throw new Error('Force-delete dialog must not open for ' + code);
  }}
  if (fetchCalls.length !== 1) {{
    throw new Error('Expected single DELETE call for ' + code + ', got ' + fetchCalls.length);
  }}
}}

// 2. HTTP 409 with code === 'restore_failed' and restore=true opens confirmDialog and retries with force_delete_without_restore=1
dialogs.length = 0;
fetchCalls.length = 0;
autoConfirm = true;
nextResponses = [
  {{ status: 409, body: {{ error: 'disk error', detail: 'disk error', code: 'restore_failed', can_force_delete: true }} }},
  {{ status: 200, body: {{ ok: true, deleted: 'demo', restored: null }} }},
];
const res = await deleteProjectWithRestoreGuard('demo', 'Demo', true);
if (!res || res.ok !== true) throw new Error('Expected force delete to succeed');
if (dialogs.length !== 1) throw new Error('Expected exactly 1 force-delete dialog, got ' + dialogs.length);
if (fetchCalls.length !== 2 || !fetchCalls[1].url.includes('force_delete_without_restore=1')) {{
  throw new Error('Expected retry with force_delete_without_restore=1: ' + JSON.stringify(fetchCalls));
}}

// 3. HTTP 409 with code === 'restore_failed' when cancelled returns null without retrying
dialogs.length = 0;
fetchCalls.length = 0;
autoConfirm = false;
nextResponses = [
  {{ status: 409, body: {{ error: 'disk error', detail: 'disk error', code: 'restore_failed', can_force_delete: true }} }},
];
const cancelled = await deleteProjectWithRestoreGuard('demo', 'Demo', true);
if (cancelled !== null) throw new Error('Expected null when user cancels force delete');
if (dialogs.length !== 1 || fetchCalls.length !== 1) {{
  throw new Error('Expected 1 dialog and 1 fetch when cancelled');
}}
"""
    proc = subprocess.run([node_bin, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


# ---- Decoupled storage cleanup overrides --------------------------------------------------------

def test_storage_clean_uses_overrides_without_saving_settings(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Clean Override", "Greek", "el", str(game_dir), resources, "Clean Override", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    # Create 4 fake build folders while project setting keep_builds defaults to 3
    for i in range(4):
        d = proj_dir / "build" / f"2026010{i}-000000"
        d.mkdir(parents=True)
        (d / "dummy.txt").write_text("data", encoding="utf-8")

    # Request clean with keep_builds=1 override; should NOT modify project.json
    body = json.dumps({"keep_work_days": 30, "keep_history": 3, "keep_builds": 1}).encode("utf-8")
    status, raw = _call(
        "POST",
        f"/api/p/{slug}/storage/clean",
        headers={**AUTH, "content-type": "application/json"},
        body=body,
    )
    assert status == 200
    job_id = json.loads(raw)["job"]

    # Wait for background job to finish
    for _ in range(100):
        st, jraw = _call("GET", f"/api/jobs/{job_id}", headers=AUTH)
        assert st == 200
        j = json.loads(jraw)
        if j["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert j["status"] == "done"
    assert j["result"]["builds"]["removed"] == 3

    # Verify stored settings in project.json were NOT mutated
    cfg = json.loads((proj_dir / "project.json").read_text(encoding="utf-8"))
    assert cfg["settings"]["keep_builds"] == 3


# ---- Project-relative source_path & GenericAdapter backward compatibility -----------------------

def test_generic_project_stores_relative_source_path_and_builds(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Relative Path Game", "Greek", "el", str(game_dir), resources, "Relative Path Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    cfg = json.loads((proj_dir / "project.json").read_text(encoding="utf-8"))
    assert cfg["source_path"] == "source/manifest.json"
    assert not Path(cfg["source_path"]).is_absolute()

    p = proj_mod.Project(proj_dir)
    try:
        assert len(p.adapter.manifest["resources"]) == 1
        assert p.resolve_source_path() == proj_dir / "source" / "manifest.json"
        # Re-importing preserves relative source_path
        p.import_source()
        assert p.config["source_path"] == "source/manifest.json"
        # Standalone build resolves relative source_path cleanly
        rep = build_mod.build(p, fallback="source")
        assert rep["verified"] is True
    finally:
        p.close()


def test_generic_adapter_backward_compat_absolute_source_path(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Legacy Abs Game", "Greek", "el", str(game_dir), resources, "Legacy Abs Game", {"id": "custom", "name": "Custom"}
    )
    proj_dir = projects_dir / created["slug"]
    cfg_path = proj_dir / "project.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["source_path"] = str((proj_dir / "source" / "manifest.json").resolve())
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    adapter = GenericAdapter(cfg, proj_dir)
    assert len(adapter.manifest["resources"]) == 1


# ---- Safe cmd_move_data -------------------------------------------------------------------------

def test_move_data_rejects_nested_paths_without_deleting(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Nested Test", "Greek", "el", str(game_dir), resources, "Nested Test", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    # Target inside source
    with pytest.raises(ValueError, match="nested"):
        cli.cmd_move_data(SimpleNamespace(folder=str(projects_dir / "nested-target")))
    assert (proj_dir / "project.json").is_file()

    # Source inside target (parent directory)
    with pytest.raises(ValueError, match="nested"):
        cli.cmd_move_data(SimpleNamespace(folder=str(tmp_path)))
    assert (proj_dir / "project.json").is_file()


def test_move_data_aborts_when_sqlite_wal_is_busy(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Locked DB Game", "Greek", "el", str(game_dir), resources, "Locked DB Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug
    db_file = proj_dir / "localie.db"
    db.close_pool(db_file)

    # Hold an active read transaction while a write occurs on another connection so WAL checkpoint reports busy != 0
    reader = sqlite3.connect(db_file)
    writer = sqlite3.connect(db_file)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM units").fetchone()
        writer.execute("UPDATE meta SET value = 'busy' WHERE key = '__wal_test__'")
        writer.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('__wal_test__', '1')")
        writer.commit()

        target = tmp_path / "moved-projects"
        with pytest.raises(RuntimeError, match="busy"):
            cli.cmd_move_data(SimpleNamespace(folder=str(target)))

        # Nothing deleted, nothing left in target
        assert (proj_dir / "project.json").is_file()
        assert not (target / slug).exists()
    finally:
        reader.rollback()
        reader.close()
        writer.close()


def test_move_data_rewrites_legacy_source_path_and_preserves_generic_project(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Legacy Move Game", "Greek", "el", str(game_dir), resources, "Legacy Move Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    orig_dir = projects_dir / slug

    # Simulate legacy project.json with absolute source_path pointing into orig_dir
    cfg_path = orig_dir / "project.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["source_path"] = str((orig_dir / "source" / "manifest.json").resolve())
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    saved_cfg: dict = {}
    monkeypatch.setattr(paths_mod, "save_config", lambda **kw: saved_cfg.update(kw))

    new_projects_dir = tmp_path / "new-disk-projects"
    cli.cmd_move_data(SimpleNamespace(folder=str(new_projects_dir)))

    assert saved_cfg.get("projects_dir") == str(new_projects_dir.resolve())
    assert not orig_dir.exists()
    moved_dir = new_projects_dir / slug
    assert (moved_dir / "project.json").is_file()

    moved_cfg = json.loads((moved_dir / "project.json").read_text(encoding="utf-8"))
    assert moved_cfg["source_path"] == "source/manifest.json"

    # Opening the moved generic project must load all resources (not empty list)
    p = proj_mod.Project(moved_dir)
    try:
        assert len(p.adapter.manifest["resources"]) == 1
        assert p.adapter.manifest["resources"][0]["path"] == "strings.json"
        entries = p.adapter.extract(p.resolve_source_path())
        assert len(entries) == 2
    finally:
        p.close()


def test_move_data_migrates_tm_db_with_synced_and_tmx_entries(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "TM Move Game", "Greek", "el", str(game_dir), resources, "TM Move Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    orig_dir = projects_dir / slug

    p = proj_mod.Project(orig_dir)
    try:
        synced = tm_mod.sync_units(
            p,
            [{"source": "Hello, world!", "target": "Γεια σου, κόσμε!", "status": "reviewed", "origin": "human"}],
        )
        assert synced == 1
        imported = tm_mod.import_entries(
            p,
            [{"source": "Save game", "target": "Αποθήκευση παιχνιδιού"}],
            source_slug="tmx:custom",
            dry_run=False,
        )
        assert imported["imported"] == 1
    finally:
        p.close()

    old_tm_db = tm_mod.tm_db_path(projects_dir=projects_dir)
    assert old_tm_db.is_file()

    saved_cfg: dict = {}
    monkeypatch.setattr(paths_mod, "save_config", lambda **kw: saved_cfg.update(kw))

    new_projects_dir = tmp_path / "new-tm-projects"
    cli.cmd_move_data(SimpleNamespace(folder=str(new_projects_dir)))

    assert saved_cfg.get("projects_dir") == str(new_projects_dir.resolve())
    assert not orig_dir.exists()
    assert not old_tm_db.exists()
    assert not old_tm_db.with_name("tm.db-wal").exists()
    assert not old_tm_db.with_name("tm.db-shm").exists()

    new_tm_db = tm_mod.tm_db_path(projects_dir=new_projects_dir)
    assert new_tm_db.is_file()

    moved_p = proj_mod.Project(new_projects_dir / slug)
    try:
        entries = tm_mod.list_workspace_entries(moved_p)
        by_source = {e["source"]: e for e in entries}
        assert by_source["Hello, world!"]["target"] == "Γεια σου, κόσμε!"
        assert by_source["Hello, world!"]["status"] == "reviewed"
        assert by_source["Save game"]["target"] == "Αποθήκευση παιχνιδιού"
        assert by_source["Save game"]["status"] == "tmx"
    finally:
        moved_p.close()
        db.close_pool(new_tm_db)


def test_move_data_migrates_tm_db_with_zero_projects(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    old_tm_db = tm_mod.tm_db_path(projects_dir=projects_dir)
    with db.pooled(old_tm_db, initialize=False) as conn:
        tm_mod.init_tm(conn)
        with db.Tx(conn):
            conn.execute(
                "INSERT INTO tm_entries("
                "source_lang, target_code, source_hash, source, target, project_slug, origin, status, updated_at"
                ") VALUES ('en','el','h1','Continue','Συνέχεια','tmx:only','tmx:import','tmx','2026-01-01T00:00:00Z')"
            )
    assert old_tm_db.is_file()

    saved_cfg: dict = {}
    monkeypatch.setattr(paths_mod, "save_config", lambda **kw: saved_cfg.update(kw))

    new_projects_dir = tmp_path / "tm-only-dest"
    cli.cmd_move_data(SimpleNamespace(folder=str(new_projects_dir)))

    assert saved_cfg.get("projects_dir") == str(new_projects_dir.resolve())
    assert not old_tm_db.exists()
    assert not old_tm_db.with_name("tm.db-wal").exists()
    assert not old_tm_db.with_name("tm.db-shm").exists()

    new_tm_db = tm_mod.tm_db_path(projects_dir=new_projects_dir)
    assert new_tm_db.is_file()
    conn = sqlite3.connect(new_tm_db)
    try:
        rows = conn.execute("SELECT source, target FROM tm_entries").fetchall()
        assert rows == [("Continue", "Συνέχεια")]
    finally:
        conn.close()


def test_move_data_aborts_when_tm_db_wal_is_busy(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "TM Busy Game", "Greek", "el", str(game_dir), resources, "TM Busy Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    p = proj_mod.Project(proj_dir)
    try:
        tm_mod.sync_units(
            p,
            [{"source": "Hello, world!", "target": "Γεια σου, κόσμε!", "status": "reviewed"}],
        )
    finally:
        p.close()

    old_tm_db = tm_mod.tm_db_path(projects_dir=projects_dir)
    db.close_pool(old_tm_db)

    # Hold an active read transaction on tm.db while another connection commits to WAL so checkpoint reports busy != 0
    reader = sqlite3.connect(old_tm_db)
    writer = sqlite3.connect(old_tm_db)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM tm_entries").fetchone()
        writer.execute("INSERT OR REPLACE INTO tm_meta(key, value) VALUES ('__wal_test__', '1')")
        writer.commit()

        target = tmp_path / "tm-busy-target"
        with pytest.raises(RuntimeError, match="busy"):
            cli.cmd_move_data(SimpleNamespace(folder=str(target)))

        assert (proj_dir / "project.json").is_file()
        assert old_tm_db.is_file()
        assert not (target / slug).exists()
        assert not (target / "tm.db").exists()
    finally:
        reader.rollback()
        reader.close()
        writer.close()


@pytest.mark.parametrize("existing_name", ["tm.db", "tm.db-wal", "tm.db-shm"])
def test_move_data_rejects_tm_db_destination_collision(tmp_path: Path, monkeypatch, existing_name: str):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "TM Collision Game", "Greek", "el", str(game_dir), resources, "TM Collision Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    p = proj_mod.Project(proj_dir)
    try:
        tm_mod.sync_units(
            p,
            [{"source": "Hello, world!", "target": "Γεια σου, κόσμε!", "status": "reviewed"}],
        )
    finally:
        p.close()

    old_tm_db = tm_mod.tm_db_path(projects_dir=projects_dir)
    target = tmp_path / "tm-collision-target"
    target.mkdir(parents=True, exist_ok=True)
    (target / existing_name).write_bytes(b"preexisting")

    with pytest.raises(FileExistsError, match=existing_name):
        cli.cmd_move_data(SimpleNamespace(folder=str(target)))

    # Pre-flight must fail before copying or removing anything
    assert (proj_dir / "project.json").is_file()
    assert old_tm_db.is_file()
    assert not (target / slug).exists()


def test_move_data_skips_missing_tm_db_cleanly(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "No TM Game", "Greek", "el", str(game_dir), resources, "No TM Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    orig_dir = projects_dir / slug
    assert not tm_mod.tm_db_path(projects_dir=projects_dir).exists()

    saved_cfg: dict = {}
    monkeypatch.setattr(paths_mod, "save_config", lambda **kw: saved_cfg.update(kw))

    new_projects_dir = tmp_path / "no-tm-dest"
    cli.cmd_move_data(SimpleNamespace(folder=str(new_projects_dir)))

    assert saved_cfg.get("projects_dir") == str(new_projects_dir.resolve())
    assert not orig_dir.exists()
    assert (new_projects_dir / slug / "project.json").is_file()
    assert not (new_projects_dir / "tm.db").exists()


def test_move_data_rolls_back_projects_and_tm_files_on_copy_failure(tmp_path: Path, monkeypatch):
    import shutil

    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "TM Rollback Game", "Greek", "el", str(game_dir), resources, "TM Rollback Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    orig_dir = projects_dir / slug

    p = proj_mod.Project(orig_dir)
    try:
        tm_mod.sync_units(
            p,
            [{"source": "Hello, world!", "target": "Γεια σου, κόσμε!", "status": "reviewed"}],
        )
    finally:
        p.close()

    old_tm_db = tm_mod.tm_db_path(projects_dir=projects_dir)
    # Create a leftover -wal sidecar after checkpointing so tm.db copies first and sidecar copy fails
    real_copy2 = shutil.copy2

    def _failing_copy2(src, dst, *args, **kwargs):
        src_path = Path(src)
        dst_path = Path(dst)
        if src_path.name == "tm.db-wal":
            dst_path.write_bytes(b"partial")
            raise OSError("simulated disk full during tm.db-wal copy")
        res = real_copy2(src, dst, *args, **kwargs)
        # Ensure sidecar exists when tm.db finishes copying so the second iteration triggers failure
        old_tm_db.with_name("tm.db-wal").write_bytes(b"wal-bytes")
        return res

    saved_cfg: dict = {}
    monkeypatch.setattr(paths_mod, "save_config", lambda **kw: saved_cfg.update(kw))
    monkeypatch.setattr(shutil, "copy2", _failing_copy2)

    target = tmp_path / "tm-rollback-dest"
    with pytest.raises(OSError, match="simulated disk full"):
        cli.cmd_move_data(SimpleNamespace(folder=str(target)))

    # Config not updated, destination cleaned up, originals intact
    assert saved_cfg == {}
    assert not (target / slug).exists()
    assert not (target / "tm.db").exists()
    assert not (target / "tm.db-wal").exists()
    assert (orig_dir / "project.json").is_file()
    assert old_tm_db.is_file()


def test_move_data_migrates_glossary_db_with_synced_and_manual_entries(tmp_path: Path, monkeypatch, capsys):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Glossary Move Game", "Greek", "el", str(game_dir), resources, "Glossary Move Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    orig_dir = projects_dir / slug

    p = proj_mod.Project(orig_dir)
    try:
        synced = wg_mod.sync_terms(
            p,
            [{"term": "Shadowheart", "translation": "Σκιόκαρδη", "status": "approved", "type": "character"}],
        )
        assert synced == 1
        manual = wg_mod.add_entry(
            {"source_lang": "en", "target_code": "el", "term": "Baldur's Gate", "translation": "Πύλη του Μπάλντουρ"},
            projects_dir=projects_dir,
        )
        assert manual["term"] == "Baldur's Gate"
    finally:
        p.close()

    old_glossary_db = wg_mod.glossary_db_path(projects_dir=projects_dir)
    assert old_glossary_db.is_file()

    saved_cfg: dict = {}
    monkeypatch.setattr(paths_mod, "save_config", lambda **kw: saved_cfg.update(kw))

    new_projects_dir = tmp_path / "new-glossary-projects"
    cli.cmd_move_data(SimpleNamespace(folder=str(new_projects_dir)))
    out = capsys.readouterr().out

    assert "glossary.db" in out
    assert saved_cfg.get("projects_dir") == str(new_projects_dir.resolve())
    assert not orig_dir.exists()
    assert not old_glossary_db.exists()
    assert not old_glossary_db.with_name("glossary.db-wal").exists()
    assert not old_glossary_db.with_name("glossary.db-shm").exists()

    new_glossary_db = wg_mod.glossary_db_path(projects_dir=new_projects_dir)
    assert new_glossary_db.is_file()

    moved_p = proj_mod.Project(new_projects_dir / slug)
    try:
        listed = wg_mod.list_workspace_terms(projects_dir=new_projects_dir)
        by_term = {r["term"]: r for r in listed["rows"]}
        assert by_term["Shadowheart"]["translation"] == "Σκιόκαρδη"
        assert by_term["Shadowheart"]["origin_project"] == slug
        assert by_term["Baldur's Gate"]["translation"] == "Πύλη του Μπάλντουρ"
        assert by_term["Baldur's Gate"]["origin_project"] == ""
        usable = {r["term"]: r for r in wg_mod.list_usable_for_project(moved_p)}
        assert set(usable) == {"Shadowheart", "Baldur's Gate"}
    finally:
        moved_p.close()
        db.close_pool(new_glossary_db)


def test_move_data_migrates_glossary_db_with_zero_projects(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    old_glossary_db = wg_mod.glossary_db_path(projects_dir=projects_dir)
    wg_mod.add_entry(
        {"source_lang": "en", "target_code": "el", "term": "Mana", "translation": "Μάνα"},
        projects_dir=projects_dir,
    )
    assert old_glossary_db.is_file()

    saved_cfg: dict = {}
    monkeypatch.setattr(paths_mod, "save_config", lambda **kw: saved_cfg.update(kw))

    new_projects_dir = tmp_path / "glossary-only-dest"
    cli.cmd_move_data(SimpleNamespace(folder=str(new_projects_dir)))

    assert saved_cfg.get("projects_dir") == str(new_projects_dir.resolve())
    assert not old_glossary_db.exists()
    assert not old_glossary_db.with_name("glossary.db-wal").exists()
    assert not old_glossary_db.with_name("glossary.db-shm").exists()

    new_glossary_db = wg_mod.glossary_db_path(projects_dir=new_projects_dir)
    assert new_glossary_db.is_file()
    conn = sqlite3.connect(new_glossary_db)
    try:
        rows = conn.execute("SELECT term, translation FROM workspace_glossary").fetchall()
        assert rows == [("Mana", "Μάνα")]
    finally:
        conn.close()


def test_move_data_aborts_when_glossary_db_wal_is_busy(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Glossary Busy Game", "Greek", "el", str(game_dir), resources, "Glossary Busy Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    p = proj_mod.Project(proj_dir)
    try:
        wg_mod.sync_terms(
            p,
            [{"term": "Potion", "translation": "Φίλτρο", "status": "approved"}],
        )
    finally:
        p.close()

    old_glossary_db = wg_mod.glossary_db_path(projects_dir=projects_dir)
    db.close_pool(old_glossary_db)

    # Hold an active read transaction on glossary.db while another connection commits to WAL so checkpoint reports busy != 0
    reader = sqlite3.connect(old_glossary_db)
    writer = sqlite3.connect(old_glossary_db)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM workspace_glossary").fetchone()
        writer.execute("INSERT OR REPLACE INTO glossary_meta(key, value) VALUES ('__wal_test__', '1')")
        writer.commit()

        target = tmp_path / "glossary-busy-target"
        with pytest.raises(RuntimeError, match="busy"):
            cli.cmd_move_data(SimpleNamespace(folder=str(target)))

        assert (proj_dir / "project.json").is_file()
        assert old_glossary_db.is_file()
        assert not (target / slug).exists()
        assert not (target / "glossary.db").exists()
    finally:
        reader.rollback()
        reader.close()
        writer.close()


@pytest.mark.parametrize("existing_name", ["glossary.db", "glossary.db-wal", "glossary.db-shm"])
def test_move_data_rejects_glossary_db_destination_collision(tmp_path: Path, monkeypatch, existing_name: str):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Glossary Collision Game",
        "Greek",
        "el",
        str(game_dir),
        resources,
        "Glossary Collision Game",
        {"id": "custom", "name": "Custom"},
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    p = proj_mod.Project(proj_dir)
    try:
        wg_mod.sync_terms(
            p,
            [{"term": "Potion", "translation": "Φίλτρο", "status": "approved"}],
        )
    finally:
        p.close()

    old_glossary_db = wg_mod.glossary_db_path(projects_dir=projects_dir)
    target = tmp_path / "glossary-collision-target"
    target.mkdir(parents=True, exist_ok=True)
    (target / existing_name).write_bytes(b"preexisting")

    with pytest.raises(FileExistsError, match=existing_name):
        cli.cmd_move_data(SimpleNamespace(folder=str(target)))

    # Pre-flight must fail before copying or removing anything
    assert (proj_dir / "project.json").is_file()
    assert old_glossary_db.is_file()
    assert not (target / slug).exists()


def test_move_data_skips_missing_glossary_db_cleanly(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "No Glossary Game", "Greek", "el", str(game_dir), resources, "No Glossary Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    orig_dir = projects_dir / slug
    assert not wg_mod.glossary_db_path(projects_dir=projects_dir).exists()

    saved_cfg: dict = {}
    monkeypatch.setattr(paths_mod, "save_config", lambda **kw: saved_cfg.update(kw))

    new_projects_dir = tmp_path / "no-glossary-dest"
    cli.cmd_move_data(SimpleNamespace(folder=str(new_projects_dir)))

    assert saved_cfg.get("projects_dir") == str(new_projects_dir.resolve())
    assert not orig_dir.exists()
    assert (new_projects_dir / slug / "project.json").is_file()
    assert not (new_projects_dir / "glossary.db").exists()


def test_move_data_rolls_back_projects_tm_and_glossary_files_on_copy_failure(tmp_path: Path, monkeypatch):
    import shutil

    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Glossary Rollback Game",
        "Greek",
        "el",
        str(game_dir),
        resources,
        "Glossary Rollback Game",
        {"id": "custom", "name": "Custom"},
    )
    slug = created["slug"]
    orig_dir = projects_dir / slug

    p = proj_mod.Project(orig_dir)
    try:
        tm_mod.sync_units(
            p,
            [{"source": "Hello, world!", "target": "Γεια σου, κόσμε!", "status": "reviewed"}],
        )
        wg_mod.sync_terms(
            p,
            [{"term": "Potion", "translation": "Φίλτρο", "status": "approved"}],
        )
    finally:
        p.close()

    old_tm_db = tm_mod.tm_db_path(projects_dir=projects_dir)
    old_glossary_db = wg_mod.glossary_db_path(projects_dir=projects_dir)
    real_copy2 = shutil.copy2

    def _failing_copy2(src, dst, *args, **kwargs):
        src_path = Path(src)
        dst_path = Path(dst)
        if src_path.name == "glossary.db-wal":
            dst_path.write_bytes(b"partial")
            raise OSError("simulated disk full during glossary.db-wal copy")
        res = real_copy2(src, dst, *args, **kwargs)
        # Ensure sidecar exists when glossary.db finishes copying so the sidecar copy triggers failure
        if src_path.name == "glossary.db":
            old_glossary_db.with_name("glossary.db-wal").write_bytes(b"wal-bytes")
        return res

    saved_cfg: dict = {}
    monkeypatch.setattr(paths_mod, "save_config", lambda **kw: saved_cfg.update(kw))
    monkeypatch.setattr(shutil, "copy2", _failing_copy2)

    target = tmp_path / "glossary-rollback-dest"
    with pytest.raises(OSError, match="simulated disk full"):
        cli.cmd_move_data(SimpleNamespace(folder=str(target)))

    # Config not updated, destination cleaned up, originals intact
    assert saved_cfg == {}
    assert not (target / slug).exists()
    assert not (target / "tm.db").exists()
    assert not (target / "glossary.db").exists()
    assert not (target / "glossary.db-wal").exists()
    assert (orig_dir / "project.json").is_file()
    assert old_tm_db.is_file()
    assert old_glossary_db.is_file()


def test_move_data_migrates_tm_and_glossary_dbs_together(tmp_path: Path, monkeypatch, capsys):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Both DBs Game", "Greek", "el", str(game_dir), resources, "Both DBs Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    orig_dir = projects_dir / slug

    p = proj_mod.Project(orig_dir)
    try:
        assert tm_mod.sync_units(
            p,
            [{"source": "Hello, world!", "target": "Γεια σου, κόσμε!", "status": "reviewed"}],
        ) == 1
        assert wg_mod.sync_terms(
            p,
            [{"term": "Potion", "translation": "Φίλτρο", "status": "approved"}],
        ) == 1
    finally:
        p.close()

    saved_cfg: dict = {}
    monkeypatch.setattr(paths_mod, "save_config", lambda **kw: saved_cfg.update(kw))

    new_projects_dir = tmp_path / "both-dbs-dest"
    cli.cmd_move_data(SimpleNamespace(folder=str(new_projects_dir)))
    out = capsys.readouterr().out

    assert "shared translation memory (tm.db), and shared workspace glossary (glossary.db)" in out
    assert saved_cfg.get("projects_dir") == str(new_projects_dir.resolve())
    assert not tm_mod.tm_db_path(projects_dir=projects_dir).exists()
    assert not wg_mod.glossary_db_path(projects_dir=projects_dir).exists()

    new_tm_db = tm_mod.tm_db_path(projects_dir=new_projects_dir)
    new_glossary_db = wg_mod.glossary_db_path(projects_dir=new_projects_dir)
    assert new_tm_db.is_file()
    assert new_glossary_db.is_file()
    db.close_pool(new_tm_db)
    db.close_pool(new_glossary_db)
