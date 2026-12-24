"""Tests for workspace-level shared Glossary (glossary.db), project overrides, and API endpoints."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from localie.core import db, glossary, interchange, prompts, qa, tasks, tm, workspace_glossary
from localie.core.project import Project
from localie.server import app as server


@pytest.fixture()
def isolated_projects(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", tmp_path)
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path)
    monkeypatch.setattr("localie.server.app.PROJECTS_DIR", tmp_path)
    yield tmp_path
    db.close_all_pools()


@pytest.fixture()
def client(isolated_projects):
    return TestClient(server.app, base_url="http://127.0.0.1:8765")


def _headers():
    return {"X-Localie-Token": server.API_TOKEN}


def _make_bg3_xml(path: Path, entries: list[tuple[str, str]]) -> Path:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<contentList>"]
    for uid, text in entries:
        lines.append(f'  <content contentuid="{uid}" version="1">{text}</content>')
    lines.append("</contentList>")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _create_project(
    tmp_path: Path,
    name: str,
    entries: list[tuple[str, str]],
    target_lang: str = "Greek",
    target_code: str = "el",
) -> Project:
    xml_path = _make_bg3_xml(tmp_path / f"{name.lower().replace(' ', '_')}.xml", entries)
    p = Project.create(name, "bg3", target_lang, target_code, source_path=str(xml_path))
    p.import_source()
    return p


def test_workspace_glossary_db_wal_rebuild_and_delete_project_preserves_terms(tmp_path, isolated_projects):
    p1 = _create_project(tmp_path, "Game Alpha", [("h001", "Meet Shadowheart at the Save Point.")])
    try:
        # Missing glossary.db degrades gracefully
        assert not workspace_glossary.glossary_db_path(p1).exists()
        stats0 = workspace_glossary.workspace_stats(p1)
        assert stats0["total_terms"] == 0
        assert stats0["share_glossary"] is True
        assert stats0["use_workspace_glossary"] is True
        assert workspace_glossary.list_usable_for_project(p1) == []

        stamp = db.now()
        with db.Tx(p1.conn):
            p1.conn.execute(
                "INSERT INTO glossary(term, translation, type, gender, note, sense, status, case_sensitive, keep_original, origin, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("Shadowheart", "Σκιόκαρδη", "character", "feminine", "Companion", "", "approved", 1, 0, "human", stamp),
            )
            # Non-approved terms must NEVER be synced
            p1.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Long Rest", "Μακρά Ανάπαυση", "proposed", "agent:test", stamp),
            )
            p1.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Tav", "", "candidate", "bootstrap", stamp),
            )
            p1.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Hello", "Γεια", "rejected", "human", stamp),
            )

        rebuilt = workspace_glossary.rebuild_workspace_glossary(isolated_projects)
        assert rebuilt["projects"] == 1
        assert rebuilt["entries"] == 1

        gdb = workspace_glossary.glossary_db_path(p1)
        assert gdb.is_file()
        assert gdb.parent == isolated_projects

        # Verify WAL mode
        with db.pooled(gdb, initialize=False) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert mode.lower() == "wal"

        # Running rebuild again creates no duplicate keys
        rebuilt2 = workspace_glossary.rebuild_workspace_glossary(isolated_projects)
        assert rebuilt2["entries"] == 1
        assert workspace_glossary.total_workspace_count(isolated_projects) == 1

        folder_to_delete = p1.folder
    finally:
        p1.close()

    # Deleting project folder must NOT delete synced workspace terms
    Project.delete(folder_to_delete)
    assert not folder_to_delete.exists()
    assert workspace_glossary.total_workspace_count(isolated_projects) == 1


def test_cross_language_isolation(tmp_path, isolated_projects):
    p_el = _create_project(tmp_path, "Greek Game", [("h001", "Open Inventory.")], target_lang="Greek", target_code="el")
    p_fr = _create_project(tmp_path, "French Game", [("h001", "Open Inventory.")], target_lang="French", target_code="fr")
    try:
        stamp = db.now()
        with db.Tx(p_el.conn):
            p_el.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Inventory", "Αποθέματα", "approved", "human", stamp),
            )
        with db.Tx(p_fr.conn):
            p_fr.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Inventory", "Inventaire", "approved", "human", stamp),
            )
        workspace_glossary.rebuild_workspace_glossary(isolated_projects)
        assert workspace_glossary.total_workspace_count(isolated_projects) == 2

        el_terms = workspace_glossary.list_usable_for_project(p_el)
        fr_terms = workspace_glossary.list_usable_for_project(p_fr)
        assert [t["translation"] for t in el_terms] == ["Αποθέματα"]
        assert [t["translation"] for t in fr_terms] == ["Inventaire"]
    finally:
        p_el.close()
        p_fr.close()


def test_auto_sync_inheritance_prompts_qa_and_overrides(tmp_path, isolated_projects, client):
    p_a = _create_project(tmp_path, "Baldur Gate 3", [
        ("h001", "Shadowheart opens the Inventory."),
    ])
    p_b = _create_project(tmp_path, "The Beast Inside", [
        ("h001", "Shadowheart checks the Inventory and Save Point."),
        ("h002", "Reach the Save Point quickly."),
    ])
    try:
        # 1) Approve a term in Project A via POST /api/p/{slug}/glossary -> auto-syncs to glossary.db
        r = client.post(
            f"/api/p/{p_a.slug}/glossary",
            json={"term": "Shadowheart", "translation": "Σκιόκαρδη", "type": "character", "gender": "feminine"},
            headers=_headers(),
        )
        assert r.status_code == 200

        # 2) Add proposed terms in Project A, then bulk approve -> auto-syncs to glossary.db
        stamp = db.now()
        with db.Tx(p_a.conn):
            p_a.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, origin, updated_at) VALUES (?,?,?,?,?,?)",
                ("Inventory", "Αποθέματα", "mechanic", "proposed", "agent:test", stamp),
            )
            p_a.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, origin, updated_at) VALUES (?,?,?,?,?,?)",
                ("Save Point", "Σημείο Αποθήκευσης", "mechanic", "proposed", "agent:test", stamp),
            )
        # Proposed terms are NOT in glossary.db yet
        assert workspace_glossary.total_workspace_count(isolated_projects) == 1

        r_bulk = client.post(
            f"/api/p/{p_a.slug}/glossary/bulk",
            json={"action": "approve_all_proposed"},
            headers=_headers(),
        )
        assert r_bulk.status_code == 200
        assert workspace_glossary.total_workspace_count(isolated_projects) == 3

        # Project B has 0 local approved terms, yet sees all 3 on its Workspace tab
        r_ws = client.get(f"/api/p/{p_b.slug}/glossary/workspace", headers=_headers())
        assert r_ws.status_code == 200
        ws_data = r_ws.json()
        assert ws_data["total"] == 3
        assert {row["term"] for row in ws_data["rows"]} == {"Shadowheart", "Inventory", "Save Point"}
        assert all(row["override_state"] == "inherited" for row in ws_data["rows"])
        own = client.get(f"/api/p/{p_a.slug}/glossary/workspace", headers=_headers()).json()
        assert all(row["override_state"] == "own" for row in own["rows"])

        # A local candidate row in Project B must NOT block inherited workspace terms
        with db.Tx(p_b.conn):
            p_b.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Shadowheart", "", "candidate", "bootstrap", stamp),
            )
        usable_b = glossary.usable_rows(p_b.conn, project=p_b)
        assert {u["term"] for u in usable_b} == {"Shadowheart", "Inventory", "Save Point"}

        # 3) Translation batch generation (tasks.claim) on Project B includes inherited workspace terms
        claimed = tasks.claim(p_b, kind="translate", agent="test")
        assert claimed is not None
        brief_text = (Path(claimed["path"]) / tasks.BRIEF).read_text(encoding="utf-8")
        assert "Shadowheart → Σκιόκαρδη" in brief_text
        assert "Inventory → Αποθέματα" in brief_text
        assert "Save Point → Σημείο Αποθήκευσης" in brief_text
        ctx = json.loads((Path(claimed["path"]) / tasks.CONTEXT).read_text(encoding="utf-8"))
        assert {g["term"] for g in ctx["glossary"]} == {"Shadowheart", "Inventory", "Save Point"}
        tasks.release(p_b, claimed["id"])

        # 4) QA on Project B flags missing inherited workspace term without manual import
        with db.Tx(p_b.conn):
            p_b.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test', updated_at=? WHERE uid='h002'",
                ("Φτάσε στο σημείο γρήγορα.", stamp),
            )
        qa_res = qa.run(p_b)
        assert qa_res["by_code"].get("glossary", 0) >= 1

        # Unit detail API also returns inherited workspace glossary matches
        uid_row = p_b.conn.execute("SELECT id FROM units WHERE uid='h002'").fetchone()
        r_unit = client.get(f"/api/p/{p_b.slug}/units/{uid_row['id']}", headers=_headers())
        assert r_unit.status_code == 200
        assert any(g["term"] == "Save Point" for g in r_unit.json()["glossary"])

        # 5) Override "Inventory" locally in Project B -> leaves glossary.db and Project A unchanged
        r_ov = client.post(
            f"/api/p/{p_b.slug}/glossary/workspace/override",
            json={"term": "Inventory", "translation": "Απόθεμα", "type": "mechanic", "status": "approved"},
            headers=_headers(),
        )
        assert r_ov.status_code == 200
        ov_id = r_ov.json()["row"]["id"]

        # Project B matcher now uses "Απόθεμα"
        b_map = {u["term"]: u["translation"] for u in glossary.usable_rows(p_b.conn, project=p_b)}
        assert b_map["Inventory"] == "Απόθεμα"
        # Project A and glossary.db still have "Αποθέματα"
        a_map = {u["term"]: u["translation"] for u in glossary.usable_rows(p_a.conn, project=p_a)}
        assert a_map["Inventory"] == "Αποθέματα"
        # Even syncing workspace from Project B does NOT overwrite glossary.db with Project B's local override
        r_sync = client.post(f"/api/p/{p_b.slug}/glossary/workspace/sync", json={"all_projects": True}, headers=_headers())
        assert r_sync.status_code == 200
        ws_after_sync = workspace_glossary.list_workspace_terms(projects_dir=isolated_projects, source_lang="en", target_code="el")
        ws_map = {w["term"]: w["translation"] for w in ws_after_sync["rows"]}
        assert ws_map["Inventory"] == "Αποθέματα"

        # 6) Reject "Save Point" locally in Project B -> suppresses it in Project B's matcher & QA, leaves Project A intact
        r_rej = client.post(
            f"/api/p/{p_b.slug}/glossary/workspace/override",
            json={"term": "Save Point", "translation": "", "status": "rejected"},
            headers=_headers(),
        )
        assert r_rej.status_code == 200
        b_map2 = {u["term"]: u["translation"] for u in glossary.usable_rows(p_b.conn, project=p_b)}
        assert "Save Point" not in b_map2
        qa_res2 = qa.run(p_b)
        assert qa_res2["by_code"].get("glossary", 0) == 0

        # Project A still sees Save Point
        a_map2 = {u["term"]: u["translation"] for u in glossary.usable_rows(p_a.conn, project=p_a)}
        assert a_map2["Save Point"] == "Σημείο Αποθήκευσης"

        # 7) Resetting local override restores inheritance
        r_reset = client.delete(f"/api/p/{p_b.slug}/glossary/workspace/override/{ov_id}", headers=_headers())
        assert r_reset.status_code == 200
        b_map3 = {u["term"]: u["translation"] for u in glossary.usable_rows(p_b.conn, project=p_b)}
        assert b_map3["Inventory"] == "Αποθέματα"

        # 8) Disabling use_workspace_glossary immediately hides workspace terms from Project B
        r_off = client.put(
            f"/api/p/{p_b.slug}/glossary/workspace/settings",
            json={"use_workspace_glossary": False},
            headers=_headers(),
        )
        assert r_off.status_code == 200
        assert r_off.json()["use_workspace_glossary"] is False

        # Reload Project B to reflect saved project.json settings
        p_b.close()
        p_b = Project(p_b.folder)
        assert glossary.usable_rows(p_b.conn, project=p_b) == []
        claimed2 = tasks.claim(p_b, kind="translate", agent="test")
        assert claimed2 is not None
        ctx2 = json.loads((Path(claimed2["path"]) / tasks.CONTEXT).read_text(encoding="utf-8"))
        assert ctx2["glossary"] == []
        tasks.release(p_b, claimed2["id"])
    finally:
        p_a.close()
        p_b.close()


def test_workspace_glossary_global_crud_and_export(tmp_path, isolated_projects, client):
    p_a = _create_project(tmp_path, "Demon Slayer 2", [("h001", "Use Water Breathing.")])
    try:
        # Add directly via global workspace endpoint
        r_add = client.post(
            "/api/workspace/glossary",
            json={
                "source_lang": "en",
                "target_code": "el",
                "term": "Water Breathing",
                "translation": "Αναπνοή του Νερού",
                "type": "spell",
                "gender": "feminine",
                "origin_project": p_a.slug,
            },
            headers=_headers(),
        )
        assert r_add.status_code == 200
        entry_id = r_add.json()["row"]["id"]

        # List and search
        r_list = client.get("/api/workspace/glossary?source_lang=en&target_code=el&q=Water", headers=_headers())
        assert r_list.status_code == 200
        assert r_list.json()["total"] == 1
        assert r_list.json()["rows"][0]["origin_project_name"] == "Demon Slayer 2"

        # Edit
        r_put = client.put(
            f"/api/workspace/glossary/{entry_id}",
            json={"translation": "Αναπνοή Νερού", "note": "Updated globally"},
            headers=_headers(),
        )
        assert r_put.status_code == 200
        assert r_put.json()["translation"] == "Αναπνοή Νερού"

        # Export CSV, TSV, TBX
        for fmt_name, needle in (("csv", "Water Breathing"), ("tsv", "Water Breathing\t"), ("tbx", "<martif")):
            r_exp = client.get(
                f"/api/workspace/glossary/export?source_lang=en&target_code=el&format={fmt_name}",
                headers=_headers(),
            )
            assert r_exp.status_code == 200
            assert needle in r_exp.text

        # Delete
        r_del = client.delete(f"/api/workspace/glossary/{entry_id}", headers=_headers())
        assert r_del.status_code == 200
        assert r_del.json()["total_all"] == 0
    finally:
        p_a.close()


def test_workspace_export_has_every_term_(tmp_path):
    conn_path = tmp_path / "glossary.db"
    with db.pooled(conn_path, initialize=False) as conn:
        workspace_glossary.init_workspace_glossary(conn)
        workspace_glossary._upsert_entries(conn, [
            ("en", "el", f"term {n}", f"Term {n}", f"Όρος {n}", "", "", "", "", 0, 0, "", "2026-01-01")
            for n in range(1203)])
    data, _, _, count = interchange.export_workspace_glossary("en", "el", projects_dir=tmp_path)
    assert count == 1203 and data.decode("utf-8-sig").count("Όρος") == 1203


def test_speaker_genders_uses_workspace_glossary_and_respects_opt_out(tmp_path, isolated_projects):
    p = _create_project(tmp_path, "Inheriting Speaker Project", [("h001", "Stay close, friend.")])
    try:
        workspace_glossary.add_entry(
            {
                "source_lang": "en",
                "target_code": "el",
                "term": "Shadowheart",
                "translation": "Σκιόκαρδη",
                "type": "character",
                "gender": "feminine",
            },
            projects_dir=isolated_projects,
        )
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET speaker='Shadowheart' WHERE uid='h001'")
        units = p.conn.execute("SELECT * FROM units").fetchall()

        assert tasks._speaker_genders(p, units) == {"Shadowheart": "feminine"}

        # Opting out hides workspace character genders
        p.update_settings({"use_workspace_glossary": False})
        assert tasks._speaker_genders(p, units) == {}
    finally:
        p.close()


def test_decided_prompts_and_claim_glossary_use_workspace_glossary(tmp_path, isolated_projects):
    p = _create_project(tmp_path, "Inheriting Glossary Task", [("h001", "Shadowheart walks to Moonrise Towers.")])
    try:
        workspace_glossary.add_entry(
            {
                "source_lang": "en",
                "target_code": "el",
                "term": "Shadowheart",
                "translation": "Σκιόκαρδη",
                "type": "character",
                "gender": "feminine",
            },
            projects_dir=isolated_projects,
        )
        workspace_glossary.add_entry(
            {
                "source_lang": "en",
                "target_code": "el",
                "term": "Emerald Grove",
                "translation": "Σμαραγδένιο Άλσος",
                "type": "location",
            },
            projects_dir=isolated_projects,
        )
        stamp = db.now()
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, status, freq, origin, updated_at) VALUES (?,?,?,?,?,?)",
                ("Shadowheart", "", "candidate", 100, "bootstrap", stamp),
            )
            p.conn.execute(
                "INSERT INTO glossary(term, translation, status, freq, origin, updated_at) VALUES (?,?,?,?,?,?)",
                ("Emerald Grove", "", "candidate", 90, "bootstrap", stamp),
            )
            p.conn.execute(
                "INSERT INTO glossary(term, translation, status, freq, origin, updated_at) VALUES (?,?,?,?,?,?)",
                ("Moonrise Towers", "", "candidate", 10, "bootstrap", stamp),
            )

        assert prompts._any_decided(p, {"shadowheart"}) is True
        assert prompts._any_decided(p, {"moonrise towers"}) is False

        decided = prompts.glossary_decided_section(p)
        assert "Shadowheart → Σκιόκαρδη" in decided
        assert "Emerald Grove → Σμαραγδένιο Άλσος" in decided

        # claim_glossary skips high-freq candidates already approved in workspace glossary
        claimed = tasks.claim_glossary(p, agent="test", max_units=1, commands=False)
        assert claimed is not None
        work_text = (Path(claimed["path"]) / tasks.GLOSSARY_WORK).read_text(encoding="utf-8")
        assert "1| Moonrise Towers" in work_text
        assert "Shadowheart" not in work_text
        assert "Emerald Grove" not in work_text

        # _write_glossary_workspace includes approved workspace terms as decided context
        brief_text = (Path(claimed["path"]) / tasks.BRIEF).read_text(encoding="utf-8")
        assert "Shadowheart → Σκιόκαρδη" in brief_text
        assert "Emerald Grove → Σμαραγδένιο Άλσος" in brief_text
        tasks.release(p, claimed["id"])

        # When use_workspace_glossary is disabled, decided section is empty and Shadowheart is claimed
        p.update_settings({"use_workspace_glossary": False})
        assert prompts._any_decided(p, {"shadowheart"}) is False
        assert prompts.glossary_decided_section(p) == ""
        claimed_off = tasks.claim_glossary(p, agent="test", max_units=1, commands=False)
        assert claimed_off is not None
        work_off = (Path(claimed_off["path"]) / tasks.GLOSSARY_WORK).read_text(encoding="utf-8")
        assert "1| Shadowheart" in work_off
        tasks.release(p, claimed_off["id"])
    finally:
        p.close()


def test_usable_rows_precedence_workspace_beats_local_proposed_but_not_explicit_overrides(tmp_path, isolated_projects):
    p = _create_project(tmp_path, "Precedence Project", [("h001", "Shadowheart checks Inventory at Camp near Save Point.")])
    try:
        for term, tr in [
            ("Shadowheart", "Σκιόκαρδη"),
            ("Inventory", "Αποθέματα"),
            ("Save Point", "Σημείο Αποθήκευσης"),
            ("Camp", "Κατασκήνωση"),
        ]:
            workspace_glossary.add_entry(
                {"source_lang": "en", "target_code": "el", "term": term, "translation": tr},
                projects_dir=isolated_projects,
            )

        stamp = db.now()
        with db.Tx(p.conn):
            # Unapproved local proposal must NOT shadow approved workspace entry
            p.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Shadowheart", "Σκιά", "proposed", "agent:test", stamp),
            )
            # Local approved overrides workspace
            p.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Inventory", "Απόθεμα", "approved", "human", stamp),
            )
            # Local rejected suppresses workspace
            p.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Save Point", "", "rejected", "human", stamp),
            )
            # Explicit local_override (even if proposed) overrides workspace
            p.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Camp", "Στρατόπεδο", "proposed", "local_override", stamp),
            )

        rows = glossary.usable_rows(p.conn, project=p)
        by_term = {r["term"]: r for r in rows}
        assert len([r for r in rows if r["term"].lower() == "shadowheart"]) == 1
        assert by_term["Shadowheart"]["translation"] == "Σκιόκαρδη"
        assert by_term["Shadowheart"]["id"] < 0

        assert by_term["Inventory"]["translation"] == "Απόθεμα"
        assert by_term["Inventory"]["id"] > 0

        assert "Save Point" not in by_term

        assert by_term["Camp"]["translation"] == "Στρατόπεδο"
        assert by_term["Camp"]["id"] > 0
    finally:
        p.close()
