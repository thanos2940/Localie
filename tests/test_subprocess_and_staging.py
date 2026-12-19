"""Tests for shared subprocess supervisor, CLI hardening, static file picker, and atomic task staging."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from localie import paths
from localie.core import db, glossary, tasks
from localie.core.project import Project
from localie.server import app as server
from localie.server import file_picker
from localie.server import runner as runner_mod
from localie.server import subprocess_supervisor
from localie.server.runner import Runner

from .fixtures import make_english_pak

FAKE = [sys.executable, str(Path(__file__).with_name("fake_agy.py"))]
AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}


def _asgi_post(path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, bytes]:
    raw = json.dumps(body or {}).encode("utf-8")
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    hdrs.append((b"content-type", b"application/json"))
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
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
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True)
        return str(pid) in (proc.stdout or "")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_done(r: Runner, timeout: float = 45.0) -> None:
    end = time.time() + timeout
    while r.running() and time.time() < end:
        time.sleep(0.1)
    assert not r.running(), "runner did not finish"


@pytest.fixture()
def project(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    pak = make_english_pak(tmp_path / "English.pak")
    p = Project.create("Supervisor Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    glossary.bootstrap(p.conn, min_freq=2)
    yield p
    runner_mod.drop(p.slug)
    p.close()
    db.close_all_pools()


# ---- AC1: build_command() model validation & engine_command() quote stripping ----

@pytest.mark.parametrize("engine", ["antigravity", "claude", "gemini"])
@pytest.mark.parametrize(
    "bad_model",
    [
        "--yolo",
        "-m",
        "-",
        "gemini-2.5-flash & calc",
        "gemini-2.5-flash|whoami",
        "gemini-2.5-flash;rm -rf /",
        "gemini-2.5-flash$(id)",
        "gemini-2.5-flash`id`",
        "gemini-2.5-flash%COMSPEC%",
        "gemini-2.5-flash^&calc",
        "gemini-2.5-flash>out.txt",
        "gemini-2.5-flash\ncalc",
        "gemini-2.5-flash\rcalc",
        "gemini-2.5-flash\x00evil",
        "gemini 2.5 flash",
        '"gemini-2.5-flash"',
        "a" * 129,
    ],
)
def test_build_command_rejects_unsafe_model_ids(engine, bad_model):
    with pytest.raises(ValueError, match="invalid model identifier"):
        runner_mod.build_command(engine, ["cli"], bad_model, "Hello", extra_flags=())


@pytest.mark.parametrize("engine", ["antigravity", "claude", "gemini"])
@pytest.mark.parametrize(
    "good_model",
    ["", "gemini-2.5-flash", "claude-sonnet-4-6", "models/gemini-2.5-pro", "llama3:8b", "vertex@1.0_beta"],
)
def test_build_command_accepts_valid_model_ids(engine, good_model):
    cmd, _stdin, _env = runner_mod.build_command(engine, ["cli"], good_model, "Hello", extra_flags=())
    if good_model:
        assert good_model in cmd
    else:
        assert "--model" not in cmd and "-m" not in cmd


def test_call_model_rejects_invalid_model_without_spawning(tmp_path):
    called = []
    reply = runner_mod.call_model(
        "gemini",
        [sys.executable, "-c", "import sys; sys.exit(0)"],
        "gemini-2.5-flash & calc",
        "Hello",
        tmp_path,
        threading.Event(),
        on_proc=lambda p: called.append(p),
    )
    assert reply.failure == "error"
    assert "invalid model identifier" in reply.message
    assert not called


def test_engine_command_strips_wrapper_quotes_and_preserves_windows_paths(monkeypatch):
    # Restore real engine_command (tests/conftest.py stubs it globally)
    monkeypatch.undo()
    monkeypatch.setenv(
        "LOCALIE_ANTIGRAVITY_CMD",
        r'"C:\Program Files\My Tool\agy.exe" --profile="C:\My Config\p.json" "arg with spaces"',
    )
    cmd = runner_mod.engine_command("antigravity")
    assert cmd == [
        r"C:\Program Files\My Tool\agy.exe",
        r"--profile=C:\My Config\p.json",
        "arg with spaces",
    ]


# ---- AC2: gemini_cli() resolves npm .cmd wrappers to direct Node execution ----

def test_gemini_cli_resolves_npm_cmd_wrapper_from_shim(tmp_path, monkeypatch):
    npm_dir = tmp_path / "AppData" / "Roaming" / "npm"
    entry = npm_dir / "node_modules" / "@google" / "gemini-cli" / "dist" / "index.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("console.log('ok');\n", encoding="utf-8")
    node_bin = npm_dir / ("node.exe" if os.name == "nt" else "node")
    node_bin.write_text("", encoding="utf-8")
    cmd_file = npm_dir / "gemini.cmd"
    cmd_file.write_text(
        '@ECHO off\r\n"%_prog%" "%dp0%\\node_modules\\@google\\gemini-cli\\dist\\index.js" %*\r\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))
    resolved = paths.gemini_cli()
    assert isinstance(resolved, list)
    assert resolved == [str(node_bin), str(entry.resolve())]


def test_gemini_cli_resolves_npm_cmd_wrapper_from_package_json_and_falls_back(tmp_path, monkeypatch):
    npm_dir = tmp_path / "AppData" / "Roaming" / "npm"
    pkg_dir = npm_dir / "node_modules" / "@google" / "gemini-cli"
    entry = pkg_dir / "bin" / "custom-entry.mjs"
    entry.parent.mkdir(parents=True)
    entry.write_text("export {};\n", encoding="utf-8")
    (pkg_dir / "package.json").write_text(json.dumps({"bin": {"gemini": "bin/custom-entry.mjs"}}), encoding="utf-8")
    node_bin = npm_dir / "node"
    node_bin.write_text("", encoding="utf-8")
    cmd_file = npm_dir / "gemini.cmd"
    cmd_file.write_text("@ECHO off\r\nREM no explicit dp0 path\r\n", encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))

    resolved = paths.gemini_cli()
    assert resolved == [str(node_bin), str(entry.resolve())]

    # When entrypoint does not exist, fall back cleanly to the .cmd path
    entry.unlink()
    fallback = paths.gemini_cli()
    assert fallback == str(cmd_file)


# ---- AC3: call_model() large prompts without deadlock + nested child cleanup ----

def test_call_model_handles_large_prompt_without_pipe_deadlock(tmp_path):
    script = tmp_path / "big_io.py"
    script.write_text(
        "import json, sys\n"
        "# Emit >128KB to stdout BEFORE reading stdin — synchronous stdin.write() would deadlock here.\n"
        "for i in range(600):\n"
        "    sys.stdout.write(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': ''}}) + ' ' * 256 + '\\n')\n"
        "sys.stdout.flush()\n"
        "data = sys.stdin.read()\n"
        "sys.stdout.write(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': f'len={len(data)}', 'usage': {'input_tokens': 10, 'output_tokens': 5}}}) + '\\n')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )
    big_prompt = "A" * 350_000
    t0 = time.monotonic()
    reply = runner_mod.call_model("antigravity", [sys.executable, str(script)], "fake-1", big_prompt, tmp_path, threading.Event())
    elapsed = time.monotonic() - t0
    assert reply.failure == ""
    assert reply.text.startswith("len=")
    assert int(reply.text.split("=")[1]) >= 350_000
    assert elapsed < 15.0


def _make_nested_sleeper(tmp_path: Path, pid_file: Path) -> Path:
    script = tmp_path / "nested_sleeper.py"
    script.write_text(
        "import json, subprocess, sys, time\n"
        "if '--help' in sys.argv:\n"
        "    sys.exit(0)\n"
        f"pid_file = {str(pid_file)!r}\n"
        "# Spawn a grandchild that inherits stdout and sleeps for 60s.\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "with open(pid_file, 'w', encoding='utf-8') as f:\n"
        "    f.write(str(child.pid))\n"
        "sys.stdout.write(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': 'partial'}}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    return script


def test_call_model_kills_nested_child_on_timeout_without_hanging(tmp_path, monkeypatch):
    pid_file = tmp_path / "child_timeout.pid"
    script = _make_nested_sleeper(tmp_path, pid_file)
    monkeypatch.setattr(runner_mod, "CALL_TIMEOUT", 1)
    monkeypatch.setattr(runner_mod, "CALL_TIMEOUT_GRACE", 0)
    monkeypatch.setattr(runner_mod, "WAIT_GRACE", 2.0)

    t0 = time.monotonic()
    reply = runner_mod.call_model("antigravity", [sys.executable, str(script)], "fake-1", "hi", tmp_path, threading.Event())
    elapsed = time.monotonic() - t0

    assert elapsed < 8.0, f"call_model hung for {elapsed:.1f}s on timeout"
    assert reply.failure != ""
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    time.sleep(0.2)
    assert not _pid_alive(child_pid), f"grandchild pid {child_pid} survived timeout kill"


def test_call_model_kills_nested_child_on_stop_event_without_hanging(tmp_path, monkeypatch):
    pid_file = tmp_path / "child_stop.pid"
    script = _make_nested_sleeper(tmp_path, pid_file)
    monkeypatch.setattr(runner_mod, "WAIT_GRACE", 2.0)

    stop = threading.Event()

    def trigger_stop():
        deadline = time.monotonic() + 5.0
        while not pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.1)
        stop.set()

    stopper = threading.Thread(target=trigger_stop, daemon=True)
    stopper.start()

    t0 = time.monotonic()
    reply = runner_mod.call_model("antigravity", [sys.executable, str(script)], "fake-1", "hi", tmp_path, stop)
    elapsed = time.monotonic() - t0
    stopper.join(timeout=2.0)

    assert elapsed < 8.0, f"call_model hung for {elapsed:.1f}s on stop_event"
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    time.sleep(0.2)
    assert not _pid_alive(child_pid), f"grandchild pid {child_pid} survived stop_event kill"


# ---- AC4: POST /api/pick-file static module, HTTP 409 lock, structured errors ----

def test_pick_file_uses_static_module_and_no_inline_python(monkeypatch):
    captured: dict = {}

    def fake_run(cmd, *, stdin_text=None, timeout=30.0, **_kwargs):
        captured["cmd"] = cmd
        captured["stdin_text"] = stdin_text
        captured["timeout"] = timeout
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"path": "/tmp/example.pak"}), "")

    monkeypatch.setattr(subprocess_supervisor, "run_captured", fake_run)
    status, body = _asgi_post("/api/pick-file", {"title": "Pick game", "folder": False}, AUTH)
    assert status == 200
    assert json.loads(body) == {"path": str(Path("/tmp/example.pak"))}
    assert captured["cmd"] == [sys.executable, "-m", "localie.server.file_picker"]
    assert "-c" not in captured["cmd"]
    payload = json.loads(captured["stdin_text"])
    assert payload["title"] == "Pick game"
    assert payload["folder"] is False
    assert captured["timeout"] == server.PICK_FILE_TIMEOUT
    assert server.PICK_FILE_TIMEOUT < 600


def test_pick_file_returns_409_on_concurrent_requests(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def slow_run(cmd, *, stdin_text=None, timeout=30.0, **_kwargs):
        entered.set()
        release.wait(timeout=5.0)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"path": ""}), "")

    monkeypatch.setattr(subprocess_supervisor, "run_captured", slow_run)

    first_result: list[tuple[int, bytes]] = []
    t = threading.Thread(target=lambda: first_result.append(_asgi_post("/api/pick-file", {}, AUTH)))
    t.start()
    assert entered.wait(timeout=3.0)

    try:
        status2, body2 = _asgi_post("/api/pick-file", {}, AUTH)
        assert status2 == 409
        assert "already open" in json.loads(body2)["detail"].lower()
    finally:
        release.set()
        t.join(timeout=5.0)

    assert first_result and first_result[0][0] == 200
    # Lock must be released after completion
    status3, _ = _asgi_post("/api/pick-file", {}, AUTH)
    assert status3 == 200


def test_pick_file_surfaces_non_zero_exit_and_timeout_errors(monkeypatch):
    def failing_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 3, "", "Native file picker is unavailable (no DISPLAY)")

    monkeypatch.setattr(subprocess_supervisor, "run_captured", failing_run)
    status, body = _asgi_post("/api/pick-file", {}, AUTH)
    assert status == 500
    data = json.loads(body)
    assert "unavailable" in data["error"].lower()
    assert data["returncode"] == 3

    def timeout_run(cmd, **_kwargs):
        raise subprocess.TimeoutExpired(cmd, server.PICK_FILE_TIMEOUT)

    monkeypatch.setattr(subprocess_supervisor, "run_captured", timeout_run)
    status_t, body_t = _asgi_post("/api/pick-file", {}, AUTH)
    assert status_t == 504
    assert "timed out" in json.loads(body_t)["detail"].lower()


def test_file_picker_module_validates_bad_json():
    proc = subprocess_supervisor.run_captured(
        [sys.executable, "-m", "localie.server.file_picker"],
        stdin_text='{"types": "not-a-list"}',
        timeout=15,
    )
    assert proc.returncode == 2
    assert "Invalid file picker parameters" in proc.stderr


# ---- AC5: Atomic task staging rollback & orphaned task recovery in Runner._batch() ----

def test_failed_write_workspace_rolls_back_sqlite_claim(project, monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("simulated disk full")

    monkeypatch.setattr(tasks, "_write_workspace", boom)

    with pytest.raises(OSError, match="simulated disk full"):
        tasks.claim(project, kind="translate", agent="runner:test")

    assert project.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    assert project.conn.execute("SELECT count(*) FROM task_items").fetchone()[0] == 0
    assert project.conn.execute("SELECT count(*) FROM units WHERE task_id IS NOT NULL").fetchone()[0] == 0
    assert project.conn.execute("SELECT count(*) FROM units WHERE status='claimed'").fetchone()[0] == 0
    work_dir = project.path("work")
    if work_dir.exists():
        assert list(work_dir.iterdir()) == []


def test_failed_glossary_staging_leaves_no_open_task_or_temp_dir(project, monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("simulated glossary write failure")

    monkeypatch.setattr(tasks, "_write_glossary_workspace", boom)

    with pytest.raises(OSError, match="simulated glossary write failure"):
        tasks.claim_glossary(project, agent="runner:test")

    assert project.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    assert project.conn.execute("SELECT count(*) FROM task_items").fetchone()[0] == 0
    work_dir = project.path("work")
    if work_dir.exists():
        assert list(work_dir.iterdir()) == []


def test_deleted_or_corrupted_task_json_releases_orphan_and_continues_runner(project):
    # Create an open runner task and delete its task.json (simulating manual deletion or crash)
    info1 = tasks.claim(project, kind="translate", unit_kind="rules", agent="runner:antigravity/fake-1", commands=False)
    assert info1 is not None
    (Path(info1["path"]) / tasks.MANIFEST).unlink()

    # Create a second open runner task with corrupted task.json
    info2 = tasks.claim(project, kind="translate", unit_kind="narration", agent="runner:antigravity/fake-1", commands=False)
    assert info2 is not None
    (Path(info2["path"]) / tasks.MANIFEST).write_text("{corrupt json", encoding="utf-8")

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "lanes": 2})
    _wait_done(r)

    assert r.status == "done", f"expected runner to recover and finish, got {r.status}: {r.message}"
    # Both orphaned tasks were released automatically
    for tid in (info1["id"], info2["id"]):
        row = project.conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()
        assert row["status"] == "released"
    # All units (including those from the released orphaned tasks) were translated
    remaining = project.conn.execute("SELECT count(*) FROM units WHERE status IN ('new', 'claimed')").fetchone()[0]
    assert remaining == 0
    assert any("releasing orphaned task" in e["text"] for e in r.log_lines)
