"""Tests for unified CSV, XLIFF, PO, glossary interchange, editable reference import, and standalone builds."""
from __future__ import annotations

import csv
import io
import json
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from localie.core import build as builder
from localie.core import db, gamefolder, glossary, interchange, risk
from localie.core.project import Project
from localie.server import app as server


@pytest.fixture()
def isolated_projects(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", tmp_path)
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path)
    monkeypatch.setattr("localie.server.app.PROJECTS_DIR", tmp_path)
    return tmp_path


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


def _seed_bg3_project(tmp_path: Path, isolated_projects: Path) -> Project:
    src = _make_bg3_xml(
        tmp_path / "english.xml",
        [
            ("h001", "Welcome to Baldur's Gate."),
            ("h002", "You gain [1] experience."),
            ("h003", "Press &lt;i&gt;Enter&lt;/i&gt; to continue."),
            ("h004", "The sword gleams in the dark."),
        ],
    )
    p = Project.create("BG3 Test", "bg3", "Greek", "el", source_path=str(src))
    p.import_source()
    stamp = db.now()
    with db.Tx(p.conn):
        p.conn.execute(
            "UPDATE units SET target=?, status='translated', origin='agent:test', note='Intro line', updated_at=? WHERE uid='h001'",
            ("Καλώς ήρθατε στο Baldur's Gate.", stamp),
        )
        p.conn.execute(
            "UPDATE units SET target=?, status='reviewed', origin='human', note='Approved line', updated_at=? WHERE uid='h002'",
            ("Κερδίζεις [1] εμπειρία.", stamp),
        )
        p.conn.execute(
            "UPDATE units SET target=?, status='translated', flags=?, updated_at=? WHERE uid='h003'",
            ("Πάτα <i>Enter</i> για συνέχεια.", json.dumps([{"level": "warning", "code": "test", "msg": "check"}]), stamp),
        )
    return p


def _wait_job(client: TestClient, job_id: str) -> dict:
    for _ in range(100):
        r = client.get(f"/api/jobs/{job_id}", headers=_headers())
        assert r.status_code == 200
        j = r.json()
        if j["status"] == "done":
            return j["result"]
        if j["status"] in ("error", "cancelled"):
            raise AssertionError(f"job failed: {j}")
        time.sleep(0.05)
    raise AssertionError("job timed out")


# ---- String Export Tests ----------------------------------------------------------------------

def test_export_strings_csv_xliff_po_and_scopes(tmp_path, isolated_projects):
    p = _seed_bg3_project(tmp_path, isolated_projects)
    try:
        # CSV all active
        data, fname, _, count = interchange.export_strings(p, "csv", "active")
        assert fname.endswith(".csv")
        assert count == 4
        rows = list(csv.DictReader(io.StringIO(data.decode("utf-8"))))
        assert [r["uid"] for r in rows] == ["h001", "h002", "h003", "h004"]
        assert rows[0]["source"] == "Welcome to Baldur's Gate."
        assert rows[0]["target"] == "Καλώς ήρθατε στο Baldur's Gate."
        assert rows[0]["status"] == "translated"
        assert rows[0]["note"] == "Intro line"

        # Scopes
        _, _, _, n_untr = interchange.export_strings(p, "csv", "untranslated")
        _, _, _, n_tr = interchange.export_strings(p, "csv", "translated")
        _, _, _, n_flag = interchange.export_strings(p, "csv", "flagged")
        assert n_untr == 1
        assert n_tr == 3
        assert n_flag == 1

        # XLIFF 1.2
        xlf_bytes, xlf_name, _, xlf_count = interchange.export_strings(p, "xliff", "active")
        assert xlf_name.endswith(".xliff")
        assert xlf_count == 4
        root = ET.fromstring(xlf_bytes.decode("utf-8"))
        ns = {"x": "urn:oasis:names:tc:xliff:document:1.2"}
        units = root.findall(".//x:trans-unit", ns)
        assert len(units) == 4
        assert units[1].attrib["id"] == "h002"
        assert units[1].attrib["approved"] == "yes"
        assert units[0].find("x:note[@from='status']", ns).text == "translated"
        assert units[0].find("x:note[@from='localie']", ns).text == "Intro line"

        # PO
        po_bytes, po_name, _, po_count = interchange.export_strings(p, "po", "active")
        assert po_name.endswith(".po")
        assert po_count == 4
        po_text = po_bytes.decode("utf-8")
        assert 'msgctxt "h001"' in po_text
        assert "#. status: translated" in po_text
        assert "#. note: Intro line" in po_text
    finally:
        p.close()


# ---- String Import (Dry-Run, Conflict Modes, Validation, History) -----------------------------

def test_import_csv_dry_run_conflict_modes_validation_and_history(tmp_path, isolated_projects):
    p = _seed_bg3_project(tmp_path, isolated_projects)
    try:
        csv_payload = (
            "uid,source,target,status,note\n"
            "h001,\"Welcome to Baldur's Gate.\",\"Καλώς ήρθατε στην Πύλη του Μπάλντουρ.\",translated,Updated\n"
            "h002,\"You gain [1] experience.\",\"Κερδίζεις [1] πόντους.\",translated,\n"
            "h003,\"Press <i>Enter</i> to continue.\",\"Πάτα Enter για συνέχεια.\",translated,\n"
            "h004,\"The sword gleams in the dark.\",\"Το σπαθί λάμπει στο σκοτάδι.\",translated,New note\n"
            "h999,\"Unknown string\",\"Άγνωστο\",translated,\n"
        ).encode("utf-8")

        # 1) Dry-run with overwrite_unapproved (default):
        #    h001 -> update (translated, not reviewed)
        #    h002 -> skipped (reviewed protected!)
        #    h003 -> invalid (dropped <i>...</i> emphasis!)
        #    h004 -> update (empty)
        #    h999 -> unknown
        dry = interchange.import_strings(p, csv_payload, "review.csv", conflict_mode="overwrite_unapproved", dry_run=True)
        assert dry["dry_run"] is True
        assert dry["matched"] == 4
        assert dry["updated"] == 2
        assert dry["unknown_uids"] == 1
        assert dry["invalid"] == 1
        assert dry["skipped"] == 2
        # Verify DB was NOT modified during dry-run
        assert p.conn.execute("SELECT target FROM units WHERE uid='h004'").fetchone()["target"] is None

        # 2) Dry-run with fill_empty: only h004 should update
        dry_fill = interchange.import_strings(p, csv_payload, "review.csv", conflict_mode="fill_empty", dry_run=True)
        assert dry_fill["updated"] == 1

        # 3) Apply overwrite_unapproved
        applied = interchange.import_strings(p, csv_payload, "review.csv", conflict_mode="overwrite_unapproved", dry_run=False)
        assert applied["updated"] == 2
        assert p.conn.execute("SELECT target FROM units WHERE uid='h001'").fetchone()["target"] == "Καλώς ήρθατε στην Πύλη του Μπάλντουρ."
        assert p.conn.execute("SELECT target, status FROM units WHERE uid='h002'").fetchone()["status"] == "reviewed"
        assert p.conn.execute("SELECT target FROM units WHERE uid='h002'").fetchone()["target"] == "Κερδίζεις [1] εμπειρία."
        assert p.conn.execute("SELECT target, status, note FROM units WHERE uid='h004'").fetchone()["target"] == "Το σπαθί λάμπει στο σκοτάδι."
        assert p.conn.execute("SELECT note FROM units WHERE uid='h004'").fetchone()["note"] == "New note"

        # History recorded for every imported translation
        hist_rows = p.conn.execute("SELECT origin, target FROM history WHERE origin='import:csv'").fetchall()
        assert len(hist_rows) == 2

        # 4) Re-importing same file: unchanged rows produce zero updates
        reimp = interchange.import_strings(p, csv_payload, "review.csv", conflict_mode="overwrite_unapproved", dry_run=False)
        assert reimp["updated"] == 0
        assert reimp["unchanged"] == 2

        # 5) overwrite_all updates reviewed h002
        over = interchange.import_strings(p, csv_payload, "review.csv", conflict_mode="overwrite_all", dry_run=False)
        assert over["updated"] == 1
        assert p.conn.execute("SELECT target FROM units WHERE uid='h002'").fetchone()["target"] == "Κερδίζεις [1] πόντους."
    finally:
        p.close()


def test_import_xliff_12_xliff_20_and_po_roundtrip(tmp_path, isolated_projects):
    p = _seed_bg3_project(tmp_path, isolated_projects)
    try:
        # XLIFF 1.2 roundtrip
        xlf_bytes, _, _, _ = interchange.export_strings(p, "xliff", "active")
        edited_xlf = xlf_bytes.decode("utf-8").replace(
            '<target state="new"></target>',
            '<target state="translated">Το ξίφος αστράφτει στο σκοτάδι.</target>',
        ).encode("utf-8")
        res = interchange.import_strings(p, edited_xlf, "edited.xliff", conflict_mode="overwrite_unapproved", dry_run=False)
        assert res["format"] == "xliff"
        assert res["updated"] == 1
        assert res["unchanged"] == 3
        assert p.conn.execute("SELECT target FROM units WHERE uid='h004'").fetchone()["target"] == "Το ξίφος αστράφτει στο σκοτάδι."

        # XLIFF 2.0 import
        xliff20 = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<xliff version="2.0" srcLang="en" trgLang="el" xmlns="urn:oasis:names:tc:xliff:document:2.0">\n'
            '  <file id="f1">\n'
            '    <unit id="h004">\n'
            '      <segment>\n'
            '        <source>The sword gleams in the dark.</source>\n'
            '        <target>Η λεπίδα λάμπει στο σκοτάδι.</target>\n'
            '      </segment>\n'
            '    </unit>\n'
            '  </file>\n'
            '</xliff>\n'
        ).encode("utf-8")
        res2 = interchange.import_strings(p, xliff20, "v2.xlf", conflict_mode="overwrite_unapproved", dry_run=False)
        assert res2["updated"] == 1
        assert p.conn.execute("SELECT target FROM units WHERE uid='h004'").fetchone()["target"] == "Η λεπίδα λάμπει στο σκοτάδι."

        # PO roundtrip
        po_bytes, _, _, _ = interchange.export_strings(p, "po", "active")
        edited_po = po_bytes.decode("utf-8").replace(
            'msgstr "Η λεπίδα λάμπει στο σκοτάδι."',
            'msgstr "Το σπαθί φέγγει στο σκοτάδι."',
        ).encode("utf-8")
        res_po = interchange.import_strings(p, edited_po, "review.po", conflict_mode="overwrite_unapproved", dry_run=False)
        assert res_po["format"] == "po"
        assert res_po["updated"] == 1
        assert res_po["unchanged"] == 3
        assert p.conn.execute("SELECT target FROM units WHERE uid='h004'").fetchone()["target"] == "Το σπαθί φέγγει στο σκοτάδι."
    finally:
        p.close()


# ---- Glossary Interchange (CSV, TSV, TBX) -----------------------------------------------------

def test_glossary_import_export_csv_tsv_tbx_and_upsert(tmp_path, isolated_projects):
    p = _seed_bg3_project(tmp_path, isolated_projects)
    try:
        csv_data = (
            "term,translation,type,gender,sense,note\n"
            "Shadowheart,Σκιόκαρδη,character,feminine,,Companion\n"
            "Sword Coast,Ακτή των Ξιφών,location,feminine,,Region\n"
        ).encode("utf-8")
        res = interchange.import_glossary(p, csv_data, "terms.csv", target_status="proposed", dry_run=False)
        assert res["dry_run"] is False
        assert res["created"] == 2
        assert res["updated"] == 0
        assert res["preview_truncated"] is False
        assert res["preview_total"] == 2

        # Upsert via TSV with status=approved (must NOT duplicate Shadowheart)
        tsv_data = (
            "term\ttranslation\ttype\tgender\n"
            "shadowheart\tΣαντόουχαρτ\tcharacter\tfeminine\n"
            "Mind Flayer\tΞεριζωτής Νου\tcreature\tmasculine\n"
        ).encode("utf-8")
        res2 = interchange.import_glossary(p, tsv_data, "terms.tsv", target_status="approved", dry_run=False)
        assert res2["created"] == 1
        assert res2["updated"] == 1
        total = p.conn.execute("SELECT count(*) FROM glossary").fetchone()[0]
        assert total == 3
        sh = p.conn.execute("SELECT translation, status FROM glossary WHERE lower(term)='shadowheart'").fetchone()
        assert sh["translation"] == "Σαντόουχαρτ"
        assert sh["status"] == "approved"

        # Export CSV, TSV, TBX and re-import TBX
        c_bytes, c_name, _, c_n = interchange.export_glossary(p, "csv")
        t_bytes, t_name, _, t_n = interchange.export_glossary(p, "tsv")
        x_bytes, x_name, _, x_n = interchange.export_glossary(p, "tbx")
        assert c_name.endswith(".csv") and c_n == 3
        assert t_name.endswith(".tsv") and t_n == 3
        assert x_name.endswith(".tbx") and x_n == 3
        assert b"<martif" in x_bytes and b"Mind Flayer" in x_bytes

        # Re-import TBX -> updates all 3 with 0 duplicates
        res_tbx = interchange.import_glossary(p, x_bytes, "export.tbx", target_status="approved", dry_run=False)
        assert res_tbx["created"] == 0
        assert res_tbx["updated"] == 3
        assert p.conn.execute("SELECT count(*) FROM glossary").fetchone()[0] == 3
    finally:
        p.close()


def test_import_strings_truncation_metadata(tmp_path, isolated_projects):
    entries = [(f"u{i:03}", f"Line [1] number {i}") for i in range(60)]
    src = _make_bg3_xml(tmp_path / "english.xml", entries)
    p = Project.create("Truncate Test", "bg3", "Greek", "el", source_path=str(src))
    p.import_source()
    try:
        # 55 valid updates -> preview_truncated=True, errors_truncated=False
        lines = ["uid,source,target"]
        for i in range(55):
            lines.append(f'u{i:03},"Line [1] number {i}","Γραμμή [1] αριθμός {i}"')
        res = interchange.import_strings(p, "\n".join(lines).encode("utf-8"), "many.csv", dry_run=True)
        assert res["updated"] == 55
        assert len(res["preview"]) == 50
        assert res["preview_total"] == 55
        assert res["preview_truncated"] is True
        assert res["errors_truncated"] is False

        # 55 invalid rows (missing [1] placeholder) -> both preview_truncated and errors_truncated True
        bad_lines = ["uid,source,target"]
        for i in range(55):
            bad_lines.append(f'u{i:03},"Line [1] number {i}","Γραμμή χωρίς αριθμό {i}"')
        bad_res = interchange.import_strings(p, "\n".join(bad_lines).encode("utf-8"), "bad.csv", dry_run=True)
        assert bad_res["invalid"] == 55
        assert len(bad_res["errors"]) == 50
        assert bad_res["errors_truncated"] is True
        assert bad_res["preview_total"] == 55
        assert bad_res["preview_truncated"] is True

        # Small import (<= 50) -> both flags False
        small_lines = ["uid,source,target", 'u000,"Line [1] number 0","Γραμμή [1] μηδέν"']
        small_res = interchange.import_strings(p, "\n".join(small_lines).encode("utf-8"), "small.csv", dry_run=True)
        assert small_res["preview_total"] == 1
        assert small_res["preview_truncated"] is False
        assert small_res["errors_truncated"] is False
    finally:
        p.close()


def test_import_glossary_dry_run_conflict_modes_and_truncation(tmp_path, isolated_projects):
    p = _seed_bg3_project(tmp_path, isolated_projects)
    try:
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status) VALUES "
                "('Shadowheart', 'Σκιόκαρδη', 'character', 'approved')"
            )
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status) VALUES "
                "('Astarion', 'Αστάριον', 'character', 'proposed')"
            )

        csv_data = (
            "term,translation,type\n"
            "Shadowheart,Σάντοουχαρτ,character\n"
            "Astarion,Ασταρίων,character\n"
            "Gale,Γκέιλ,character\n"
        ).encode("utf-8")

        # 1) Default dry_run=True & conflict_mode='preserve_approved' must not mutate DB
        dry = interchange.import_glossary(p, csv_data, "terms.csv", target_status="proposed")
        assert dry["dry_run"] is True
        assert dry["conflict_mode"] == "preserve_approved"
        assert dry["created"] == 1
        assert dry["updated"] == 2
        assert dry["skipped"] == 0
        assert dry["preview_total"] == 3
        assert dry["preview_truncated"] is False
        by_term = {r["term"]: r for r in dry["preview"]}
        assert by_term["Shadowheart"]["action"] == "update"
        assert by_term["Shadowheart"]["old_translation"] == "Σκιόκαρδη"
        assert by_term["Shadowheart"]["new_translation"] == "Σάντοουχαρτ"
        assert by_term["Shadowheart"]["old_status"] == "approved"
        assert by_term["Shadowheart"]["new_status"] == "approved"
        assert by_term["Gale"]["action"] == "create"
        assert by_term["Gale"]["new_status"] == "proposed"
        # DB untouched
        assert p.conn.execute("SELECT count(*) FROM glossary").fetchone()[0] == 2
        assert p.conn.execute("SELECT translation FROM glossary WHERE term='Shadowheart'").fetchone()[0] == "Σκιόκαρδη"

        # 2) add_only skips existing terms
        dry_add = interchange.import_glossary(p, csv_data, "terms.csv", target_status="proposed", conflict_mode="add_only", dry_run=True)
        assert dry_add["created"] == 1
        assert dry_add["updated"] == 0
        assert dry_add["skipped"] == 2
        by_term_add = {r["term"]: r for r in dry_add["preview"]}
        assert by_term_add["Shadowheart"]["action"] == "skipped"
        assert by_term_add["Gale"]["action"] == "create"

        # 3) Commit with preserve_approved keeps Shadowheart approved while updating translation
        applied = interchange.import_glossary(p, csv_data, "terms.csv", target_status="proposed", conflict_mode="preserve_approved", dry_run=False)
        assert applied["dry_run"] is False
        sh = p.conn.execute("SELECT translation, status FROM glossary WHERE term='Shadowheart'").fetchone()
        assert sh["translation"] == "Σάντοουχαρτ"
        assert sh["status"] == "approved"
        assert p.conn.execute("SELECT count(*) FROM glossary").fetchone()[0] == 3

        # 4) overwrite_all downgrades approved term when target_status='proposed'
        over = interchange.import_glossary(p, csv_data, "terms.csv", target_status="proposed", conflict_mode="overwrite_all", dry_run=False)
        assert over["conflict_mode"] == "overwrite_all"
        sh_after = p.conn.execute("SELECT status FROM glossary WHERE term='Shadowheart'").fetchone()
        assert sh_after["status"] == "proposed"
        by_term_over = {r["term"]: r for r in over["preview"]}
        assert by_term_over["Shadowheart"]["old_status"] == "approved"
        assert by_term_over["Shadowheart"]["new_status"] == "proposed"

        # 5) Truncation with >50 terms
        many_rows = ["term,translation"] + [f"Term{i:03},Όρος{i:03}" for i in range(55)]
        trunc = interchange.import_glossary(p, "\n".join(many_rows).encode("utf-8"), "many.csv", dry_run=True)
        assert len(trunc["preview"]) == 50
        assert trunc["preview_total"] == 55
        assert trunc["preview_truncated"] is True

        # 6) Invalid conflict_mode rejected
        with pytest.raises(ValueError):
            interchange.import_glossary(p, csv_data, "terms.csv", conflict_mode="bad_mode")
    finally:
        p.close()


# ---- Editable Reference Onboarding (BG3 & Generic) --------------------------------------------

def test_import_reference_as_editable_bg3_and_generic(tmp_path, isolated_projects, client):
    # 1) BG3 via API POST /api/projects
    bg3_src = _make_bg3_xml(tmp_path / "en.xml", [("u1", "Hello traveler."), ("u2", "Farewell.")])
    bg3_ref = _make_bg3_xml(tmp_path / "el.xml", [("u1", "Γεια σου ταξιδιώτη."), ("u2", "Αντίο.")])
    r = client.post(
        "/api/projects",
        headers=_headers(),
        json={
            "name": "BG3 Migrate",
            "game": "bg3",
            "source_path": str(bg3_src),
            "reference_path": str(bg3_ref),
            "import_reference_as_editable": True,
            "target_code": "el",
            "target_lang": "Greek",
        },
    )
    assert r.status_code == 200
    body = r.json()
    res = _wait_job(client, body["job"])
    assert res["reference"]["editable_imported"] == 2

    p_bg3 = Project(isolated_projects / body["slug"])
    try:
        rows = p_bg3.conn.execute("SELECT uid, target, ref, status, origin FROM units ORDER BY uid").fetchall()
        assert all(row["status"] == "translated" for row in rows)
        assert rows[0]["target"] == "Γεια σου ταξιδιώτη."
        assert rows[0]["ref"] == "Γεια σου ταξιδιώτη."
        assert rows[0]["origin"] == "import:reference"
        assert p_bg3.conn.execute("SELECT count(*) FROM history WHERE origin='import:reference'").fetchone()[0] == 2
    finally:
        p_bg3.close()

    # 2) Generic project with standalone reference CSV file
    game_dir = tmp_path / "demo_generic"
    game_dir.mkdir()
    src_csv = game_dir / "en.csv"
    src_csv.write_text("key,en\nMENU_PLAY,Play Game\nMENU_QUIT,Quit\n", encoding="utf-8")
    ref_csv = tmp_path / "el_existing.csv"
    ref_csv.write_text("key,el\nMENU_PLAY,Παίξε\nMENU_QUIT,Έξοδος\n", encoding="utf-8")

    res_gen = gamefolder.create_project(
        name="Generic Migrate",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "id": "r01",
            "path": "en.csv",
            "format": "csv",
            "options": {"delimiter": ",", "quoting": True, "header": True, "key_col": 0, "text_col": 1},
            "language": "en",
            "install": "replace",
            "strings": 2,
        }],
        title="Demo Generic",
        engine={"name": "Custom"},
        source_lang="en",
        reference_path=str(ref_csv),
        import_reference_as_editable=True,
    )
    assert res_gen["reference_file"]["editable_imported"] == 2
    p_gen = Project(isolated_projects / res_gen["slug"])
    try:
        rows = p_gen.conn.execute("SELECT uid, target, status FROM units ORDER BY uid").fetchall()
        assert len(rows) == 2
        assert all(r["status"] == "translated" for r in rows)
        assert {r["target"] for r in rows} == {"Παίξε", "Έξοδος"}
    finally:
        p_gen.close()


# ---- HTTP API Endpoints & Standalone Build Download -------------------------------------------

def test_api_interchange_glossary_and_standalone_builds(tmp_path, isolated_projects, client):
    # Create a generic project so standalone build produces manifest.json + files/ (downloaded as zip)
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    (game_dir / "strings.csv").write_text("key,en\nk1,Start\nk2,Options\n", encoding="utf-8")
    res_gen = gamefolder.create_project(
        name="API Demo",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "id": "r01",
            "path": "strings.csv",
            "format": "csv",
            "options": {"delimiter": ",", "quoting": True, "header": True, "key_col": 0, "text_col": 1},
            "language": "en",
            "install": "replace",
            "strings": 2,
        }],
        title="API Demo",
        engine={"name": "Custom"},
    )
    slug = res_gen["slug"]

    # Export XLIFF via API
    r_exp = client.get(f"/api/p/{slug}/interchange/export?format=xliff&scope=active", headers=_headers())
    assert r_exp.status_code == 200
    assert "attachment" in r_exp.headers["content-disposition"]
    assert b"<xliff" in r_exp.content

    # Edit and import via API (dry-run then apply)
    edited = r_exp.content.decode("utf-8").replace(
        '<target state="new"></target>',
        '<target state="translated">Έναρξη</target>',
        1,
    ).encode("utf-8")
    r_dry = client.post(
        f"/api/p/{slug}/interchange/import",
        headers=_headers(),
        files={"file": ("review.xliff", edited, "application/xliff+xml")},
        data={"conflict_mode": "overwrite_unapproved", "dry_run": "true"},
    )
    assert r_dry.status_code == 200
    assert r_dry.json()["updated"] == 1

    r_app = client.post(
        f"/api/p/{slug}/interchange/import",
        headers=_headers(),
        files={"file": ("review.xliff", edited, "application/xliff+xml")},
        data={"conflict_mode": "overwrite_unapproved", "dry_run": "false"},
    )
    assert r_app.status_code == 200
    assert r_app.json()["updated"] == 1

    # Glossary import (dry-run default, then commit with propagation_job) + export via API
    r_gi_dry = client.post(
        f"/api/p/{slug}/glossary/import",
        headers=_headers(),
        files={"file": ("g.csv", b"term,translation\nStart,\xce\x95\xce\xba\xce\xba\xce\xaf\xce\xbd\xce\xb7\xcf\x83\xce\xb7\n", "text/csv")},
        data={"target_status": "approved"},
    )
    assert r_gi_dry.status_code == 200
    dry_body = r_gi_dry.json()
    assert dry_body["dry_run"] is True
    assert dry_body["conflict_mode"] == "preserve_approved"
    assert dry_body["created"] == 1
    assert "propagation_job" not in dry_body

    r_gi = client.post(
        f"/api/p/{slug}/glossary/import",
        headers=_headers(),
        files={"file": ("g.csv", b"term,translation\nStart,\xce\x95\xce\xba\xce\xba\xce\xaf\xce\xbd\xce\xb7\xcf\x83\xce\xb7\n", "text/csv")},
        data={"target_status": "approved", "dry_run": "false"},
    )
    assert r_gi.status_code == 200
    gi_body = r_gi.json()
    assert gi_body["dry_run"] is False
    assert gi_body["created"] == 1
    assert gi_body.get("propagation_job")
    prop_res = _wait_job(client, gi_body["propagation_job"])
    assert prop_res["terms"] >= 1
    assert prop_res["flagged"] >= 1

    r_ge = client.get(f"/api/p/{slug}/glossary/export?format=tbx", headers=_headers())
    assert r_ge.status_code == 200
    assert b"<martif" in r_ge.content
    assert b"Start" in r_ge.content

    # Standalone build creation, listing, and safe download
    r_b = client.post(f"/api/p/{slug}/build", headers=_headers(), json={"fallback": "source"})
    assert r_b.status_code == 200
    _wait_job(client, r_b.json()["job"])

    r_list = client.get(f"/api/p/{slug}/builds", headers=_headers())
    assert r_list.status_code == 200
    builds = r_list.json()
    assert len(builds) == 1
    bname = builds[0]["name"]

    r_dl = client.get(f"/api/p/{slug}/builds/{bname}/download", headers=_headers())
    assert r_dl.status_code == 200
    assert r_dl.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(r_dl.content)) as zf:
        names = zf.namelist()
        assert "manifest.json" in names
        assert any(n.startswith("files/") for n in names)

    # Path traversal rejected
    r_bad = client.get(f"/api/p/{slug}/builds/..%2Fproject.json/download", headers=_headers())
    assert r_bad.status_code in (400, 404)


def test_parse_xliff_single_pass_inline_tags_multisegment_and_malformed():
    # XLIFF 1.2 with inline markup, self-closing tags, escaped entities, and notes
    xlf12 = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">\n'
        '  <file original="demo" source-language="en" target-language="el" datatype="plaintext">\n'
        '    <body>\n'
        '      <trans-unit id="u1">\n'
        '        <source>Press <g id="1">Enter</g> &amp; <x id="2"/> now.</source>\n'
        '        <target>Πάτα <g id="1">Enter</g> &amp; <x id="2"/> τώρα.</target>\n'
        '        <note from="status">translated</note>\n'
        '        <note from="localie">Keep inline tags</note>\n'
        '      </trans-unit>\n'
        '      <trans-unit id="u2">\n'
        '        <source>Press &lt;i&gt;Enter&lt;/i&gt;.</source>\n'
        '        <target>Πάτα &lt;i&gt;Enter&lt;/i&gt;.</target>\n'
        '      </trans-unit>\n'
        '    </body>\n'
        '  </file>\n'
        '</xliff>\n'
    ).encode("utf-8")
    recs = interchange._parse_xliff_import(xlf12)
    assert len(recs) == 2
    assert recs[0] == {
        "uid": "u1",
        "source": "Press Enter &  now.",
        "target": "Πάτα Enter &  τώρα.",
        "note": "Keep inline tags",
    }
    assert recs[1] == {
        "uid": "u2",
        "source": "Press <i>Enter</i>.",
        "target": "Πάτα <i>Enter</i>.",
        "note": "",
    }

    # XLIFF 2.0 multi-segment unit
    xlf20 = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xliff version="2.0" srcLang="en" trgLang="el" xmlns="urn:oasis:names:tc:xliff:document:2.0">\n'
        '  <file id="f1">\n'
        '    <unit id="u_multi">\n'
        '      <segment><source>First.</source><target>Πρώτο.</target></segment>\n'
        '      <segment><source>Second.</source><target>Δεύτερο.</target></segment>\n'
        '    </unit>\n'
        '  </file>\n'
        '</xliff>\n'
    ).encode("utf-8")
    recs2 = interchange._parse_xliff_import(xlf20)
    assert [r["uid"] for r in recs2] == ["u_multi#0", "u_multi#1"]
    assert [r["target"] for r in recs2] == ["Πρώτο.", "Δεύτερο."]

    # Malformed XML rejected
    with pytest.raises(ValueError, match="malformed XLIFF XML"):
        interchange._parse_xliff_import(b"<xliff><file><body><trans-unit id='1'><source>broken</trans-unit>")

    # DTD / entity declarations rejected
    with pytest.raises(ValueError, match="DTD"):
        interchange._parse_xliff_import(b'<!DOCTYPE xliff [<!ENTITY x "y">]><xliff/>')

    # Non-XLIFF root rejected
    with pytest.raises(ValueError, match="not a valid XLIFF"):
        interchange._parse_xliff_import(b"<root><item/></root>")


def test_import_strings_targeted_lookup_and_source_fallback(tmp_path, isolated_projects):
    src = _make_bg3_xml(
        tmp_path / "en.xml",
        [
            ("u1", "Unique line."),
            ("u2", "Duplicate line."),
            ("u3", "Duplicate line."),
            ("u4", "Matched by UID."),
        ],
    )
    p = Project.create("Lookup Test", "bg3", "Greek", "el", source_path=str(src))
    p.import_source()
    try:
        # PO file: u1 has no msgctxt/#:, Duplicate line has no msgctxt/#: (ambiguous -> unknown), u4 has msgctxt
        po_data = (
            'msgid ""\n'
            'msgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\n'
            'msgid "Unique line."\n'
            'msgstr "Μοναδική γραμμή."\n\n'
            'msgid "Duplicate line."\n'
            'msgstr "Διπλή γραμμή."\n\n'
            'msgctxt "u4"\n'
            'msgid "Matched by UID."\n'
            'msgstr "Ταίριαξε με UID."\n'
        ).encode("utf-8")
        res = interchange.import_strings(p, po_data, "review.po", dry_run=False)
        assert res["matched"] == 2
        assert res["updated"] == 2
        assert res["unknown_uids"] == 1
        assert p.conn.execute("SELECT target FROM units WHERE uid='u1'").fetchone()["target"] == "Μοναδική γραμμή."
        assert p.conn.execute("SELECT target FROM units WHERE uid='u4'").fetchone()["target"] == "Ταίριαξε με UID."
        assert p.conn.execute("SELECT target FROM units WHERE uid='u2'").fetchone()["target"] is None
    finally:
        p.close()


def test_import_strings_and_glossary_chunked_writes(tmp_path, isolated_projects, monkeypatch):
    count = interchange.WRITE_CHUNK * 2 + 50  # 1,050 rows -> 3 write chunks
    src = _make_bg3_xml(
        tmp_path / "bulk.xml",
        [(f"h{i:04d}", f"Line number {i}.") for i in range(count)],
    )
    p = Project.create("Chunk Test", "bg3", "Greek", "el", source_path=str(src))
    p.import_source()
    try:
        csv_lines = ["uid,source,target"]
        for i in range(count):
            csv_lines.append(f"h{i:04d},Line number {i}.,Γραμμή αριθμός {i}.")
        csv_bytes = ("\n".join(csv_lines) + "\n").encode("utf-8")

        tx_count = 0
        orig_tx = db.Tx

        class CountingTx(orig_tx):
            def __enter__(self):
                nonlocal tx_count
                tx_count += 1
                return super().__enter__()

        monkeypatch.setattr(db, "Tx", CountingTx)
        res = interchange.import_strings(p, csv_bytes, "bulk.csv", dry_run=False)
        assert res["updated"] == count
        assert tx_count == 3
        assert p.conn.execute("SELECT count(*) FROM units WHERE status='translated'").fetchone()[0] == count
        assert p.conn.execute("SELECT count(*) FROM history WHERE origin='import:csv'").fetchone()[0] == count

        # Glossary chunked import
        tx_count = 0
        g_lines = ["term,translation"]
        for i in range(count):
            g_lines.append(f"Term{i:04d},Όρος{i:04d}")
        g_bytes = ("\n".join(g_lines) + "\n").encode("utf-8")
        g_res = interchange.import_glossary(
            p, g_bytes, "terms.csv", target_status="approved", dry_run=False, propagate=False
        )
        assert g_res["created"] == count
        assert tx_count == 3
        assert p.conn.execute("SELECT count(*) FROM glossary").fetchone()[0] == count
    finally:
        p.close()


def _checked_out(p) -> int:
    """Pooled connections to this project's database that are still in use (other tests may hold their own)."""
    key = str((p.folder / "localie.db").resolve())
    return sum(k == key for k, _ in db._CHECKED_OUT.values())


def test_streaming_exports_pagination_and_connection_release(tmp_path, isolated_projects, client):
    p = _seed_bg3_project(tmp_path, isolated_projects)
    slug = p.slug
    try:
        # Seed glossary with frequency ties to verify keyset tie-breaking
        with db.Tx(p.conn):
            for term, tr, freq in [
                ("Shadowheart", "Σκιόκαρδη", 10),
                ("Astarion", "Αστάριον", 10),
                ("astarion_alt", "Αστάριον Β", 10),
                ("Gale", "Γκέιλ", 5),
                ("Wyll", "Γουίλ", 5),
                ("Lae'zel", "Λαέζελ", 1),
            ]:
                p.conn.execute(
                    "INSERT INTO glossary(term, translation, type, status, freq) VALUES (?,?,?,?,?)",
                    (term, tr, "character", "approved", freq),
                )

        # String streaming with page_size=2 must be byte-identical to export_strings
        for fmt in ("csv", "xliff", "po", "tmx"):
            expected, fname, media, _ = interchange.export_strings(p, fmt=fmt, scope="active")
            chunks, s_fname, s_media = interchange.stream_strings(p, fmt=fmt, scope="active", page_size=2)
            chunk_list = list(chunks)
            assert len(chunk_list) >= 3  # header + >=2 pages (+ optional footer)
            assert b"".join(chunk_list) == expected
            assert s_fname == fname
            assert s_media == media

        # Glossary streaming with page_size=2 must be byte-identical to export_glossary
        for fmt in ("csv", "tsv", "tbx"):
            expected, fname, media, _ = interchange.export_glossary(p, fmt=fmt)
            chunks, s_fname, s_media = interchange.stream_glossary(p, fmt=fmt, page_size=2)
            chunk_list = list(chunks)
            assert len(chunk_list) >= 4
            assert b"".join(chunk_list) == expected
            assert s_fname == fname
            assert s_media == media
    finally:
        p.close()

    # Invalid format/scope returns 400 and does not leak pooled connections
    err_client = TestClient(server.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)
    r_bad_fmt = err_client.get(f"/api/p/{slug}/interchange/export?format=bogus", headers=_headers())
    assert r_bad_fmt.status_code == 400
    r_bad_scope = err_client.get(f"/api/p/{slug}/interchange/export?format=csv&scope=bogus", headers=_headers())
    assert r_bad_scope.status_code == 400
    r_bad_gfmt = err_client.get(f"/api/p/{slug}/glossary/export?format=bogus", headers=_headers())
    assert r_bad_gfmt.status_code == 400
    assert _checked_out(p) == 0

    # Mid-stream generator close (simulating client disconnect) must release pooled connection
    import asyncio

    async def _check_disconnect():
        resp_str = server.interchange_export(slug, format="csv", scope="active")
        it_str = resp_str.body_iterator
        assert await anext(it_str)  # header chunk
        await it_str.aclose()
        assert _checked_out(p) == 0

        resp_gl = server.glossary_export(slug, format="tbx", status="")
        it_gl = resp_gl.body_iterator
        assert await anext(it_gl)  # header chunk
        await it_gl.aclose()
        assert _checked_out(p) == 0

    asyncio.run(_check_disconnect())


def test_import_endpoints_offload_to_threadpool(tmp_path, isolated_projects):
    import asyncio
    from starlette.datastructures import UploadFile

    p = _seed_bg3_project(tmp_path, isolated_projects)
    slug = p.slug
    p.close()

    csv_payload = (
        "uid,source,target\n"
        "h004,\"The sword gleams in the dark.\",\"Το σπαθί λάμπει στο σκοτάδι.\"\n"
    ).encode("utf-8")
    g_payload = "term,translation\nBaldur,Μπάλντουρ\n".encode("utf-8")

    async def _run():
        # Run a ticker concurrently on the event loop to prove imports execute off-loop
        ticks = 0
        stop = False

        async def _ticker():
            nonlocal ticks
            while not stop:
                await asyncio.sleep(0.005)
                ticks += 1

        task = asyncio.create_task(_ticker())
        try:
            uf1 = UploadFile(filename="review.csv", file=io.BytesIO(csv_payload))
            res1 = await server.interchange_import(slug, file=uf1, conflict_mode="overwrite_unapproved", dry_run=False, format="")
            assert res1["updated"] == 1

            uf2 = UploadFile(filename="terms.csv", file=io.BytesIO(g_payload))
            res2 = await server.glossary_import(
                slug,
                file=uf2,
                target_status="approved",
                conflict_mode="preserve_approved",
                dry_run=False,
                format="",
            )
            assert res2["created"] == 1
            return res2["propagation_job"]
        finally:
            stop = True
            await task

    job_id = asyncio.run(_run())
    deadline = time.monotonic() + 30
    while server.jobs.get(job_id)["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.02)            # the glossary change is still being applied
    assert server.jobs.get(job_id)["status"] == "done"
    assert _checked_out(p) == 0


# ---- Round-trip Hardening Regressions ---------------------------------------------------------

def test_csv_roundtrip_with_commas_semicolons_quotes_and_newlines(tmp_path, isolated_projects):
    src = _make_bg3_xml(
        tmp_path / "english.xml",
        [
            ("h001", 'Wait, hero; "listen" closely:\nA; B; C; D.'),
            ("h002", "Alpha; beta; gamma; delta"),
        ],
    )
    p = Project.create("CSV Punctuation", "bg3", "Greek", "el", source_path=str(src))
    try:
        p.import_source()
        stamp = db.now()
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', note=?, updated_at=? WHERE uid='h001'",
                ('Περίμενε, ήρωα; "άκου" καλά:\nΑ; Β; Γ; Δ.', 'Note; with, "quotes"\nand newline', stamp),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', note=?, updated_at=? WHERE uid='h002'",
                ("Άλφα; βήτα; γάμμα; δέλτα", "Second; note; here", stamp),
            )
        csv_bytes, _, _, count = interchange.export_strings(p, "csv", "active")
        assert count == 2

        fmt, records = interchange.parse_string_import(p, csv_bytes, "export.csv")
        assert fmt == "csv"
        assert len(records) == 2
        assert records[0] == {
            "uid": "h001",
            "source": 'Wait, hero; "listen" closely:\nA; B; C; D.',
            "target": 'Περίμενε, ήρωα; "άκου" καλά:\nΑ; Β; Γ; Δ.',
            "note": 'Note; with, "quotes"\nand newline',
        }
        assert records[1] == {
            "uid": "h002",
            "source": "Alpha; beta; gamma; delta",
            "target": "Άλφα; βήτα; γάμμα; δέλτα",
            "note": "Second; note; here",
        }
    finally:
        p.close()


@pytest.mark.parametrize(
    "source_lang,target_code,target_lang,term,translation",
    [
        ("en", "en-GB", "British English", "Color", "Colour"),
        ("zh-Hans", "zh-Hant", "Traditional Chinese", "软件", "軟體"),
    ],
)
def test_tbx_glossary_roundtrip_regional_and_script_bcp47_pairs(
    tmp_path, isolated_projects, source_lang, target_code, target_lang, term, translation
):
    src = _make_bg3_xml(tmp_path / "source.xml", [("h001", "Hello")])
    p = Project.create(f"TBX {source_lang}->{target_code}", "bg3", target_lang, target_code, source_path=str(src))
    try:
        p.config["source_lang"] = source_lang
        p.save_config()
        p.import_source()
        stamp = db.now()
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, gender, note, sense, status, "
                "case_sensitive, keep_original, origin, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (term, translation, "item", "", "Regional term", "UI label", "approved", 1, 1, "manual", stamp),
            )

        tbx_bytes, _, _, count = interchange.export_glossary(p, "tbx")
        assert count == 1
        tbx_text = tbx_bytes.decode("utf-8")
        assert f'xml:lang="{source_lang.lower()}"' in tbx_text
        assert f'xml:lang="{target_code.lower()}"' in tbx_text

        parsed = interchange._parse_glossary_tbx(tbx_bytes, source_lang, target_code)
        assert len(parsed) == 1
        assert parsed[0]["term"] == term
        # Export writes term when keep_original=1; verify distinct translation on normal entry too
        with db.Tx(p.conn):
            p.conn.execute("UPDATE glossary SET keep_original=0 WHERE term=?", (term,))
        tbx_bytes2, _, _, _ = interchange.export_glossary(p, "tbx")
        parsed2 = interchange._parse_glossary_tbx(tbx_bytes2, source_lang, target_code)
        assert len(parsed2) == 1
        assert parsed2[0]["term"] == term
        assert parsed2[0]["translation"] == translation

        # Re-importing TBX updates cleanly without overwriting src_term or creating duplicates
        res = interchange.import_glossary(p, tbx_bytes2, "export.tbx", target_status="approved")
        assert res["created"] == 0
        assert res["updated"] == 1
        row = p.conn.execute("SELECT term, translation, case_sensitive FROM glossary").fetchone()
        assert row["term"] == term
        assert row["translation"] == translation
        assert row["case_sensitive"] == 1  # preserved across TBX import
    finally:
        p.close()


def test_tbx_primary_subtag_fallback_when_languages_differ():
    tbx = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<martif type="TBX" xml:lang="en-US">\n'
        '  <text><body>\n'
        '    <termEntry id="g-1">\n'
        '      <langSet xml:lang="en-US"><tig><term>Sword</term></tig></langSet>\n'
        '      <langSet xml:lang="el-GR"><tig><term>Σπαθί</term></tig></langSet>\n'
        '    </termEntry>\n'
        '  </body></text>\n'
        '</martif>\n'
    ).encode("utf-8")
    items = interchange._parse_glossary_tbx(tbx, "en", "el")
    assert len(items) == 1
    assert items[0]["term"] == "Sword"
    assert items[0]["translation"] == "Σπαθί"


def test_po_export_escapes_header_metadata_and_imports_plurals(tmp_path, isolated_projects):
    from localie.formats import gettext as po_fmt

    src = _make_bg3_xml(tmp_path / "english.xml", [("h001", "One apple"), ("h002", "Save")])
    tricky_name = 'Game "Alpha" \\ Beta\nEdition 2'
    p = Project.create(tricky_name, "bg3", "Greek", "el", source_path=str(src))
    try:
        p.import_source()
        po_bytes, _, _, count = interchange.export_strings(p, "po", "active")
        assert count == 2
        po_text = po_bytes.decode("utf-8")

        # Must parse cleanly with _parse_po and preserve header metadata without broken quotes/newlines
        entries = po_fmt._parse_po(po_text)
        assert entries and entries[0].fields["msgid"][0] == ""
        header_val = entries[0].fields["msgstr"][0]
        assert f"Project-Id-Version: {tricky_name}\n" in header_val
        assert "Language: el\n" in header_val

        # Plural PO import must read msgstr[0] instead of returning empty target
        plural_po = (
            'msgid ""\n'
            'msgstr ""\n'
            '"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
            'msgctxt "h001"\n'
            'msgid "One apple"\n'
            'msgid_plural "%d apples"\n'
            'msgstr[0] "Ένα μήλο"\n'
            'msgstr[1] "%d μήλα"\n'
        ).encode("utf-8")
        fmt, records = interchange.parse_string_import(p, plural_po, "plurals.po")
        assert fmt == "po"
        assert len(records) == 1
        assert records[0]["uid"] == "h001"
        assert records[0]["target"] == "Ένα μήλο"

        res = interchange.import_strings(p, plural_po, "plurals.po", dry_run=False)
        assert res["updated"] == 1
        assert p.conn.execute("SELECT target FROM units WHERE uid='h001'").fetchone()["target"] == "Ένα μήλο"
    finally:
        p.close()


def test_xliff20_inline_mrk_unescape_and_unit_notes(tmp_path, isolated_projects):
    p = _seed_bg3_project(tmp_path, isolated_projects)
    try:
        xliff20 = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<xliff version="2.0" srcLang="en" trgLang="el" xmlns="urn:oasis:names:tc:xliff:document:2.0">\n'
            '  <file id="f1">\n'
            '    <unit id="h004">\n'
            '      <notes>\n'
            '        <note from="status">translated</note>\n'
            '        <note>Weapon &amp; combat note</note>\n'
            '      </notes>\n'
            '      <segment>\n'
            '        <source><mrk id="m1" type="comment">The sword &amp; shield</mrk></source>\n'
            '        <target>Το <mrk id="m1" type="term">σπαθί &amp; η ασπίδα</mrk> λάμπουν.</target>\n'
            '      </segment>\n'
            '    </unit>\n'
            '  </file>\n'
            '</xliff>\n'
        ).encode("utf-8")

        fmt, records = interchange.parse_string_import(p, xliff20, "v2.xlf")
        assert fmt == "xliff"
        assert len(records) == 1
        assert records[0]["uid"] == "h004"
        assert records[0]["source"] == "The sword & shield"
        assert records[0]["target"] == "Το σπαθί & η ασπίδα λάμπουν."
        assert records[0]["note"] == "Weapon & combat note"
        assert "<mrk" not in records[0]["target"]
        assert "&amp;" not in records[0]["target"]

        res = interchange.import_strings(p, xliff20, "v2.xlf", dry_run=False)
        assert res["updated"] == 1
        row = p.conn.execute("SELECT target, note FROM units WHERE uid='h004'").fetchone()
        assert row["target"] == "Το σπαθί & η ασπίδα λάμπουν."
        assert row["note"] == "Weapon & combat note"
    finally:
        p.close()


# ---- Bulk Import Validation, Risk Scoring & Glossary Propagation ------------------------------

def _unit_flag_codes(conn, unit_id: int) -> set[str]:
    return {r[0] for r in conn.execute("SELECT code FROM unit_flags WHERE unit_id=?", (unit_id,))}


def test_import_strings_flags_glossary_and_scores_risk_across_formats(tmp_path, isolated_projects):
    src = _make_bg3_xml(
        tmp_path / "en.xml",
        [
            ("u01", "Shadowheart guards the camp."),
            ("u02", "Will you help us?"),
            ("u03", "Shadowheart speaks softly."),
            ("u04", "Shadowheart waits outside."),
        ],
    )
    p = Project.create("Import QA", "bg3", "Greek", "el", source_path=str(src))
    p.import_source()
    try:
        # Seed an approved glossary term and a proposed glossary term
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, case_sensitive, keep_original, origin, updated_at) "
                "VALUES ('Shadowheart', 'Σκιόκαρδη', 'character', 'approved', 1, 0, 'human', ?)",
                (db.now(),),
            )

        # 1) CSV import: u01 violates glossary, u02 has punctuation warning ('?' instead of Greek ';')
        csv_data = (
            "uid,source,target\n"
            "u01,Shadowheart guards the camp.,Η Σαντόουχαρτ φυλάει το στρατόπεδο.\n"
            "u02,Will you help us?,Θα μας βοηθήσεις?\n"
        ).encode("utf-8")

        dry = interchange.import_strings(p, csv_data, "batch.csv", dry_run=True)
        assert dry["updated"] == 2
        preview_by_uid = {item["uid"]: item for item in dry["preview"]}
        assert any("Shadowheart" in w for w in preview_by_uid["u01"].get("warnings", []))
        assert preview_by_uid["u02"].get("warnings")
        # Dry run must not write to DB
        assert p.conn.execute("SELECT target FROM units WHERE uid='u01'").fetchone()["target"] is None

        applied = interchange.import_strings(p, csv_data, "batch.csv", dry_run=False)
        assert applied["updated"] == 2

        u01 = p.conn.execute("SELECT id, flags, risk FROM units WHERE uid='u01'").fetchone()
        u01_flags = json.loads(u01["flags"])
        assert any(f["code"] == "glossary" and f["level"] == "warning" for f in u01_flags)
        assert "glossary" in _unit_flag_codes(p.conn, u01["id"])
        assert u01["risk"] >= 40

        u02 = p.conn.execute("SELECT id, flags, risk FROM units WHERE uid='u02'").fetchone()
        u02_flags = json.loads(u02["flags"])
        assert any(f["code"] == "punctuation" and f["level"] == "warning" for f in u02_flags)
        assert "punctuation" in _unit_flag_codes(p.conn, u02["id"])
        assert u02["risk"] > 0

        # 2) XLIFF 1.2 import violating glossary
        xlf = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">\n'
            '  <file original="test" source-language="en" target-language="el" datatype="plaintext">\n'
            '    <body>\n'
            '      <trans-unit id="u03">\n'
            '        <source>Shadowheart speaks softly.</source>\n'
            '        <target>Η Σαντόουχαρτ μιλάει απαλά.</target>\n'
            '      </trans-unit>\n'
            '    </body>\n'
            '  </file>\n'
            '</xliff>\n'
        ).encode("utf-8")
        res_xlf = interchange.import_strings(p, xlf, "batch.xliff", dry_run=False)
        assert res_xlf["updated"] == 1
        u03 = p.conn.execute("SELECT id, flags, risk FROM units WHERE uid='u03'").fetchone()
        assert "glossary" in _unit_flag_codes(p.conn, u03["id"])
        assert u03["risk"] >= 40

        # 3) PO import violating glossary
        po = (
            'msgctxt "u04"\n'
            'msgid "Shadowheart waits outside."\n'
            'msgstr "Η Σαντόουχαρτ περιμένει έξω."\n'
        ).encode("utf-8")
        res_po = interchange.import_strings(p, po, "batch.po", dry_run=False)
        assert res_po["updated"] == 1
        u04 = p.conn.execute("SELECT id, flags, risk FROM units WHERE uid='u04'").fetchone()
        assert "glossary" in _unit_flag_codes(p.conn, u04["id"])
        assert u04["risk"] >= 40

        # With 4 translated units, review_floor(25%) includes flagged imported units instead of returning 101
        floor = risk.review_floor(p.conn, 25)
        assert floor < 101
        assert floor <= u01["risk"]
    finally:
        p.close()


def test_glossary_tristate_keep_original_and_case_sensitive_upsert(tmp_path, isolated_projects):
    p = _seed_bg3_project(tmp_path, isolated_projects)
    try:
        # Initial import with keep_original=1 and case_sensitive=0
        initial_csv = (
            "term,translation,type,keep_original,case_sensitive\n"
            "Baldur's Gate,Πύλη του Μπάλντουρ,location,1,0\n"
        ).encode("utf-8")
        res1 = interchange.import_glossary(p, initial_csv, "g1.csv", target_status="approved", dry_run=False)
        assert res1["created"] == 1
        row = p.conn.execute("SELECT keep_original, case_sensitive FROM glossary WHERE term=?", ("Baldur's Gate",)).fetchone()
        assert row["keep_original"] == 1
        assert row["case_sensitive"] == 0

        # Minimal CSV omitting flag columns must preserve stored flags
        minimal_csv = (
            "term,translation,note\n"
            "Baldur's Gate,Πύλη του Μπάλντουρ,Updated note\n"
        ).encode("utf-8")
        res2 = interchange.import_glossary(p, minimal_csv, "g2.csv", target_status="approved", dry_run=False)
        assert res2["updated"] == 1
        row = p.conn.execute("SELECT keep_original, case_sensitive, note FROM glossary WHERE term=?", ("Baldur's Gate",)).fetchone()
        assert row["keep_original"] == 1
        assert row["case_sensitive"] == 0
        assert row["note"] == "Updated note"

        # Explicit keep_original=0 and case_sensitive=1 must update both stored flags
        update_csv = (
            "term,translation,keep_original,case_sensitive\n"
            "Baldur's Gate,Πύλη του Μπάλντουρ,0,1\n"
        ).encode("utf-8")
        res3 = interchange.import_glossary(p, update_csv, "g3.csv", target_status="approved", dry_run=False)
        assert res3["updated"] == 1
        row = p.conn.execute("SELECT keep_original, case_sensitive FROM glossary WHERE term=?", ("Baldur's Gate",)).fetchone()
        assert row["keep_original"] == 0
        assert row["case_sensitive"] == 1

        # Malformed boolean raises ValueError instead of silently coercing
        bad_csv = b"term,translation,keep_original\nBaldur's Gate,X,maybe\n"
        with pytest.raises(ValueError, match="invalid boolean"):
            interchange.import_glossary(p, bad_csv, "bad.csv")
    finally:
        p.close()

def test_import_strings_punctuation_warning_alone_visible_in_review_floor(tmp_path, isolated_projects):
    src = _make_bg3_xml(
        tmp_path / "en.xml",
        [
            ("u01", "Are you ready?"),
            ("u02", "The gate is open."),
            ("u03", "Follow me."),
            ("u04", "Stay close."),
        ],
    )
    p = Project.create("Punctuation Risk", "bg3", "Greek", "el", source_path=str(src))
    p.import_source()
    try:
        csv_data = (
            "uid,source,target\n"
            "u01,Are you ready?,Είσαι έτοιμος?\n"
            "u02,The gate is open.,Η πύλη είναι ανοιχτή.\n"
            "u03,Follow me.,Ακολούθησέ με.\n"
            "u04,Stay close.,Μείνε κοντά.\n"
        ).encode("utf-8")
        res = interchange.import_strings(p, csv_data, "punc.csv", dry_run=False)
        assert res["updated"] == 4
        u01 = p.conn.execute("SELECT id, flags, risk FROM units WHERE uid='u01'").fetchone()
        assert "punctuation" in _unit_flag_codes(p.conn, u01["id"])
        assert u01["risk"] > 0
        assert risk.review_floor(p.conn, 25) == u01["risk"]
        assert risk.review_floor(p.conn, 25) < 101
    finally:
        p.close()


def test_import_glossary_propagates_sync_and_async_via_api(tmp_path, isolated_projects, client):
    src = _make_bg3_xml(
        tmp_path / "en.xml",
        [
            ("u01", "Shadowheart guards the camp."),
            ("u02", "A Mind Flayer approaches."),
        ],
    )
    p = Project.create("Glossary Prop", "bg3", "Greek", "el", source_path=str(src))
    p.import_source()
    slug = p.slug
    stamp = db.now()
    with db.Tx(p.conn):
        p.conn.execute(
            "UPDATE units SET target=?, status='translated', origin='agent:test', updated_at=? WHERE uid='u01'",
            ("Η Σαντόουχαρτ φυλάει το στρατόπεδο.", stamp),
        )
        p.conn.execute(
            "UPDATE units SET target=?, status='translated', origin='agent:test', updated_at=? WHERE uid='u02'",
            ("Ένας Αρπαχτής Νου πλησιάζει.", stamp),
        )
    try:
        # 1) Direct library call propagates synchronously
        csv_data = "term,translation,type\nShadowheart,Σκιόκαρδη,character\n".encode("utf-8")
        res = interchange.import_glossary(p, csv_data, "terms.csv", target_status="approved", dry_run=False)
        assert res["created"] == 1
        assert res["affected_terms"] == ["Shadowheart"]
        assert res["propagation"]["flagged"] == 1

        u01 = p.conn.execute("SELECT id, flags, risk FROM units WHERE uid='u01'").fetchone()
        assert any(f["code"] == "glossary" for f in json.loads(u01["flags"]))
        assert "glossary" in _unit_flag_codes(p.conn, u01["id"])
        assert u01["risk"] >= 40
        gid1 = p.conn.execute("SELECT id FROM glossary WHERE term='Shadowheart'").fetchone()["id"]
        assert glossary.get_stale_counts(p.conn).get(str(gid1)) == 1

        # Re-importing identical term does not trigger propagation
        res_same = interchange.import_glossary(p, csv_data, "terms.csv", target_status="approved", dry_run=False)
        assert res_same["affected_terms"] == []
        assert "propagation" not in res_same
    finally:
        p.close()

    # 2) HTTP POST /api/p/{slug}/glossary/import schedules coalesced background propagation
    csv_api = "term,translation,type\nMind Flayer,Ξεριζωτής Νου,creature\n".encode("utf-8")
    r_gi = client.post(
        f"/api/p/{slug}/glossary/import",
        headers=_headers(),
        files={"file": ("g2.csv", csv_api, "text/csv")},
        data={"target_status": "proposed", "dry_run": "false"},
    )
    assert r_gi.status_code == 200
    body = r_gi.json()
    assert body["created"] == 1
    assert "propagation_job" in body
    prop_res = _wait_job(client, body["propagation_job"])
    assert prop_res["flagged"] == 1

    # Re-posting identical term returns no propagation_job
    r_same = client.post(
        f"/api/p/{slug}/glossary/import",
        headers=_headers(),
        files={"file": ("g2.csv", csv_api, "text/csv")},
        data={"target_status": "proposed", "dry_run": "false"},
    )
    assert r_same.status_code == 200
    assert "propagation_job" not in r_same.json()

    p2 = Project(isolated_projects / slug)
    try:
        u02 = p2.conn.execute("SELECT id, flags, risk FROM units WHERE uid='u02'").fetchone()
        assert any(f["code"] == "glossary" for f in json.loads(u02["flags"]))
        assert "glossary" in _unit_flag_codes(p2.conn, u02["id"])
        assert u02["risk"] >= 40
        gid2 = p2.conn.execute("SELECT id FROM glossary WHERE term='Mind Flayer'").fetchone()["id"]
        assert glossary.get_stale_counts(p2.conn).get(str(gid2)) == 1
    finally:
        p2.close()


def test_editable_reference_imports_persist_flags_and_risk(tmp_path, isolated_projects):
    # 1) Project.import_reference(as_editable=True)
    bg3_src = _make_bg3_xml(
        tmp_path / "en_ref.xml",
        [
            ("r1", "Shadowheart is here."),
            ("r2", "Will you stay?"),
        ],
    )
    bg3_ref = _make_bg3_xml(
        tmp_path / "el_ref.xml",
        [
            ("r1", "Η Σαντόουχαρτ είναι εδώ."),
            ("r2", "Θα μείνεις?"),
        ],
    )
    p = Project.create("Ref QA BG3", "bg3", "Greek", "el", source_path=str(bg3_src))
    p.import_source()
    try:
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, case_sensitive, keep_original, origin, updated_at) "
                "VALUES ('Shadowheart', 'Σκιόκαρδη', 'character', 'approved', 1, 0, 'human', ?)",
                (db.now(),),
            )
        res = p.import_reference(str(bg3_ref), as_editable=True)
        assert res["editable_imported"] == 2

        r1 = p.conn.execute("SELECT id, flags, risk FROM units WHERE uid='r1'").fetchone()
        assert "glossary" in _unit_flag_codes(p.conn, r1["id"])
        assert r1["risk"] >= 40

        r2 = p.conn.execute("SELECT id, flags, risk FROM units WHERE uid='r2'").fetchone()
        assert "punctuation" in _unit_flag_codes(p.conn, r2["id"])
        assert r2["risk"] > 0
        assert risk.review_floor(p.conn, 50) < 101
    finally:
        p.close()

    # 2) gamefolder.import_reference_resources(as_editable=True)
    game_dir = tmp_path / "demo_ref_resources"
    game_dir.mkdir()
    (game_dir / "en.csv").write_text(
        "key,en\nK1,Shadowheart is here.\nK2,Will you stay?\n",
        encoding="utf-8",
    )
    (game_dir / "el.csv").write_text(
        "key,el\nK1,Η Σαντόουχαρτ είναι εδώ.\nK2,Θα μείνεις?\n",
        encoding="utf-8",
    )
    res_gen = gamefolder.create_project(
        name="Ref QA Generic",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "id": "r01",
            "path": "en.csv",
            "format": "csv",
            "options": {"delimiter": ",", "quoting": True, "header": True, "key_col": 0, "text_col": 1},
            "language": "en",
            "install": "replace",
            "strings": 2,
        }],
        title="Ref QA Generic",
        engine={"name": "Custom"},
        source_lang="en",
    )
    p_gen = Project(isolated_projects / res_gen["slug"])
    try:
        with db.Tx(p_gen.conn):
            p_gen.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, case_sensitive, keep_original, origin, updated_at) "
                "VALUES ('Shadowheart', 'Σκιόκαρδη', 'character', 'approved', 1, 0, 'human', ?)",
                (db.now(),),
            )
        ref_res = gamefolder.import_reference_resources(
            p_gen,
            str(game_dir),
            [{
                "path": "el.csv",
                "format": "csv",
                "options": {"delimiter": ",", "quoting": True, "header": True, "key_col": 0, "text_col": 1},
                "language": "el",
            }],
            as_editable=True,
        )
        assert ref_res["editable_imported"] == 2

        k1 = p_gen.conn.execute("SELECT id, flags, risk FROM units WHERE uid='r01:K1'").fetchone()
        assert "glossary" in _unit_flag_codes(p_gen.conn, k1["id"])
        assert k1["risk"] >= 40

        k2 = p_gen.conn.execute("SELECT id, flags, risk FROM units WHERE uid='r01:K2'").fetchone()
        assert "punctuation" in _unit_flag_codes(p_gen.conn, k2["id"])
        assert k2["risk"] > 0
        assert risk.review_floor(p_gen.conn, 50) < 101
    finally:
        p_gen.close()


# ---- Lossless Plurals, CSV Formula Unescaping & Non-English Source Language Tags --------------

def _seed_russian_plural_po_project(tmp_path: Path, isolated_projects: Path) -> Project:
    from localie import formats

    game_dir = tmp_path / "ru_game"
    loc = game_dir / "locale"
    loc.mkdir(parents=True, exist_ok=True)
    po_bytes = (
        'msgid ""\n'
        'msgstr ""\n'
        '"Content-Type: text/plain; charset=UTF-8\\n"\n'
        '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
        'msgid "Start"\n'
        'msgstr ""\n\n'
        'msgid "%d iron sword"\n'
        'msgid_plural "%d iron swords"\n'
        'msgstr[0] ""\n'
        'msgstr[1] ""\n'
    ).encode("utf-8")
    rel = "locale/en.po"
    (game_dir / rel).write_bytes(po_bytes)
    opts = formats.get("po").detect(po_bytes, rel, "en")
    created = gamefolder.create_project(
        name="Russian Plurals",
        target_lang="Russian",
        target_code="ru",
        game_dir=str(game_dir),
        resources=[{
            "id": "r00",
            "path": rel,
            "format": "po",
            "options": opts,
            "language": "en",
            "install": "replace",
            "strings": 2,
        }],
        title="Russian Plurals",
        engine={"id": "custom"},
        source_lang="en",
    )
    p = Project(isolated_projects / created["slug"])
    initial_forms = {
        "one": "%d железный меч",
        "few": "%d железных меча",
        "many": "%d железных мечей",
        "other": "%d железного меча",
    }
    stamp = db.now()
    with db.Tx(p.conn):
        p.conn.execute(
            "UPDATE units SET target=?, status='translated', origin='human', updated_at=? WHERE source='Start'",
            ("Начать", stamp),
        )
        p.conn.execute(
            "UPDATE units SET target=?, plural_forms=?, status='translated', origin='human', note='Weapon plural', updated_at=? "
            "WHERE source='%d iron sword'",
            (initial_forms["one"], json.dumps(initial_forms, ensure_ascii=False), stamp),
        )
    return p


@pytest.mark.parametrize("fmt", ["csv", "xliff", "tmx", "po"])
def test_russian_plurals_lossless_roundtrip_across_all_formats(tmp_path, isolated_projects, fmt):
    p = _seed_russian_plural_po_project(tmp_path, isolated_projects)
    try:
        plural_uid = p.conn.execute("SELECT uid FROM units WHERE source='%d iron sword'").fetchone()["uid"]
        exported, fname, _, count = interchange.export_strings(p, fmt, "active")
        assert count == 2
        text = exported.decode("utf-8")

        # Verify format-specific plural structures are emitted
        if fmt == "csv":
            rows = list(csv.DictReader(io.StringIO(text)))
            assert "source_plural" in rows[0]
            for cat in ("one", "few", "many", "other"):
                assert f"target_{cat}" in rows[0]
        elif fmt == "xliff":
            assert 'restype="x-gettext-plurals"' in text
            for cat in ("one", "few", "many", "other"):
                assert f'resname="{cat}"' in text
        elif fmt == "tmx":
            assert '<prop type="x-source-plural">%d iron swords</prop>' in text
            for cat in ("one", "few", "many", "other"):
                assert f'<prop type="x-plural-category">{cat}</prop>' in text
        elif fmt == "po":
            assert 'msgid_plural "%d iron swords"' in text

        # Edit every Russian plural category in the exported file and re-import
        updated_forms = {
            "one": "%d стальной меч",
            "few": "%d стальных меча",
            "many": "%d стальных мечей",
            "other": "%d стального меча",
        }
        edited = (
            text.replace("%d железный меч", updated_forms["one"])
            .replace("%d железных меча", updated_forms["few"])
            .replace("%d железных мечей", updated_forms["many"])
            .replace("%d железного меча", updated_forms["other"])
        ).encode("utf-8")

        res = interchange.import_strings(p, edited, fname, dry_run=False, conflict_mode="overwrite_all")
        assert res["invalid"] == 0, res["errors"]
        assert res["updated"] == 1

        row = p.conn.execute("SELECT target, plural_forms FROM units WHERE uid=?", (plural_uid,)).fetchone()
        assert row["target"] == updated_forms["one"]
        assert json.loads(row["plural_forms"]) == updated_forms

        # Verify build.collect_texts emits exact updated plural forms with zero stale categories
        texts, _ = builder.collect_texts(p)
        assert texts[plural_uid] == updated_forms

        # Streaming export with page_size=1 must be byte-identical to export_strings
        expected2, _, _, _ = interchange.export_strings(p, fmt, "active")
        chunks, _, _ = interchange.stream_strings(p, fmt, "active", page_size=1)
        assert b"".join(chunks) == expected2
    finally:
        p.close()


def test_flat_csv_and_xliff_reject_partial_non_plural_update_for_plural_unit(tmp_path, isolated_projects):
    p = _seed_russian_plural_po_project(tmp_path, isolated_projects)
    try:
        plural_uid = p.conn.execute("SELECT uid FROM units WHERE source='%d iron sword'").fetchone()["uid"]
        before = p.conn.execute("SELECT target, plural_forms FROM units WHERE uid=?", (plural_uid,)).fetchone()

        # Flat CSV omitting target_* plural columns
        flat_csv = (
            "uid,source,target\n"
            f"{plural_uid},%d iron sword,%d новый меч\n"
        ).encode("utf-8")
        res_csv = interchange.import_strings(p, flat_csv, "flat.csv", dry_run=False, conflict_mode="overwrite_all")
        assert res_csv["updated"] == 0
        assert res_csv["invalid"] == 1
        assert res_csv["errors"] and "plural" in res_csv["errors"][0]["errors"][0].lower()

        # Flat XLIFF <trans-unit> without <group restype="x-gettext-plurals">
        flat_xliff = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">\n'
            '  <file original="test" source-language="en" target-language="ru" datatype="plaintext">\n'
            '    <body>\n'
            f'      <trans-unit id="{plural_uid}">\n'
            '        <source>%d iron sword</source>\n'
            '        <target>%d новый меч</target>\n'
            '      </trans-unit>\n'
            '    </body>\n'
            '  </file>\n'
            '</xliff>\n'
        ).encode("utf-8")
        res_xlf = interchange.import_strings(p, flat_xliff, "flat.xliff", dry_run=False, conflict_mode="overwrite_all")
        assert res_xlf["updated"] == 0
        assert res_xlf["invalid"] == 1
        assert res_xlf["errors"] and "plural" in res_xlf["errors"][0]["errors"][0].lower()

        # DB remained completely untouched (no mixed stale plural_forms)
        after = p.conn.execute("SELECT target, plural_forms FROM units WHERE uid=?", (plural_uid,)).fetchone()
        assert after["target"] == before["target"]
        assert after["plural_forms"] == before["plural_forms"]
    finally:
        p.close()


def test_plural_import_runs_stored_as_validation(tmp_path, isolated_projects, monkeypatch):
    p = _seed_russian_plural_po_project(tmp_path, isolated_projects)
    try:
        plural_uid = p.conn.execute("SELECT uid FROM units WHERE source='%d iron sword'").fetchone()["uid"]
        before = p.conn.execute("SELECT target, plural_forms FROM units WHERE uid=?", (plural_uid,)).fetchone()

        calls: list[dict] = []
        real_stored_as = p.adapter.stored_as

        def spy_stored_as(texts):
            calls.append(dict(texts))
            out = real_stored_as(texts)
            for uid, val in texts.items():
                if isinstance(val, dict) and any("BAD_FORM" in v for v in val.values()):
                    out[uid] = None
            return out

        monkeypatch.setattr(p.adapter, "stored_as", spy_stored_as)

        csv_bytes, fname, _, _ = interchange.export_strings(p, "csv", "active")
        bad_csv = csv_bytes.decode("utf-8").replace("%d железных мечей", "%d BAD_FORM мечей").encode("utf-8")

        res = interchange.import_strings(p, bad_csv, fname, dry_run=False, conflict_mode="overwrite_all")
        assert res["updated"] == 0
        assert res["invalid"] == 1
        assert res["errors"] and "file format cannot hold" in res["errors"][0]["errors"][0]
        # Verify stored_as was called once with the completed plural dict
        assert len(calls) == 1
        assert plural_uid in calls[0]
        assert isinstance(calls[0][plural_uid], dict)
        assert set(calls[0][plural_uid].keys()) == {"one", "few", "many", "other"}

        after = p.conn.execute("SELECT target, plural_forms FROM units WHERE uid=?", (plural_uid,)).fetchone()
        assert after["target"] == before["target"]
        assert after["plural_forms"] == before["plural_forms"]
    finally:
        p.close()


def test_csv_and_tsv_reversible_formula_escaping_for_strings_and_glossary(tmp_path, isolated_projects):
    formula_strings = [
        ("u01", "- Hello!", "- Γεια σου!"),
        ("u02", "+5 HP", "+5 Ζωή"),
        ("u03", "=SUM(A1:A2)", "=ΑΘΡΟΙΣΜΑ(A1:A2)"),
        ("u04", "@mention", "@αναφορά"),
        ("u05", "'- already quoted dash", "'- ήδη με απόστροφο"),
        ("u06", "'+ already quoted plus", "'+ ήδη με συν"),
        ("u07", "'Tis a fine day", "'Όμορφη μέρα"),
    ]
    src = _make_bg3_xml(tmp_path / "en.xml", [(uid, s) for uid, s, _ in formula_strings])
    p = Project.create("Formula Roundtrip", "bg3", "Greek", "el", source_path=str(src))
    try:
        p.import_source()
        stamp = db.now()
        with db.Tx(p.conn):
            for uid, _, tgt in formula_strings:
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', updated_at=? WHERE uid=?",
                    (tgt, stamp, uid),
                )

        csv_bytes, _, _, count = interchange.export_strings(p, "csv", "active")
        assert count == len(formula_strings)

        # Raw exported CSV must still protect spreadsheets against formula execution
        raw_rows = {r["uid"]: r for r in csv.DictReader(io.StringIO(csv_bytes.decode("utf-8")))}
        assert raw_rows["u01"]["target"] == "'- Γεια σου!"
        assert raw_rows["u02"]["target"] == "'+5 Ζωή"
        assert raw_rows["u03"]["target"] == "'=ΑΘΡΟΙΣΜΑ(A1:A2)"
        assert raw_rows["u04"]["target"] == "'@αναφορά"
        assert raw_rows["u05"]["target"] == "''- ήδη με απόστροφο"
        assert raw_rows["u06"]["target"] == "''+ ήδη με συν"
        assert raw_rows["u07"]["target"] == "'Όμορφη μέρα"

        # Parsing & re-importing restores exact byte-identical strings
        _, parsed = interchange.parse_string_import(p, csv_bytes, "export.csv")
        by_uid = {r["uid"]: r for r in parsed}
        for uid, orig_src, orig_tgt in formula_strings:
            assert by_uid[uid]["source"] == orig_src
            assert by_uid[uid]["target"] == orig_tgt

        # Clear targets and re-import to verify DB stores exact original text
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target=NULL, status='new'")
        res = interchange.import_strings(p, csv_bytes, "export.csv", dry_run=False)
        assert res["updated"] == len(formula_strings)
        for uid, _, orig_tgt in formula_strings:
            got = p.conn.execute("SELECT target FROM units WHERE uid=?", (uid,)).fetchone()["target"]
            assert got == orig_tgt

        # Glossary CSV and TSV round-trip with formula-prefixed terms and translations
        glossary_items = [
            ("- Dash Term", "- Όρος παύλας"),
            ("+5 HP", "+5 Ζωή"),
            ("=Equal", "=Ίσον"),
            ("@Tag", "@Ετικέτα"),
            ("'- Quoted Dash", "'- Απόστροφος παύλα"),
            ("'+ Quoted Plus", "'+ Απόστροφος συν"),
            ("'Tis", "'Είναι"),
        ]
        with db.Tx(p.conn):
            for term, tr in glossary_items:
                p.conn.execute(
                    "INSERT INTO glossary(term, translation, type, status, updated_at) VALUES (?,?,?,?,?)",
                    (term, tr, "item", "approved", stamp),
                )

        for gfmt in ("csv", "tsv"):
            g_bytes, g_name, _, g_count = interchange.export_glossary(p, gfmt)
            assert g_count == len(glossary_items)
            with db.Tx(p.conn):
                p.conn.execute("DELETE FROM glossary")
            g_res = interchange.import_glossary(p, g_bytes, g_name, target_status="approved", dry_run=False, propagate=False)
            assert g_res["created"] == len(glossary_items)
            rows = {r["term"]: r["translation"] for r in p.conn.execute("SELECT term, translation FROM glossary")}
            assert rows == dict(glossary_items)
    finally:
        p.close()


@pytest.mark.parametrize(
    "src_code,expected_tag,src_text,tgt_text",
    [
        ("ja", "ja", "冒険が始まる。", "Η περιπέτεια ξεκινά."),
        ("ru", "ru", "Приключение начинается.", "Η περιπέτεια ξεκινά."),
        ("zh-hans", "zh-hans", "冒险开始了。", "Η περιπέτεια ξεκινά."),
        ("es-419", "es-419", "La aventura comienza.", "Η περιπέτεια ξεκινά."),
    ],
)
def test_non_english_source_projects_emit_bcp47_and_match_tmx(
    tmp_path, isolated_projects, src_code, expected_tag, src_text, tgt_text
):
    game_dir = tmp_path / f"game_{src_code}"
    game_dir.mkdir()
    (game_dir / "strings.csv").write_text(f"key,{src_code}\nk1,{src_text}\n", encoding="utf-8")
    created = gamefolder.create_project(
        name=f"Game {src_code}",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "id": "r01",
            "path": "strings.csv",
            "format": "csv",
            "options": {"delimiter": ",", "quoting": True, "header": True, "key_col": 0, "text_col": 1},
            "language": src_code,
            "install": "replace",
            "strings": 1,
        }],
        title=f"Game {src_code}",
        engine={"id": "custom"},
        source_lang=src_code,
    )
    p = Project(isolated_projects / created["slug"])
    try:
        # Confirm gamefolder.create_project stored the full English name in config
        assert p.config["source_lang"] != expected_tag

        # XLIFF header uses resolved BCP-47 tag
        xlf_bytes, _, _, _ = interchange.export_strings(p, "xliff", "active")
        xlf_root = ET.fromstring(xlf_bytes.decode("utf-8"))
        ns = {"x": "urn:oasis:names:tc:xliff:document:1.2"}
        assert xlf_root.find("x:file", ns).attrib["source-language"] == expected_tag

        # TBX header and langSet use resolved BCP-47 tag
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, updated_at) VALUES (?,?,?,?,?)",
                (src_text, tgt_text, "item", "approved", db.now()),
            )
        tbx_bytes, _, _, _ = interchange.export_glossary(p, "tbx")
        tbx_text = tbx_bytes.decode("utf-8")
        assert f'<martif type="TBX" xml:lang="{expected_tag}">' in tbx_text
        assert f'<langSet xml:lang="{expected_tag}">' in tbx_text

        # TMX export uses resolved BCP-47 tag and TMX import matches 100% of segments
        tmx_bytes, _, _, _ = interchange.export_strings(p, "tmx", "active")
        tmx_root = ET.fromstring(tmx_bytes.decode("utf-8"))
        assert tmx_root.find("header").attrib["srclang"] == expected_tag

        incoming_tmx = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<tmx version="1.4">\n'
            f'  <header srclang="{expected_tag}" datatype="plaintext"/>\n'
            '  <body>\n'
            '    <tu tuid="r01:k1">\n'
            f'      <tuv xml:lang="{expected_tag}"><seg>{src_text}</seg></tuv>\n'
            f'      <tuv xml:lang="el"><seg>{tgt_text}</seg></tuv>\n'
            '    </tu>\n'
            '  </body>\n'
            '</tmx>\n'
        ).encode("utf-8")
        res = interchange.import_strings(p, incoming_tmx, "mem.tmx", dry_run=False)
        assert res["total"] == 1
        assert res["matched"] == 1
        assert res["updated"] == 1
        assert p.conn.execute("SELECT target FROM units WHERE uid='r01:k1'").fetchone()["target"] == tgt_text
    finally:
        p.close()


# ---- Symmetric CSV Formula Round-trip, Kept-Original QA, PO Plural stored_as, Full Metadata ----

def test_csv_formula_and_apostrophe_roundtrip_strings_and_glossary(tmp_path, isolated_projects):
    src = _make_bg3_xml(
        tmp_path / "en.xml",
        [
            ("d1", "- Wait!"),
            ("d2", "'- Keep literal apostrophe-dash"),
            ("d3", "''- Keep double apostrophe-dash"),
            ("d4", "'Tis a fine day."),
            ("d5", "+10 Gold"),
        ],
    )
    p = Project.create("CSV Formula Roundtrip", "bg3", "Greek", "el", source_path=str(src))
    p.import_source()
    try:
        stamp = db.now()
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET status='new' WHERE status='skip'")
            p.conn.execute(
                "UPDATE units SET target=?, note=?, status='translated', updated_at=? WHERE uid='d1'",
                ("- Περίμενε!", "-note", stamp),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', updated_at=? WHERE uid='d2'",
                ("'- Περίμενε!", stamp),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', updated_at=? WHERE uid='d3'",
                ("''- Περίμενε!", stamp),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', updated_at=? WHERE uid='d4'",
                ("'Ναι, καλή μέρα.", stamp),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', updated_at=? WHERE uid='d5'",
                ("+10 Χρυσός", stamp),
            )

        # Exported CSV stays formula-safe for spreadsheet tools
        csv_bytes, _, _, count = interchange.export_strings(p, "csv", "active")
        assert count == 5
        rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8"))))
        by_uid = {r["uid"]: r for r in rows}
        assert by_uid["d1"]["source"] == "'- Wait!"
        assert by_uid["d1"]["target"] == "'- Περίμενε!"
        assert by_uid["d1"]["note"] == "'-note"
        assert by_uid["d2"]["source"] == "''- Keep literal apostrophe-dash"
        assert by_uid["d2"]["target"] == "''- Περίμενε!"
        assert by_uid["d3"]["target"] == "'''- Περίμενε!"
        assert by_uid["d4"]["source"] == "'Tis a fine day."
        assert by_uid["d4"]["target"] == "'Ναι, καλή μέρα."
        assert by_uid["d5"]["target"] == "'+10 Χρυσός"

        # Re-importing the untouched CSV produces zero updates and preserves exact text
        fmt, parsed = interchange.parse_string_import(p, csv_bytes, "export.csv")
        assert fmt == "csv"
        parsed_by_uid = {r["uid"]: r for r in parsed}
        assert parsed_by_uid["d1"]["target"] == "- Περίμενε!"
        assert parsed_by_uid["d1"]["note"] == "-note"
        assert parsed_by_uid["d2"]["target"] == "'- Περίμενε!"
        assert parsed_by_uid["d3"]["target"] == "''- Περίμενε!"
        assert parsed_by_uid["d4"]["target"] == "'Ναι, καλή μέρα."
        assert parsed_by_uid["d5"]["target"] == "+10 Χρυσός"

        dry = interchange.import_strings(p, csv_bytes, "export.csv", dry_run=True)
        assert dry["updated"] == 0
        assert dry["unchanged"] == 5

        # Single-row round-trip check specifically for '- Περίμενε!'
        one_row = (
            "uid,source,target\n"
            f"d1,{by_uid['d1']['source']},{by_uid['d1']['target']}\n"
        ).encode("utf-8")
        dry_one = interchange.import_strings(p, one_row, "one.csv", dry_run=True)
        assert dry_one["updated"] == 0
        assert dry_one["unchanged"] == 1

        # Glossary CSV & TSV round-trip with formula prefixes and literal apostrophe prefixes
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, gender, status, sense, note, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("+1 Sword", "+1 Σπαθί", "item", "", "approved", "-bonus", "=formula-note", stamp),
            )
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, gender, status, sense, note, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("'-1 Curse", "'-1 Κατάρα", "item", "", "approved", "", "'Tis fine", stamp),
            )

        for gfmt, delim in (("csv", ","), ("tsv", "\t")):
            g_bytes, _, _, g_count = interchange.export_glossary(p, gfmt)
            assert g_count == 2
            g_raw_rows = list(csv.DictReader(io.StringIO(g_bytes.decode("utf-8")), delimiter=delim))
            g_raw = {r["term"]: r for r in g_raw_rows}
            assert "'+1 Sword" in g_raw
            assert "''-1 Curse" in g_raw

            parsed_g = interchange._parse_glossary_delimited(g_bytes, delim, "el", "Greek")
            by_term = {item["term"]: item for item in parsed_g}
            assert "+1 Sword" in by_term
            assert by_term["+1 Sword"]["translation"] == "+1 Σπαθί"
            assert by_term["+1 Sword"]["sense"] == "-bonus"
            assert by_term["+1 Sword"]["note"] == "=formula-note"
            assert "'-1 Curse" in by_term
            assert by_term["'-1 Curse"]["translation"] == "'-1 Κατάρα"
            assert by_term["'-1 Curse"]["note"] == "'Tis fine"
    finally:
        p.close()


def test_kept_original_downgraded_to_warning_in_import_strings_and_editable_reference(tmp_path, isolated_projects):
    src = _make_bg3_xml(
        tmp_path / "en_kept.xml",
        [
            ("k1", "Ignis!"),
            ("k2", "Baldur's Gate is waiting for you."),
        ],
    )
    p = Project.create("Kept Original QA", "bg3", "Greek", "el", source_path=str(src))
    p.import_source()
    try:
        # 1) import_strings accepts kept-original with invalid=0 and a 'kept' warning
        csv_data = (
            "uid,source,target\n"
            "k2,Baldur's Gate is waiting for you.,Baldur's Gate is waiting for you.\n"
        ).encode("utf-8")
        dry = interchange.import_strings(p, csv_data, "kept.csv", dry_run=True)
        assert dry["invalid"] == 0
        assert dry["updated"] == 1
        assert dry["preview"][0]["action"] == "update"
        assert any("left unchanged" in w for w in dry["preview"][0].get("warnings", []))

        applied = interchange.import_strings(p, csv_data, "kept.csv", dry_run=False)
        assert applied["invalid"] == 0
        assert applied["updated"] == 1
        row = p.conn.execute("SELECT id, target, flags FROM units WHERE uid='k2'").fetchone()
        assert row["target"] == "Baldur's Gate is waiting for you."
        flags = json.loads(row["flags"])
        assert any(f["code"] == "kept" and f["level"] == "warning" for f in flags)
        assert not any(f["code"] == "untranslated" for f in flags)

        # 2) apply_editable_reference(as_editable=True) also applies kept-original row with 'kept' warning
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target=NULL, status='new', flags=NULL WHERE uid='k2'")
        rows_map = {
            r["uid"]: r
            for r in p.conn.execute("SELECT id, uid, source, status, kind FROM units").fetchall()
        }
        matched, editable = interchange.apply_editable_reference(
            p,
            {"k2": "Baldur's Gate is waiting for you."},
            rows_map,
            as_editable=True,
        )
        assert matched == 1
        assert editable == 1
        row2 = p.conn.execute("SELECT target, status, flags FROM units WHERE uid='k2'").fetchone()
        assert row2["target"] == "Baldur's Gate is waiting for you."
        assert row2["status"] == "translated"
        flags2 = json.loads(row2["flags"])
        assert any(f["code"] == "kept" and f["level"] == "warning" for f in flags2)
    finally:
        p.close()


def test_po_plural_import_runs_adapter_stored_as_check(tmp_path, isolated_projects, monkeypatch):
    game_dir = tmp_path / "po_plural_game"
    game_dir.mkdir()
    po_src = (
        'msgid ""\n'
        'msgstr ""\n'
        '"Content-Type: text/plain; charset=UTF-8\\n"\n'
        '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
        'msgctxt "apple"\n'
        'msgid "%d apple"\n'
        'msgid_plural "%d apples"\n'
        'msgstr[0] ""\n'
        'msgstr[1] ""\n'
    )
    (game_dir / "messages.po").write_text(po_src, encoding="utf-8")
    res_gen = gamefolder.create_project(
        name="PO Plural StoredAs",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "id": "r01",
            "path": "messages.po",
            "format": "po",
            "options": {},
            "language": "en",
            "install": "replace",
            "strings": 1,
        }],
        title="PO Plural StoredAs",
        engine={"name": "Custom"},
        source_lang="en",
    )
    p = Project(isolated_projects / res_gen["slug"])
    try:
        unit_uid = p.conn.execute("SELECT uid FROM units").fetchone()["uid"]
        plural_po = (
            'msgid ""\n'
            'msgstr ""\n'
            '"Content-Type: text/plain; charset=UTF-8\\n"\n'
            '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
            f'msgctxt "{unit_uid}"\n'
            'msgid "%d apple"\n'
            'msgid_plural "%d apples"\n'
            'msgstr[0] "%d μήλο"\n'
            'msgstr[1] "%d μήλα"\n'
        ).encode("utf-8")

        calls: list[dict] = []
        real_stored_as = p.adapter.stored_as

        def spy_stored_as(texts):
            calls.append(dict(texts))
            return {uid: None for uid in texts}

        monkeypatch.setattr(p.adapter, "stored_as", spy_stored_as)
        bad_res = interchange.import_strings(p, plural_po, "plurals.po", dry_run=True)
        assert len(calls) == 1
        assert isinstance(calls[0][unit_uid], dict)
        assert calls[0][unit_uid] == {"one": "%d μήλο", "other": "%d μήλα"}
        assert bad_res["invalid"] == 1
        assert bad_res["updated"] == 0

        # With real stored_as, valid Greek plural forms pass cleanly
        monkeypatch.setattr(p.adapter, "stored_as", real_stored_as)
        ok_res = interchange.import_strings(p, plural_po, "plurals.po", dry_run=False)
        assert ok_res["invalid"] == 0
        assert ok_res["updated"] == 1
    finally:
        p.close()


def test_export_metadata_speaker_context_flags_across_all_formats_and_readonly_reimport(tmp_path, isolated_projects):
    p = _seed_bg3_project(tmp_path, isolated_projects)
    try:
        flag_payload = [
            {"level": "warning", "code": "glossary", "msg": "expected Σκιόκαρδη"},
            {"level": "error", "code": "placeholder", "msg": "missing [1]"},
        ]
        stamp = db.now()
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET speaker=?, context=?, flags=?, note=?, updated_at=? WHERE uid='h003'",
                ("Astarion", "Camp dialogue; Act 1", json.dumps(flag_payload, ensure_ascii=False), None, stamp),
            )
            p.conn.execute(
                "UPDATE units SET speaker=?, context=? WHERE uid='h001'",
                ("Narrator", "Opening narration"),
            )

        # 1) CSV scope='flagged' includes speaker, context, flags after tags
        csv_bytes, _, _, csv_count = interchange.export_strings(p, "csv", "flagged")
        assert csv_count == 1
        csv_rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8"))))
        assert list(csv_rows[0].keys()) == ["uid", "source", "target", "status", "note", "tags", "speaker", "context", "flags"]
        assert csv_rows[0]["uid"] == "h003"
        assert csv_rows[0]["speaker"] == "Astarion"
        assert csv_rows[0]["context"] == "Camp dialogue; Act 1"
        assert "[warning:glossary] expected Σκιόκαρδη" in csv_rows[0]["flags"]
        assert "[error:placeholder] missing [1]" in csv_rows[0]["flags"]

        # 2) XLIFF 1.2 scope='flagged' includes speaker, context, qa notes, and re-import does not copy them to units.note
        xlf_bytes, _, _, xlf_count = interchange.export_strings(p, "xliff", "flagged")
        assert xlf_count == 1
        root = ET.fromstring(xlf_bytes.decode("utf-8"))
        ns = {"x": "urn:oasis:names:tc:xliff:document:1.2"}
        tu = root.find(".//x:trans-unit", ns)
        assert tu.find("x:note[@from='speaker']", ns).text == "Astarion"
        assert tu.find("x:note[@from='context']", ns).text == "Camp dialogue; Act 1"
        qa_note = tu.find("x:note[@from='qa']", ns).text
        assert "[warning:glossary] expected Σκιόκαρδη" in qa_note
        assert "[error:placeholder] missing [1]" in qa_note

        xlf_edited = xlf_bytes.decode("utf-8").replace(
            "Πάτα &lt;i&gt;Enter&lt;/i&gt; για συνέχεια.",
            "Πατήστε &lt;i&gt;Enter&lt;/i&gt; για συνέχεια.",
        ).encode("utf-8")
        xlf_res = interchange.import_strings(p, xlf_edited, "flagged.xliff", dry_run=False)
        assert xlf_res["updated"] == 1
        h003_after_xlf = p.conn.execute("SELECT target, note, speaker, context FROM units WHERE uid='h003'").fetchone()
        assert h003_after_xlf["target"] == "Πατήστε <i>Enter</i> για συνέχεια."
        assert h003_after_xlf["note"] is None
        assert h003_after_xlf["speaker"] == "Astarion"
        assert h003_after_xlf["context"] == "Camp dialogue; Act 1"

        # Restore flags on h003 so scope='flagged' exports it again for PO and TMX
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET flags=? WHERE uid='h003'",
                (json.dumps(flag_payload, ensure_ascii=False),),
            )

        # 3) PO scope='flagged' includes speaker, context, qa comments, and re-import does not copy them to units.note
        po_bytes, _, _, po_count = interchange.export_strings(p, "po", "flagged")
        assert po_count == 1
        po_text = po_bytes.decode("utf-8")
        assert "#. speaker: Astarion" in po_text
        assert "#. context: Camp dialogue; Act 1" in po_text
        assert "#. qa: [warning:glossary] expected Σκιόκαρδη" in po_text
        assert "#. qa: [error:placeholder] missing [1]" in po_text

        po_edited = po_text.replace(
            'msgstr "Πατήστε <i>Enter</i> για συνέχεια."',
            'msgstr "Πάτησε <i>Enter</i> για συνέχεια."',
        ).encode("utf-8")
        po_res = interchange.import_strings(p, po_edited, "flagged.po", dry_run=False)
        assert po_res["updated"] == 1
        h003_after_po = p.conn.execute("SELECT target, note, speaker, context FROM units WHERE uid='h003'").fetchone()
        assert h003_after_po["target"] == "Πάτησε <i>Enter</i> για συνέχεια."
        assert h003_after_po["note"] is None
        assert h003_after_po["speaker"] == "Astarion"
        assert h003_after_po["context"] == "Camp dialogue; Act 1"

        # Restore flags on h003 for TMX check
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET flags=? WHERE uid='h003'",
                (json.dumps(flag_payload, ensure_ascii=False),),
            )

        # 4) TMX scope='flagged' includes x-speaker, x-context, x-qa props, and parse_tmx leaves note empty
        tmx_bytes, _, _, tmx_count = interchange.export_strings(p, "tmx", "flagged")
        assert tmx_count == 1
        tmx_root = ET.fromstring(tmx_bytes.decode("utf-8"))
        tu_tmx = tmx_root.find(".//tu")
        props = {el.attrib.get("type"): el.text for el in tu_tmx.findall("prop")}
        assert props["x-speaker"] == "Astarion"
        assert props["x-context"] == "Camp dialogue; Act 1"
        assert "[warning:glossary] expected Σκιόκαρδη" in props["x-qa"]
        assert "[error:placeholder] missing [1]" in props["x-qa"]
        tmx_recs = interchange.parse_tmx(tmx_bytes, "en", "el")
        assert len(tmx_recs) == 1
        assert tmx_recs[0]["note"] == ""
    finally:
        p.close()
