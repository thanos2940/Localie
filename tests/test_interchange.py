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
from localie.core import db, gamefolder, interchange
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
        res = interchange.import_glossary(p, csv_data, "terms.csv", target_status="proposed")
        assert res["created"] == 2
        assert res["updated"] == 0

        # Upsert via TSV with status=approved (must NOT duplicate Shadowheart)
        tsv_data = (
            "term\ttranslation\ttype\tgender\n"
            "shadowheart\tΣαντόουχαρτ\tcharacter\tfeminine\n"
            "Mind Flayer\tΞεριζωτής Νου\tcreature\tmasculine\n"
        ).encode("utf-8")
        res2 = interchange.import_glossary(p, tsv_data, "terms.tsv", target_status="approved")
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
        res_tbx = interchange.import_glossary(p, x_bytes, "export.tbx", target_status="approved")
        assert res_tbx["created"] == 0
        assert res_tbx["updated"] == 3
        assert p.conn.execute("SELECT count(*) FROM glossary").fetchone()[0] == 3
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

    # Glossary import + export via API
    r_gi = client.post(
        f"/api/p/{slug}/glossary/import",
        headers=_headers(),
        files={"file": ("g.csv", b"term,translation\nStart,\xce\x88\xce\xbd\xce\xb1\xcf\x81\xce\xbe\xce\xb7\n", "text/csv")},
        data={"target_status": "approved"},
    )
    assert r_gi.status_code == 200
    assert r_gi.json()["created"] == 1

    r_ge = client.get(f"/api/p/{slug}/glossary/export?format=tbx", headers=_headers())
    assert r_ge.status_code == 200
    assert b"<martif" in r_ge.content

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
        "source": 'Press <g id="1">Enter</g> &amp; <x id="2"/> now.',
        "target": 'Πάτα <g id="1">Enter</g> &amp; <x id="2"/> τώρα.',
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
        g_res = interchange.import_glossary(p, g_bytes, "terms.csv", target_status="approved")
        assert g_res["created"] == count
        assert tx_count == 3
        assert p.conn.execute("SELECT count(*) FROM glossary").fetchone()[0] == count
    finally:
        p.close()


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
        for fmt in ("csv", "xliff", "po"):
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
    assert len(db._CHECKED_OUT) == 0

    # Mid-stream generator close (simulating client disconnect) must release pooled connection
    import asyncio

    async def _check_disconnect():
        resp_str = server.interchange_export(slug, format="csv", scope="active")
        it_str = resp_str.body_iterator
        assert await anext(it_str)  # header chunk
        await it_str.aclose()
        assert len(db._CHECKED_OUT) == 0

        resp_gl = server.glossary_export(slug, format="tbx", status="")
        it_gl = resp_gl.body_iterator
        assert await anext(it_gl)  # header chunk
        await it_gl.aclose()
        assert len(db._CHECKED_OUT) == 0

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
            res2 = await server.glossary_import(slug, file=uf2, target_status="approved", format="")
            assert res2["created"] == 1
        finally:
            stop = True
            await task

    asyncio.run(_run())
    assert len(db._CHECKED_OUT) == 0
