"""Tests for bulk unit status actions and find-and-replace preview/apply endpoints."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from localie.core import db, gamefolder, project as proj_mod
from localie.server import app as server
from localie.server import runner


def _call(method: str, path: str, query: str = "", body: dict | None = None) -> tuple[int, dict]:
    headers = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}
    raw_body = b""
    if body is not None:
        headers["Content-Type"] = "application/json"
        raw_body = json.dumps(body).encode("utf-8")
    hdrs = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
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
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": raw_body, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    data = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(data) if data else {}


def _seed_project(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    loc_file = game_dir / "strings.json"
    entries = {
        "u1": "Are you ready for the Shadow Curse?",
        "u2": "The Shadow Curse spreads across the land.",
        "u3": "Shadowheart watches the shadows.",
        "u4": "Deal {0} Radiant damage.",
        "u5": "Untranslated line waiting for an agent.",
        "u6": "Skipped line about shadows.",
        "u7": "Locked line inside an open agent task.",
    }
    loc_file.write_text(json.dumps(entries), encoding="utf-8")

    resources = [{
        "path": "strings.json",
        "format": "json",
        "language": "en",
        "install": "replace",
        "strings": len(entries),
    }]
    res = gamefolder.create_project(
        name="Bulk Test Game",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=resources,
        title="Bulk Test Game",
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res["slug"]
    with server.opened(slug) as p:
        stamp = db.now()
        rows = p.conn.execute("SELECT id, uid FROM units ORDER BY id").fetchall()
        by_key = {r["uid"].split(":", 1)[1]: r["id"] for r in rows}
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, target_f=?, status='translated', origin='agent:gemini', risk=20, updated_at=? WHERE id=?",
                ("Είσαι έτοιμος για τη Σκιώδη Κατάρα;", "Είσαι έτοιμη για τη Σκιώδη Κατάρα;", stamp, by_key["u1"]),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', risk=15, updated_at=? WHERE id=?",
                ("Η Σκιώδη Κατάρα απλώνεται στη γη.", stamp, by_key["u2"]),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='checked', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Η Σκιόκαρδη κοιτάζει τις σκιές.", stamp, by_key["u3"]),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Προκαλεί {0} πόντους ζημιάς.", stamp, by_key["u4"]),
            )
            # u5 remains status='new', target=NULL
            p.conn.execute(
                "UPDATE units SET target=?, status='skip', origin='human', updated_at=? WHERE id=?",
                ("Παραλειμμένη γραμμή.", stamp, by_key["u6"]),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='claimed', task_id='task-open-1', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Κλειδωμένη Σκιώδη Κατάρα σε εργασία.", stamp, by_key["u7"]),
            )
    return slug, by_key


def test_bulk_approve_skip_unskip_reset_and_task_lock(tmp_path: Path, monkeypatch):
    slug, by_key = _seed_project(tmp_path, monkeypatch)
    try:
        # Approve u1, u2 (translated), u5 (untranslated -> skipped_other), u7 (locked -> skipped_locked)
        st, r = _call("POST", f"/api/p/{slug}/units/bulk", body={
            "action": "approve",
            "ids": [by_key["u1"], by_key["u2"], by_key["u5"], by_key["u7"]],
        })
        assert st == 200
        assert r["ok"] is True
        assert r["updated"] == 2
        assert r["skipped_locked"] == 1
        assert r["skipped_other"] == 1

        with server.opened(slug) as p:
            statuses = {r["id"]: (r["status"], r["risk"], r["task_id"]) for r in p.conn.execute("SELECT id, status, risk, task_id FROM units")}
            assert statuses[by_key["u1"]][:2] == ("reviewed", 0)
            assert statuses[by_key["u2"]][:2] == ("reviewed", 0)
            assert statuses[by_key["u5"]][0] == "new"
            assert statuses[by_key["u7"]][0] == "claimed"

        # Skip by filter (status=reviewed) excluding u2
        st, r = _call("POST", f"/api/p/{slug}/units/bulk", body={
            "action": "skip",
            "filter": {"status": "reviewed"},
            "exclude_ids": [by_key["u2"]],
        })
        assert st == 200
        assert r["updated"] == 1
        assert r["skipped_locked"] == 0

        # Un-skip u1 (skip) and u2 (reviewed -> skipped_other) and u6 (skip)
        st, r = _call("POST", f"/api/p/{slug}/units/bulk", body={
            "action": "unskip",
            "ids": [by_key["u1"], by_key["u2"], by_key["u6"]],
        })
        assert st == 200
        assert r["updated"] == 2
        assert r["skipped_other"] == 1

        with server.opened(slug) as p:
            u1 = p.conn.execute("SELECT status, target FROM units WHERE id=?", (by_key["u1"],)).fetchone()
            u2 = p.conn.execute("SELECT status, target FROM units WHERE id=?", (by_key["u2"],)).fetchone()
            assert u1["status"] == "new"
            assert u2["status"] == "reviewed"

        # Reset u2 and u7 (locked)
        st, r = _call("POST", f"/api/p/{slug}/units/bulk", body={
            "action": "reset",
            "ids": [by_key["u2"], by_key["u7"]],
        })
        assert st == 200
        assert r["updated"] == 1
        assert r["skipped_locked"] == 1
        with server.opened(slug) as p:
            u2 = p.conn.execute("SELECT status, target, target_f FROM units WHERE id=?", (by_key["u2"],)).fetchone()
            u7 = p.conn.execute("SELECT status, target, task_id FROM units WHERE id=?", (by_key["u7"],)).fetchone()
            assert u2["status"] == "new" and u2["target"] is None
            assert u7["status"] == "claimed" and u7["target"] is not None and u7["task_id"] == "task-open-1"
    finally:
        runner.drop(slug)


def test_find_and_replace_preview_optout_apply_and_history(tmp_path: Path, monkeypatch):
    slug, by_key = _seed_project(tmp_path, monkeypatch)
    try:
        # Dry-run preview across all matching strings for "Σκιώδη Κατάρα" -> "Κατάρα της Σκιάς"
        # Should match u1, u2 (unlocked) and report u7 as skipped_locked
        st, r = _call("POST", f"/api/p/{slug}/units/replace", body={
            "find": "Σκιώδη Κατάρα",
            "replace": "Κατάρα της Σκιάς",
            "filter": {},
            "dry_run": True,
        })
        assert st == 200
        assert r["ok"] is True
        assert r["dry_run"] is True
        assert r["total_matches"] == 2
        assert r["skipped_locked"] == 1
        assert [row["id"] for row in r["rows"]] == [by_key["u1"], by_key["u2"]]
        assert "Κατάρα της Σκιάς" in r["rows"][0]["after"]

        # Apply while opting out u2 via exclude_ids
        st, r = _call("POST", f"/api/p/{slug}/units/replace", body={
            "find": "Σκιώδη Κατάρα",
            "replace": "Κατάρα της Σκιάς",
            "filter": {},
            "exclude_ids": [by_key["u2"]],
            "dry_run": False,
        })
        assert st == 200
        assert r["ok"] is True
        assert r["updated"] == 1
        assert r["skipped_locked"] == 1

        with server.opened(slug) as p:
            u1 = p.conn.execute("SELECT target, origin FROM units WHERE id=?", (by_key["u1"],)).fetchone()
            u2 = p.conn.execute("SELECT target, origin FROM units WHERE id=?", (by_key["u2"],)).fetchone()
            u7 = p.conn.execute("SELECT target, origin FROM units WHERE id=?", (by_key["u7"],)).fetchone()
            assert u1["target"] == "Είσαι έτοιμος για τη Κατάρα της Σκιάς;"
            assert u1["origin"] == "human"
            assert u2["target"] == "Η Σκιώδη Κατάρα απλώνεται στη γη."
            assert u2["origin"] == "agent:gemini"
            assert u7["target"] == "Κλειδωμένη Σκιώδη Κατάρα σε εργασία."

            hist = p.conn.execute("SELECT target, origin FROM history WHERE unit_id=?", (by_key["u1"],)).fetchall()
            assert len(hist) == 1
            assert hist[0]["target"] == u1["target"]
            assert hist[0]["origin"] == "human"
    finally:
        runner.drop(slug)


def test_find_and_replace_options_feminine_and_validation_guard(tmp_path: Path, monkeypatch):
    slug, by_key = _seed_project(tmp_path, monkeypatch)
    try:
        # Case-sensitive & whole-word check on u3 ("Η Σκιόκαρδη κοιτάζει τις σκιές.")
        st, r = _call("POST", f"/api/p/{slug}/units/replace", body={
            "find": "Σκιές",
            "replace": "σκιές-νέο",
            "case_sensitive": True,
            "ids": [by_key["u3"]],
            "dry_run": True,
        })
        assert st == 200
        assert r["total_matches"] == 0

        # Whole-word should not match "Σκι" inside "Σκιόκαρδη"
        st, r = _call("POST", f"/api/p/{slug}/units/replace", body={
            "find": "Σκι",
            "replace": "Χ",
            "whole_word": True,
            "ids": [by_key["u3"]],
            "dry_run": True,
        })
        assert st == 200
        assert r["total_matches"] == 0

        # Regex & feminine variant (target_f) on u1
        st, r = _call("POST", f"/api/p/{slug}/units/replace", body={
            "find": r"Σκιώδη\s+(Κατάρα)",
            "replace": r"Μαύρη \1",
            "regex": True,
            "target_field": "target_f",
            "ids": [by_key["u1"]],
            "dry_run": False,
        })
        assert st == 200
        assert r["ok"] is True
        assert r["updated"] == 1
        with server.opened(slug) as p:
            u1 = p.conn.execute("SELECT target, target_f, origin FROM units WHERE id=?", (by_key["u1"],)).fetchone()
            assert u1["target_f"] == "Είσαι έτοιμη για τη Μαύρη Κατάρα;"
            assert u1["origin"] == "human"
            assert p.conn.execute("SELECT count(*) FROM history WHERE unit_id=?", (by_key["u1"],)).fetchone()[0] == 1

        # Invalid regex returns 400
        st, r = _call("POST", f"/api/p/{slug}/units/replace", body={
            "find": "[unclosed",
            "replace": "x",
            "regex": True,
            "filter": {},
            "dry_run": True,
        })
        assert st == 400
        assert "invalid regular expression" in (r.get("detail") or r.get("error") or "")

        # Markup error guard: removing {0} placeholder from u4 causes validation error
        st, r = _call("POST", f"/api/p/{slug}/units/replace", body={
            "find": "{0}",
            "replace": "0",
            "ids": [by_key["u4"]],
            "dry_run": True,
        })
        assert st == 200
        assert r["total_matches"] == 1
        assert r["error_rows"] == 1
        assert r["rows"][0]["has_errors"] is True

        # Apply without force is blocked
        st, r = _call("POST", f"/api/p/{slug}/units/replace", body={
            "find": "{0}",
            "replace": "0",
            "ids": [by_key["u4"]],
            "dry_run": False,
        })
        assert st == 200
        assert r["ok"] is False
        assert r["error_count"] == 1
        assert r["updated"] == 0

        # Apply with force=True succeeds
        st, r = _call("POST", f"/api/p/{slug}/units/replace", body={
            "find": "{0}",
            "replace": "0",
            "ids": [by_key["u4"]],
            "dry_run": False,
            "force": True,
        })
        assert st == 200
        assert r["ok"] is True
        assert r["updated"] == 1
    finally:
        runner.drop(slug)


def test_find_and_replace_preview_pagination(tmp_path: Path, monkeypatch):
    slug, by_key = _seed_project(tmp_path, monkeypatch)
    try:
        # Match u1 and u2, paginate with limit=1
        st, p1 = _call("POST", f"/api/p/{slug}/units/replace", body={
            "find": "Σκιώδη",
            "replace": "Νέα",
            "filter": {},
            "dry_run": True,
            "limit": 1,
            "offset": 0,
        })
        assert st == 200
        assert p1["total_matches"] == 2
        assert len(p1["rows"]) == 1
        assert p1["has_more"] is True
        assert p1["rows"][0]["id"] == by_key["u1"]

        st, p2 = _call("POST", f"/api/p/{slug}/units/replace", body={
            "find": "Σκιώδη",
            "replace": "Νέα",
            "filter": {},
            "dry_run": True,
            "limit": 1,
            "offset": 1,
        })
        assert st == 200
        assert p2["total_matches"] == 2
        assert len(p2["rows"]) == 1
        assert p2["has_more"] is False
        assert p2["rows"][0]["id"] == by_key["u2"]
    finally:
        runner.drop(slug)
