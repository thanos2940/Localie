"""Tests for dry-run patch diff preview, selective keep, source-changed filtering, and editor diff clearing."""
from __future__ import annotations

import json
import time
from pathlib import Path

from localie.core import db, gamefolder, project as proj_mod
from localie.server import app as server
from localie.server import runner
from tests.test_gui_backend import AUTH, _call


def _wait_job(job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, body = _call("GET", f"/api/jobs/{job_id}", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        if data["status"] == "done":
            return data["result"]
        if data["status"] == "error":
            raise AssertionError(f"job failed: {data.get('error')}")
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} timed out")


def _post_json(path: str, payload: dict) -> tuple[int, dict]:
    status, body = _call(
        "POST",
        path,
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps(payload).encode("utf-8"),
    )
    return status, json.loads(body)


def _put_json(path: str, payload: dict) -> tuple[int, dict]:
    status, body = _call(
        "PUT",
        path,
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps(payload).encode("utf-8"),
    )
    return status, json.loads(body)


def _get_json(path: str) -> tuple[int, dict]:
    p, _, q = path.partition("?")
    status, body = _call("GET", p, query=q, headers=AUTH)
    return status, json.loads(body)


def _seed_generic_project(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    strings = {
        "DLG_001": "Keep your voice down. The Watch has ears in every alley.",
        "ITEM_004": "Restores {0} Health over {1} seconds.",
        "DLG_002": "Then let them hear. I paid for this room in silver.",
        "UI_OK": "Confirm",
        "OLD_LINE": "This line will be removed in the patch.",
    }
    (game_dir / "strings.json").write_text(json.dumps(strings, indent=2), encoding="utf-8")

    res = gamefolder.create_project(
        name="Aethergate Chronicles",
        target_lang="German",
        target_code="de",
        game_dir=str(game_dir),
        resources=[{
            "path": "strings.json",
            "format": "json",
            "language": "en",
            "install": "replace",
            "strings": len(strings),
        }],
        title="Aethergate Chronicles",
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res["slug"]
    with server.opened(slug) as p:
        by_key = {}
        for r in p.conn.execute("SELECT id, uid FROM units").fetchall():
            by_key[r["uid"].split(":", 1)[1]] = (r["id"], r["uid"])
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, target_f=?, status='reviewed', origin='human', note='keep-tag' WHERE id=?",
                ("Halt die Stimme gesenkt. Die Wache hat überall Ohren.", "Halt deine Stimme gesenkt.", by_key["DLG_001"][0]),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human' WHERE id=?",
                ("Stellt {0} Gesundheit über {1} Sekunden wieder her.", by_key["ITEM_004"][0]),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='checked', origin='agent:claude' WHERE id=?",
                ("Dann sollen sie es hören. Ich habe dieses Zimmer mit Silber bezahlt.", by_key["DLG_002"][0]),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human' WHERE id=?",
                ("Bestätigen", by_key["UI_OK"][0]),
            )
    return slug, game_dir, by_key


def test_schema_migration_adds_previous_source_columns_and_partial_index(tmp_path):
    conn = db.connect(tmp_path / "mig.db")
    db.init(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(units)")}
    assert {"previous_source", "source_changed_at"} <= cols
    idx = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='ix_units_source_changed'"
    ).fetchone()
    assert idx is not None
    assert "previous_source IS NOT NULL" in idx[0]

    # Idempotent re-run
    db._source_diff_columns(conn)
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    conn.close()


def test_gamefolder_refresh_dry_run_is_non_mutating_and_selective_keep_works(tmp_path, monkeypatch):
    slug, game_dir, by_key = _seed_generic_project(tmp_path, monkeypatch)

    # Create a backup file to verify dry-run does not touch .localie-original backups
    backup_path = game_dir / ("strings.json" + gamefolder.BACKUP)
    backup_path.write_text('{"backup": "original"}', encoding="utf-8")
    backup_before = backup_path.read_bytes()

    with server.opened(slug) as p:
        manifest_before = p.adapter.manifest_path.read_text(encoding="utf-8")
        orig_file = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][0]["original"]
        orig_before = orig_file.read_bytes()
        config_before = (p.folder / "project.json").read_text(encoding="utf-8")

    # Apply a game patch to strings.json on disk
    patched = {
        "DLG_001": "Keep your voice down. The Watch has ears in every shadowed alley.",
        "ITEM_004": "Restores {0} Health over {1} sec.",
        "DLG_002": "Then let them hear. I paid for this room in gold crowns, and I expect silence.",
        "UI_OK": "Confirm",
        "NEW_LINE_1": "A new quest begins.",
        "NEW_LINE_2": "Check your journal.",
    }
    (game_dir / "strings.json").write_text(json.dumps(patched, indent=2), encoding="utf-8")

    # 1. Dry-run via API
    st, data = _post_json(f"/api/p/{slug}/game/rescan", {"dry_run": True, "diff_offset": 0, "diff_limit": 2})
    assert st == 200
    res = _wait_job(data["job"])
    assert res["dry_run"] is True
    assert res["changed_files"] == ["strings.json"]
    assert res["import"]["added"] == 2
    assert res["import"]["changed"] == 3
    assert res["import"]["obsolete"] == 1
    assert res["diff_total"] == 3
    assert len(res["diffs"]) == 2
    assert res["has_more_diffs"] is True

    # Page 2 of dry-run diffs
    st2, data2 = _post_json(f"/api/p/{slug}/game/rescan", {"dry_run": True, "diff_offset": 2, "diff_limit": 2})
    assert st2 == 200
    res2 = _wait_job(data2["job"])
    assert len(res2["diffs"]) == 1
    assert res2["has_more_diffs"] is False

    # Verify ZERO writes to disk or SQLite
    assert backup_path.read_bytes() == backup_before
    with server.opened(slug) as p:
        assert p.adapter.manifest_path.read_text(encoding="utf-8") == manifest_before
        assert orig_file.read_bytes() == orig_before
        assert (p.folder / "project.json").read_text(encoding="utf-8") == config_before
        row1 = p.conn.execute("SELECT source, status, previous_source FROM units WHERE id=?", (by_key["DLG_001"][0],)).fetchone()
        assert row1["source"] == "Keep your voice down. The Watch has ears in every alley."
        assert row1["status"] == "reviewed"
        assert row1["previous_source"] is None

    # 2. Apply patch keeping DLG_001 and ITEM_004 with keep_approvals=True, resetting DLG_002
    keep_uids = [by_key["DLG_001"][1], by_key["ITEM_004"][1]]
    st_apply, apply_data = _post_json(
        f"/api/p/{slug}/game/rescan",
        {"dry_run": False, "keep_uids": keep_uids, "keep_approvals": True},
    )
    assert st_apply == 200
    applied = _wait_job(apply_data["job"])
    assert applied["import"]["added"] == 2
    assert applied["import"]["changed"] == 3
    assert applied["import"]["kept"] == 2
    assert applied["import"]["obsolete"] == 1

    with server.opened(slug) as p:
        r_dlg1 = p.conn.execute("SELECT * FROM units WHERE id=?", (by_key["DLG_001"][0],)).fetchone()
        assert r_dlg1["source"] == patched["DLG_001"]
        assert r_dlg1["previous_source"] == "Keep your voice down. The Watch has ears in every alley."
        assert r_dlg1["source_changed_at"] is not None
        assert r_dlg1["target"] == "Halt die Stimme gesenkt. Die Wache hat überall Ohren."
        assert r_dlg1["target_f"] == "Halt deine Stimme gesenkt."
        assert r_dlg1["status"] == "reviewed"

        r_dlg2 = p.conn.execute("SELECT * FROM units WHERE id=?", (by_key["DLG_002"][0],)).fetchone()
        assert r_dlg2["source"] == patched["DLG_002"]
        assert r_dlg2["previous_source"] == "Then let them hear. I paid for this room in silver."
        assert r_dlg2["source_changed_at"] is not None
        assert r_dlg2["status"] == "new"

        r_ok = p.conn.execute("SELECT * FROM units WHERE id=?", (by_key["UI_OK"][0],)).fetchone()
        assert r_ok["previous_source"] is None
        assert r_ok["status"] == "reviewed"


def test_keep_approvals_false_downgrades_reviewed_to_translated_and_keep_all_excludes(tmp_path, monkeypatch):
    slug, game_dir, by_key = _seed_generic_project(tmp_path, monkeypatch)

    patched = {
        "DLG_001": "Keep your voice down. The Watch has ears in every dark alley.",
        "ITEM_004": "Restores {0} HP over {1} seconds.",
        "DLG_002": "Then let them hear. I paid for this room in silver.",
        "UI_OK": "Confirm",
        "OLD_LINE": "This line will be removed in the patch.",
    }
    (game_dir / "strings.json").write_text(json.dumps(patched, indent=2), encoding="utf-8")

    st, data = _post_json(
        f"/api/p/{slug}/game/rescan",
        {
            "dry_run": False,
            "keep_all": True,
            "exclude_uids": [by_key["ITEM_004"][1]],
            "keep_approvals": False,
        },
    )
    assert st == 200
    applied = _wait_job(data["job"])
    assert applied["import"]["changed"] == 2
    assert applied["import"]["kept"] == 1

    with server.opened(slug) as p:
        r_dlg1 = p.conn.execute("SELECT status, target, previous_source FROM units WHERE id=?", (by_key["DLG_001"][0],)).fetchone()
        assert r_dlg1["status"] == "translated"
        assert r_dlg1["target"] == "Halt die Stimme gesenkt. Die Wache hat überall Ohren."
        assert r_dlg1["previous_source"] is not None

        r_item = p.conn.execute("SELECT status, previous_source FROM units WHERE id=?", (by_key["ITEM_004"][0],)).fetchone()
        assert r_item["status"] == "new"
        assert r_item["previous_source"] is not None


def test_source_changed_filter_note_search_and_clearing_previous_source(tmp_path, monkeypatch):
    slug, game_dir, by_key = _seed_generic_project(tmp_path, monkeypatch)

    # Patch two strings and apply
    patched = {
        "DLG_001": "Keep your voice down. The Watch has ears in every shadowed alley.",
        "ITEM_004": "Restores {0} Health over {1} sec.",
        "DLG_002": "Then let them hear. I paid for this room in silver.",
        "UI_OK": "Confirm",
        "OLD_LINE": "This line will be removed in the patch.",
    }
    (game_dir / "strings.json").write_text(json.dumps(patched, indent=2), encoding="utf-8")
    st, data = _post_json(f"/api/p/{slug}/game/rescan", {"dry_run": False, "keep_uids": [by_key["DLG_001"][1]], "keep_approvals": True})
    assert st == 200
    _wait_job(data["job"])

    # Filter by status=source_changed
    st_f, res_f = _get_json(f"/api/p/{slug}/units?status=source_changed")
    assert st_f == 200
    assert res_f["total"] == 2
    returned_ids = {r["id"] for r in res_f["rows"]}
    assert returned_ids == {by_key["DLG_001"][0], by_key["ITEM_004"][0]}
    assert all(r["previous_source"] for r in res_f["rows"])

    # Search by field=note
    st_n, res_n = _get_json(f"/api/p/{slug}/units?field=note&q=keep-tag")
    assert st_n == 200
    assert res_n["total"] == 1
    assert res_n["rows"][0]["id"] == by_key["DLG_001"][0]

    # Search by field=note for the auto-appended "[source changed ...]" tag
    st_n2, res_n2 = _get_json(f"/api/p/{slug}/units?field=note&q=source%20changed")
    assert st_n2 == 200
    assert res_n2["total"] == 2

    # Dismiss diff clears previous_source without changing status
    st_d, res_d = _put_json(f"/api/p/{slug}/units/{by_key['ITEM_004'][0]}", {"action": "dismiss_diff"})
    assert st_d == 200
    assert res_d["ok"] is True

    st_f2, res_f2 = _get_json(f"/api/p/{slug}/units?status=source_changed")
    assert st_f2 == 200
    assert res_f2["total"] == 1
    assert res_f2["rows"][0]["id"] == by_key["DLG_001"][0]

    # Approving a string clears previous_source
    st_a, res_a = _put_json(
        f"/api/p/{slug}/units/{by_key['DLG_001'][0]}",
        {"target": "Halt die Stimme gesenkt. Die Wache hat in jeder dunklen Gasse Ohren.", "approve": True},
    )
    assert st_a == 200
    assert res_a["ok"] is True
    assert res_a["status"] == "reviewed"

    st_f3, res_f3 = _get_json(f"/api/p/{slug}/units?status=source_changed")
    assert st_f3 == 200
    assert res_f3["total"] == 0


def test_import_endpoint_dry_run_and_apply(tmp_path, monkeypatch):
    slug, game_dir, by_key = _seed_generic_project(tmp_path, monkeypatch)

    # Update the cached original directly to simulate non-generic /import flow
    with server.opened(slug) as p:
        orig_file = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][0]["original"]
        patched = {
            "DLG_001": "Keep your voice down. The Watch listens in every alley.",
            "ITEM_004": "Restores {0} Health over {1} seconds.",
            "DLG_002": "Then let them hear. I paid for this room in silver.",
            "UI_OK": "Confirm",
            "OLD_LINE": "This line will be removed in the patch.",
        }
        orig_file.write_text(json.dumps(patched, indent=2), encoding="utf-8")

    st, data = _post_json(f"/api/p/{slug}/import", {"dry_run": True})
    assert st == 200
    preview = _wait_job(data["job"])
    assert preview["dry_run"] is True
    assert preview["changed"] == 1
    assert len(preview["diffs"]) == 1
    assert preview["diffs"][0]["uid"] == by_key["DLG_001"][1]
    assert preview["diffs"][0]["old_source"] == "Keep your voice down. The Watch has ears in every alley."
    assert preview["diffs"][0]["new_source"] == "Keep your voice down. The Watch listens in every alley."

    # Verify DB untouched after /import dry_run
    with server.opened(slug) as p:
        row = p.conn.execute("SELECT source, previous_source FROM units WHERE id=?", (by_key["DLG_001"][0],)).fetchone()
        assert row["source"] == "Keep your voice down. The Watch has ears in every alley."
        assert row["previous_source"] is None

    # Now apply via /import keeping DLG_001 with approvals
    st2, data2 = _post_json(
        f"/api/p/{slug}/import",
        {"dry_run": False, "keep_uids": [by_key["DLG_001"][1]], "keep_approvals": True},
    )
    assert st2 == 200
    applied = _wait_job(data2["job"])
    assert applied["changed"] == 1
    assert applied["kept"] == 1

    with server.opened(slug) as p:
        row = p.conn.execute("SELECT source, previous_source, status FROM units WHERE id=?", (by_key["DLG_001"][0],)).fetchone()
        assert row["source"] == "Keep your voice down. The Watch listens in every alley."
        assert row["previous_source"] == "Keep your voice down. The Watch has ears in every alley."
        assert row["status"] == "reviewed"


def test_kept_unit_placeholder_mismatch_revalidates_demotes_clears_dismissals_and_excludes_from_export(
    tmp_path, monkeypatch
):
    from localie.core import build as build_mod

    slug, game_dir, by_key = _seed_generic_project(tmp_path, monkeypatch)

    # Seed a printf-style unit and dismissed_flags rows on both ITEM_004 and DLG_001
    with server.opened(slug) as p:
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET source=?, source_hash=?, target=?, status='reviewed', origin='human' WHERE id=?",
                ("Welcome, %s!", proj_mod.text_hash("Welcome, %s!"), "Willkommen, %s!", by_key["DLG_002"][0]),
            )
            p.conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (
                    by_key["ITEM_004"][0],
                    "length",
                    db.target_hash("Stellt {0} Gesundheit über {1} Sekunden wieder her."),
                    db.now(),
                ),
            )
            p.conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (
                    by_key["DLG_002"][0],
                    "punctuation",
                    db.target_hash("Willkommen, %s!"),
                    db.now(),
                ),
            )

    # Patch ITEM_004 ({0},{1} -> {0},{1},{2}) and DLG_002 (%s -> %d); keep DLG_001 safe
    patched = {
        "DLG_001": "Keep your voice down. The Watch has ears in every shadowed alley.",
        "ITEM_004": "Restores {0} Health over {1} seconds ({2} max).",
        "DLG_002": "Welcome, %d!",
        "UI_OK": "Confirm",
        "OLD_LINE": "This line will be removed in the patch.",
    }
    (game_dir / "strings.json").write_text(json.dumps(patched, indent=2), encoding="utf-8")

    # 1. Dry-run preview surfaces both placeholder mismatches without mutating DB
    st_dry, dry_data = _post_json(f"/api/p/{slug}/game/rescan", {"dry_run": True})
    assert st_dry == 200
    preview = _wait_job(dry_data["job"])
    assert preview["qa_error_count"] == 2
    assert set(preview["qa_error_uids"]) == {by_key["ITEM_004"][1], by_key["DLG_002"][1]}
    diffs_by_uid = {d["uid"]: d for d in preview["diffs"]}
    assert diffs_by_uid[by_key["DLG_001"][1]]["has_qa_error"] is False
    assert diffs_by_uid[by_key["DLG_001"][1]]["qa_issues"] == []
    assert diffs_by_uid[by_key["ITEM_004"][1]]["has_qa_error"] is True
    assert any(i["code"] == "markup" and i["level"] == "error" for i in diffs_by_uid[by_key["ITEM_004"][1]]["qa_issues"])
    assert diffs_by_uid[by_key["DLG_002"][1]]["has_qa_error"] is True
    assert any(i["code"] == "markup" and i["level"] == "error" for i in diffs_by_uid[by_key["DLG_002"][1]]["qa_issues"])

    # 2. Apply via keep_all=True, keep_approvals=True: broken units must be demoted to 'new' with flags & nonzero risk
    st_apply, apply_data = _post_json(
        f"/api/p/{slug}/game/rescan",
        {"dry_run": False, "keep_all": True, "keep_approvals": True},
    )
    assert st_apply == 200
    applied = _wait_job(apply_data["job"])
    assert applied["import"]["kept"] == 1
    assert applied["import"]["demoted"] == 2

    with server.opened(slug) as p:
        expected_archived = {
            "ITEM_004": ("Stellt {0} Gesundheit über {1} Sekunden wieder her.", "reviewed", "human"),
            "DLG_002": ("Willkommen, %s!", "reviewed", "human"),
        }
        for key in ("ITEM_004", "DLG_002"):
            uid_id, uid = by_key[key]
            row = p.conn.execute(
                "SELECT status, target, target_f, plural_forms, origin, flags, risk FROM units WHERE id=?",
                (uid_id,),
            ).fetchone()
            assert row["status"] == "new", f"{key} should be demoted to new"
            assert row["target"] is None, f"{key} stale target should be cleared"
            assert row["target_f"] is None
            assert row["plural_forms"] is None
            assert row["origin"] is None
            flags = json.loads(row["flags"] or "[]")
            assert any(f["code"] == "markup" and f["level"] == "error" for f in flags), flags
            assert row["risk"] > 0
            hist = p.conn.execute(
                "SELECT target, target_f, plural_forms, status, origin FROM history WHERE unit_id=? ORDER BY id DESC LIMIT 1",
                (uid_id,),
            ).fetchone()
            assert hist is not None, f"{key} previous target should be archived in history"
            exp_tgt, exp_status, exp_origin = expected_archived[key]
            assert hist["target"] == exp_tgt
            assert hist["status"] == exp_status
            assert hist["origin"] == exp_origin
            dismissed = p.conn.execute(
                "SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid_id,)
            ).fetchone()[0]
            assert dismissed == 0

        # Valid kept unit DLG_001 remains reviewed and exportable
        r_dlg1 = p.conn.execute("SELECT status, flags, risk FROM units WHERE id=?", (by_key["DLG_001"][0],)).fetchone()
        assert r_dlg1["status"] == "reviewed"

        # Broken units are excluded from collect_texts export output
        texts, _ = build_mod.collect_texts(p)
        assert by_key["ITEM_004"][1] not in texts
        assert by_key["DLG_002"][1] not in texts
        assert by_key["DLG_001"][1] in texts


def test_kept_unit_via_keep_uids_with_glossary_warning_persists_flags_and_clears_dismissals(
    tmp_path, monkeypatch
):
    slug, game_dir, by_key = _seed_generic_project(tmp_path, monkeypatch)

    with server.opened(slug) as p:
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, note, freq, status, updated_at) VALUES (?,?,?,?,?,?)",
                ("citadel", "Zitadelle", "", 5, "approved", db.now()),
            )
            p.conn.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (
                    by_key["DLG_001"][0],
                    "glossary",
                    db.target_hash("Halt die Stimme gesenkt. Die Wache hat überall Ohren."),
                    db.now(),
                ),
            )

    patched = {
        "DLG_001": "Keep your voice down. The Watch in the citadel has ears everywhere.",
        "ITEM_004": "Restores {0} Health over {1} seconds.",
        "DLG_002": "Then let them hear. I paid for this room in silver.",
        "UI_OK": "Confirm",
        "OLD_LINE": "This line will be removed in the patch.",
    }
    (game_dir / "strings.json").write_text(json.dumps(patched, indent=2), encoding="utf-8")

    st, data = _post_json(
        f"/api/p/{slug}/game/rescan",
        {"dry_run": False, "keep_uids": [by_key["DLG_001"][1]], "keep_approvals": False},
    )
    assert st == 200
    applied = _wait_job(data["job"])
    assert applied["import"]["kept"] == 1
    assert applied["import"]["demoted"] == 0

    with server.opened(slug) as p:
        row = p.conn.execute("SELECT status, flags, risk FROM units WHERE id=?", (by_key["DLG_001"][0],)).fetchone()
        assert row["status"] == "translated"
        flags = json.loads(row["flags"] or "[]")
        assert any(f["code"] == "glossary" for f in flags), flags
        assert row["risk"] > 0
        dismissed = p.conn.execute(
            "SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (by_key["DLG_001"][0],)
        ).fetchone()[0]
        assert dismissed == 0


def test_updating_source_hash_via_sqlite_clears_dismissed_flags_even_when_status_unchanged(tmp_path):
    conn = db.connect(tmp_path / "trigger.db")
    db.init(conn)
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, target, status, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("u1", "Hello {0}", "hash_v1", "dialogue", "Hallo {0}", "reviewed", db.now()),
        )
        uid_id = conn.execute("SELECT id FROM units WHERE uid='u1'").fetchone()[0]
        conn.execute(
            "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
            (uid_id, "length", db.target_hash("Hallo {0}"), db.now()),
        )
    assert conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid_id,)).fetchone()[0] == 1

    # Update only source_hash while keeping status='reviewed'
    with db.Tx(conn):
        conn.execute("UPDATE units SET source_hash='hash_v2' WHERE id=?", (uid_id,))
    assert conn.execute("SELECT status FROM units WHERE id=?", (uid_id,)).fetchone()[0] == "reviewed"
    assert conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid_id,)).fetchone()[0] == 0

    # Same for status='translated'
    with db.Tx(conn):
        conn.execute("UPDATE units SET status='translated' WHERE id=?", (uid_id,))
        conn.execute(
            "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
            (uid_id, "punctuation", db.target_hash("Hallo {0}"), db.now()),
        )
        conn.execute("UPDATE units SET source_hash='hash_v3' WHERE id=?", (uid_id,))
    assert conn.execute("SELECT status FROM units WHERE id=?", (uid_id,)).fetchone()[0] == "translated"
    assert conn.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (uid_id,)).fetchone()[0] == 0
    conn.close()


def test_import_source_dry_run_and_apply_match_format_and_glossary_issues(tmp_path, monkeypatch):
    slug, game_dir, by_key = _seed_generic_project(tmp_path, monkeypatch)

    with server.opened(slug) as p:
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, note, freq, status, updated_at) VALUES (?,?,?,?,?,?)",
                ("citadel", "Zitadelle", "", 5, "approved", db.now()),
            )
        patched = {
            "DLG_001": "Keep your voice down. The Watch in the citadel has ears everywhere.",
            "ITEM_004": "Restores {0} HP over {1} seconds.",
            "DLG_002": "Then let them hear. I paid for this room in silver.",
            "UI_OK": "Confirm",
            "OLD_LINE": "This line will be removed in the patch.",
        }
        orig_file = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][0]["original"]
        orig_file.write_text(json.dumps(patched, indent=2), encoding="utf-8")

        stored_calls: list[dict] = []
        item_uid = by_key["ITEM_004"][1]

        def fake_stored_as(texts):
            stored_calls.append(dict(texts))
            return {item_uid: None} if item_uid in texts else {}

        monkeypatch.setattr(p.adapter, "stored_as", fake_stored_as)

        dry = p.import_source(None, dry_run=True)
        assert len(stored_calls) == 1, "dry_run should call adapter.stored_as in one batch"
        diffs_by_uid = {d["uid"]: d for d in dry["diffs"]}
        dlg1_uid = by_key["DLG_001"][1]
        assert any(i["code"] == "glossary" and i["level"] == "warning" for i in diffs_by_uid[dlg1_uid]["qa_issues"])
        assert any(i["code"] == "format" and i["level"] == "error" for i in diffs_by_uid[item_uid]["qa_issues"])
        assert diffs_by_uid[item_uid]["has_qa_error"] is True
        assert dry["qa_error_count"] == 1
        assert dry["qa_error_uids"] == [item_uid]

        stored_calls.clear()
        applied = p.import_source(None, dry_run=False, keep_all=True, keep_approvals=False)
        assert len(stored_calls) == 1, "apply should call adapter.stored_as in one batch"
        assert applied["kept"] == 1
        assert applied["demoted"] == 1

        r_dlg1 = p.conn.execute("SELECT status, flags FROM units WHERE id=?", (by_key["DLG_001"][0],)).fetchone()
        r_item = p.conn.execute("SELECT status, target, flags, risk FROM units WHERE id=?", (by_key["ITEM_004"][0],)).fetchone()
        assert json.loads(r_dlg1["flags"]) == diffs_by_uid[dlg1_uid]["qa_issues"]
        assert json.loads(r_item["flags"]) == diffs_by_uid[item_uid]["qa_issues"]
        assert r_item["status"] == "new"
        assert r_item["target"] is None
        assert r_item["risk"] > 0


def test_patch_reset_and_demoted_units_archive_history_clear_targets_and_auto_pretranslate_tm(
    tmp_path, monkeypatch
):
    from localie.core import tm

    slug, game_dir, by_key = _seed_generic_project(tmp_path, monkeypatch)

    # Create a sibling project with exact reviewed TM matches for the patched source strings
    sib = proj_mod.Project.create("Sibling TM", "bg3", "German", "de")
    new_dlg1_src = "Keep your voice down. The Watch patrols every alley now."
    new_item_src = "Restores {0} Health over {1} seconds ({2} max)."
    new_dlg1_tgt = "Sprich leiser. Die Wache patrouilliert jetzt in jeder Gasse."
    new_item_tgt = "Stellt {0} Gesundheit über {1} Sekunden wieder her (max. {2})."
    try:
        stamp = db.now()
        with db.Tx(sib.conn):
            sib.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, target, status, origin, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("s1", 1, new_dlg1_src, proj_mod.text_hash(new_dlg1_src), "dialogue", new_dlg1_tgt, "reviewed", "human", stamp),
            )
            sib.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, target, status, origin, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("s2", 1, new_item_src, proj_mod.text_hash(new_item_src), "description", new_item_tgt, "reviewed", "human", stamp),
            )
        assert tm.sync_project(sib) == 2
    finally:
        sib.close()

    with server.opened(slug) as p:
        # Also give DLG_002 a plural_forms payload to confirm reset archives & clears plural_forms
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET plural_forms=?, target_f=? WHERE id=?",
                (json.dumps({"one": "1 Silber", "other": "%d Silber"}), "Weibliche Variante", by_key["DLG_002"][0]),
            )

        orig_file = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][0]["original"]
        patched = {
            "DLG_001": new_dlg1_src,   # will be reset (excluded from keep_uids) -> filled from TM
            "ITEM_004": new_item_src,  # kept in keep_uids but demoted by {2} mismatch -> filled from TM
            "DLG_002": "Then let them hear. I paid in gold.",  # reset with no TM match -> cleared & archived
            "UI_OK": "Confirm",
            "OLD_LINE": "This line will be removed in the patch.",
        }
        orig_file.write_text(json.dumps(patched, indent=2), encoding="utf-8")

        res = p.import_source(
            None,
            dry_run=False,
            keep_uids=[by_key["ITEM_004"][1]],
            keep_approvals=True,
        )
        assert res["demoted"] == 1
        assert res["pretranslated"] == 2

        # DLG_001 (reset) archived old target/target_f and received exact TM match
        r_dlg1 = p.conn.execute("SELECT status, target, origin, flags FROM units WHERE id=?", (by_key["DLG_001"][0],)).fetchone()
        assert r_dlg1["target"] == new_dlg1_tgt
        assert r_dlg1["status"] == "checked"
        assert r_dlg1["origin"] == f"tm:{sib.slug}"
        assert r_dlg1["flags"] is None
        h_dlg1 = p.conn.execute(
            "SELECT target, target_f, status, origin FROM history WHERE unit_id=? ORDER BY id ASC",
            (by_key["DLG_001"][0],),
        ).fetchall()
        assert any(
            h["target"] == "Halt die Stimme gesenkt. Die Wache hat überall Ohren."
            and h["target_f"] == "Halt deine Stimme gesenkt."
            and h["status"] == "reviewed"
            and h["origin"] == "human"
            for h in h_dlg1
        )

        # ITEM_004 (demoted) archived old target, received exact TM match, and cleared error flags
        r_item = p.conn.execute("SELECT status, target, origin, flags FROM units WHERE id=?", (by_key["ITEM_004"][0],)).fetchone()
        assert r_item["target"] == new_item_tgt
        assert r_item["status"] == "checked"
        assert r_item["origin"] == f"tm:{sib.slug}"
        assert r_item["flags"] is None
        h_item = p.conn.execute(
            "SELECT target, status, origin FROM history WHERE unit_id=? ORDER BY id ASC",
            (by_key["ITEM_004"][0],),
        ).fetchall()
        assert any(
            h["target"] == "Stellt {0} Gesundheit über {1} Sekunden wieder her."
            and h["status"] == "reviewed"
            and h["origin"] == "human"
            for h in h_item
        )

        # DLG_002 (reset, no TM match) cleared target/target_f/plural_forms/origin and archived them
        r_dlg2 = p.conn.execute(
            "SELECT status, target, target_f, plural_forms, origin FROM units WHERE id=?",
            (by_key["DLG_002"][0],),
        ).fetchone()
        assert r_dlg2["status"] == "new"
        assert r_dlg2["target"] is None
        assert r_dlg2["target_f"] is None
        assert r_dlg2["plural_forms"] is None
        assert r_dlg2["origin"] is None
        h_dlg2 = p.conn.execute(
            "SELECT target, target_f, plural_forms, status, origin FROM history WHERE unit_id=? ORDER BY id DESC LIMIT 1",
            (by_key["DLG_002"][0],),
        ).fetchone()
        assert h_dlg2 is not None
        assert h_dlg2["target"] == "Dann sollen sie es hören. Ich habe dieses Zimmer mit Silber bezahlt."
        assert h_dlg2["target_f"] == "Weibliche Variante"
        assert json.loads(h_dlg2["plural_forms"]) == {"one": "1 Silber", "other": "%d Silber"}
        assert h_dlg2["status"] == "checked"
        assert h_dlg2["origin"] == "agent:claude"


