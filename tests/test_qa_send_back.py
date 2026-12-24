"""Tests for live QA summary recalculation on send_back, skipped counts, and error_codes API."""
from __future__ import annotations

import json
from pathlib import Path

from localie import paths as paths_mod
from localie.core import db, gamefolder, project as proj_mod, qa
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
    monkeypatch.setattr(paths_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    strings = {
        "u_agent_multi": "Health: {0}/{1} in the REC deck?",
        "u_agent_markup": "Mana: {0}/{1}",
        "u_human_markup": "Stamina: {0}/{1}",
        "u_reviewed_markup": "Armor: {0}/{1}",
        "u_locked_markup": "Shield: {0}/{1}",
        "u_ignored_warn": "Press Tab to inspect the monitor.",
        "u_clean": "Open the ancient door.",
    }
    (game_dir / "strings.json").write_text(json.dumps(strings), encoding="utf-8")

    res = gamefolder.create_project(
        name="QA SendBack Test",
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
        title="QA SendBack Test",
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res["slug"]
    with server.opened(slug) as p:
        by_key = {}
        for r in p.conn.execute("SELECT id, source FROM units").fetchall():
            for k, src in strings.items():
                if r["source"] == src:
                    by_key[k] = r["id"]
        stamp = db.now()
        with db.Tx(p.conn):
            # Agent translation with multiple flags: markup (missing {1}), latin ("Rec"), punctuation ("?")
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Υγεία: {0} στο Rec?", stamp, by_key["u_agent_multi"]),
            )
            # Agent translation with markup error + ignored warning later? Just markup error
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Μάνα: {0}", stamp, by_key["u_agent_markup"]),
            )
            # Human-edited string with markup error -> must be skipped by send_back
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='human', updated_at=? WHERE id=?",
                ("Αντοχή: {0}", stamp, by_key["u_human_markup"]),
            )
            # Reviewed string with markup error -> must be skipped by send_back
            p.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Πανοπλία: {0}", stamp, by_key["u_reviewed_markup"]),
            )
            # Open-task string with markup error -> must be skipped by send_back
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', task_id='task-open', updated_at=? WHERE id=?",
                ("Ασπίδα: {0}", stamp, by_key["u_locked_markup"]),
            )
            # Agent translation with latin warning (will be dismissed)
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Πατήστε Tab για έλεγχο της οθόνης.", stamp, by_key["u_ignored_warn"]),
            )
            # Clean translation
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Άνοιξε την παλιά πόρτα.", stamp, by_key["u_clean"]),
            )
        qa.run(p)
    return slug, by_key


def test_qa_info_includes_sorted_error_codes(tmp_path: Path, monkeypatch):
    slug, _ = _seed_project(tmp_path, monkeypatch)
    try:
        status, data = _api("GET", f"/api/p/{slug}/qa")
        assert status == 200
        assert data["error_codes"] == sorted(qa.ERROR_CODES)
        assert set(data["error_codes"]) == {"empty", "markup", "format", "script", "bidi", "untranslated", "shifted"}
        assert len(data["codes"]) == 17
        assert len(data["error_codes"]) == 7
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_send_back_recalculates_live_summary_and_reports_skipped(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        # Dismiss 'latin' warning on u_ignored_warn so ignored > 0 before send_back
        st, _ = _api("POST", f"/api/p/{slug}/units/{ids['u_ignored_warn']}/dismissals", {"code": "latin"})
        assert st == 200
        with server.opened(slug) as p:
            before = qa.run(p)

        assert before["checked"] == 7
        assert before["by_code"]["markup"] == 5
        assert before["by_code"]["latin"] == 1
        assert before["by_code"]["punctuation"] == 1
        assert before["flagged"] == 5
        assert before["errors"] == 5
        assert before["ignored"] == 1
        assert before["ignored_by_code"] == {"latin": 1}
        original_at = before["at"]

        # Send back 'markup' via API
        status, res = _api("POST", f"/api/p/{slug}/qa/send-back", {"codes": ["markup"]})
        assert status == 200
        # u_agent_multi and u_agent_markup are requeued (2);
        # u_human_markup, u_reviewed_markup, u_locked_markup are skipped (3)
        assert res == {"count": 2, "skipped": 3}

        # Verify GET /api/p/{slug}/qa reflects exact live counts immediately
        status, info = _api("GET", f"/api/p/{slug}/qa")
        assert status == 200
        after = info["last"]
        assert after["at"] == original_at
        assert after["checked"] == 5
        assert after["flagged"] == 3
        assert after["errors"] == 3
        # Remaining 3 markup strings (human, reviewed, open-task) stay nonzero!
        assert after["by_code"].get("markup") == 3
        # Co-occurring flags on requeued multi-flag string u_agent_multi were decremented to 0
        assert after["by_code"].get("latin", 0) == 0
        assert after["by_code"].get("punctuation", 0) == 0
        # Ignored counts remain intact for untouched u_ignored_warn
        assert after["ignored"] == 1
        assert after["ignored_by_code"] == {"latin": 1}
        # Risk bands match live DB (total translated = 5)
        assert sum(after["risk"].values()) == 5
        # u_agent_multi and u_agent_markup were high-risk; remaining 3 have:
        # u_human_markup (risk 0), u_reviewed_markup (risk 0), u_locked_markup (high risk),
        # u_ignored_warn (risk 0), u_clean (risk 0)
        assert after["risk"]["high"] == 1
        assert after["risk"]["none"] == 4

        # Sending back 'markup' again requeues 0 and skips 3
        status2, res2 = _api("POST", f"/api/p/{slug}/qa/send-back", {"codes": ["markup"]})
        assert status2 == 200
        assert res2 == {"count": 0, "skipped": 3}
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_send_back_empty_or_non_retranslatable_codes(tmp_path: Path, monkeypatch):
    slug, _ = _seed_project(tmp_path, monkeypatch)
    try:
        status, res = _api("POST", f"/api/p/{slug}/qa/send-back", {"codes": []})
        assert status == 200
        assert res == {"count": 0, "skipped": 0}

        status2, res2 = _api("POST", f"/api/p/{slug}/qa/send-back", {"codes": ["glossary"]})
        assert status2 == 200
        assert res2 == {"count": 0, "skipped": 0}
    finally:
        runner.drop(slug)
        db.close_all_pools()
