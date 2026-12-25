"""Tests for string labels: migration 17, normalization, API filtering/facets/saved views, bulk tagging, and CSV interchange."""
from __future__ import annotations

import csv
import io

import pytest
from fastapi.testclient import TestClient

from localie.core import db, interchange
from localie.core.project import Project
from localie.server import app as server

from .fixtures import make_english_pak


@pytest.fixture()
def isolated_projects(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr("localie.server.app.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr("localie.server.runner.PROJECTS_DIR", tmp_path / "projects")
    yield tmp_path / "projects"
    db.close_all_pools()


@pytest.fixture()
def client(isolated_projects):
    return TestClient(
        server.app,
        base_url="http://127.0.0.1:8765",
        headers={"X-Localie-Token": server.API_TOKEN},
    )


@pytest.fixture()
def project(tmp_path, isolated_projects):
    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("u01", "Keep your coin purse close, traveller."),
            ("u02", "A mind flayer tadpole? Gods above."),
            ("u03", "Roll for Persuasion."),
            ("u04", "Shadowheart's artefact pulses."),
            ("u05", "Legacy removed line."),
        ],
    )
    p = Project.create("Labels Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    stamp = db.now()
    with db.Tx(p.conn):
        p.conn.execute(
            "UPDATE units SET target=?, status='translated', note='Tavern note', grp='act1/tavern.dlg', updated_at=? WHERE uid='u01'",
            ("Κράτα το πουγκί σου κοντά.", stamp),
        )
        p.conn.execute(
            "UPDATE units SET target=?, status='reviewed', note='Approved note', grp='act1/tavern.dlg', updated_at=? WHERE uid='u02'",
            ("Προνύμφη mind flayer;", stamp),
        )
        p.conn.execute(
            "UPDATE units SET target=?, status='claimed', task_id='task-001', note='Claimed note', grp='act1/armory.dlg', updated_at=? WHERE uid='u03'",
            ("Ρίξε ζάρι Πειθούς.", stamp),
        )
        p.conn.execute(
            "UPDATE units SET status='obsolete', target='Παλιά γραμμή', updated_at=? WHERE uid='u05'",
            (stamp,),
        )
    yield p
    p.close()
    db.close_all_pools()


def test_labels_migration_upgrade_trigger_and_index_plan(tmp_path):
    db_path = tmp_path / "upgrade.db"
    conn = db.connect(db_path)
    # Build a database from before the labels: SCHEMA + the steps before theirs
    before = db.MIGRATIONS.index(db._unit_labels)
    conn.executescript(db.SCHEMA)
    with db.Tx(conn):
        for step in db.MIGRATIONS[:before]:
            step(conn)
        db.set_meta(conn, "schema_version", before)
        conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, status, target, note) "
            "VALUES ('h1', 'Hello', 'hash1', 'dialogue', 'translated', 'Γεια', 'keep me')"
        )
    assert db.schema_version(conn) == before

    # Opening via db.init runs the labels step cleanly without altering units
    db.init(conn)
    assert db.schema_version(conn) == db.SCHEMA_VERSION

    row = conn.execute("SELECT id, uid, source, target, status, note FROM units WHERE uid='h1'").fetchone()
    assert dict(row) == {
        "id": row["id"],
        "uid": "h1",
        "source": "Hello",
        "target": "Γεια",
        "status": "translated",
        "note": "keep me",
    }

    # Idempotency
    db._unit_labels(conn)

    # Verify index usage via EXPLAIN QUERY PLAN
    with db.Tx(conn):
        db.add_unit_labels(conn, [row["id"]], ["patch-1.4"], stamp=db.now())
    plan = " ".join(
        str(r["detail"])
        for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT u.id FROM units u "
            "WHERE u.id IN (SELECT unit_id FROM unit_labels WHERE label = ?)",
            ("patch-1.4",),
        ).fetchall()
    )
    assert "ix_unit_labels_label" in plan

    # AFTER DELETE ON units trigger cleans up unit_labels
    with db.Tx(conn):
        conn.execute("DELETE FROM units WHERE id=?", (row["id"],))
    remaining = conn.execute("SELECT count(*) FROM unit_labels WHERE unit_id=?", (row["id"],)).fetchone()[0]
    assert remaining == 0
    conn.close()


def test_label_normalization_rules():
    assert db.normalize_label("  patch-1.4  ") == "patch-1.4"
    assert db.normalize_label("  act  1\t\ntavern ") == "act 1 tavern"
    assert db.normalize_label("a" * 48) == "a" * 48
    assert db.normalize_labels(["  qa-sweep ", "patch-1.4", "qa-sweep"]) == ["qa-sweep", "patch-1.4"]

    with pytest.raises(ValueError, match="empty"):
        db.normalize_label("   ")
    with pytest.raises(ValueError, match="comma"):
        db.normalize_label("patch-1.4,qa-sweep")
    with pytest.raises(ValueError, match="48"):
        db.normalize_label("x" * 49)


def test_single_unit_label_endpoints_and_put(project, client):
    slug = project.slug
    u1_id = project.conn.execute("SELECT id FROM units WHERE uid='u01'").fetchone()[0]
    u3_id = project.conn.execute("SELECT id FROM units WHERE uid='u03'").fetchone()[0]

    # Add label (with extra spaces normalized)
    r = client.post(f"/api/p/{slug}/units/{u1_id}/labels", json={"label": "  patch   1.4 "})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "labels": ["patch 1.4"]}

    # Add second label
    r = client.post(f"/api/p/{slug}/units/{u1_id}/labels", json={"label": "act-1-tavern"})
    assert r.status_code == 200
    assert r.json()["labels"] == ["act-1-tavern", "patch 1.4"]

    # Reject invalid labels
    assert client.post(f"/api/p/{slug}/units/{u1_id}/labels", json={"label": "a,b"}).status_code == 400
    assert client.post(f"/api/p/{slug}/units/{u1_id}/labels", json={"label": "   "}).status_code == 400
    assert client.post(f"/api/p/{slug}/units/{u1_id}/labels", json={"label": "z" * 49}).status_code == 400

    # Unit detail returns labels and leaves target/status/note intact
    detail = client.get(f"/api/p/{slug}/units/{u1_id}").json()
    assert detail["labels"] == ["act-1-tavern", "patch 1.4"]
    assert detail["target"] == "Κράτα το πουγκί σου κοντά."
    assert detail["status"] == "translated"
    assert detail["note"] == "Tavern note"

    # Remove label via DELETE
    r = client.delete(f"/api/p/{slug}/units/{u1_id}/labels", params={"label": "act-1-tavern"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "labels": ["patch 1.4"]}

    # PUT with action="set_labels" replaces labels even on a claimed unit without altering translation/status/note
    r = client.put(
        f"/api/p/{slug}/units/{u3_id}",
        json={"action": "set_labels", "labels": ["qa-sweep", "patch-1.4"]},
    )
    assert r.status_code == 200
    assert r.json()["labels"] == ["patch-1.4", "qa-sweep"]
    u3 = project.conn.execute("SELECT target, status, note, task_id FROM units WHERE id=?", (u3_id,)).fetchone()
    assert (u3["target"], u3["status"], u3["note"], u3["task_id"]) == (
        "Ρίξε ζάρι Πειθούς.", "claimed", "Claimed note", "task-001",
    )


def test_units_label_filter_facets_and_saved_views(project, client):
    slug = project.slug
    ids = {r["uid"]: r["id"] for r in project.conn.execute("SELECT id, uid FROM units").fetchall()}
    with db.Tx(project.conn):
        db.add_unit_labels(project.conn, [ids["u01"], ids["u02"], ids["u05"]], ["patch-1.4"])
        db.add_unit_labels(project.conn, [ids["u02"], ids["u04"]], ["qa-sweep"])

    # GET /units returns batch-loaded labels on every row
    all_res = client.get(f"/api/p/{slug}/units").json()
    by_uid = {r["uid"]: r["labels"] for r in all_res["rows"]}
    assert by_uid["u01"] == ["patch-1.4"]
    assert by_uid["u02"] == ["patch-1.4", "qa-sweep"]
    assert by_uid["u03"] == []
    assert by_uid["u04"] == ["qa-sweep"]
    assert "u05" not in by_uid  # obsolete hidden by default

    # Filter by label
    filtered = client.get(f"/api/p/{slug}/units", params={"label": "patch-1.4"}).json()
    assert filtered["total"] == 2
    assert [r["uid"] for r in filtered["rows"]] == ["u01", "u02"]

    # Facets exclude obsolete by default, include when include_obsolete=1
    facets = client.get(f"/api/p/{slug}/units/facets").json()
    assert facets["label"] == [
        {"value": "patch-1.4", "count": 2},
        {"value": "qa-sweep", "count": 2},
    ]
    facets_obs = client.get(f"/api/p/{slug}/units/facets", params={"include_obsolete": "1"}).json()
    assert facets_obs["label"] == [
        {"value": "patch-1.4", "count": 3},
        {"value": "qa-sweep", "count": 2},
    ]

    # Saved filter round-trip preserves label
    saved = client.post(
        f"/api/p/{slug}/saved-filters",
        json={"name": "Patch 1.4 QA", "filters": {"label": "patch-1.4", "status": "translated"}},
    )
    assert saved.status_code == 200
    assert saved.json()["filters"] == {"label": "patch-1.4", "status": "translated"}
    views = client.get(f"/api/p/{slug}/saved-filters").json()["views"]
    assert any(v["name"] == "Patch 1.4 QA" and v["filters"].get("label") == "patch-1.4" for v in views)


def test_bulk_add_and_remove_labels_including_claimed_units(project, client):
    slug = project.slug
    ids = {r["uid"]: r["id"] for r in project.conn.execute("SELECT id, uid FROM units").fetchall()}

    # Bulk add by explicit IDs including claimed unit u03
    r = client.post(
        f"/api/p/{slug}/units/bulk",
        json={"action": "add_labels", "ids": [ids["u01"], ids["u02"], ids["u03"]], "labels": ["patch-1.4", "wave-a"]},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["matched"] == 3
    assert data["updated"] == 3
    assert data["added"] == 6
    assert data["skipped_locked"] == 0

    # Verify target/status/note untouched on all 3 units
    for uid, exp_target, exp_status, exp_note in [
        ("u01", "Κράτα το πουγκί σου κοντά.", "translated", "Tavern note"),
        ("u02", "Προνύμφη mind flayer;", "reviewed", "Approved note"),
        ("u03", "Ρίξε ζάρι Πειθούς.", "claimed", "Claimed note"),
    ]:
        row = project.conn.execute("SELECT target, status, note FROM units WHERE uid=?", (uid,)).fetchone()
        assert (row["target"], row["status"], row["note"]) == (exp_target, exp_status, exp_note)

    # Bulk remove by filter (using label filter itself!)
    r2 = client.post(
        f"/api/p/{slug}/units/bulk",
        json={"action": "remove_labels", "filter": {"label": "patch-1.4"}, "labels": ["wave-a"]},
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["matched"] == 3
    assert d2["updated"] == 3
    assert d2["removed"] == 3
    assert d2["skipped_locked"] == 0

    labels_map = db.load_unit_labels(project.conn, [ids["u01"], ids["u02"], ids["u03"]])
    assert labels_map == {ids["u01"]: ["patch-1.4"], ids["u02"]: ["patch-1.4"], ids["u03"]: ["patch-1.4"]}


def test_csv_export_and_import_with_tags_and_labels_columns(project):
    ids = {r["uid"]: r["id"] for r in project.conn.execute("SELECT id, uid FROM units").fetchall()}
    with db.Tx(project.conn):
        db.add_unit_labels(project.conn, [ids["u01"]], ["patch-1.4", "act-1-tavern"])
        db.add_unit_labels(project.conn, [ids["u02"]], ["=formula-tag"])

    # Export CSV
    csv_bytes, fname, _, count = interchange.export_strings(project, "csv", "active")
    assert fname.endswith(".csv")
    assert count == 4  # excludes obsolete u05
    rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8"))))
    assert list(rows[0].keys()) == ["uid", "source", "target", "status", "note", "tags", "speaker", "context", "flags"]
    by_uid = {r["uid"]: r for r in rows}
    assert by_uid["u01"]["tags"] == "act-1-tavern, patch-1.4"
    assert by_uid["u02"]["tags"] == "'=formula-tag"  # _csv_safe formula escaping
    assert by_uid["u04"]["tags"] == ""

    # Round-tripping the exported CSV unescapes '=formula-tag back to =formula-tag without adding duplicate tags
    roundtrip = interchange.import_strings(project, csv_bytes, "export.csv", dry_run=False)
    assert roundtrip["updated"] == 0
    assert roundtrip["labels_added"] == 0
    assert db.load_unit_labels(project.conn, [ids["u02"]])[ids["u02"]] == ["=formula-tag"]

    # Import CSV with `tags` column (updates u04 translation + attaches tags; attaches tag to unchanged u01 without corrupting translation)
    import_csv = (
        "uid,source,target,tags\n"
        "u01,Keep your coin purse close,Κράτα το πουγκί σου κοντά.,qa-sweep\n"
        "u04,Shadowheart's artefact pulses.,Το τεχνούργημα πάλλεται.,\"patch-1.4,  release  wave\"\n"
    ).encode("utf-8")
    res = interchange.import_strings(project, import_csv, "QA.csv", dry_run=False)
    assert res["updated"] == 1
    assert res["labels_added"] == 3
    labels_map = db.load_unit_labels(project.conn, [ids["u01"], ids["u04"]])
    assert labels_map[ids["u01"]] == ["act-1-tavern", "patch-1.4", "qa-sweep"]
    assert labels_map[ids["u04"]] == ["patch-1.4", "release wave"]
    u01 = project.conn.execute("SELECT target, status FROM units WHERE uid='u01'").fetchone()
    assert (u01["target"], u01["status"]) == ("Κράτα το πουγκί σου κοντά.", "translated")

    # Import CSV with `labels` header alias and tag-only row on untranslated/reviewed unit
    import_csv_2 = (
        "uid,target,labels\n"
        "u02,Προνύμφη mind flayer;,boss-review\n"
    ).encode("utf-8")
    res2 = interchange.import_strings(project, import_csv_2, "labels.csv", dry_run=False)
    assert res2["labels_added"] == 1
    assert "boss-review" in db.load_unit_labels(project.conn, [ids["u02"]])[ids["u02"]]
    u02 = project.conn.execute("SELECT target, status FROM units WHERE uid='u02'").fetchone()
    assert (u02["target"], u02["status"]) == ("Προνύμφη mind flayer;", "reviewed")

    # Reject >48-char tag in CSV import cleanly
    bad_csv = f"uid,target,tags\nu04,Το τεχνούργημα πάλλεται.,{'x' * 49}\n".encode("utf-8")
    res_bad = interchange.import_strings(project, bad_csv, "bad.csv", dry_run=False)
    assert res_bad["invalid"] == 1
    assert res_bad["labels_added"] == 0
