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
