"""Tests for POST /api/p/{slug}/units/bulk (approve, reset, skip, unskip, replace dry-run & commit)."""
from __future__ import annotations

import json
from pathlib import Path

from localie.core import db, gamefolder, project as proj_mod
from localie.server import app as server
from localie.server import runner
from tests.test_gui_backend import AUTH, _call


def _post_bulk(slug: str, payload: dict) -> tuple[int, dict]:
    status, body = _call(
        "POST",
        f"/api/p/{slug}/units/bulk",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps(payload).encode("utf-8"),
    )
    return status, json.loads(body)


def _seed_project(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    strings = {
        "u1": "Open the ancient door.",
        "u2": "The ancient sword glows.",
        "u3": "Health: {0}/{1}",
        "u4": "Locked in task line.",
        "u5": "Untranslated line.",
        "u6": "Another ancient shield.",
    }
    (game_dir / "strings.json").write_text(json.dumps(strings), encoding="utf-8")

    res = gamefolder.create_project(
        name="Bulk Test",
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
        title="Bulk Test",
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
            # u1: translated, no issues
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Άνοιξε την παλιά πόρτα.", stamp, by_key["u1"]),
            )
            # u2: translated, flagged with punctuation
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', flags=?, risk=45, updated_at=? WHERE id=?",
                (
                    "Το παλιά σπαθί λάμπει.",
                    json.dumps([{"level": "warning", "code": "punctuation", "msg": "check punctuation"}]),
                    stamp,
                    by_key["u2"],
                ),
            )
            # u3: translated with placeholders {0}/{1}, flagged with markup
            p.conn.execute(
                "UPDATE units SET target=?, status='checked', origin='agent:gemini', flags=?, risk=80, updated_at=? WHERE id=?",
                (
                    "Υγεία: {0}/{1}",
                    json.dumps([{"level": "error", "code": "markup", "msg": "tag mismatch"}]),
                    stamp,
                    by_key["u3"],
                ),
            )
            # u4: translated, locked in an open task
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', task_id='task-open-1', updated_at=? WHERE id=?",
                ("Κλειδωμένη παλιά γραμμή.", stamp, by_key["u4"]),
            )
            # u5: stays 'new' with target=NULL
            # u6: translated, no issues
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Άλλη μια παλιά ασπίδα.", stamp, by_key["u6"]),
            )
    return slug, by_key


def test_bulk_approve_skip_unskip_and_locked_protection(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        # Approve u1 (translated), u4 (locked), u5 (untranslated)
        status, res = _post_bulk(slug, {
            "ids": [ids["u1"], ids["u4"], ids["u5"]],
            "action": "approve",
        })
        assert status == 200
        assert res["ok"] is True
        assert res["updated"] == 1
        assert res["skipped_locked"] == 1
        assert res["skipped_untranslated"] == 1

        with server.opened(slug) as p:
            rows = {r["id"]: dict(r) for r in p.conn.execute("SELECT id, status, task_id FROM units").fetchall()}
            assert rows[ids["u1"]]["status"] == "reviewed"
            assert rows[ids["u4"]]["status"] == "translated"  # untouched because locked
            assert rows[ids["u5"]]["status"] == "new"         # untouched because untranslated

        # Skip u5 and u4 (locked)
        status, res = _post_bulk(slug, {"ids": [ids["u5"], ids["u4"]], "action": "skip"})
        assert status == 200
        assert res["updated"] == 1
        assert res["skipped_locked"] == 1

        with server.opened(slug) as p:
            assert p.conn.execute("SELECT status FROM units WHERE id=?", (ids["u5"],)).fetchone()[0] == "skip"
            assert p.conn.execute("SELECT status FROM units WHERE id=?", (ids["u4"],)).fetchone()[0] == "translated"

        # Unskip by filter
        status, res = _post_bulk(slug, {"filter": {"status": "skip"}, "action": "unskip"})
        assert status == 200
        assert res["updated"] == 1
        assert res["skipped_locked"] == 0
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT status FROM units WHERE id=?", (ids["u5"],)).fetchone()[0] == "new"
    finally:
        runner.drop(slug)


def test_bulk_reset_records_history_and_respects_filter(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        # Reset only rows matching QA code 'punctuation' (u2)
        status, res = _post_bulk(slug, {
            "filter": {"code": "punctuation", "flagged": True},
            "action": "reset",
        })
        assert status == 200
        assert res["updated"] == 1
        assert res["skipped_locked"] == 0

        with server.opened(slug) as p:
            u2 = p.conn.execute("SELECT status, target, flags, risk FROM units WHERE id=?", (ids["u2"],)).fetchone()
            assert u2["status"] == "new"
            assert u2["target"] is None
            assert u2["flags"] is None
            assert u2["risk"] == 0
            hist = p.conn.execute("SELECT target, origin FROM history WHERE unit_id=?", (ids["u2"],)).fetchall()
            assert len(hist) == 1
            assert hist[0]["target"] == "Το παλιά σπαθί λάμπει."
            assert hist[0]["origin"] == "agent:gemini"
            # Other rows untouched
            u1 = p.conn.execute("SELECT status, target FROM units WHERE id=?", (ids["u1"],)).fetchone()
            assert u1["status"] == "translated"
            assert u1["target"] is not None
    finally:
        runner.drop(slug)


def test_bulk_replace_dry_run_and_commit_with_history(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        # Dry-run across all strings: u1, u2, u6 match 'παλιά'; u4 is locked and skipped
        status, dry = _post_bulk(slug, {
            "filter": {},
            "action": "replace",
            "find": "παλιά",
            "replace": "αρχαία",
            "dry_run": True,
        })
        assert status == 200
        assert dry["ok"] is True
        assert dry["dry_run"] is True
        assert dry["matched"] == 3
        assert dry["skipped_locked"] == 1
        assert dry["error_count"] == 0
        assert len(dry["rows"]) == 3
        assert all("αρχαία" in r["after"] and "παλιά" in r["before"] for r in dry["rows"])

        # Confirm DB was NOT modified by dry-run
        with server.opened(slug) as p:
            t1 = p.conn.execute("SELECT target FROM units WHERE id=?", (ids["u1"],)).fetchone()[0]
            assert "παλιά" in t1
            assert p.conn.execute("SELECT count(*) FROM history").fetchone()[0] == 0

        # Commit excluding u2
        status, res = _post_bulk(slug, {
            "filter": {},
            "action": "replace",
            "find": "παλιά",
            "replace": "αρχαία",
            "dry_run": False,
            "exclude_ids": [ids["u2"]],
        })
        assert status == 200
        assert res["ok"] is True
        assert res["updated"] == 2
        assert res["skipped_locked"] == 1

        with server.opened(slug) as p:
            t1 = p.conn.execute("SELECT target, origin FROM units WHERE id=?", (ids["u1"],)).fetchone()
            t2 = p.conn.execute("SELECT target FROM units WHERE id=?", (ids["u2"],)).fetchone()
            t4 = p.conn.execute("SELECT target FROM units WHERE id=?", (ids["u4"],)).fetchone()
            t6 = p.conn.execute("SELECT target, origin FROM units WHERE id=?", (ids["u6"],)).fetchone()
            assert t1["target"] == "Άνοιξε την αρχαία πόρτα."
            assert t1["origin"] == "human"
            assert t2["target"] == "Το παλιά σπαθί λάμπει."  # excluded
            assert t4["target"] == "Κλειδωμένη παλιά γραμμή."  # locked
            assert t6["target"] == "Άλλη μια αρχαία ασπίδα."
            assert t6["origin"] == "human"
            hist = p.conn.execute("SELECT unit_id, target, origin FROM history ORDER BY unit_id").fetchall()
            assert [(h["unit_id"], h["origin"]) for h in hist] == [(ids["u1"], "human"), (ids["u6"], "human")]
    finally:
        runner.drop(slug)


def test_bulk_replace_blocks_validation_errors_unless_skip_or_force(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        # Replacing '{0}' with '' on u3 breaks placeholder validation (error)
        status, dry = _post_bulk(slug, {
            "ids": [ids["u3"]],
            "action": "replace",
            "find": "{0}",
            "replace": "",
            "dry_run": True,
        })
        assert status == 200
        assert dry["matched"] == 1
        assert dry["error_count"] == 1
        assert dry["rows"][0]["has_error"] is True
        assert any(i["level"] == "error" for i in dry["rows"][0]["issues"])

        # Commit without force or skip_errors -> rejected, DB untouched
        status, blocked = _post_bulk(slug, {
            "ids": [ids["u3"]],
            "action": "replace",
            "find": "{0}",
            "replace": "",
            "dry_run": False,
        })
        assert status == 200
        assert blocked["ok"] is False
        assert blocked["updated"] == 0
        assert blocked["error_count"] == 1
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT target FROM units WHERE id=?", (ids["u3"],)).fetchone()[0] == "Υγεία: {0}/{1}"

        # Commit with skip_errors=True -> skips u3 cleanly
        status, skipped = _post_bulk(slug, {
            "ids": [ids["u3"]],
            "action": "replace",
            "find": "{0}",
            "replace": "",
            "dry_run": False,
            "skip_errors": True,
        })
        assert status == 200
        assert skipped["ok"] is True
        assert skipped["updated"] == 0
        assert skipped["skipped_errors"] == 1

        # Commit with force=True -> applies anyway and writes history
        status, forced = _post_bulk(slug, {
            "ids": [ids["u3"]],
            "action": "replace",
            "find": "{0}",
            "replace": "",
            "dry_run": False,
            "force": True,
        })
        assert status == 200
        assert forced["ok"] is True
        assert forced["updated"] == 1
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT target FROM units WHERE id=?", (ids["u3"],)).fetchone()[0] == "Υγεία: /{1}"
            assert p.conn.execute("SELECT count(*) FROM history WHERE unit_id=?", (ids["u3"],)).fetchone()[0] == 1
    finally:
        runner.drop(slug)


def test_bulk_replace_case_insensitive_and_regex_validation(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        # Case-insensitive literal replace
        status, res = _post_bulk(slug, {
            "ids": [ids["u1"]],
            "action": "replace",
            "find": "ΠΑΛΙΆ",
            "replace": "αρχαία",
            "case_sensitive": False,
            "dry_run": False,
        })
        assert status == 200
        assert res["updated"] == 1
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT target FROM units WHERE id=?", (ids["u1"],)).fetchone()[0] == "Άνοιξε την αρχαία πόρτα."

        # Invalid regex returns 400 error
        status, err = _post_bulk(slug, {
            "ids": [ids["u1"]],
            "action": "replace",
            "find": "[unclosed",
            "replace": "x",
            "regex": True,
            "dry_run": True,
        })
        assert status == 400
        assert "regular expression" in (err.get("detail") or err.get("error") or "").lower()

        # Valid regex with capture group backreference works identically to stdlib re
        status, res = _post_bulk(slug, {
            "ids": [ids["u1"]],
            "action": "replace",
            "find": r"(αρχαία)\s+(πόρτα)",
            "replace": r"\2 \1",
            "regex": True,
            "dry_run": False,
        })
        assert status == 200
        assert res["updated"] == 1
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT target FROM units WHERE id=?", (ids["u1"],)).fetchone()[0] == "Άνοιξε την πόρτα αρχαία."
    finally:
        runner.drop(slug)


def test_bulk_replace_redos_timeout_and_bounds(tmp_path: Path, monkeypatch):
    import time

    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        # Seed a long adversarial target string that triggers catastrophic backtracking on (a+)+$
        with server.opened(slug) as p:
            with db.Tx(p.conn):
                p.conn.execute(
                    "UPDATE units SET target=? WHERE id=?",
                    ("a" * 500 + "!", ids["u1"]),
                )

        # Per-row regex timeout returns HTTP 408 quickly instead of hanging
        t0 = time.monotonic()
        status, err = _post_bulk(slug, {
            "ids": [ids["u1"]],
            "action": "replace",
            "find": r"(a+)+$",
            "replace": "x",
            "regex": True,
            "dry_run": True,
        })
        elapsed = time.monotonic() - t0
        assert status == 408
        assert "timed out" in (err.get("detail") or err.get("error") or "").lower()
        assert elapsed < 2.0

        # Total request deadline returns HTTP 408
        monkeypatch.setattr(server, "BULK_REPLACE_DEADLINE", -1.0)
        status, err = _post_bulk(slug, {
            "ids": [ids["u1"]],
            "action": "replace",
            "find": "a",
            "replace": "b",
            "dry_run": True,
        })
        assert status == 408
        assert "timed out" in (err.get("detail") or err.get("error") or "").lower()
        monkeypatch.setattr(server, "BULK_REPLACE_DEADLINE", 5.0)

        # Oversized regex pattern (> 500 chars) returns HTTP 400
        status, err = _post_bulk(slug, {
            "ids": [ids["u1"]],
            "action": "replace",
            "find": "a" * (server.BULK_REGEX_MAX_LEN + 1),
            "replace": "x",
            "regex": True,
            "dry_run": True,
        })
        assert status == 400
        assert "maximum length" in (err.get("detail") or err.get("error") or "").lower()

        # Invalid replacement templates (\99 and \g<missing>) return HTTP 400
        for bad_repl in (r"\99", r"\g<missing>"):
            status, err = _post_bulk(slug, {
                "ids": [ids["u1"]],
                "action": "replace",
                "find": r"(a)",
                "replace": bad_repl,
                "regex": True,
                "dry_run": True,
            })
            assert status == 400
            assert "replacement template" in (err.get("detail") or err.get("error") or "").lower()

        # Row cap exceeded returns HTTP 400
        monkeypatch.setattr(server, "BULK_REPLACE_MAX_ROWS", 1)
        status, err = _post_bulk(slug, {
            "ids": [ids["u1"], ids["u2"]],
            "action": "replace",
            "find": "παλιά",
            "replace": "αρχαία",
            "dry_run": True,
        })
        assert status == 400
        assert "maximum" in (err.get("detail") or err.get("error") or "").lower()
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_bulk_replace_releases_db_connection_during_loop(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        conn_states: list[object] = []
        orig_validate = server._validate

        def spy_validate(p, *args, **kwargs):
            conn_states.append(p._conn)
            return orig_validate(p, *args, **kwargs)

        monkeypatch.setattr(server, "_validate", spy_validate)
        status, res = _post_bulk(slug, {
            "ids": [ids["u1"]],
            "action": "replace",
            "find": "παλιά",
            "replace": "αρχαία",
            "dry_run": False,
        })
        assert status == 200
        assert res["updated"] == 1
        assert conn_states == [None]
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_bulk_malformed_payloads_return_400(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        # Non-list / string ids (must NOT split "123" into [1, 2, 3])
        for bad_ids in ("123", 123, True, {"a": 1}, [None], [True], [False], ["1"], [1.5]):
            status, _ = _post_bulk(slug, {"ids": bad_ids, "action": "approve"})
            assert status == 400, f"expected 400 for ids={bad_ids!r}, got {status}"

        # Verify no units were approved by ids="123"
        with server.opened(slug) as p:
            reviewed = p.conn.execute("SELECT count(*) FROM units WHERE status='reviewed'").fetchone()[0]
            assert reviewed == 0

        # Malformed exclude_ids
        for bad_excl in ("1", 123, False, {"a": 1}, [None], [True], [False], ["1"]):
            status, _ = _post_bulk(slug, {
                "ids": [ids["u1"]],
                "action": "replace",
                "find": "παλιά",
                "replace": "αρχαία",
                "exclude_ids": bad_excl,
                "dry_run": True,
            })
            assert status == 400, f"expected 400 for exclude_ids={bad_excl!r}, got {status}"

        # Malformed filter container
        for bad_filter in ("bad", 123, [1, 2], True):
            status, _ = _post_bulk(slug, {"filter": bad_filter, "action": "approve"})
            assert status == 400, f"expected 400 for filter={bad_filter!r}, got {status}"

        # Malformed filter string fields
        for key in ("status", "kind", "q", "field", "code", "sort"):
            for bad_val in (123, ["x"], {"a": 1}, True):
                status, _ = _post_bulk(slug, {"filter": {key: bad_val}, "action": "approve"})
                assert status == 400, f"expected 400 for filter.{key}={bad_val!r}, got {status}"

        # Malformed filter.flagged
        for bad_flagged in (123, ["true"], {"v": 1}):
            status, _ = _post_bulk(slug, {"filter": {"flagged": bad_flagged}, "action": "approve"})
            assert status == 400, f"expected 400 for filter.flagged={bad_flagged!r}, got {status}"

        # Valid filter with nullable string fields and string flagged still succeeds
        status, res = _post_bulk(slug, {
            "filter": {"status": None, "q": None, "flagged": "true", "code": "punctuation"},
            "action": "approve",
        })
        assert status == 200
        assert res["updated"] == 1

        # Malformed action, find, replace types
        for bad_action in (None, 123, ["approve"], {"a": "approve"}):
            status, _ = _post_bulk(slug, {"ids": [ids["u1"]], "action": bad_action})
            assert status == 400
        for bad_text in (123, ["a"], {"a": 1}, True):
            status, _ = _post_bulk(slug, {
                "ids": [ids["u1"]],
                "action": "replace",
                "find": bad_text,
                "replace": "x",
                "dry_run": True,
            })
            assert status == 400
            status, _ = _post_bulk(slug, {
                "ids": [ids["u1"]],
                "action": "replace",
                "find": "παλιά",
                "replace": bad_text,
                "dry_run": True,
            })
            assert status == 400
    finally:
        runner.drop(slug)
        db.close_all_pools()
