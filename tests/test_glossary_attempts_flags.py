"""Tests for glossary attempts and flags columns, safety-blocked capping, and API reset."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from localie.core import db, tasks
from localie.core.project import STUCK_AFTER, Project
from localie.server import app as app_mod
from localie.server import runner as runner_mod
from localie.server.runner import Runner

from .fixtures import make_english_pak

FAKE = [sys.executable, str(Path(__file__).with_name("fake_agy.py"))]


def _patch_projects_dir(monkeypatch, tmp_path: Path) -> Path:
    pdir = tmp_path / "projects"
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", pdir)
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", pdir)
    monkeypatch.setattr(app_mod, "PROJECTS_DIR", pdir)
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", pdir)
    return pdir


def _client() -> TestClient:
    return TestClient(
        app_mod.app,
        base_url="http://127.0.0.1:8765",
        headers={"X-Localie-Token": app_mod.API_TOKEN},
    )


def _wait_done(r: Runner, timeout: float = 60) -> None:
    end = time.time() + timeout
    while r.running() and time.time() < end:
        time.sleep(0.1)
    assert not r.running(), "runner did not finish"


def test_glossary_migration_adds_columns_and_is_idempotent(tmp_path):
    db_path = tmp_path / "proj.db"
    conn = db.connect(db_path)
    try:
        conn.executescript(db.SCHEMA)
        with db.Tx(conn):
            before = db.MIGRATIONS.index(db._glossary_attempts_and_flags)
            for step in db.MIGRATIONS[:before]:
                step(conn)
            db.set_meta(conn, "schema_version", before)
            conn.execute("INSERT INTO glossary(term, status, freq) VALUES ('Shadowheart', 'candidate', 5)")

        cols_before = {r[1] for r in conn.execute("PRAGMA table_info(glossary)")}
        assert "attempts" not in cols_before
        assert "flags" not in cols_before

        db.init(conn)
        assert db.schema_version(conn) == db.SCHEMA_VERSION
        cols_after = {r[1] for r in conn.execute("PRAGMA table_info(glossary)")}
        assert "attempts" in cols_after
        assert "flags" in cols_after

        row = conn.execute("SELECT term, attempts, flags FROM glossary WHERE term='Shadowheart'").fetchone()
        assert row["attempts"] == 0
        assert row["flags"] is None

        # Re-running migration and init(force_ddl=True) is safe and preserves data
        db._glossary_attempts_and_flags(conn)
        db.init(conn, force_ddl=True)
        row2 = conn.execute("SELECT term, attempts, flags FROM glossary WHERE term='Shadowheart'").fetchone()
        assert row2["attempts"] == 0
        assert row2["flags"] is None
    finally:
        conn.close()
        db.close_all_pools()


def test_submit_glossary_blocked_caps_attempts_preserves_flags_and_counts_released(tmp_path, monkeypatch):
    _patch_projects_dir(monkeypatch, tmp_path)
    pak = make_english_pak(tmp_path / "English.pak", [("u1", "Hello world.")])
    p = Project.create("Glossary Blocked Submit", "bg3", "Greek", "el", source_path=str(pak))
    try:
        existing_flag = {"level": "warning", "code": "type", "msg": "existing note"}
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, status, freq, flags) VALUES ('Blinded', 'candidate', 10, ?)",
                (json.dumps([existing_flag]),),
            )
            p.conn.execute("INSERT INTO glossary(term, status, freq) VALUES ('Harbour', 'candidate', 5)")

        info = tasks.claim_glossary(p, agent="runner:test", commands=False)
        assert info is not None
        work_file = Path(info["path"]) / tasks.GLOSSARY_WORK
        # Write translations for both lines; line 1 ('Blinded') is marked blocked so it must NOT be saved
        work_file.write_text(
            "1| Τυφλωμένος | mechanic | masculine\n"
            "2| Λιμάνι | location | neuter\n",
            encoding="utf-8",
        )

        res = tasks.submit(p, info["id"], partial=True, agent="test", blocked={1})
        assert res["ok"] is True
        assert res["saved"] == 1
        assert res["released"] == 1

        rows = {
            r["term"]: dict(r)
            for r in p.conn.execute("SELECT term, status, translation, attempts, flags FROM glossary")
        }
        assert rows["Harbour"]["status"] == "proposed"
        assert rows["Harbour"]["translation"] == "Λιμάνι"
        assert rows["Harbour"]["attempts"] == 0

        blk = rows["Blinded"]
        assert blk["status"] == "candidate"
        assert blk["translation"] is None
        assert blk["attempts"] >= STUCK_AFTER
        blk_flags = json.loads(blk["flags"])
        codes = [f["code"] for f in blk_flags]
        assert "blocked" in codes
        assert "type" in codes
    finally:
        p.close()
        db.close_all_pools()


def test_submit_glossary_unreturned_increments_attempts_only_when_count_untranslated(tmp_path, monkeypatch):
    _patch_projects_dir(monkeypatch, tmp_path)
    pak = make_english_pak(tmp_path / "English.pak", [("u1", "Hello world.")])
    p = Project.create("Glossary Unreturned", "bg3", "Greek", "el", source_path=str(pak))
    try:
        with db.Tx(p.conn):
            p.conn.execute("INSERT INTO glossary(term, status, freq) VALUES ('Alpha', 'candidate', 10)")
            p.conn.execute("INSERT INTO glossary(term, status, freq) VALUES ('Beta', 'candidate', 5)")

        # 1) count_untranslated=True increments attempts on unreturned line
        info1 = tasks.claim_glossary(p, agent="runner:test", commands=False)
        work1 = Path(info1["path"]) / tasks.GLOSSARY_WORK
        work1.write_text("1| Alpha\n2| Βήτα | other | neuter\n", encoding="utf-8")
        res1 = tasks.submit(p, info1["id"], partial=True, agent="test", count_untranslated=True)
        assert res1["ok"] is True
        assert res1["saved"] == 1
        assert res1["released"] == 1
        row = p.conn.execute("SELECT status, attempts FROM glossary WHERE term='Alpha'").fetchone()
        assert row["status"] == "candidate"
        assert row["attempts"] == 1

        # 2) count_untranslated=False leaves attempts unchanged on unreturned line
        info2 = tasks.claim_glossary(p, agent="runner:test", commands=False)
        work2 = Path(info2["path"]) / tasks.GLOSSARY_WORK
        work2.write_text("1| Alpha\n", encoding="utf-8")
        res2 = tasks.submit(p, info2["id"], partial=True, agent="test", count_untranslated=False)
        assert res2["ok"] is True
        assert res2["saved"] == 0
        assert res2["released"] == 1
        row2 = p.conn.execute("SELECT status, attempts FROM glossary WHERE term='Alpha'").fetchone()
        assert row2["status"] == "candidate"
        assert row2["attempts"] == 1
    finally:
        p.close()
        db.close_all_pools()


def test_claim_glossary_respects_max_attempts_but_allows_manual_claim(tmp_path, monkeypatch):
    _patch_projects_dir(monkeypatch, tmp_path)
    pak = make_english_pak(tmp_path / "English.pak", [("u1", "Hello world.")])
    p = Project.create("Glossary Claim Cap", "bg3", "Greek", "el", source_path=str(pak))
    try:
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, status, freq, attempts, flags) VALUES ('BlockedTerm', 'candidate', 20, ?, ?)",
                (STUCK_AFTER, json.dumps([tasks._BLOCKED_FLAG])),
            )
            p.conn.execute("INSERT INTO glossary(term, status, freq, attempts) VALUES ('FreshTerm', 'candidate', 5, 0)")

        # Automated claim with max_attempts skips BlockedTerm and picks FreshTerm
        info = tasks.claim_glossary(p, agent="runner:test", commands=False, max_attempts=runner_mod.MAX_ATTEMPTS)
        assert info is not None
        manifest = json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
        assert list(manifest["sources"].values()) == ["FreshTerm"]

        # Next automated claim sees only BlockedTerm -> returns None
        assert tasks.claim_glossary(p, agent="runner:test", commands=False, max_attempts=runner_mod.MAX_ATTEMPTS) is None
        assert tasks.claim(p, kind="glossary", agent="runner:test", commands=False, max_attempts=runner_mod.MAX_ATTEMPTS) is None

        # Manual claim without max_attempts still allows claiming BlockedTerm
        manual = tasks.claim_glossary(p, agent="manual", commands=False)
        assert manual is not None
        manual_manifest = json.loads((Path(manual["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
        assert list(manual_manifest["sources"].values()) == ["BlockedTerm"]
    finally:
        p.close()
        db.close_all_pools()


def test_runner_blocked_glossary_does_not_starve_translate_and_review(tmp_path, monkeypatch):
    _patch_projects_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    monkeypatch.setenv("FAKE_MODE", "block_line")

    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("tr1", "The quiet road leads to the old harbour town."),
            ("rev1", "A lantern hangs beside the stone gate."),
        ],
    )
    p = Project.create("Runner Blocked Glossary", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        p.update_settings({"review_share": 100, "antigravity_fallbacks": "", "api_fallbacks": ""})
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET kind='rules', grp=NULL WHERE uid='tr1'")
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Ένα φανάρι κρέμεται δίπλα στην πέτρινη πύλη.', "
                "status='translated', origin='agent:test', risk=80 WHERE uid='rev1'"
            )
            p.conn.execute(
                "INSERT INTO glossary(term, status, freq, examples) VALUES ('Blinded', 'candidate', 10, '[\"You are Blinded.\"]')"
            )

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.start({
            "engine": "antigravity",
            "model": "fake-1",
            "phases": ["glossary", "translate", "review"],
            "auto_guides": False,
            "auto_fonts": False,
        })
        _wait_done(r)
        assert r.status == "done", r.message

        # Blocked glossary candidate was claimed exactly once and then skipped
        gloss_tasks = p.conn.execute("SELECT id, status FROM tasks WHERE kind='glossary'").fetchall()
        assert len(gloss_tasks) == 1
        assert gloss_tasks[0]["status"] == "submitted"

        g = p.conn.execute("SELECT status, attempts, flags FROM glossary WHERE term='Blinded'").fetchone()
        assert g["status"] == "candidate"
        assert g["attempts"] >= runner_mod.MAX_ATTEMPTS
        g_flags = json.loads(g["flags"] or "[]")
        assert any(f.get("code") == "blocked" for f in g_flags)

        # Both downstream translate and review units were processed
        u_rows = {row["uid"]: row["status"] for row in p.conn.execute("SELECT uid, status FROM units")}
        assert u_rows["tr1"] in ("translated", "checked")
        assert u_rows["rev1"] == "checked"
    finally:
        p.close()
        db.close_all_pools()


def test_glossary_api_exposes_and_clears_attempts_and_blocked_flags(tmp_path, monkeypatch):
    _patch_projects_dir(monkeypatch, tmp_path)
    pak = make_english_pak(tmp_path / "English.pak", [("u1", "Hello world.")])
    p = Project.create("Glossary API Flags", "bg3", "Greek", "el", source_path=str(pak))
    other_flag = {"level": "warning", "code": "type", "msg": "unknown type"}
    try:
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, status, freq, attempts, flags) VALUES ('TermEdit', 'candidate', 10, ?, ?)",
                (STUCK_AFTER, json.dumps([other_flag, tasks._BLOCKED_FLAG])),
            )
            p.conn.execute(
                "INSERT INTO glossary(term, status, freq, attempts, flags) VALUES ('TermBulk', 'candidate', 8, ?, ?)",
                (STUCK_AFTER, json.dumps([other_flag, tasks._BLOCKED_FLAG])),
            )
            p.conn.execute(
                "INSERT INTO glossary(term, status, freq) VALUES ('TermClean', 'candidate', 3)"
            )
        slug = p.slug
        edit_id = p.conn.execute("SELECT id FROM glossary WHERE term='TermEdit'").fetchone()[0]
        bulk_id = p.conn.execute("SELECT id FROM glossary WHERE term='TermBulk'").fetchone()[0]
        p.close()

        client = _client()
        # 1) GET listing exposes attempts and parsed flags
        listing = client.get(f"/api/p/{slug}/glossary?status=candidate")
        assert listing.status_code == 200
        by_term = {row["term"]: row for row in listing.json()["rows"]}
        assert by_term["TermEdit"]["attempts"] == STUCK_AFTER
        assert {f["code"] for f in by_term["TermEdit"]["flags"]} == {"type", "blocked"}
        assert by_term["TermClean"]["attempts"] == 0
        assert by_term["TermClean"]["flags"] == []

        # 2) PUT edit clears attempts and removes only the blocked flag
        r_edit = client.put(f"/api/p/{slug}/glossary/{edit_id}", json={"note": "checked manually"})
        assert r_edit.status_code == 200
        edited = r_edit.json()
        assert edited["attempts"] == 0
        assert [f["code"] for f in edited["flags"]] == ["type"]

        # 3) POST bulk action='candidate' clears attempts and removes only the blocked flag
        r_bulk = client.post(
            f"/api/p/{slug}/glossary/bulk",
            json={"ids": [bulk_id], "action": "candidate"},
        )
        assert r_bulk.status_code == 200

        listing_after = client.get(f"/api/p/{slug}/glossary?status=candidate")
        assert listing_after.status_code == 200
        by_term_after = {row["term"]: row for row in listing_after.json()["rows"]}
        assert by_term_after["TermBulk"]["attempts"] == 0
        assert [f["code"] for f in by_term_after["TermBulk"]["flags"]] == ["type"]

        # 4) Re-enabled candidate is now eligible for automated runner claim again
        p2 = Project(app_mod.PROJECTS_DIR / slug)
        try:
            claimed = tasks.claim_glossary(p2, agent="runner:test", commands=False, max_attempts=runner_mod.MAX_ATTEMPTS)
            assert claimed is not None
            manifest = json.loads((Path(claimed["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
            assert "TermBulk" in manifest["sources"].values()
        finally:
            p2.close()
    finally:
        db.close_all_pools()
