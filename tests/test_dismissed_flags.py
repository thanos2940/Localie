"""Tests for persistent per-warning dismissal (schema, QA persistence/pruning, single & bulk APIs, filtering)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from localie.core import db, gamefolder, project as proj_mod, qa, risk
from localie.server import app as server
from localie.server import runner
from tests.test_gui_backend import AUTH, _call


def _api(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    headers = {**AUTH}
    payload = b""
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body).encode("utf-8")
    status, raw = _call(method, path, headers=headers, body=payload)
    return status, json.loads(raw) if raw else {}


def _seed_project(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    strings = {
        "u_latin_punct": "Insert the VHS tape into the REC deck?",
        "u_latin_only": "Press Tab to inspect the security monitor.",
        "u_kept": "OK",
        "u_kept_phrase": "Alpha Beta Gamma Delta",
        "u_markup_err": "Health: {0}/{1}",
        "u_locked": "Check Room 204 for clues.",
        "u_clean": "Open the ancient door.",
    }
    (game_dir / "strings.json").write_text(json.dumps(strings), encoding="utf-8")

    res = gamefolder.create_project(
        name="Dismiss Test",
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
        title="Dismiss Test",
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res["slug"]
    with server.opened(slug) as p:
        by_key = {}
        for r in p.conn.execute("SELECT id, uid, source FROM units").fetchall():
            for k, src in strings.items():
                if r["source"] == src:
                    by_key[k] = r["id"]
        stamp = db.now()
        with db.Tx(p.conn):
            # u_latin_punct: has latin warning ("Rec") AND punctuation warning ("?" instead of ";")
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Εισαγάγετε την κασέτα Rec στη συσκευή?", stamp, by_key["u_latin_punct"]),
            )
            # u_latin_only: has latin warning ("Tab")
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Πατήστε Tab για να ελέγξετε την οθόνη.", stamp, by_key["u_latin_only"]),
            )
            # u_kept: unchanged short token
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("OK", stamp, by_key["u_kept"]),
            )
            # u_kept_phrase: unchanged 4-word phrase -> triggers 'kept' warning
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Alpha Beta Gamma Delta", stamp, by_key["u_kept_phrase"]),
            )
            # u_markup_err: missing placeholder {1} -> triggers 'markup' error
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Υγεία: {0}", stamp, by_key["u_markup_err"]),
            )
            # u_locked: has latin warning ("Room") but locked in an open task
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', task_id='task-1', updated_at=? WHERE id=?",
                ("Ελέγξτε το Room 204 για στοιχεία.", stamp, by_key["u_locked"]),
            )
            # u_clean: no issues
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Άνοιξε την παλιά πόρτα.", stamp, by_key["u_clean"]),
            )
        qa.run(p)
    return slug, by_key


def test_single_dismiss_restore_and_risk_recompute(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        uid = ids["u_latin_punct"]
        detail_before = server.unit_detail(slug, uid)
        codes_before = {i["code"] for i in detail_before["issues"]}
        assert "latin" in codes_before
        assert "punctuation" in codes_before
        assert detail_before["dismissed_issues"] == []
        risk_before = detail_before["risk"]
        assert risk_before > 0

        # Dismiss only 'latin'
        status, res = _api("POST", f"/api/p/{slug}/units/{uid}/dismissals", {"code": "latin"})
        assert status == 200
        assert res["ok"] is True
        active_codes = {i["code"] for i in res["issues"]}
        dismissed_codes = {i["code"] for i in res["dismissed_issues"]}
        assert "latin" not in active_codes
        assert "punctuation" in active_codes
        assert "latin" in dismissed_codes
        assert res["risk"] < risk_before

        # Verify DB state: unit_flags only indexes active flags
        with server.opened(slug) as p:
            uf = {r[0] for r in p.conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (uid,))}
            assert "latin" not in uf
            assert "punctuation" in uf
            df = {r[0] for r in p.conn.execute("SELECT code FROM dismissed_flags WHERE unit_id=?", (uid,))}
            assert df == {"latin"}

        # GET unit_detail returns both active issues and dismissed_issues
        detail_after = server.unit_detail(slug, uid)
        assert "latin" not in {i["code"] for i in detail_after["issues"]}
        assert "punctuation" in {i["code"] for i in detail_after["issues"]}
        assert "latin" in {i["code"] for i in detail_after["dismissed_issues"]}

        # Filter GET /units?ignored=1 and with code=latin
        ignored_list = server.units(slug, ignored=True)
        assert [r["id"] for r in ignored_list["rows"]] == [uid]
        ignored_latin = server.units(slug, ignored=True, code="latin")
        assert [r["id"] for r in ignored_latin["rows"]] == [uid]
        ignored_kept = server.units(slug, ignored=True, code="kept")
        assert ignored_kept["rows"] == []

        # Restore 'latin' via DELETE
        res_del = server.restore_unit_warning(slug, uid, code="latin")
        assert res_del["ok"] is True
        assert "latin" in {i["code"] for i in res_del["issues"]}
        assert res_del["dismissed_issues"] == []
        assert res_del["risk"] == risk_before

        with server.opened(slug) as p:
            uf = {r[0] for r in p.conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (uid,))}
            assert "latin" in uf
            assert p.conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid,)).fetchone()[0] == 0
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_error_level_issues_cannot_be_dismissed(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        uid = ids["u_markup_err"]
        for err_code in ("markup", "format", "empty", "script", "untranslated", "shifted"):
            status, res = _api("POST", f"/api/p/{slug}/units/{uid}/dismissals", {"code": err_code})
            assert status == 400, (err_code, status, res)

        # Verify markup error remains in units.flags and unit_flags
        with server.opened(slug) as p:
            uf = {r[0] for r in p.conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (uid,))}
            assert "markup" in uf
            assert p.conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid,)).fetchone()[0] == 0

        # Bulk dismiss_warnings also rejects error codes with HTTP 400
        status, _ = _api("POST", f"/api/p/{slug}/units/bulk", {
            "ids": [uid],
            "action": "dismiss_warnings",
            "code": "markup",
        })
        assert status == 400

        # Bulk dismiss_warnings (all) skips error-level flags and leaves them intact
        status, res = _api("POST", f"/api/p/{slug}/units/bulk", {
            "ids": [uid],
            "action": "dismiss_warnings",
        })
        assert status == 200
        assert res["updated"] == 0
        with server.opened(slug) as p:
            uf = {r[0] for r in p.conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (uid,))}
            assert "markup" in uf
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_qa_run_preserves_valid_dismissals_and_drops_stale_ones(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        uid_latin = ids["u_latin_only"]
        uid_kept = ids["u_kept_phrase"]

        # Dismiss latin on u_latin_only and kept on u_kept_phrase
        assert _api("POST", f"/api/p/{slug}/units/{uid_latin}/dismissals", {"code": "latin"})[0] == 200
        assert _api("POST", f"/api/p/{slug}/units/{uid_kept}/dismissals", {"code": "kept"})[0] == 200

        # Run full QA: both valid dismissals must be preserved and recorded in qa_last
        with server.opened(slug) as p:
            summary = qa.run(p)
            assert summary["ignored"] == 2
            assert summary["ignored_by_code"].get("latin") == 1
            assert summary["ignored_by_code"].get("kept") == 1
            # Neither unit should have those codes in unit_flags
            uf_latin = {r[0] for r in p.conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (uid_latin,))}
            uf_kept = {r[0] for r in p.conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (uid_kept,))}
            assert "latin" not in uf_latin
            assert "kept" not in uf_kept

            # Simulate an agent / direct edit changing target text of u_latin_only (still has Latin word 'Tab')
            p.conn.execute(
                "UPDATE units SET target=? WHERE id=?",
                ("Πάτησε Tab για έλεγχο της οθόνης.", uid_latin),
            )
            # Stale dismissal should no longer match and qa.run() must drop it and re-surface 'latin'
            summary2 = qa.run(p)
            assert summary2["ignored"] == 1
            assert summary2["ignored_by_code"].get("latin", 0) == 0
            assert summary2["ignored_by_code"].get("kept") == 1
            uf_latin2 = {r[0] for r in p.conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (uid_latin,))}
            assert "latin" in uf_latin2
            assert p.conn.execute(
                "SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid_latin,)
            ).fetchone()[0] == 0
            assert p.conn.execute(
                "SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid_kept,)
            ).fetchone()[0] == 1
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_edit_save_validate_delete_reset_skip_cleanup(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        uid = ids["u_latin_only"]
        assert _api("POST", f"/api/p/{slug}/units/{uid}/dismissals", {"code": "latin"})[0] == 200

        # Live validate with SAME text keeps latin suppressed
        status, val_same = _api("POST", f"/api/p/{slug}/units/{uid}/validate", {
            "target": "Πατήστε Tab για να ελέγξετε την οθόνη.",
        })
        assert status == 200
        assert "latin" not in {i["code"] for i in val_same["issues"]}
        assert "latin" in {i["code"] for i in val_same["dismissed_issues"]}

        # Live validate with CHANGED text re-surfaces latin immediately
        status, val_diff = _api("POST", f"/api/p/{slug}/units/{uid}/validate", {
            "target": "Πατήστε Tab για έλεγχο.",
        })
        assert status == 200
        assert "latin" in {i["code"] for i in val_diff["issues"]}
        assert val_diff["dismissed_issues"] == []

        # Saving SAME text preserves dismissal and keeps units.flags clean
        status, save_same = _api("PUT", f"/api/p/{slug}/units/{uid}", {
            "target": "Πατήστε Tab για να ελέγξετε την οθόνη.",
            "approve": True,
        })
        assert status == 200
        assert save_same["ok"] is True
        assert "latin" not in {i["code"] for i in save_same["issues"]}
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid,)).fetchone()[0] == 1

        # Saving CHANGED text expires dismissal and deletes stale row
        status, save_diff = _api("PUT", f"/api/p/{slug}/units/{uid}", {
            "target": "Πατήστε Tab για έλεγχο.",
            "approve": False,
        })
        assert status == 200
        assert "latin" in {i["code"] for i in save_diff["issues"]}
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid,)).fetchone()[0] == 0

        # Re-dismiss, then test skip removes dismissed_flags
        assert _api("POST", f"/api/p/{slug}/units/{uid}/dismissals", {"code": "latin"})[0] == 200
        assert _api("PUT", f"/api/p/{slug}/units/{uid}", {"action": "skip"})[0] == 200
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid,)).fetchone()[0] == 0

        # Test reset and delete triggers on u_kept_phrase
        uid_k = ids["u_kept_phrase"]
        assert _api("POST", f"/api/p/{slug}/units/{uid_k}/dismissals", {"code": "kept"})[0] == 200
        assert _api("PUT", f"/api/p/{slug}/units/{uid_k}", {"action": "reset"})[0] == 200
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid_k,)).fetchone()[0] == 0

        # Test DELETE FROM units trigger
        uid_p = ids["u_latin_punct"]
        assert _api("POST", f"/api/p/{slug}/units/{uid_p}/dismissals", {"code": "latin"})[0] == 200
        with server.opened(slug) as p:
            with db.Tx(p.conn):
                p.conn.execute("DELETE FROM units WHERE id=?", (uid_p,))
            assert p.conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid_p,)).fetchone()[0] == 0
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_bulk_dismiss_and_restore_warnings(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        # Select u_latin_punct, u_latin_only, u_markup_err, and u_locked
        selected = [ids["u_latin_punct"], ids["u_latin_only"], ids["u_markup_err"], ids["u_locked"]]
        status, res = _api("POST", f"/api/p/{slug}/units/bulk", {
            "ids": selected,
            "action": "dismiss_warnings",
            "code": "latin",
        })
        assert status == 200
        assert res["ok"] is True
        assert res["updated"] == 2  # u_latin_punct & u_latin_only
        assert res["dismissed"] == 2
        assert res["skipped_locked"] == 1  # u_locked

        with server.opened(slug) as p:
            # u_latin_punct still has punctuation active, latin dismissed
            uf1 = {r[0] for r in p.conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (ids["u_latin_punct"],))}
            assert uf1 == {"punctuation"}
            # u_latin_only has no active flags left
            uf2 = {r[0] for r in p.conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (ids["u_latin_only"],))}
            assert uf2 == set()
            # u_locked untouched
            uf_lock = {r[0] for r in p.conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (ids["u_locked"],))}
            assert "latin" in uf_lock
            # qa_info reports live ignored_by_code
            qa_data = server.qa_info(slug)
            assert qa_data["ignored_by_code"].get("latin") == 2

        # Bulk restore via filter={ignored: True, code: "latin"}
        status, res_r = _api("POST", f"/api/p/{slug}/units/bulk", {
            "filter": {"ignored": True, "code": "latin"},
            "action": "restore_warnings",
            "code": "latin",
        })
        assert status == 200
        assert res_r["ok"] is True
        assert res_r["updated"] == 2
        assert res_r["restored"] == 2

        with server.opened(slug) as p:
            assert p.conn.execute("SELECT count(*) FROM dismissed_flags").fetchone()[0] == 0
            uf2 = {r[0] for r in p.conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (ids["u_latin_only"],))}
            assert "latin" in uf2
    finally:
        runner.drop(slug)
        db.close_all_pools()
