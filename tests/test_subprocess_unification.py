"""Tests for unified subprocess supervision, bounded Unity layout workers, and locked jobs.coalesce."""
from __future__ import annotations

import ast
import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from localie.adapters.bg3 import game as bg3_game
from localie.adapters.bg3 import lslib
from localie.archives import iostore, ueaes, unity, unity_layouts
from localie.archives.base import ArchiveError
from localie.core import subprocess_supervisor as core_supervisor
from localie.server import app as server_app
from localie.server import jobs
from localie.server import runner as runner_mod
from localie.server import subprocess_supervisor as server_supervisor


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


def _make_hanging_script(tmp_path: Path, name: str, pid_file: Path, *, before_sleep: str = "") -> Path:
    script = tmp_path / name
    script.write_text(
        "import subprocess, sys, time\n"
        f"pid_file = {str(pid_file)!r}\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "with open(pid_file, 'w', encoding='utf-8') as f:\n"
        "    f.write(str(child.pid))\n"
        f"{before_sleep}\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    return script


# ---- 1. Core supervisor module & zero raw subprocess calls --------------------------------------

def test_server_supervisor_is_exact_reexport_of_core():
    assert server_supervisor is core_supervisor
    for name in ("spawn", "terminate_tree", "wait_bounded", "run_streaming", "run_captured"):
        assert hasattr(core_supervisor, name)
        assert getattr(server_supervisor, name) is getattr(core_supervisor, name)


def test_no_raw_subprocess_run_or_popen_outside_core_supervisor():
    repo_root = Path(__file__).resolve().parents[1]
    pkg_dir = repo_root / "localie"
    allowed = (pkg_dir / "core" / "subprocess_supervisor.py").resolve()
    offenders: list[str] = []

    for py_file in sorted(pkg_dir.rglob("*.py")):
        if py_file.resolve() == allowed:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"
                    and node.func.attr in ("run", "Popen")
                ):
                    rel = py_file.relative_to(repo_root)
                    offenders.append(f"{rel}:{node.lineno}: subprocess.{node.func.attr}")

    assert offenders == [], f"Raw subprocess calls found outside core supervisor: {offenders}"


# ---- 2. Hung external tools terminate process trees on timeout ----------------------------------

def test_retoc_timeout_kills_process_tree_and_raises_archive_error(tmp_path: Path, monkeypatch):
    pid_file = tmp_path / "retoc_child.pid"
    script = _make_hanging_script(tmp_path, "fake_retoc.py", pid_file)
    monkeypatch.setattr(iostore, "RETOC_TIMEOUT", 0.4)

    t0 = time.monotonic()
    with pytest.raises(ArchiveError, match=r"retoc .*timed out"):
        iostore._run_retoc(sys.executable, [str(script)])
    elapsed = time.monotonic() - t0

    assert elapsed < 5.0
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    time.sleep(0.2)
    assert not _pid_alive(child_pid), f"grandchild pid {child_pid} survived retoc timeout"


def test_runner_probe_cli_auth_timeout_kills_process_tree(tmp_path: Path, monkeypatch):
    pid_file = tmp_path / "probe_child.pid"
    script = _make_hanging_script(tmp_path, "fake_cli.py", pid_file)
    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: [sys.executable, str(script)] if eng == "claude" else None)

    t0 = time.monotonic()
    res = runner_mod.probe_cli_auth("claude", timeout=0.4)
    elapsed = time.monotonic() - t0

    assert elapsed < 5.0
    assert res["status"] == "unreachable"
    assert res["ok"] is False
    assert "Timed out" in res["message"]
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    time.sleep(0.2)
    assert not _pid_alive(child_pid), f"grandchild pid {child_pid} survived CLI probe timeout"


def test_lslib_and_ueaes_and_runner_quota_route_through_run_captured(tmp_path: Path, monkeypatch):
    recorded: list[tuple[list[str], float, str | None]] = []

    def fake_run_captured(cmd, *, stdin_text=None, timeout=30.0, **_kwargs):
        recorded.append((list(cmd), float(timeout), stdin_text))
        if "convert-loca" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "ok\n", "")
        if "/quota" in cmd:
            return subprocess.CompletedProcess(cmd, 0, '{"command":{"data":{"groups":[{"name":"G"}]}}}\n', "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(core_supervisor, "run_captured", fake_run_captured)

    fake_divine = tmp_path / "Divine.exe"
    fake_divine.write_bytes(b"MZ")
    monkeypatch.setattr(lslib, "LSLIB_DIVINE", fake_divine)
    lslib.convert_loca(tmp_path / "a.loca", tmp_path / "b.xml")

    fake_tool = tmp_path / "AESDumpster.exe"
    fake_exe = tmp_path / "Game.exe"
    fake_tool.write_bytes(b"MZ")
    fake_exe.write_bytes(b"MZ")
    assert ueaes.aesdumpster_keys(fake_exe, tool_path=fake_tool) == []

    groups = runner_mod.antigravity_quota(["agy"])
    assert groups == [{"name": "G"}]

    assert len(recorded) == 3
    assert recorded[0][0][:3] == [str(fake_divine), "-g", "bg3"]
    assert recorded[0][1] == 600.0
    assert recorded[1] == ([str(fake_tool), str(fake_exe)], 60.0, "\n")
    assert recorded[2] == (["agy", "-p", "/quota", "--output-format", "json"], 60.0, None)


# ---- 3. Unity Layouts bounded startup/read timeouts & supervised close --------------------------

def test_unity_layouts_start_timeout_kills_process_tree_and_marks_dead(tmp_path: Path, monkeypatch):
    pid_file = tmp_path / "layout_start_child.pid"
    script = _make_hanging_script(tmp_path, "hang_start_worker.py", pid_file)

    real_spawn = core_supervisor.spawn

    def spawn_hanging(_cmd, **kwargs):
        return real_spawn([sys.executable, str(script)], **kwargs)

    monkeypatch.setattr(core_supervisor, "spawn", spawn_hanging)

    lay = unity_layouts.Layouts(tmp_path, "2022.3.1f1", start_timeout=0.4, read_timeout=0.4)
    t0 = time.monotonic()
    res = lay.nodes("Assembly-CSharp.dll", "DialogueManager")
    elapsed = time.monotonic() - t0

    assert res is None
    assert elapsed < 5.0
    assert lay.dead is True
    assert "timed out" in lay.error.lower()
    assert lay._proc is None
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    time.sleep(0.2)
    assert not _pid_alive(child_pid), f"grandchild pid {child_pid} survived Layouts._start timeout"


def test_unity_layouts_ask_timeout_kills_hung_worker_and_recovers_for_next_class(tmp_path: Path, monkeypatch):
    pid_file = tmp_path / "layout_ask_child.pid"
    worker_script = tmp_path / "partial_hang_worker.py"
    worker_script.write_text(
        "import json, subprocess, sys, time\n"
        f"pid_file = {str(pid_file)!r}\n"
        "sys.stdout.buffer.write(json.dumps({'ready': True}).encode() + b'\\n')\n"
        "sys.stdout.buffer.flush()\n"
        "for raw in sys.stdin.buffer:\n"
        "    req = json.loads(raw)\n"
        "    if req['c'] == 'HangClass':\n"
        "        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "        with open(pid_file, 'w', encoding='utf-8') as f:\n"
        "            f.write(str(child.pid))\n"
        "        time.sleep(60)\n"
        "    sys.stdout.buffer.write(json.dumps({'nodes': [[0, 'MonoBehaviour', 'Base', 0]]}).encode() + b'\\n')\n"
        "    sys.stdout.buffer.flush()\n",
        encoding="utf-8",
    )

    real_spawn = core_supervisor.spawn
    spawned_pids: list[int] = []

    def spawn_worker(_cmd, **kwargs):
        proc = real_spawn([sys.executable, str(worker_script)], **kwargs)
        spawned_pids.append(proc.pid)
        return proc

    monkeypatch.setattr(core_supervisor, "spawn", spawn_worker)
    monkeypatch.setattr(unity_layouts, "_tree", lambda raw: raw)

    lay = unity_layouts.Layouts(tmp_path, "2022.3.1f1", start_timeout=5.0, read_timeout=0.4)
    try:
        # 1. Hung class unblocks after read_timeout, kills worker + grandchild, returns None
        t0 = time.monotonic()
        assert lay.nodes("Assembly-CSharp.dll", "HangClass") is None
        assert time.monotonic() - t0 < 5.0
        assert lay.dead is False
        assert lay._proc is None
        assert pid_file.is_file()
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        time.sleep(0.2)
        assert not _pid_alive(child_pid), f"grandchild pid {child_pid} survived Layouts._ask timeout"
        assert not _pid_alive(spawned_pids[0]), f"worker pid {spawned_pids[0]} survived Layouts._ask timeout"

        # 2. Subsequent class spawns a fresh worker and succeeds
        assert lay.nodes("Assembly-CSharp.dll", "GoodClass") == [[0, "MonoBehaviour", "Base", 0]]
        assert len(spawned_pids) == 2
        # 3. Cached reuse does not respawn
        assert lay.nodes("Assembly-CSharp.dll", "GoodClass") == [[0, "MonoBehaviour", "Base", 0]]
        assert len(spawned_pids) == 2
    finally:
        lay.close()

    time.sleep(0.2)
    for pid in spawned_pids:
        assert not _pid_alive(pid), f"worker pid {pid} survived Layouts.close()"


# ---- 4. Bounded _GENERATORS cache, idle eviction, atexit & lifespan shutdown --------------------

def test_unity_generators_bounded_lru_idle_eviction_and_close_all(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(unity, "_GENERATORS", {})
    monkeypatch.setattr(unity, "_GENERATOR_LAST_USED", {})
    monkeypatch.setattr(unity, "_MAX_GENERATORS", 2)
    monkeypatch.setattr(unity, "_GENERATOR_IDLE_TTL", 10.0)

    clock = [100.0]
    monkeypatch.setattr(unity.time, "monotonic", lambda: clock[0])

    closed: list[str] = []

    class FakeLayouts:
        def __init__(self, root: Path, version: str):
            self.root = Path(root)
            self.version = version
            self.closed = False

        def close(self) -> None:
            self.closed = True
            closed.append(self.root.name)

    monkeypatch.setattr(unity_layouts, "Layouts", FakeLayouts)

    g1 = unity._generator(tmp_path / "Game1", "2022.3")
    clock[0] += 1.0
    g2 = unity._generator(tmp_path / "Game2", "2022.3")
    # Reuse g1 within active scan -> same object, refreshed as MRU
    clock[0] += 1.0
    assert unity._generator(tmp_path / "Game1", "2022.3") is g1
    assert closed == []

    # Adding Game3 evicts LRU (Game2) and closes it
    clock[0] += 1.0
    g3 = unity._generator(tmp_path / "Game3", "2022.3")
    assert g2.closed is True
    assert g1.closed is False
    assert g3.closed is False
    assert closed == ["Game2"]

    # Advance past idle TTL -> accessing Game3 evicts idle Game1 and closes it
    clock[0] += 15.0
    assert unity._generator(tmp_path / "Game3", "2022.3") is g3
    assert g1.closed is True
    assert g3.closed is False
    assert closed == ["Game2", "Game1"]

    # close_all_generators closes remaining workers and empties the cache
    assert unity.close_all_generators() == 1
    assert g3.closed is True
    assert unity._GENERATORS == {}
    assert unity.close_all_generators() == 0


def test_lifespan_shutdown_closes_unity_generators(monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(runner_mod, "autostart", lambda: [])
    monkeypatch.setattr(runner_mod, "stop_all", lambda: called.append("runner.stop_all"))
    monkeypatch.setattr(unity, "close_all_generators", lambda: called.append("unity.close_all_generators") or 0)
    monkeypatch.setattr(server_app.db, "close_all_pools", lambda: called.append("db.close_all_pools"))

    async def _run_lifespan():
        async with server_app.lifespan(server_app.app):
            pass

    asyncio.run(_run_lifespan())
    assert called == ["runner.stop_all", "unity.close_all_generators", "db.close_all_pools"]


def test_unity_registers_close_all_generators_with_atexit():
    # Verify close_all_generators is registered as an atexit callback by running a quick subprocess check
    code = (
        "import atexit\n"
        "registered = []\n"
        "orig = atexit.register\n"
        "def spy(fn, *a, **kw):\n"
        "    registered.append(getattr(fn, '__name__', ''))\n"
        "    return orig(fn, *a, **kw)\n"
        "atexit.register = spy\n"
        "import localie.archives.unity\n"
        "assert 'close_all_generators' in registered, registered\n"
    )
    proc = core_supervisor.run_captured([sys.executable, "-c", code], timeout=15)
    assert proc.returncode == 0, proc.stderr


# ---- 5. jobs.coalesce locked state updates under concurrent polling -----------------------------

def test_jobs_coalesce_concurrent_get_observes_consistent_state():
    stop_polling = threading.Event()
    errors: list[BaseException] = []
    snapshots: list[dict] = []

    def work(batch: list, progress) -> dict:
        for i, item in enumerate(batch):
            progress(f"processing {item} ({i})")
            time.sleep(0.002)
        return {"count": len(batch)}

    job_id = jobs.coalesce("test-coalesce-lock", "qa", list(range(30)), work, project="test-proj")

    def poller():
        try:
            while not stop_polling.is_set():
                snap = jobs.get(job_id)
                if snap is None:
                    continue
                snapshots.append(snap)
                # Invariants that must hold under _LOCK:
                assert isinstance(snap["messages"], list)
                assert len(snap["messages"]) <= jobs.MAX_MESSAGES
                if snap["status"] == "done":
                    assert snap["result"] is not None
                if snap["finished_at"] is not None:
                    assert snap["status"] in ("done", "error", "cancelled")
        except BaseException as exc:
            errors.append(exc)

    pollers = [threading.Thread(target=poller, daemon=True) for _ in range(4)]
    for t in pollers:
        t.start()

    # Coalesce additional batches while worker and pollers are active
    for extra in range(30, 60, 5):
        jobs.coalesce("test-coalesce-lock", "qa", list(range(extra, extra + 5)), work, project="test-proj")
        time.sleep(0.005)

    deadline = time.monotonic() + 10.0
    final_snap = None
    while time.monotonic() < deadline:
        snap = jobs.get(job_id)
        if snap and snap["finished_at"] is not None:
            final_snap = snap
            break
        time.sleep(0.01)

    stop_polling.set()
    for t in pollers:
        t.join(timeout=2.0)

    assert not errors, f"Concurrent poller errors: {errors!r}"
    assert final_snap is not None
    assert final_snap["status"] == "done"
    assert final_snap["result"]["count"] == 60
    assert snapshots, "Expected at least one concurrent snapshot"


def test_jobs_coalesce_error_and_cancel_lock_invariants(caplog):
    # Error path sets status, redacted error, and finished_at atomically under _LOCK without exposing trace
    def failing(batch, progress):
        progress("about to fail")
        raise RuntimeError("boom in coalesce")

    with caplog.at_level("ERROR", logger="localie.server.jobs"):
        err_id = jobs.coalesce("test-coalesce-err", "qa", [1], failing, project="coalesce-slug")
        deadline = time.monotonic() + 5.0
        snap = None
        while time.monotonic() < deadline:
            snap = jobs.get(err_id)
            if snap and snap["finished_at"] is not None:
                break
            time.sleep(0.01)
    assert snap is not None
    assert snap["status"] == "error"
    assert snap["error"] == "Internal server error"
    assert "trace" not in snap
    assert snap["finished_at"] is not None
    assert any(
        err_id in rec.getMessage()
        and "qa" in rec.getMessage()
        and "coalesce-slug" in rec.getMessage()
        and rec.exc_info is not None
        for rec in caplog.records
    )

    # Cancel path appends "Stopped." and caps messages at MAX_MESSAGES
    started = threading.Event()
    proceed = threading.Event()

    def cancellable(batch, progress):
        for i in range(jobs.MAX_MESSAGES + 10):
            progress(f"line-{i}")
        started.set()
        proceed.wait(timeout=5.0)
        progress("after-cancel")
        return {"ok": True}

    cancel_id = jobs.coalesce("test-coalesce-cancel", "qa", [1], cancellable)
    assert started.wait(timeout=5.0)
    assert jobs.cancel(cancel_id) is True
    proceed.set()

    deadline = time.monotonic() + 5.0
    csnap = None
    while time.monotonic() < deadline:
        csnap = jobs.get(cancel_id)
        if csnap and csnap["finished_at"] is not None:
            break
        time.sleep(0.01)
    assert csnap is not None
    assert csnap["status"] == "cancelled"
    assert csnap["messages"][-1] == "Stopped."
    assert len(csnap["messages"]) <= jobs.MAX_MESSAGES
