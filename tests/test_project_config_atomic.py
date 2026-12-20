"""Tests for per-project locked read-modify-write, atomic project.json writes, and Runner._settings cache."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from localie.adapters.bg3.loca import LocaEntry, write_loca
from localie.adapters.bg3.pak import write_pak
from localie.core import db, gamefiles, project as project_mod
from localie.core.project import Project
from localie.server import runner as runner_mod
from localie.server.runner import Runner

from .fixtures import make_game


@pytest.fixture()
def bg3_project(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    monkeypatch.setattr(project_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", projects_dir)
    game = make_game(tmp_path / "Baldurs Gate 3")
    live = game / "Data" / "Localization" / "English.pak"
    p = Project.create("Atomic Config Test", "bg3", "Greek", "el", source_path=str(live))
    p.update_settings({"game_dir": str(game)})
    try:
        yield p, game, live
    finally:
        p.close()
        db.close_all_pools()


def _make_reference_pak(path: Path) -> Path:
    loca = write_loca([LocaEntry("h10000001g0001g0001g0001g000000000001", 1, "Γεια σου")])
    write_pak(path, [("Localization/Greek/greek.loca", loca)])
    return path


def _tmp_files(folder: Path) -> list[Path]:
    return [p for p in folder.iterdir() if p.name.endswith(".tmp")]


def test_stale_import_source_preserves_concurrent_guardrail_settings(bg3_project):
    p_stale, _game, live = bg3_project
    p_fresh = Project(p_stale.folder)
    try:
        p_fresh.update_settings({
            "cli_only": True,
            "budget_cost_project": 12.5,
            "budget_tokens_day": 50_000,
            "api_fallbacks": "api:gemini:gemini-2.5-flash",
        })

        # Stale snapshot finishes import_source after settings changed on disk.
        p_stale.import_source(str(live))

        disk = json.loads((p_stale.folder / "project.json").read_text(encoding="utf-8"))
        assert disk["source_path"] == str(live)
        assert disk.get("imported_at")
        assert disk["settings"]["cli_only"] is True
        assert disk["settings"]["budget_cost_project"] == 12.5
        assert disk["settings"]["budget_tokens_day"] == 50_000
        assert disk["settings"]["api_fallbacks"] == "api:gemini:gemini-2.5-flash"

        # Stale instance's in-memory config/settings are synced with the merged result.
        assert p_stale.settings["cli_only"] is True
        assert p_stale.settings["budget_cost_project"] == 12.5
        assert p_stale.settings["budget_tokens_day"] == 50_000
        assert p_stale.settings["api_fallbacks"] == "api:gemini:gemini-2.5-flash"
    finally:
        p_fresh.close()


def test_stale_import_reference_preserves_concurrent_guardrail_settings(bg3_project, tmp_path):
    p_stale, _game, live = bg3_project
    p_stale.import_source(str(live))
    ref_pak = _make_reference_pak(tmp_path / "Greek.pak")

    p_fresh = Project(p_stale.folder)
    try:
        p_fresh.update_settings({
            "cli_only": True,
            "budget_cost_project": 3.25,
            "budget_tokens_day": 25_000,
            "api_fallbacks": "api:openai:gpt-4o-mini",
        })

        p_stale.import_reference(str(ref_pak))

        disk = json.loads((p_stale.folder / "project.json").read_text(encoding="utf-8"))
        assert disk["reference_path"] == str(ref_pak)
        assert disk["settings"]["cli_only"] is True
        assert disk["settings"]["budget_cost_project"] == 3.25
        assert disk["settings"]["budget_tokens_day"] == 25_000
        assert disk["settings"]["api_fallbacks"] == "api:openai:gpt-4o-mini"
        assert p_stale.settings["cli_only"] is True
        assert p_stale.settings["budget_cost_project"] == 3.25
    finally:
        p_fresh.close()


def test_stale_ensure_original_preserves_concurrent_guardrail_settings(bg3_project):
    p_stale, _game, live = bg3_project
    p_stale.import_source(str(live))
    p_fresh = Project(p_stale.folder)
    try:
        p_fresh.update_settings({
            "cli_only": True,
            "budget_cost_project": 7.75,
            "budget_tokens_day": 10_000,
            "api_fallbacks": "api:anthropic:claude-3-5-haiku",
        })

        res = gamefiles.ensure_original(p_stale)
        backup = live.with_name("English.pak.localie-original")
        assert res["backup"] == str(backup)

        disk = json.loads((p_stale.folder / "project.json").read_text(encoding="utf-8"))
        assert disk["source_path"] == str(backup)
        assert disk["settings"]["cli_only"] is True
        assert disk["settings"]["budget_cost_project"] == 7.75
        assert disk["settings"]["budget_tokens_day"] == 10_000
        assert disk["settings"]["api_fallbacks"] == "api:anthropic:claude-3-5-haiku"
        assert p_stale.settings["cli_only"] is True
        assert p_stale.config["source_path"] == str(backup)
    finally:
        p_fresh.close()


def test_stale_save_config_delta_preserves_concurrent_changes(bg3_project):
    p_stale, _game, _live = bg3_project
    p_fresh = Project(p_stale.folder)
    try:
        p_fresh.update_settings({"cli_only": True, "budget_cost_project": 9.0})

        p_stale.config["custom_note"] = "from-stale"
        p_stale.save_config()

        disk = json.loads((p_stale.folder / "project.json").read_text(encoding="utf-8"))
        assert disk["custom_note"] == "from-stale"
        assert disk["settings"]["cli_only"] is True
        assert disk["settings"]["budget_cost_project"] == 9.0
        assert p_stale.settings["cli_only"] is True
        assert p_stale.settings["budget_cost_project"] == 9.0
    finally:
        p_fresh.close()


def test_concurrent_disjoint_update_settings_stress(bg3_project):
    p_base, _game, _live = bg3_project
    folder = p_base.folder

    for iteration in range(40):
        p_a = Project(folder)
        p_b = Project(folder)
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def worker_a(it=iteration):
            try:
                barrier.wait()
                p_a.update_settings({
                    "cli_only": (it % 2 == 0),
                    "budget_tokens_day": 1000 + it,
                })
            except BaseException as exc:
                errors.append(exc)

        def worker_b(it=iteration):
            try:
                barrier.wait()
                p_b.update_settings({
                    "budget_cost_project": round(1.0 + it * 0.25, 2),
                    "api_fallbacks": f"api:gemini:model-{it}",
                })
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker_a)
        t2 = threading.Thread(target=worker_b)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        p_a.close()
        p_b.close()

        assert not errors, errors
        disk = json.loads((folder / "project.json").read_text(encoding="utf-8"))
        assert disk["settings"]["cli_only"] is (iteration % 2 == 0)
        assert disk["settings"]["budget_tokens_day"] == 1000 + iteration
        assert disk["settings"]["budget_cost_project"] == round(1.0 + iteration * 0.25, 2)
        assert disk["settings"]["api_fallbacks"] == f"api:gemini:model-{iteration}"

    assert _tmp_files(folder) == []


def test_atomic_replace_changes_inode_and_cleans_up_on_failure(bg3_project, monkeypatch):
    p, _game, _live = bg3_project
    cfg_path = p.folder / "project.json"
    assert _tmp_files(p.folder) == []

    ino_before = cfg_path.stat().st_ino
    p.update_settings({"cli_only": True})
    ino_after = cfg_path.stat().st_ino
    assert ino_after != ino_before
    assert _tmp_files(p.folder) == []

    # Simulate os.replace failure: temp file must be removed and previous project.json left intact.
    before_text = cfg_path.read_text(encoding="utf-8")
    before_ino = cfg_path.stat().st_ino

    def boom(_src, _dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="simulated replace failure"):
        p.update_settings({"cli_only": False, "budget_cost_project": 99.0})

    assert _tmp_files(p.folder) == []
    assert cfg_path.read_text(encoding="utf-8") == before_text
    assert cfg_path.stat().st_ino == before_ino
    assert p.settings["cli_only"] is True


def test_per_project_lock_is_reentrant_and_keyed_by_resolved_path(bg3_project, tmp_path):
    p, _game, _live = bg3_project
    lock_direct = project_mod._config_lock(p.folder)
    lock_unnormalized = project_mod._config_lock(p.folder / "." / ".." / p.folder.name)
    assert lock_direct is lock_unnormalized

    # Reentrant acquisition on the same thread must not deadlock.
    with lock_direct:
        p.update_settings({"cli_only": True})
    assert p.settings["cli_only"] is True

    # Symlink to the same folder resolves to the same lock when supported.
    link = tmp_path / "project_symlink"
    try:
        link.symlink_to(p.folder, target_is_directory=True)
    except OSError:
        return
    assert project_mod._config_lock(link) is lock_direct


def test_update_settings_preserves_validation_errors(bg3_project):
    p, _game, _live = bg3_project
    before = (p.folder / "project.json").read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="non-negative integer"):
        p.update_settings({"budget_tokens_day": True})
    with pytest.raises(ValueError, match="non-negative"):
        p.update_settings({"budget_tokens_day": -5})
    with pytest.raises(ValueError, match="non-negative number"):
        p.update_settings({"budget_cost_project": False})
    with pytest.raises(ValueError, match="non-negative number"):
        p.update_settings({"budget_cost_project": float("nan")})
    with pytest.raises(ValueError, match="non-negative number"):
        p.update_settings({"cli_only": True, "budget_cost_project": -1.0})

    # Validation failure must not partially mutate in-memory or on-disk settings.
    assert p.settings["cli_only"] is False
    assert (p.folder / "project.json").read_text(encoding="utf-8") == before


def test_runner_settings_cache_detects_same_mtime_and_same_size_atomic_replace(bg3_project):
    p, _game, _live = bg3_project
    cfg_path = p.folder / "project.json"
    p.update_settings({"budget_tokens_day": 1000})

    r = Runner(p.folder)
    first = r._settings()
    assert first["budget_tokens_day"] == 1000
    st1 = cfg_path.stat()
    assert r._settings_cache is not None
    assert r._settings_cache[0] == (st1.st_mtime_ns, st1.st_size, st1.st_ino)

    # Write a same-length value (1000 -> 2000) and reset mtime_ns back to st1.st_mtime_ns.
    p.update_settings({"budget_tokens_day": 2000})
    os.utime(cfg_path, ns=(st1.st_atime_ns, st1.st_mtime_ns))
    st2 = cfg_path.stat()
    assert st2.st_mtime_ns == st1.st_mtime_ns
    assert st2.st_size == st1.st_size
    assert st2.st_ino != st1.st_ino

    second = r._settings()
    assert second["budget_tokens_day"] == 2000
    assert r._settings_cache[0] == (st2.st_mtime_ns, st2.st_size, st2.st_ino)


def test_runner_settings_concurrent_readers_never_see_truncated_or_empty_settings(bg3_project):
    p, _game, _live = bg3_project
    p.update_settings({"cli_only": True, "budget_tokens_day": 5000})

    stop = threading.Event()
    errors: list[str] = []

    def writer():
        w = Project(p.folder)
        try:
            for i in range(150):
                w.update_settings({
                    "cli_only": (i % 2 == 0),
                    "budget_tokens_day": 5000 + i,
                    "budget_cost_project": round(1.0 + i * 0.1, 2),
                })
        except BaseException as exc:
            errors.append(f"writer: {exc!r}")
        finally:
            w.close()
            stop.set()

    def reader(idx: int):
        r = Runner(p.folder)
        reads = 0
        while not stop.is_set() or reads < 20:
            s = r._settings()
            if not s or "budget_tokens_day" not in s or "cli_only" not in s:
                errors.append(f"reader-{idx}: empty or incomplete settings {s!r}")
                return
            reads += 1
            if reads % 25 == 0:
                time.sleep(0)

    threads = [threading.Thread(target=writer)] + [
        threading.Thread(target=reader, args=(i,)) for i in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert not errors, errors
    assert _tmp_files(p.folder) == []
