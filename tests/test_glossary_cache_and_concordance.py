"""Tests for version-keyed glossary bundle caching and bounded concordance ranking."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from localie import paths as paths_mod
from localie.core import db, glossary, project as proj_mod, workspace_glossary
from localie.server import app as server, runner as runner_mod

from .fixtures import make_english_pak


def _isolate_projects(tmp_path: Path, monkeypatch) -> Path:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", projects_dir)
    glossary.clear_matcher_cache(drop_lock=True)
    return projects_dir


def _make_client() -> TestClient:
    return TestClient(
        server.app,
        base_url="http://127.0.0.1:8765",
        headers={"X-Localie-Token": server.API_TOKEN},
    )


def _create_project(tmp_path: Path, monkeypatch, name: str, strings: list[tuple[str, str]]) -> proj_mod.Project:
    pak = make_english_pak(tmp_path / f"{proj_mod.slugify(name)}.pak", strings)
    p = proj_mod.Project.create(name, "bg3", "Greek", "el", str(pak))
    p.import_source()
    return p


def test_editor_endpoints_reuse_cached_glossary_bundle_with_zero_sql(tmp_path: Path, monkeypatch):
    _isolate_projects(tmp_path, monkeypatch)
    p = _create_project(
        tmp_path,
        monkeypatch,
        "Editor Cache",
        [
            ("u1", "Shadowheart holds the Artifact in Baldur's Gate."),
            ("u2", "Shadowheart holds the Artifact in Baldur's Gate."),
            ("u3", "One Shadowheart sword"),
        ],
    )
    try:
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, keep_original, updated_at) VALUES (?,?,?,?,?,?)",
                ("Shadowheart", "Σαντοουχάρτ", "character", "approved", 0, db.now()),
            )
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, keep_original, updated_at) VALUES (?,?,?,?,?,?)",
                ("Artifact", "", "item", "approved", 1, db.now()),
            )
            # Translate u1 with a glossary warning (missing Shadowheart translation) so dismissals can target it
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='human' WHERE uid='u1'",
                ("Κρατάει το Artifact στην Πύλη του Μπάλντουρ.",),
            )
            # Translate u2 differently so suggest_unit gets an exact local TM hit for u1
            p.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human' WHERE uid='u2'",
                ("Η Σαντοουχάρτ κρατάει το Artifact στην Πύλη του Μπάλντουρ.",),
            )
            # Make u3 a plural unit for _validate_unit_text plural checks
            p.conn.execute(
                "UPDATE units SET source_plural=? WHERE uid='u3'",
                ("Many Shadowheart swords",),
            )
        u1_id = p.conn.execute("SELECT id FROM units WHERE uid='u1'").fetchone()[0]
        u3_row = p.conn.execute("SELECT * FROM units WHERE uid='u3'").fetchone()

        calls = 0
        orig_usable = glossary.usable_rows

        def spy_usable(conn, project=None):
            nonlocal calls
            calls += 1
            return orig_usable(conn, project=project)

        monkeypatch.setattr(glossary, "usable_rows", spy_usable)
        client = _make_client()

        # 1. Cold _validate and _validate_unit_text (single & plural) must each fetch at most once (no double-fetch)
        glossary.clear_matcher_cache(p.folder)
        calls = 0
        issues_single = server._validate(p, "Shadowheart holds Artifact.", "Η Σαντοουχάρτ κρατάει Artifact.", "dialogue")
        assert calls == 1
        assert not any(i["code"] == "glossary" for i in issues_single)

        # Warm _validate: 0 SQL fetches
        calls = 0
        server._validate(p, "Shadowheart holds Artifact.", "Η Σαντοουχάρτ κρατάει Artifact.", "dialogue")
        assert calls == 0

        # Cold plural _validate_unit_text: 1 SQL fetch (not 2)
        glossary.clear_matcher_cache(p.folder)
        calls = 0
        issues_plural = server._validate_unit_text(
            p,
            u3_row,
            "Ένα σπαθί της Σαντοουχάρτ",
            {"one": "Ένα σπαθί της Σαντοουχάρτ", "other": "Πολλά σπαθιά της Σαντοουχάρτ"},
        )
        assert calls == 1
        assert not any(i["code"] == "glossary" for i in issues_plural)

        # Warm plural _validate_unit_text: 0 SQL fetches
        calls = 0
        server._validate_unit_text(
            p,
            u3_row,
            "Ένα σπαθί",
            {"one": "Ένα σπαθί", "other": "Πολλά σπαθιά"},
        )
        assert calls == 0

        # 2. Warm interactive editor endpoints on unchanged DB -> 0 usable_rows() queries each
        # Cache is already warm from above; verify unit_detail, validate_unit, suggest_unit
        calls = 0
        res_detail = client.get(f"/api/p/{p.slug}/units/{u1_id}")
        assert res_detail.status_code == 200
        assert calls == 0
        assert any(g["term"] == "Shadowheart" for g in res_detail.json()["glossary"])

        calls = 0
        res_val = client.post(
            f"/api/p/{p.slug}/units/{u1_id}/validate",
            json={"target": "Κρατάει το Artifact στην Πύλη του Μπάλντουρ."},
        )
        assert res_val.status_code == 200
        assert calls == 0
        assert any(i["code"] == "glossary" for i in res_val.json()["issues"])

        calls = 0
        res_sug = client.post(f"/api/p/{p.slug}/units/{u1_id}/suggest")
        assert res_sug.status_code == 200
        assert calls == 0
        assert res_sug.json()["model"] == "tm"

        # dismiss_unit_warning: reads cached bundle before writing dismissed_flags -> 0 usable_rows() calls
        calls = 0
        res_dis = client.post(f"/api/p/{p.slug}/units/{u1_id}/dismissals", json={"code": "glossary"})
        assert res_dis.status_code == 200
        assert calls == 0
        assert any(i["code"] == "glossary" for i in res_dis.json()["dismissed_issues"])

        # Re-warm after dismiss_unit_warning DB write, then verify restore_unit_warning hits warm cache (0 calls)
        assert client.get(f"/api/p/{p.slug}/units/{u1_id}").status_code == 200
        calls = 0
        res_rest = client.delete(f"/api/p/{p.slug}/units/{u1_id}/dismissals?code=glossary")
        assert res_rest.status_code == 200
        assert calls == 0
        assert any(i["code"] == "glossary" for i in res_rest.json()["issues"])

        # Re-warm after restore_unit_warning DB write, then verify save_unit hits warm cache (0 calls)
        assert client.get(f"/api/p/{p.slug}/units/{u1_id}").status_code == 200
        calls = 0
        res_save = client.put(
            f"/api/p/{p.slug}/units/{u1_id}",
            json={"target": "Η Σαντοουχάρτ κρατάει το Artifact στην Πύλη του Μπάλντουρ."},
        )
        assert res_save.status_code == 200
        assert res_save.json()["ok"] is True
        assert calls == 0
    finally:
        p.close()


def test_glossary_cache_invalidation_on_local_workspace_setting_vocab_and_clear(tmp_path: Path, monkeypatch):
    projects_dir = _isolate_projects(tmp_path, monkeypatch)
    p = _create_project(
        tmp_path,
        monkeypatch,
        "Invalidation Test",
        [
            ("u1", "Shadowheart enters Neverwinter."),
        ],
    )
    try:
        u1_id = p.conn.execute("SELECT id FROM units WHERE uid='u1'").fetchone()[0]
        client = _make_client()

        # Warm with empty glossary
        r0 = client.get(f"/api/p/{p.slug}/units/{u1_id}")
        assert r0.status_code == 200
        assert r0.json()["glossary"] == []

        # 1. Insert local glossary term -> next request rebuilds automatically
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, updated_at) VALUES (?,?,?,?,?)",
                ("Shadowheart", "Σαντοουχάρτ", "character", "approved", db.now()),
            )
        r1 = client.get(f"/api/p/{p.slug}/units/{u1_id}")
        assert r1.status_code == 200
        assert {g["term"]: g["translation"] for g in r1.json()["glossary"]} == {"Shadowheart": "Σαντοουχάρτ"}

        # 2. Add workspace glossary term -> next request detects glossary.db version change
        workspace_glossary.add_entry(
            {
                "term": "Neverwinter",
                "translation": "Νέβεργουιντερ",
                "source_lang": "English",
                "target_code": "el",
                "type": "location",
            },
            projects_dir=projects_dir,
        )
        r2 = client.get(f"/api/p/{p.slug}/units/{u1_id}")
        assert r2.status_code == 200
        assert {g["term"]: g["translation"] for g in r2.json()["glossary"]} == {
            "Shadowheart": "Σαντοουχάρτ",
            "Neverwinter": "Νέβεργουιντερ",
        }

        # 3. Update workspace glossary term -> immediately reflected
        ws_entry = workspace_glossary.list_workspace_terms(projects_dir=projects_dir)["rows"][0]
        workspace_glossary.update_entry(ws_entry["id"], {"translation": "Νεβεργουίντερ"}, projects_dir=projects_dir)
        r3 = client.get(f"/api/p/{p.slug}/units/{u1_id}")
        assert r3.status_code == 200
        assert {g["term"]: g["translation"] for g in r3.json()["glossary"]}["Neverwinter"] == "Νεβεργουίντερ"

        # 4. Toggle use_workspace_glossary off -> workspace term disappears immediately
        p.update_settings({"use_workspace_glossary": False})
        r4 = client.get(f"/api/p/{p.slug}/units/{u1_id}")
        assert r4.status_code == 200
        assert {g["term"] for g in r4.json()["glossary"]} == {"Shadowheart"}

        # Toggle back on -> workspace term returns
        p.update_settings({"use_workspace_glossary": True})
        r5 = client.get(f"/api/p/{p.slug}/units/{u1_id}")
        assert r5.status_code == 200
        assert {g["term"] for g in r5.json()["glossary"]} == {"Shadowheart", "Neverwinter"}

        # 5. Explicit clear_caches(folder) evicts glossary bundle cache
        assert str(p.folder) in glossary._MATCHER_CACHE
        proj_mod.clear_caches(p.folder)
        assert str(p.folder) not in glossary._MATCHER_CACHE
    finally:
        folder = p.folder
        p.close()

    # 6. delete_project clears both cache entry and lock
    p2 = proj_mod.Project(folder)
    try:
        glossary.matcher_bundle(p2.conn, p2.vocab(), project=p2)
        assert str(folder) in glossary._MATCHER_CACHE
        assert str(folder) in glossary._MATCHER_LOCKS
    finally:
        p2.close()
    proj_mod.delete_project(folder)
    assert str(folder) not in glossary._MATCHER_CACHE
    assert str(folder) not in glossary._MATCHER_LOCKS


def test_glossary_cache_bounded_lru_and_single_flight_concurrency(tmp_path: Path, monkeypatch):
    _isolate_projects(tmp_path, monkeypatch)
    monkeypatch.setattr(glossary, "_MATCHER_CACHE_MAX", 2)

    p1 = _create_project(tmp_path, monkeypatch, "LRU One", [("u1", "Alpha text.")])
    p2 = _create_project(tmp_path, monkeypatch, "LRU Two", [("u1", "Beta text.")])
    p3 = _create_project(tmp_path, monkeypatch, "LRU Three", [("u1", "Gamma text.")])
    try:
        glossary.matcher_bundle(p1.conn, p1.vocab(), project=p1)
        glossary.matcher_bundle(p2.conn, p2.vocab(), project=p2)
        assert list(glossary._MATCHER_CACHE.keys()) == [str(p1.folder), str(p2.folder)]

        # Touch p1 so p2 becomes least-recently-used
        glossary.matcher_bundle(p1.conn, p1.vocab(), project=p1)
        glossary.matcher_bundle(p3.conn, p3.vocab(), project=p3)
        assert len(glossary._MATCHER_CACHE) == 2
        assert str(p2.folder) not in glossary._MATCHER_CACHE
        assert set(glossary._MATCHER_CACHE.keys()) == {str(p1.folder), str(p3.folder)}

        # Single-flight concurrency test on cold cache for p1
        glossary.clear_matcher_cache(p1.folder)
        orig_usable = glossary.usable_rows
        build_calls = 0
        build_lock = threading.Lock()

        def slow_usable(conn, project=None):
            nonlocal build_calls
            with build_lock:
                build_calls += 1
            time.sleep(0.05)
            return orig_usable(conn, project=project)

        monkeypatch.setattr(glossary, "usable_rows", slow_usable)

        barrier = threading.Barrier(4)
        results: list[tuple] = []
        errors: list[BaseException] = []

        def worker():
            proj = proj_mod.Project(p1.folder)
            try:
                vocab = proj.vocab()
                barrier.wait(timeout=5.0)
                results.append(glossary.matcher_bundle(proj.conn, vocab, project=proj))
            except BaseException as exc:
                errors.append(exc)
            finally:
                proj.close()

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert not errors
        assert len(results) == 4
        assert build_calls == 1
        assert all(r[0] is results[0][0] for r in results)
    finally:
        p1.close()
        p2.close()
        p3.close()


def test_concordance_fts_bounded_top_k_and_no_temp_btree(tmp_path: Path, monkeypatch):
    _isolate_projects(tmp_path, monkeypatch)
    strings = [(f"u{i:03d}", f"The ancient dragon guards tower {i}.") for i in range(40)]
    p = _create_project(tmp_path, monkeypatch, "Concordance FTS", strings)
    try:
        with db.Tx(p.conn):
            for i in range(40):
                status = "reviewed" if i % 10 == 0 else ("checked" if i % 5 == 0 else "translated")
                p.conn.execute(
                    "UPDATE units SET target=?, status=?, origin='human' WHERE uid=?",
                    (f"Ο αρχαίος δράκος φυλάει τον πύργο {i}.", status, f"u{i:03d}"),
                )

        # Verify EXPLAIN QUERY PLAN for FTS5 concordance SQL avoids USE TEMP B-TREE FOR ORDER BY
        match_expr = db.fts_query("dragon", ("source", "target"))
        plan_rows = p.conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT u.id, u.uid, u.kind, u.status, u.source, u.target, u.speaker, f.rank AS score "
            "FROM units_fts f JOIN units u ON u.id = f.rowid "
            "WHERE units_fts MATCH ? AND u.status != 'obsolete' AND u.target IS NOT NULL AND trim(u.target) != '' "
            "ORDER BY f.rank LIMIT ?",
            (match_expr, 200),
        ).fetchall()
        plan_text = " ".join(r["detail"] for r in plan_rows)
        assert "USE TEMP B-TREE FOR ORDER BY" not in plan_text

        client = _make_client()
        monkeypatch.setattr(server, "CONCORDANCE_FTS_CANDIDATE_LIMIT", 12)

        res = client.get(f"/api/p/{p.slug}/concordance", params={"q": "dragon", "limit": 5})
        assert res.status_code == 200
        body = res.json()
        assert body["has_more"] is True
        assert len(body["rows"]) == 5
        # Status ordering preserved within top-K candidates: reviewed before checked before translated
        ranks = [server._CONCORDANCE_STATUS_RANK.get(r["status"], 3) for r in body["rows"]]
        assert ranks == sorted(ranks)
        assert set(body["rows"][0].keys()) == {"id", "uid", "kind", "status", "source", "target", "speaker"}

        # When limit >= candidate count and total matches <= limit, has_more is False
        res_exact = client.get(f"/api/p/{p.slug}/concordance", params={"q": "tower 39", "limit": 5})
        assert res_exact.status_code == 200
        assert res_exact.json()["has_more"] is False
        assert [r["uid"] for r in res_exact.json()["rows"]] == ["u039"]
    finally:
        p.close()


def test_concordance_fallback_bounded_scan_and_has_more(tmp_path: Path, monkeypatch):
    _isolate_projects(tmp_path, monkeypatch)
    strings = []
    for i in range(40):
        if i == 35:
            strings.append((f"u{i:03d}", "Wait... what happened here?"))
        else:
            strings.append((f"u{i:03d}", f"Plain sentence number {i}."))
    p = _create_project(tmp_path, monkeypatch, "Concordance Fallback", strings)
    try:
        with db.Tx(p.conn):
            for i in range(40):
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='human' WHERE uid=?",
                    (f"Απλή πρόταση {i}.", f"u{i:03d}"),
                )

        client = _make_client()

        # 1. Scan cap reached before row 35 -> stops at cap and reports has_more=True
        monkeypatch.setattr(server, "CONCORDANCE_FALLBACK_SCAN_LIMIT", 15)
        res_capped = client.get(f"/api/p/{p.slug}/concordance", params={"q": "...", "limit": 20})
        assert res_capped.status_code == 200
        assert res_capped.json()["rows"] == []
        assert res_capped.json()["has_more"] is True

        # 2. Scan cap covers all 40 rows -> finds u035 and reports has_more=False
        monkeypatch.setattr(server, "CONCORDANCE_FALLBACK_SCAN_LIMIT", 100)
        res_found = client.get(f"/api/p/{p.slug}/concordance", params={"q": "...", "limit": 20})
        assert res_found.status_code == 200
        assert [r["uid"] for r in res_found.json()["rows"]] == ["u035"]
        assert res_found.json()["has_more"] is False

        # 3. Early exit on page_limit + 1 matches with status priority ranking
        with db.Tx(p.conn):
            for i in range(10):
                st = "reviewed" if i in (8, 9) else ("checked" if i in (6, 7) else "translated")
                p.conn.execute(
                    "UPDATE units SET source=?, status=? WHERE uid=?",
                    (f"Hold on... line {i}", st, f"u{i:03d}"),
                )
        res_early = client.get(f"/api/p/{p.slug}/concordance", params={"q": "...", "limit": 3})
        assert res_early.status_code == 200
        body = res_early.json()
        assert body["has_more"] is True
        assert len(body["rows"]) == 3
        assert [r["status"] for r in body["rows"]] == ["reviewed", "reviewed", "checked"]
    finally:
        p.close()
