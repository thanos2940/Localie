"""Tests for linked game groups, fast target-language cloning, and group patch sync."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from localie.core import db, gamefolder, project as proj_mod
from localie.paths import DEFAULTS_DIR
from localie.server import app as server
from localie.server import jobs, runner
from tests.test_gui_backend import AUTH, _call


def _setup_workspace(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    return projects_dir


def _create_sample_game(tmp_path: Path, monkeypatch, name: str = "Hades II — Greek", title: str = "Hades II"):
    projects_dir = _setup_workspace(tmp_path, monkeypatch)
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    loc_file = game_dir / "strings.json"
    loc_file.write_text(
        json.dumps({
            "keep_me": "Welcome to the Underworld.",
            "change_me": "Defeat Chronos.",
            "remove_me": "Old placeholder line.",
        }, indent=2),
        encoding="utf-8",
    )
    resources = [{
        "path": "strings.json",
        "format": "json",
        "language": "en",
        "install": "replace",
        "strings": 3,
    }]
    res = gamefolder.create_project(
        name=name,
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=resources,
        title=title,
        engine={"id": "unknown", "name": "Unknown"},
    )
    return res["slug"], projects_dir, game_dir, loc_file


def _poll_job(job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, body = _call("GET", f"/api/jobs/{job_id}", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        if data["status"] in ("done", "error", "cancelled"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")


def test_compute_game_group_normalization_and_legacy_backfill(tmp_path, monkeypatch):
    assert proj_mod.normalize_game_dir(r"D:\Games\Baldur's Gate 3\\") == "d:/games/baldur's gate 3"
    assert proj_mod.normalize_game_dir("d:/games/baldur's gate 3/") == "d:/games/baldur's gate 3"

    g1 = proj_mod.compute_game_group({"game": "generic", "game_title": "Hades II", "settings": {"game_dir": r"D:\Games\Hades II"}})
    g2 = proj_mod.compute_game_group({"game": "generic", "game_title": "Hades II", "settings": {"game_dir": "d:/games/hades ii/"}})
    assert g1 == g2

    slug, projects_dir, _game_dir, _loc_file = _create_sample_game(tmp_path, monkeypatch)
    cfg_path = projects_dir / slug / "project.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    original_group = cfg.pop("game_group")
    assert original_group
    # Simulate a legacy project without game_group in project.json
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    status, body = _call("GET", "/api/projects", headers=AUTH)
    assert status == 200
    items = json.loads(body)
    assert len(items) == 1
    assert items[0]["slug"] == slug
    assert items[0]["game_group"] == original_group
    assert items[0]["game_title"] == "Hades II"

    # Legacy project.json was not mutated on disk during dynamic backfill
    disk_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "game_group" not in disk_cfg


def test_add_language_clones_source_only_with_hardlinks(tmp_path, monkeypatch):
    slug, projects_dir, _game_dir, _loc_file = _create_sample_game(tmp_path, monkeypatch)

    with server.opened(slug) as p:
        p.write_text("context_guide.md", "Custom Underworld context guide.")
        p.write_text("style_rules.md", "Custom Greek style rules that must NOT be copied.")
        with db.Tx(p.conn):
            # Mark one unit translated, one skip, one obsolete
            rows = list(p.conn.execute("SELECT id, uid FROM units ORDER BY id"))
            p.conn.execute(
                "UPDATE units SET target='Καλώς ήρθες.', target_f='Καλώς ήρθες.', ref='Ref', "
                "status='reviewed', origin='human', flags='[{\"code\":\"len\"}]', note='n', attempts=2, risk=40 "
                "WHERE id=?",
                (rows[0]["id"],),
            )
            p.conn.execute("UPDATE units SET status='skip' WHERE id=?", (rows[1]["id"],))
            p.conn.execute("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                           (rows[0]["id"], "Old", "human", db.now()))
            p.conn.execute(
                "INSERT INTO dialogs(grp, path, synopsis, trigger, category, lines) VALUES (?,?,?,?,?,?)",
                ("dlg_intro", "intro.json", "Opening scene", "on_start", "story", 3),
            )
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, gender, note, status, freq, origin, updated_at) "
                "VALUES ('Chronos', 'Κρόνος', 'character', 'masculine', 'Titan of Time', 'approved', 12, 'human', ?)",
                (db.now(),),
            )
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, freq, origin, updated_at) "
                "VALUES ('RejectedTerm', 'ΟΧΙ', 'other', 'rejected', 1, 'human', ?)",
                (db.now(),),
            )
            p.conn.execute(
                "INSERT INTO tasks(id, kind, status, agent, unit_count, path, created_at) "
                "VALUES ('t1', 'translate', 'submitted', 'claude', 1, 'work/t1', ?)",
                (db.now(),),
            )
            db.add_usage(p.conn, "claude", "claude-sonnet", calls=1, tokens_in=100, tokens_out=50)
        src_stats = p.stats()
        src_group = p.game_group

    status, body = _call(
        "POST",
        f"/api/p/{slug}/add-language",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({
            "target_code": "fr",
            "target_lang": "French",
            "copy_context_guide": True,
            "copy_glossary": True,
        }).encode(),
    )
    assert status == 200, body.decode()
    created = json.loads(body)
    fr_slug = created["slug"]
    assert created["game_group"] == src_group
    assert created["target_code"] == "fr"
    assert created["target_lang"] == "French"
    assert created["active"] == src_stats["active"]
    assert created["done"] == 0
    assert created["cloned"]["hardlinked"] >= 1

    # Verify hardlinked source/originals/ file shares the same inode, while manifest.json is copied (not hardlinked)
    src_orig = next((projects_dir / slug / "source" / "originals").iterdir())
    fr_orig = projects_dir / fr_slug / "source" / "originals" / src_orig.name
    assert fr_orig.is_file()
    assert os.stat(src_orig).st_ino == os.stat(fr_orig).st_ino

    src_man = projects_dir / slug / "source" / "manifest.json"
    fr_man = projects_dir / fr_slug / "source" / "manifest.json"
    assert fr_man.read_text(encoding="utf-8") == src_man.read_text(encoding="utf-8")
    assert os.stat(src_man).st_ino != os.stat(fr_man).st_ino

    with server.opened(fr_slug) as fp:
        # Context guide copied; style_rules.md comes from DEFAULTS_DIR, NOT source sibling
        assert fp.read_text("context_guide.md") == "Custom Underworld context guide."
        assert fp.read_text("style_rules.md") == (DEFAULTS_DIR / "style_default.md").read_text(encoding="utf-8")
        assert "Custom Greek style rules" not in fp.read_text("style_rules.md")

        # Units: exact active count, zero target/ref/origin/flags, statuses reset to new/skip
        units = list(fp.conn.execute("SELECT * FROM units ORDER BY id"))
        assert len(units) == 3
        assert sum(1 for u in units if u["status"] == "new") == 2
        assert sum(1 for u in units if u["status"] == "skip") == 1
        for u in units:
            assert u["target"] is None
            assert u["target_f"] is None
            assert u["ref"] is None
            assert u["origin"] is None
            assert u["flags"] is None
            assert u["attempts"] == 0
            assert u["risk"] == 0

        # Dialogs cloned
        dialogs = list(fp.conn.execute("SELECT * FROM dialogs"))
        assert len(dialogs) == 1
        assert dialogs[0]["grp"] == "dlg_intro"
        assert dialogs[0]["synopsis"] == "Opening scene"

        # Glossary: only non-rejected terms, with translation & gender cleared and status='candidate'
        gloss = list(fp.conn.execute("SELECT * FROM glossary"))
        assert len(gloss) == 1
        assert gloss[0]["term"] == "Chronos"
        assert gloss[0]["translation"] is None
        assert gloss[0]["gender"] is None
        assert gloss[0]["status"] == "candidate"
        assert gloss[0]["note"] == "Titan of Time"

        # History, tasks, usage never copied
        assert fp.conn.execute("SELECT count(*) FROM history").fetchone()[0] == 0
        assert fp.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
        assert fp.conn.execute("SELECT count(*) FROM usage").fetchone()[0] == 0


def test_add_language_hardlink_fallback_and_optional_flags(tmp_path, monkeypatch):
    slug, projects_dir, _game_dir, _loc_file = _create_sample_game(tmp_path, monkeypatch)

    with server.opened(slug) as p:
        p.write_text("context_guide.md", "Source context guide.")
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, status, updated_at) VALUES ('Hades', 'Άδης', 'approved', ?)",
                (db.now(),),
            )

    def _fail_link(_src, _dst):
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", _fail_link)

    status, body = _call(
        "POST",
        f"/api/p/{slug}/add-language",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({
            "target_code": "de",
            "target_lang": "German",
            "copy_context_guide": False,
            "copy_glossary": False,
        }).encode(),
    )
    assert status == 200, body.decode()
    created = json.loads(body)
    de_slug = created["slug"]
    assert created["cloned"]["hardlinked"] == 0
    assert created["cloned"]["copied"] >= 1

    src_orig = next((projects_dir / slug / "source" / "originals").iterdir())
    de_orig = projects_dir / de_slug / "source" / "originals" / src_orig.name
    assert de_orig.read_bytes() == src_orig.read_bytes()

    with server.opened(de_slug) as dp:
        assert dp.read_text("context_guide.md") == ""
        assert dp.conn.execute("SELECT count(*) FROM glossary").fetchone()[0] == 0


def test_add_language_rejects_duplicate_target_code_in_group(tmp_path, monkeypatch):
    slug, _projects_dir, _game_dir, _loc_file = _create_sample_game(tmp_path, monkeypatch)

    status, body = _call(
        "POST",
        f"/api/p/{slug}/add-language",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({"target_code": "el", "target_lang": "Greek"}).encode(),
    )
    assert status == 409, body.decode()


def test_delete_sibling_leaves_other_languages_intact(tmp_path, monkeypatch):
    slug, projects_dir, _game_dir, _loc_file = _create_sample_game(tmp_path, monkeypatch)

    status, body = _call(
        "POST",
        f"/api/p/{slug}/add-language",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({"target_code": "fr", "target_lang": "French"}).encode(),
    )
    assert status == 200
    fr_slug = json.loads(body)["slug"]

    del_status, _ = _call("DELETE", f"/api/p/{fr_slug}", headers=AUTH)
    assert del_status == 200
    assert not (projects_dir / fr_slug).exists()
    assert (projects_dir / slug).is_dir()

    # Original sibling and its source/originals remain intact
    with server.opened(slug) as p:
        assert p.stats()["active"] == 3
        orig = next((p.folder / "source" / "originals").iterdir())
        assert orig.is_file()
        assert "Welcome to the Underworld." in orig.read_text(encoding="utf-8")


def test_group_rescan_reads_game_dir_once_and_propagates_to_all_siblings(tmp_path, monkeypatch):
    slug, projects_dir, game_dir, loc_file = _create_sample_game(tmp_path, monkeypatch)

    # Clone French and German siblings
    for code, lang in (("fr", "French"), ("de", "German")):
        st, b = _call(
            "POST",
            f"/api/p/{slug}/add-language",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"target_code": code, "target_lang": lang}).encode(),
        )
        assert st == 200, b.decode()

    status, body = _call("GET", "/api/projects", headers=AUTH)
    assert status == 200
    all_projs = json.loads(body)
    assert len(all_projs) == 3
    group_id = all_projs[0]["game_group"]
    assert {p["game_group"] for p in all_projs} == {group_id}

    slugs_by_code = {p["target_code"]: p["slug"] for p in all_projs}

    # Add translations to unchanged + changed lines in Greek and French
    for code, kept_tr, changed_tr in (
        ("el", "Καλώς ήρθες στον Κάτω Κόσμο.", "Νίκησε τον Κρόνο."),
        ("fr", "Bienvenue aux Enfers.", "Vaincs Chronos."),
    ):
        with server.opened(slugs_by_code[code]) as p:
            with db.Tx(p.conn):
                p.conn.execute(
                    "UPDATE units SET target=?, status='reviewed', origin='human' WHERE uid LIKE '%:keep_me'",
                    (kept_tr,),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='human' WHERE uid LIKE '%:change_me'",
                    (changed_tr,),
                )

    # Simulate a game patch in game_dir
    loc_file.write_text(
        json.dumps({
            "keep_me": "Welcome to the Underworld.",
            "change_me": "Defeat Chronos before dawn!",
            "added_me": "A new boon awaits.",
        }, indent=2),
        encoding="utf-8",
    )

    # Count how many times the live game file is read from game_dir
    read_calls = 0
    orig_read_bytes = Path.read_bytes

    def counting_read_bytes(self):
        nonlocal read_calls
        if self.resolve() == loc_file.resolve():
            read_calls += 1
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)

    res_status, res_body = _call(
        "POST",
        f"/api/game-groups/{group_id}/rescan",
        headers={**AUTH, "Content-Type": "application/json"},
        body=b"{}",
    )
    assert res_status == 200, res_body.decode()
    job_info = json.loads(res_body)
    done = _poll_job(job_info["job"])
    assert done["status"] == "done", done
    result = done["result"]

    # Game file was read ONCE for all 3 sibling languages
    assert read_calls == 1
    assert result["changed_files"] == ["strings.json"]
    assert result["errors"] == []
    assert len(result["projects"]) == 3
    for row in result["projects"]:
        assert row["added"] == 1
        assert row["changed"] == 1
        assert row["obsolete"] == 1

    # Verify unchanged translations preserved and changed/added/obsolete applied in every sibling
    for code, expected_kept in (("el", "Καλώς ήρθες στον Κάτω Κόσμο."), ("fr", "Bienvenue aux Enfers."), ("de", None)):
        with server.opened(slugs_by_code[code]) as p:
            by_key = {r["uid"].split(":", 1)[1]: r for r in p.conn.execute("SELECT uid, source, target, status FROM units")}
            assert by_key["keep_me"]["target"] == expected_kept
            if expected_kept is not None:
                assert by_key["keep_me"]["status"] == "reviewed"
            assert by_key["change_me"]["source"] == "Defeat Chronos before dawn!"
            assert by_key["change_me"]["status"] == "new"
            assert by_key["added_me"]["source"] == "A new boon awaits."
            assert by_key["added_me"]["status"] == "new"
            assert by_key["remove_me"]["status"] == "obsolete"


def test_single_project_refresh_preserves_backup_after_sibling_export(tmp_path, monkeypatch):
    from localie.core import gamefiles

    el_slug, projects_dir, game_dir, loc_file = _create_sample_game(tmp_path, monkeypatch)
    orig_bytes = loc_file.read_bytes()

    st, b = _call(
        "POST",
        f"/api/p/{el_slug}/add-language",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({"target_code": "fr", "target_lang": "French"}).encode(),
    )
    assert st == 200, b.decode()
    fr_slug = json.loads(b)["slug"]

    # Translate Greek sibling and export to shared game_dir
    with server.opened(el_slug) as p_el:
        with db.Tx(p_el.conn):
            p_el.conn.execute(
                "UPDATE units SET target='Καλώς ήρθες στον Κάτω Κόσμο.', status='translated' WHERE uid LIKE '%:keep_me'"
            )
            p_el.conn.execute(
                "UPDATE units SET target='Νίκησε τον Κρόνο.', status='translated' WHERE uid LIKE '%:change_me'"
            )
        gamefiles.export_to_game(p_el)

    backup_file = game_dir / ("strings.json" + gamefolder.BACKUP)
    assert backup_file.is_file()
    assert backup_file.read_bytes() == orig_bytes
    assert "Καλώς ήρθες" in loc_file.read_text(encoding="utf-8")

    # Running single-project refresh on French sibling must recognize Greek's export hash,
    # preserve .localie-original backup, and import zero Greek translations as source text.
    with server.opened(fr_slug) as p_fr:
        res = gamefolder.refresh(p_fr)
        assert res["changed"] == []
        sources = {r["source"] for r in p_fr.conn.execute("SELECT source FROM units")}
        assert "Welcome to the Underworld." in sources
        assert "Defeat Chronos." in sources
        assert not any("Καλώς ήρθες" in s or "Νίκησε" in s for s in sources)

    assert backup_file.read_bytes() == orig_bytes


def test_single_project_refresh_with_unreadable_sibling_db_preserves_backup(tmp_path, monkeypatch):
    from localie.core import gamefiles

    el_slug, projects_dir, game_dir, loc_file = _create_sample_game(tmp_path, monkeypatch)
    orig_bytes = loc_file.read_bytes()

    st, b = _call(
        "POST",
        f"/api/p/{el_slug}/add-language",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({"target_code": "fr", "target_lang": "French"}).encode(),
    )
    assert st == 200, b.decode()
    fr_slug = json.loads(b)["slug"]

    # Export Greek sibling so .localie-original exists and live file has Greek text
    with server.opened(el_slug) as p_el:
        with db.Tx(p_el.conn):
            p_el.conn.execute(
                "UPDATE units SET target='Καλώς ήρθες στον Κάτω Κόσμο.', status='translated' WHERE uid LIKE '%:keep_me'"
            )
        gamefiles.export_to_game(p_el)

    backup_file = game_dir / ("strings.json" + gamefolder.BACKUP)
    assert backup_file.read_bytes() == orig_bytes

    # Corrupt Greek sibling's SQLite DB so its export hashes cannot be inspected
    db.close_all_pools()
    (projects_dir / el_slug / "localie.db").write_bytes(b"not a valid sqlite database")

    # Single-project refresh on French sibling must be conservative and NOT overwrite backup
    with server.opened(fr_slug) as p_fr:
        res = gamefolder.refresh(p_fr)
        assert res["changed"] == []
        sources = {r["source"] for r in p_fr.conn.execute("SELECT source FROM units")}
        assert "Welcome to the Underworld." in sources
        assert not any("Καλώς ήρθες" in s for s in sources)

    assert backup_file.read_bytes() == orig_bytes


def test_group_rescan_validates_body_and_reports_corrupt_sibling_errors(tmp_path, monkeypatch):
    el_slug, projects_dir, _game_dir, _loc_file = _create_sample_game(tmp_path, monkeypatch)
    st, b = _call(
        "POST",
        f"/api/p/{el_slug}/add-language",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({"target_code": "fr", "target_lang": "French"}).encode(),
    )
    assert st == 200, b.decode()
    fr_slug = json.loads(b)["slug"]

    status, body = _call("GET", "/api/projects", headers=AUTH)
    assert status == 200
    group_id = json.loads(body)[0]["game_group"]

    # Unknown fields and non-boolean flags must be rejected by GroupRescanRequest
    for bad_payload in (
        {"unknown_key": True},
        {"keep_all": "true"},
        {"keep_all": 1},
        {"keep_approvals": "yes"},
        {"keep_uids": "not-a-list"},
        {"exclude_uids": [123]},
    ):
        bad_status, bad_body = _call(
            "POST",
            f"/api/game-groups/{group_id}/rescan",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps(bad_payload).encode(),
        )
        assert bad_status in (400, 422), (bad_payload, bad_status, bad_body.decode())
        assert json.loads(bad_body).get("error")

    # Corrupt French sibling's database and verify it is recorded in result["errors"]
    db.close_all_pools()
    (projects_dir / fr_slug / "localie.db").write_bytes(b"corrupt sqlite bytes")

    res_status, res_body = _call(
        "POST",
        f"/api/game-groups/{group_id}/rescan",
        headers={**AUTH, "Content-Type": "application/json"},
        body=b"{}",
    )
    assert res_status == 200, res_body.decode()
    job_info = json.loads(res_body)
    done = _poll_job(job_info["job"])
    assert done["status"] == "done", done
    result = done["result"]
    assert [p["slug"] for p in result["projects"]] == [el_slug]
    assert len(result["errors"]) == 1
    assert result["errors"][0]["slug"] == fr_slug
    assert result["errors"][0]["error"]


def test_delete_project_cancels_and_waits_for_active_group_rescan(tmp_path, monkeypatch):
    import threading

    el_slug, projects_dir, _game_dir, _loc_file = _create_sample_game(tmp_path, monkeypatch)
    st, b = _call(
        "POST",
        f"/api/p/{el_slug}/add-language",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({"target_code": "fr", "target_lang": "French"}).encode(),
    )
    assert st == 200, b.decode()
    fr_slug = json.loads(b)["slug"]

    status, body = _call("GET", "/api/projects", headers=AUTH)
    assert status == 200
    group_id = json.loads(body)[0]["game_group"]

    entered = threading.Event()
    release = threading.Event()
    real_refresh_group = gamefolder.refresh_group
    order: list[str] = []

    def slow_refresh_group(projects, progress=lambda m: None, **kwargs):
        entered.set()
        release.wait(timeout=5.0)
        progress("resuming after wait")
        return real_refresh_group(projects, progress=progress, **kwargs)

    real_delete_project = server.delete_project

    def tracked_delete_project(folder):
        order.append("delete_project")
        return real_delete_project(folder)

    monkeypatch.setattr(gamefolder, "refresh_group", slow_refresh_group)
    monkeypatch.setattr(server, "delete_project", tracked_delete_project)

    res_status, res_body = _call(
        "POST",
        f"/api/game-groups/{group_id}/rescan",
        headers={**AUTH, "Content-Type": "application/json"},
        body=b"{}",
    )
    assert res_status == 200, res_body.decode()
    job_id = json.loads(res_body)["job"]
    assert jobs.get(job_id)["can_cancel"] is True
    assert entered.wait(timeout=5.0)

    def release_after_cancel_signal():
        deadline = time.time() + 5.0
        while time.time() < deadline:
            with jobs._LOCK:
                if jobs._JOBS[job_id]["_stop"]:
                    order.append("cancel_signalled")
                    release.set()
                    return
            time.sleep(0.01)
        release.set()

    watcher = threading.Thread(target=release_after_cancel_signal)
    watcher.start()
    try:
        del_status, del_body = _call("DELETE", f"/api/p/{fr_slug}", headers=AUTH)
    finally:
        watcher.join(timeout=5.0)

    assert del_status == 200, del_body.decode()
    assert order == ["cancel_signalled", "delete_project"]
    assert jobs.get(job_id)["status"] == "cancelled"
    assert not (projects_dir / fr_slug).exists()
    assert (projects_dir / el_slug).is_dir()


def test_group_rescan_dry_run_is_non_mutating_and_reports_qa_errors(tmp_path, monkeypatch):
    slug, projects_dir, game_dir, loc_file = _create_sample_game(tmp_path, monkeypatch)

    # Clone German sibling
    st, b = _call(
        "POST",
        f"/api/p/{slug}/add-language",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({"target_code": "de", "target_lang": "German"}).encode(),
    )
    assert st == 200, b.decode()
    de_slug = json.loads(b)["slug"]

    status, body = _call("GET", "/api/projects", headers=AUTH)
    assert status == 200
    all_projs = json.loads(body)
    group_id = all_projs[0]["game_group"]

    # Translate Greek strings (one safe, one that will have a placeholder mismatch after patch)
    with server.opened(slug) as p:
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human' WHERE uid LIKE '%:keep_me'",
                ("Καλώς ήρθες στον Κάτω Κόσμο.",),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human' WHERE uid LIKE '%:change_me'",
                ("Νίκησε τον Κρόνο.",),
            )

    # Create a backup file on disk to verify dry-run never touches .localie-original backups
    backup_path = game_dir / ("strings.json" + gamefolder.BACKUP)
    backup_path.write_text('{"backup": "keep-untouched"}', encoding="utf-8")
    backup_before = backup_path.read_bytes()

    snapshots = {}
    for s in (slug, de_slug):
        with server.opened(s) as p:
            orig_file = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][0]["original"]
            snapshots[s] = {
                "manifest": p.adapter.manifest_path.read_text(encoding="utf-8"),
                "orig": orig_file.read_bytes(),
                "orig_path": orig_file,
                "units": [dict(r) for r in p.conn.execute("SELECT uid, source, target, status FROM units ORDER BY id")],
            }

    # Patch strings.json: change_me gains a {0} placeholder (causing QA error in Greek), keep_me tweaks text safely, remove_me removed, added_me added
    loc_file.write_text(
        json.dumps({
            "keep_me": "Welcome to the Underworld!",
            "change_me": "Defeat {0} before dawn!",
            "added_me": "A new boon awaits.",
        }, indent=2),
        encoding="utf-8",
    )

    # 1. Dry-run group rescan
    res_status, res_body = _call(
        "POST",
        f"/api/game-groups/{group_id}/rescan",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({"dry_run": True}).encode(),
    )
    assert res_status == 200, res_body.decode()
    done = _poll_job(json.loads(res_body)["job"])
    assert done["status"] == "done", done
    result = done["result"]

    assert result["dry_run"] is True
    assert result["changed_files"] == ["strings.json"]
    assert result["errors"] == []
    assert result["qa_error_count"] == 1
    by_code = {row["target_code"]: row for row in result["projects"]}
    assert set(by_code) == {"el", "de"}
    assert by_code["el"]["added"] == 1
    assert by_code["el"]["changed"] == 2
    assert by_code["el"]["obsolete"] == 1
    assert by_code["el"]["qa_error_count"] == 1
    assert by_code["de"]["added"] == 1
    assert by_code["de"]["changed"] == 2
    assert by_code["de"]["obsolete"] == 1
    assert by_code["de"]["qa_error_count"] == 0

    # Verify ZERO writes to backups, manifests, originals, or SQLite
    assert backup_path.read_bytes() == backup_before
    for s in (slug, de_slug):
        with server.opened(s) as p:
            assert p.adapter.manifest_path.read_text(encoding="utf-8") == snapshots[s]["manifest"]
            assert snapshots[s]["orig_path"].read_bytes() == snapshots[s]["orig"]
            after_units = [dict(r) for r in p.conn.execute("SELECT uid, source, target, status FROM units ORDER BY id")]
            assert after_units == snapshots[s]["units"]

    # 2. Apply with keep_all=True, keep_approvals=False: keeps safe translation, demotes placeholder mismatch
    apply_status, apply_body = _call(
        "POST",
        f"/api/game-groups/{group_id}/rescan",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({"dry_run": False, "keep_all": True, "keep_approvals": False}).encode(),
    )
    assert apply_status == 200, apply_body.decode()
    applied = _poll_job(json.loads(apply_body)["job"])
    assert applied["status"] == "done", applied
    applied_by_code = {row["target_code"]: row for row in applied["result"]["projects"]}
    assert applied_by_code["el"]["kept"] == 1
    assert applied_by_code["el"]["demoted"] == 1

    with server.opened(slug) as p:
        by_key = {r["uid"].split(":", 1)[1]: r for r in p.conn.execute("SELECT uid, source, target, status FROM units")}
        assert by_key["keep_me"]["status"] == "translated"
        assert by_key["keep_me"]["target"] == "Καλώς ήρθες στον Κάτω Κόσμο."
        assert by_key["change_me"]["status"] == "new"
        assert by_key["remove_me"]["status"] == "obsolete"


def test_group_rescan_job_is_cancellable():
    import threading

    gate = threading.Event()
    reached = []

    def work(progress):
        progress("Reading strings.json…")
        gate.wait(5)
        progress("Updating Greek…")
        reached.append("after")

    job_id = jobs.start("group-rescan", work, project=None)
    assert jobs.get(job_id)["can_cancel"] is True
    assert jobs.cancel(job_id) is True
    gate.set()
    done = _poll_job(job_id)
    assert done["status"] == "cancelled"
    assert reached == []


def test_group_rescan_dry_run_is_non_mutating_paginated_and_reports_qa_and_errors(tmp_path, monkeypatch):
    projects_dir = _setup_workspace(tmp_path, monkeypatch)
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    loc_file = game_dir / "strings.json"
    loc_file.write_text(
        json.dumps({
            "keep_unchanged": "Welcome to Baldur's Gate.",
            "change_1": "The ancient shrine hums with energy.",
            "change_2": "Rest at camp to restore spell slots.",
            "change_3": "You gained {0} experience points.",
            "remove_me": "Deprecated tutorial tip.",
        }, indent=2),
        encoding="utf-8",
    )
    res = gamefolder.create_project(
        name="BG3 — French",
        target_lang="French",
        target_code="fr",
        game_dir=str(game_dir),
        resources=[{
            "path": "strings.json",
            "format": "json",
            "language": "en",
            "install": "replace",
            "strings": 5,
        }],
        title="Baldur's Gate 3",
        engine={"id": "unknown", "name": "Unknown"},
    )
    fr_slug = res["slug"]

    # Clone German and Spanish siblings
    sibling_slugs = {"fr": fr_slug}
    for code, lang in (("de", "German"), ("es", "Spanish")):
        st, b = _call(
            "POST",
            f"/api/p/{fr_slug}/add-language",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"target_code": code, "target_lang": lang}).encode(),
        )
        assert st == 200, b.decode()
        sibling_slugs[code] = json.loads(b)["slug"]

    status, body = _call("GET", "/api/projects", headers=AUTH)
    assert status == 200
    all_projs = json.loads(body)
    group_id = all_projs[0]["game_group"]

    # Seed translations in French and German
    with server.opened(sibling_slugs["fr"]) as p:
        by_key = {r["uid"].split(":", 1)[1]: r["uid"] for r in p.conn.execute("SELECT uid FROM units")}
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human' WHERE uid=?",
                ("L'ancien sanctuaire bourdonne d'énergie.", by_key["change_1"]),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='human' WHERE uid=?",
                ("Reposez-vous au camp pour restaurer vos sorts.", by_key["change_2"]),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human' WHERE uid=?",
                ("Vous avez gagné {0} points d'expérience.", by_key["change_3"]),
            )
    with server.opened(sibling_slugs["de"]) as p:
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human' WHERE uid=?",
                ("Der alte Schrein summt vor Energie.", by_key["change_1"]),
            )

    # Make Spanish fail by pointing its manifest to a missing source file
    es_manifest_path = projects_dir / sibling_slugs["es"] / "source" / "manifest.json"
    es_man = json.loads(es_manifest_path.read_text(encoding="utf-8"))
    es_man["resources"][0]["path"] = "missing_spanish_source.json"
    es_manifest_path.write_text(json.dumps(es_man, indent=2), encoding="utf-8")

    # Create a backup file in game_dir to verify dry_run never modifies backups
    backup_path = game_dir / ("strings.json" + gamefolder.BACKUP)
    backup_path.write_text('{"backup": "untouched"}', encoding="utf-8")
    backup_before = backup_path.read_bytes()

    # Snapshot manifests, cached originals, and DB state before dry-run
    snapshots = {}
    for code in ("fr", "de"):
        with server.opened(sibling_slugs[code]) as p:
            orig_file = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][0]["original"]
            snapshots[code] = (
                p.adapter.manifest_path.read_text(encoding="utf-8"),
                orig_file.read_bytes(),
                orig_file,
            )

    # Patch strings.json on disk: 1 added, 3 changed (change_3 changes placeholder {0} -> {1}), 1 removed
    loc_file.write_text(
        json.dumps({
            "keep_unchanged": "Welcome to Baldur's Gate.",
            "change_1": "The forgotten shrine hums with energy.",
            "change_2": "Rest at camp to replenish spell slots.",
            "change_3": "You gained {1} experience points.",
            "new_line": "Press [G] to toggle party formation.",
        }, indent=2),
        encoding="utf-8",
    )

    # Count reads of the live game file during dry-run
    read_calls = 0
    orig_read_bytes = Path.read_bytes

    def counting_read_bytes(self):
        nonlocal read_calls
        if self.resolve() == loc_file.resolve():
            read_calls += 1
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)

    # 1. Dry-run page 1 (limit=2)
    st, b = _call(
        "POST",
        f"/api/game-groups/{group_id}/rescan",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({
            "dry_run": True,
            "diff_offset": 0,
            "diff_limit": 2,
            "active_slug": sibling_slugs["fr"],
        }).encode(),
    )
    assert st == 200, b.decode()
    done = _poll_job(json.loads(b)["job"])
    assert done["status"] == "done", done
    preview = done["result"]

    assert read_calls == 1
    assert preview["dry_run"] is True
    assert preview["changed_files"] == ["strings.json"]
    assert preview["diff_total"] == 3
    assert len(preview["diffs"]) == 2
    assert preview["has_more_diffs"] is True
    assert preview["qa_error_count"] == 1
    assert preview["qa_error_uids"] == [by_key["change_3"]]
    assert preview["preview_lang"] == "French"

    # Per-project counts & QA info
    by_slug = {row["slug"]: row for row in preview["projects"]}
    assert set(by_slug.keys()) == {sibling_slugs["fr"], sibling_slugs["de"]}
    assert by_slug[sibling_slugs["fr"]]["added"] == 1
    assert by_slug[sibling_slugs["fr"]]["changed"] == 3
    assert by_slug[sibling_slugs["fr"]]["obsolete"] == 1
    assert by_slug[sibling_slugs["fr"]]["qa_error_count"] == 1
    assert by_slug[sibling_slugs["fr"]]["qa_error_uids"] == [by_key["change_3"]]
    assert by_slug[sibling_slugs["de"]]["qa_error_count"] == 0

    # Structured error for failing Spanish sibling
    assert len(preview["errors"]) == 1
    err = preview["errors"][0]
    assert err["slug"] == sibling_slugs["es"]
    assert err["target_lang"] == "Spanish"
    assert err["error"]

    # 2. Dry-run page 2 (offset=2, limit=2)
    st2, b2 = _call(
        "POST",
        f"/api/game-groups/{group_id}/rescan",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({
            "dry_run": True,
            "diff_offset": 2,
            "diff_limit": 2,
            "active_slug": sibling_slugs["fr"],
        }).encode(),
    )
    assert st2 == 200
    preview2 = _poll_job(json.loads(b2)["job"])["result"]
    assert len(preview2["diffs"]) == 1
    assert preview2["has_more_diffs"] is False
    assert preview2["diffs"][0]["uid"] == by_key["change_3"]
    assert preview2["diffs"][0]["has_qa_error"] is True

    # 3. Verify ZERO writes to backup, manifests, cached originals, or DBs
    assert backup_path.read_bytes() == backup_before
    for code in ("fr", "de"):
        man_before, orig_before, orig_file = snapshots[code]
        with server.opened(sibling_slugs[code]) as p:
            assert p.adapter.manifest_path.read_text(encoding="utf-8") == man_before
            assert orig_file.read_bytes() == orig_before
            row = p.conn.execute("SELECT source, status FROM units WHERE uid=?", (by_key["change_1"],)).fetchone()
            assert row["source"] == "The ancient shrine hums with energy."
            assert row["status"] == "reviewed"

    # 4. Apply with keep_all=True, exclude_uids=[change_2, change_3], keep_approvals=True
    st_apply, b_apply = _call(
        "POST",
        f"/api/game-groups/{group_id}/rescan",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({
            "dry_run": False,
            "keep_all": True,
            "exclude_uids": [by_key["change_2"], by_key["change_3"]],
            "keep_approvals": True,
        }).encode(),
    )
    assert st_apply == 200, b_apply.decode()
    applied = _poll_job(json.loads(b_apply)["job"])["result"]
    assert applied["dry_run"] is False
    assert len(applied["errors"]) == 1
    assert applied["errors"][0]["slug"] == sibling_slugs["es"]

    # Both French and German kept change_1 as reviewed; change_2 & change_3 reset to new
    for code in ("fr", "de"):
        with server.opened(sibling_slugs[code]) as p:
            rows = {r["uid"]: r for r in p.conn.execute("SELECT uid, source, status FROM units")}
            assert rows[by_key["change_1"]]["source"] == "The forgotten shrine hums with energy."
            assert rows[by_key["change_1"]]["status"] == "reviewed"
            assert rows[by_key["change_2"]]["status"] == "new"
            assert rows[by_key["change_3"]]["status"] == "new"

