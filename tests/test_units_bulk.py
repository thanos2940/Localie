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


def test_bulk_replace_validates_with_open_project_connection(tmp_path: Path, monkeypatch):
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
        assert len(conn_states) == 1
        assert conn_states[0] is not None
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
def _seed_many_units(tmp_path: Path, monkeypatch, count: int = 7):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    strings = {f"k{i}": f"Ancient line number {i}." for i in range(1, count + 1)}
    (game_dir / "strings.json").write_text(json.dumps(strings), encoding="utf-8")

    res = gamefolder.create_project(
        name="Bulk Many",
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
        title="Bulk Many",
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res["slug"]
    with server.opened(slug) as p:
        rows = p.conn.execute("SELECT id, uid, source FROM units ORDER BY id").fetchall()
        stamp = db.now()
        with db.Tx(p.conn):
            for idx, r in enumerate(rows, start=1):
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                    (f"Παλιά γραμμή {idx}.", stamp, r["id"]),
                )
        unit_ids = [r["id"] for r in rows]
        unit_uids = [r["uid"] for r in rows]
    return slug, unit_ids, unit_uids


def test_bulk_multipage_keyset_streaming_and_dedup_ids(tmp_path: Path, monkeypatch):
    slug, unit_ids, _uids = _seed_many_units(tmp_path, monkeypatch, count=7)
    monkeypatch.setattr(server, "BULK_PAGE_SIZE", 2)
    monkeypatch.setattr(server, "BULK_WRITE_CHUNK", 2)
    try:
        # Approve all 7 via filter across 4 keyset pages (2+2+2+1)
        status, res = _post_bulk(slug, {"filter": {"status": "translated"}, "action": "approve"})
        assert status == 200
        assert res["ok"] is True
        assert res["updated"] == 7
        assert res["skipped_locked"] == 0
        assert res["skipped_untranslated"] == 0

        # Skip via explicit ids with duplicates spanning multiple chunks
        dup_ids = [unit_ids[0], unit_ids[1], unit_ids[0], unit_ids[2], unit_ids[3], unit_ids[1], unit_ids[4]]
        status, res = _post_bulk(slug, {"ids": dup_ids, "action": "skip"})
        assert status == 200
        assert res["updated"] == 5

        # Unskip via filter across multiple pages while status mutates out of filter
        status, res = _post_bulk(slug, {"filter": {"status": "skip"}, "action": "unskip"})
        assert status == 200
        assert res["updated"] == 5

        # Reset remaining translated/reviewed rows across multiple pages
        status, res = _post_bulk(slug, {"filter": {}, "action": "reset"})
        assert status == 200
        assert res["updated"] == 7
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT count(*) FROM units WHERE status='new' AND target IS NULL").fetchone()[0] == 7
            assert p.conn.execute("SELECT count(*) FROM history").fetchone()[0] == 7
    finally:
        runner.drop(slug)


def test_bulk_replace_risk_sort_preview_order_across_pages(tmp_path: Path, monkeypatch):
    slug, unit_ids, _uids = _seed_many_units(tmp_path, monkeypatch, count=6)
    monkeypatch.setattr(server, "BULK_PAGE_SIZE", 2)
    try:
        # Assign risk scores with ties and one zero-risk row (excluded by sort == 'risk')
        risks = [20, 80, 50, 80, 0, 50]
        with server.opened(slug) as p:
            with db.Tx(p.conn):
                for uid_id, rscore in zip(unit_ids, risks):
                    p.conn.execute("UPDATE units SET risk=? WHERE id=?", (rscore, uid_id))

        status, dry = _post_bulk(slug, {
            "filter": {"sort": "risk"},
            "action": "replace",
            "find": "Παλιά",
            "replace": "Αρχαία",
            "dry_run": True,
        })
        assert status == 200
        assert dry["ok"] is True
        assert dry["matched"] == 5
        assert dry["preview_truncated"] is False
        # Expected order: (80, id[1]), (80, id[3]), (50, id[2]), (50, id[5]), (20, id[0])
        assert [r["id"] for r in dry["rows"]] == [
            unit_ids[1], unit_ids[3], unit_ids[2], unit_ids[5], unit_ids[0],
        ]
    finally:
        runner.drop(slug)


def test_bulk_replace_batches_stored_as_per_page_and_reports_format_errors(tmp_path: Path, monkeypatch):
    from localie.adapters.generic import GenericAdapter

    slug, unit_ids, unit_uids = _seed_many_units(tmp_path, monkeypatch, count=5)
    monkeypatch.setattr(server, "BULK_PAGE_SIZE", 3)
    monkeypatch.setattr(server, "BULK_WRITE_CHUNK", 2)

    bad_uid = unit_uids[3]
    calls: list[list[str]] = []

    def fake_stored_as(self, texts: dict[str, str]) -> dict[str, str | None]:
        calls.append(sorted(texts.keys()))
        if bad_uid in texts:
            return {bad_uid: None}
        return {}

    monkeypatch.setattr(GenericAdapter, "stored_as", fake_stored_as)
    try:
        # Dry run across 2 pages (3 rows + 2 rows) -> stored_as called once per page
        status, dry = _post_bulk(slug, {
            "filter": {},
            "action": "replace",
            "find": "Παλιά",
            "replace": "Αρχαία",
            "dry_run": True,
        })
        assert status == 200
        assert dry["matched"] == 5
        assert dry["error_count"] == 1
        assert len(calls) == 2
        assert [len(c) for c in calls] == [3, 2]
        bad_row = next(r for r in dry["rows"] if r["uid"] == bad_uid)
        assert bad_row["has_error"] is True
        assert any(i["code"] == "format" and i["level"] == "error" for i in bad_row["issues"])

        # Atomic commit rejects all writes because page 2 has a format error
        calls.clear()
        status, blocked = _post_bulk(slug, {
            "filter": {},
            "action": "replace",
            "find": "Παλιά",
            "replace": "Αρχαία",
            "dry_run": False,
        })
        assert status == 200
        assert blocked["ok"] is False
        assert blocked["updated"] == 0
        assert blocked["error_count"] == 1
        assert len(calls) == 2
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT count(*) FROM units WHERE target LIKE 'Αρχαία%'").fetchone()[0] == 0
            assert p.conn.execute("SELECT count(*) FROM history").fetchone()[0] == 0

        # skip_errors=True commits the 4 valid rows and skips only bad_uid
        calls.clear()
        status, res = _post_bulk(slug, {
            "filter": {},
            "action": "replace",
            "find": "Παλιά",
            "replace": "Αρχαία",
            "dry_run": False,
            "skip_errors": True,
        })
        assert status == 200
        assert res["ok"] is True
        assert res["updated"] == 4
        assert res["skipped_errors"] == 1
        assert res["error_count"] == 1
        assert len(calls) == 2
        with server.opened(slug) as p:
            assert p.conn.execute("SELECT target FROM units WHERE uid=?", (bad_uid,)).fetchone()[0].startswith("Παλιά")
            assert p.conn.execute("SELECT count(*) FROM units WHERE target LIKE 'Αρχαία%'").fetchone()[0] == 4
            assert p.conn.execute("SELECT count(*) FROM history").fetchone()[0] == 4
    finally:
        runner.drop(slug)


def test_glossary_check_terms_skips_tokenization_when_matches_empty(monkeypatch):
    from localie.core import glossary, langs

    def _boom(*_args, **_kwargs):
        raise AssertionError("should not tokenize or stem when matches is empty")

    monkeypatch.setattr(langs, "words", _boom)
    monkeypatch.setattr(langs, "stem", _boom)
    monkeypatch.setattr(langs, "fold", _boom)

    assert glossary.check_terms("Άνοιξε την αρχαία πόρτα.", [], langs.get("el")) == []


def test_bulk_chunked_commits_and_concurrent_task_lock(tmp_path: Path, monkeypatch):
    slug, unit_ids, _uids = _seed_many_units(tmp_path, monkeypatch, count=5)
    monkeypatch.setattr(server, "BULK_PAGE_SIZE", 5)
    monkeypatch.setattr(server, "BULK_WRITE_CHUNK", 2)

    orig_tx = db.Tx
    tx_count = 0
    lock_target_id = unit_ids[3]

    class CountingTx(orig_tx):
        def __exit__(self, exc_type, exc, tb):
            nonlocal tx_count
            res = super().__exit__(exc_type, exc, tb)
            tx_count += 1
            # Simulate a concurrent task claim locking unit_ids[3] right after the first chunk commits
            if tx_count == 1 and lock_target_id is not None:
                self.conn.execute("UPDATE units SET task_id='concurrent-task' WHERE id=?", (lock_target_id,))
                self.conn.commit()
            return res

    monkeypatch.setattr(db, "Tx", CountingTx)
    try:
        status, res = _post_bulk(slug, {
            "filter": {},
            "action": "replace",
            "find": "Παλιά",
            "replace": "Αρχαία",
            "dry_run": False,
        })
        assert status == 200
        assert res["ok"] is True
        # 5 rows chunked into 2 + 2 + 1 = 3 write transactions; 1 row was concurrently locked
        assert tx_count == 3
        assert res["updated"] == 4
        assert res["skipped_locked"] == 1

        with server.opened(slug) as p:
            locked_row = p.conn.execute("SELECT target, task_id FROM units WHERE id=?", (lock_target_id,)).fetchone()
            assert locked_row["target"].startswith("Παλιά")
            assert locked_row["task_id"] == "concurrent-task"
            # No orphan history row for the concurrently locked unit
            assert p.conn.execute("SELECT count(*) FROM history WHERE unit_id=?", (lock_target_id,)).fetchone()[0] == 0
            assert p.conn.execute("SELECT count(*) FROM history").fetchone()[0] == 4

        # Now test concurrent lock during chunked reset as well
        tx_count = 0
        lock_target_id = unit_ids[4]
        status, res = _post_bulk(slug, {"filter": {}, "action": "reset"})
        assert status == 200
        # 4 unlocked rows (unit_ids[3] is already locked) chunked into 2 + 2 = 2 transactions;
        # unit_ids[4] gets locked after chunk 1
        assert tx_count == 2
        assert res["updated"] == 3
        assert res["skipped_locked"] == 2
        with server.opened(slug) as p:
            row4 = p.conn.execute("SELECT status, target FROM units WHERE id=?", (unit_ids[4],)).fetchone()
            assert row4["status"] == "translated"
            assert row4["target"].startswith("Αρχαία")
            # unit_ids[4] only has its 1 history row from the earlier replace, not from reset
            assert p.conn.execute("SELECT count(*) FROM history WHERE unit_id=?", (unit_ids[4],)).fetchone()[0] == 1
    finally:
        runner.drop(slug)


def test_bulk_multipage_approve_atomic_counts_concurrent_lock_and_full_tm_sync(tmp_path: Path, monkeypatch):
    from localie.core import tm

    slug, unit_ids, _uids = _seed_many_units(tmp_path, monkeypatch, count=7)
    monkeypatch.setattr(server, "BULK_PAGE_SIZE", 2)
    monkeypatch.setattr(server, "BULK_WRITE_CHUNK", 2)

    with server.opened(slug) as p:
        with db.Tx(p.conn):
            # Page 1: unit_ids[0] translated, unit_ids[1] untranslated
            p.conn.execute("UPDATE units SET status='new', target=NULL WHERE id=?", (unit_ids[1],))
            # Page 2: unit_ids[2] translated, unit_ids[3] locked
            p.conn.execute("UPDATE units SET task_id='open-task-1' WHERE id=?", (unit_ids[3],))
            # Page 3: unit_ids[4] translated, unit_ids[5] translated (will be concurrently locked)
            # Page 4: unit_ids[6] untranslated
            p.conn.execute("UPDATE units SET status='new', target=NULL WHERE id=?", (unit_ids[6],))

    orig_tx = db.Tx
    tx_count = 0
    concurrent_lock_id = unit_ids[5]

    class CountingApproveTx(orig_tx):
        def __exit__(self, exc_type, exc, tb):
            nonlocal tx_count
            res = super().__exit__(exc_type, exc, tb)
            if self.conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='units'").fetchone()[0]:
                tx_count += 1
                if tx_count == 1:
                    self.conn.execute("UPDATE units SET task_id='concurrent-lock' WHERE id=?", (concurrent_lock_id,))
                    self.conn.commit()
            return res

    monkeypatch.setattr(db, "Tx", CountingApproveTx)
    try:
        status, res = _post_bulk(slug, {"filter": {}, "action": "approve"})
        assert status == 200
        assert res["ok"] is True
        assert res["updated"] == 3
        assert res["skipped_locked"] == 2
        assert res["skipped_untranslated"] == 2
        # 3 non-empty eligible chunks across pages 1, 2, 3
        assert tx_count == 3

        with server.opened(slug) as p:
            statuses = {r["id"]: r["status"] for r in p.conn.execute("SELECT id, status FROM units").fetchall()}
            assert statuses[unit_ids[0]] == "reviewed"
            assert statuses[unit_ids[1]] == "new"
            assert statuses[unit_ids[2]] == "reviewed"
            assert statuses[unit_ids[3]] == "translated"
            assert statuses[unit_ids[4]] == "reviewed"
            assert statuses[unit_ids[5]] == "translated"
            assert statuses[unit_ids[6]] == "new"
            # All 3 approved units across pages 1, 2, 3 were synced to TM; locked/untranslated were not
            assert tm.workspace_stats(p)["total_segments"] == 3

        # Zero-row approve (all matching units untranslated) succeeds without UnboundLocalError
        status, empty_res = _post_bulk(slug, {"filter": {"status": "new"}, "action": "approve"})
        assert status == 200
        assert empty_res["ok"] is True
        assert empty_res["updated"] == 0
        assert empty_res["skipped_untranslated"] == 2
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_bulk_replace_clears_stale_dismissed_flags_and_preserves_locked(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "BULK_PAGE_SIZE", 5)
    monkeypatch.setattr(server, "BULK_WRITE_CHUNK", 1)
    stamp = db.now()

    with server.opened(slug) as p:
        u1_target = p.conn.execute("SELECT target FROM units WHERE id=?", (ids["u1"],)).fetchone()[0]
        u2_target = p.conn.execute("SELECT target FROM units WHERE id=?", (ids["u2"],)).fetchone()[0]
        u4_target = p.conn.execute("SELECT target FROM units WHERE id=?", (ids["u4"],)).fetchone()[0]
        u6_target = p.conn.execute("SELECT target FROM units WHERE id=?", (ids["u6"],)).fetchone()[0]
        u2_new_target = u2_target.replace("παλιά", "αρχαία")
        with db.Tx(p.conn):
            # u1: stale dismissal for old target hash -> must be cleared on replace
            p.conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (ids["u1"], "punctuation", db.target_hash(u1_target), stamp),
            )
            # u2: one stale dismissal (old hash) and one matching dismissal (new hash)
            p.conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (ids["u2"], "punctuation", db.target_hash(u2_target), stamp),
            )
            p.conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (ids["u2"], "length", db.target_hash(u2_new_target), stamp),
            )
            # u4: initially locked -> dismissal must remain intact
            p.conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (ids["u4"], "punctuation", db.target_hash(u4_target), stamp),
            )
            # u6: will be concurrently locked after first chunk commits -> dismissal must remain intact
            p.conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (ids["u6"], "punctuation", db.target_hash(u6_target), stamp),
            )

    orig_tx = db.Tx
    tx_count = 0

    class LockingReplaceTx(orig_tx):
        def __exit__(self, exc_type, exc, tb):
            nonlocal tx_count
            res = super().__exit__(exc_type, exc, tb)
            tx_count += 1
            if tx_count == 1:
                self.conn.execute("UPDATE units SET task_id='concurrent-replace-lock' WHERE id=?", (ids["u6"],))
                self.conn.commit()
            return res

    monkeypatch.setattr(db, "Tx", LockingReplaceTx)
    try:
        status, res = _post_bulk(slug, {
            "filter": {},
            "action": "replace",
            "find": "παλιά",
            "replace": "αρχαία",
            "dry_run": False,
        })
        assert status == 200
        assert res["ok"] is True
        assert res["updated"] == 2
        assert res["skipped_locked"] == 2

        with server.opened(slug) as p:
            u1_d = p.conn.execute("SELECT code, target_hash FROM dismissed_flags WHERE unit_id=?", (ids["u1"],)).fetchall()
            assert u1_d == []
            u2_d = p.conn.execute("SELECT code, target_hash FROM dismissed_flags WHERE unit_id=?", (ids["u2"],)).fetchall()
            assert [(r["code"], r["target_hash"]) for r in u2_d] == [("length", db.target_hash(u2_new_target))]
            u4_d = p.conn.execute("SELECT code FROM dismissed_flags WHERE unit_id=?", (ids["u4"],)).fetchall()
            assert [r["code"] for r in u4_d] == ["punctuation"]
            u6_d = p.conn.execute("SELECT code FROM dismissed_flags WHERE unit_id=?", (ids["u6"],)).fetchall()
            assert [r["code"] for r in u6_d] == ["punctuation"]
            assert p.conn.execute("SELECT count(*) FROM history WHERE unit_id=?", (ids["u6"],)).fetchone()[0] == 0
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_bulk_replace_max_rows_enforced_without_full_materialization(tmp_path: Path, monkeypatch):
    slug, unit_ids, _uids = _seed_many_units(tmp_path, monkeypatch, count=7)
    monkeypatch.setattr(server, "BULK_PAGE_SIZE", 2)
    monkeypatch.setattr(server, "BULK_WRITE_CHUNK", 2)
    monkeypatch.setattr(server, "BULK_REPLACE_MAX_ROWS", 3)

    validate_calls = 0
    orig_validate = server._validate

    def spy_validate(*args, **kwargs):
        nonlocal validate_calls
        validate_calls += 1
        return orig_validate(*args, **kwargs)

    monkeypatch.setattr(server, "_validate", spy_validate)
    try:
        # Filter-based replace with skip_errors=True must reject before scanning/committing any page
        status, err = _post_bulk(slug, {
            "filter": {},
            "action": "replace",
            "find": "Παλιά",
            "replace": "Αρχαία",
            "dry_run": False,
            "skip_errors": True,
        })
        assert status == 400
        assert "maximum" in (err.get("detail") or err.get("error") or "").lower()
        assert validate_calls == 0

        # Explicit ids exceeding cap must also reject without partial commits
        status, err = _post_bulk(slug, {
            "ids": unit_ids,
            "action": "replace",
            "find": "Παλιά",
            "replace": "Αρχαία",
            "dry_run": False,
            "skip_errors": True,
        })
        assert status == 400
        assert "maximum" in (err.get("detail") or err.get("error") or "").lower()
        assert validate_calls == 0

        with server.opened(slug) as p:
            assert p.conn.execute("SELECT count(*) FROM units WHERE target LIKE 'Αρχαία%'").fetchone()[0] == 0
            # Lock 4 of the 7 rows so only 3 unlocked rows remain (== BULK_REPLACE_MAX_ROWS)
            with db.Tx(p.conn):
                for locked_id in unit_ids[:4]:
                    p.conn.execute("UPDATE units SET task_id='lock-cap' WHERE id=?", (locked_id,))

        status, ok_res = _post_bulk(slug, {
            "filter": {},
            "action": "replace",
            "find": "Παλιά",
            "replace": "Αρχαία",
            "dry_run": False,
        })
        assert status == 200
        assert ok_res["ok"] is True
        assert ok_res["updated"] == 3
        assert ok_res["skipped_locked"] == 4
        assert validate_calls == 3
    finally:
        runner.drop(slug)
        db.close_all_pools()


