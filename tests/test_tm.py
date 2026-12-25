"""Tests for workspace shared Translation Memory (tm.db), TMX 1.4b interchange, and TM pre-translation."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from localie.core import db, interchange, langs, markup, qa, risk, tasks, tm
from localie.core.project import Project
from localie.server import app as server
from localie.server.runner import Runner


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


def _create_project(tmp_path: Path, name: str, entries: list[tuple[str, str]], target_lang: str = "Greek", target_code: str = "el") -> Project:
    xml_path = _make_bg3_xml(tmp_path / f"{name.lower().replace(' ', '_')}.xml", entries)
    p = Project.create(name, "bg3", target_lang, target_code, source_path=str(xml_path))
    p.import_source()
    return p


def test_tm_wal_mode_graceful_delete_and_rebuild(tmp_path, isolated_projects):
    p1 = _create_project(tmp_path, "Game One", [
        ("h001", "Press Start to begin."),
        ("h002", "You gain [1] gold."),
    ])
    try:
        # Missing tm.db degrades gracefully
        assert not tm.tm_db_path(p1).exists()
        stats0 = tm.workspace_stats(p1)
        assert stats0["total_segments"] == 0
        assert stats0["projects"] == []
        assert tm.lookup_exact(p1, ["deadbeef"]) == {}

        # Approve a string and sync
        stamp = db.now()
        with db.Tx(p1.conn):
            p1.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='h001'",
                ("Πάτα Start για να ξεκινήσεις.", stamp),
            )
        synced = tm.sync_project(p1)
        assert synced == 1

        tm_path = tm.tm_db_path(p1)
        assert tm_path.is_file()
        assert tm_path.parent == isolated_projects

        # Verify WAL mode on tm.db
        with db.pooled(tm_path, initialize=False) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert mode.lower() == "wal"

        # Deleting tm.db degrades gracefully and can be rebuilt from existing projects
        db.close_pool(tm_path)
        tm_path.unlink()
        assert tm.workspace_stats(p1)["total_segments"] == 0

        rebuilt = tm.rebuild_workspace_tm(isolated_projects)
        assert rebuilt["projects"] == 1
        assert rebuilt["entries"] == 1
        stats1 = tm.workspace_stats(p1)
        assert stats1["total_segments"] == 1
        assert stats1["projects"][0]["slug"] == p1.slug
        assert stats1["projects"][0]["name"] == "Game One"
    finally:
        p1.close()


def test_auto_sync_on_unit_approve_bulk_approve_and_review_submit(tmp_path, isolated_projects, client):
    p1 = _create_project(tmp_path, "Alpha Game", [
        ("h001", "Open the iron door."),
        ("h002", "Close the wooden chest."),
        ("h003", "Inspect the ancient statue."),
    ])
    try:
        rows = {r["uid"]: r["id"] for r in p1.conn.execute("SELECT id, uid FROM units").fetchall()}

        # 1) Single-unit approve via PUT /api/p/{slug}/units/{uid}
        r = client.put(
            f"/api/p/{p1.slug}/units/{rows['h001']}",
            json={"target": "Άνοιξε τη σιδερένια πόρτα.", "approve": True},
            headers=_headers(),
        )
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert tm.workspace_stats(p1)["total_segments"] == 1

        # 2) Bulk approve via POST /api/p/{slug}/units/bulk
        stamp = db.now()
        with db.Tx(p1.conn):
            p1.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test', updated_at=? WHERE id=?",
                ("Κλείσε το ξύλινο σεντούκι.", stamp, rows["h002"]),
            )
            p1.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test', updated_at=? WHERE id=?",
                ("Εξέτασε το αρχαίο άγαλμα.", stamp, rows["h003"]),
            )
        r = client.post(
            f"/api/p/{p1.slug}/units/bulk",
            json={"action": "approve", "ids": [rows["h002"]]},
            headers=_headers(),
        )
        assert r.status_code == 200
        assert r.json()["updated"] == 1
        assert tm.workspace_stats(p1)["total_segments"] == 2

        # 3) Review task submit syncs checked units to tm.db
        claimed = tasks.claim(p1, kind="review", agent="tester", max_units=10)
        assert claimed["unit_count"] == 1
        res = tasks.submit(p1, claimed["id"])
        assert res["ok"] is True
        assert res["saved"] == 1
        assert tm.workspace_stats(p1)["total_segments"] == 3

        # 4) TM endpoints: GET /tm, PUT /tm/settings, POST /tm/sync
        info = client.get(f"/api/p/{p1.slug}/tm", headers=_headers())
        assert info.status_code == 200
        assert info.json()["total_segments"] == 3
        assert info.json()["share_tm"] is True

        upd = client.put(
            f"/api/p/{p1.slug}/tm/settings",
            json={"share_tm": False, "auto_pretranslate_tm": False},
            headers=_headers(),
        )
        assert upd.status_code == 200
        assert upd.json()["share_tm"] is False
        assert upd.json()["auto_pretranslate_tm"] is False

        synced = client.post(
            f"/api/p/{p1.slug}/tm/sync",
            json={"all_projects": True},
            headers=_headers(),
        )
        assert synced.status_code == 200
        assert synced.json()["ok"] is True
    finally:
        p1.close()


def test_auto_pretranslate_on_source_import_and_language_isolation(tmp_path, isolated_projects):
    p1 = _create_project(tmp_path, "Source Game", [
        ("h001", "Welcome to the tavern."),
        ("h002", "You gain [1] experience."),
        ("h003", "Press &lt;i&gt;Enter&lt;/i&gt; to continue."),
    ])
    try:
        stamp = db.now()
        with db.Tx(p1.conn):
            p1.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='h001'",
                ("Καλώς ήρθες στην ταβέρνα.", stamp),
            )
            p1.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='h002'",
                ("Κερδίζεις [1] εμπειρία.", stamp),
            )
            # Intentionally corrupt markup in tm.db to verify validation skips invalid matches
            p1.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='h003'",
                ("Πάτα Enter για συνέχεια.", stamp),
            )
        assert tm.sync_project(p1) == 3

        # Second Greek project with overlapping source strings -> auto pre-translates valid 100% matches
        p2 = _create_project(tmp_path, "Sequel Game", [
            ("s001", "Welcome to the tavern."),
            ("s002", "You gain [1] experience."),
            ("s003", "Press &lt;i&gt;Enter&lt;/i&gt; to continue."),
            ("s004", "A brand new quest awaits."),
        ])
        try:
            u1 = p2.conn.execute("SELECT target, status, origin, risk FROM units WHERE uid='s001'").fetchone()
            assert u1["target"] == "Καλώς ήρθες στην ταβέρνα."
            assert u1["status"] == "checked"
            assert u1["origin"] == f"tm:{p1.slug}"
            assert u1["risk"] == 0

            u2 = p2.conn.execute("SELECT target, origin FROM units WHERE uid='s002'").fetchone()
            assert u2["target"] == "Κερδίζεις [1] εμπειρία."
            assert u2["origin"] == f"tm:{p1.slug}"

            # s003 had broken <i> tag in TM -> skipped by markup validation
            u3 = p2.conn.execute("SELECT target, status FROM units WHERE uid='s003'").fetchone()
            assert u3["target"] is None
            assert u3["status"] == "new"

            # s004 had no match
            u4 = p2.conn.execute("SELECT target, status FROM units WHERE uid='s004'").fetchone()
            assert u4["target"] is None
            assert u4["status"] == "new"

            # History records origin = 'tm:<source_slug>'
            hist = p2.conn.execute("SELECT origin, target FROM history WHERE origin=?", (f"tm:{p1.slug}",)).fetchall()
            assert len(hist) == 2
        finally:
            p2.close()

        # French project does NOT get Greek TM entries
        p_fr = _create_project(tmp_path, "French Game", [("f001", "Welcome to the tavern.")], target_lang="French", target_code="fr")
        try:
            uf = p_fr.conn.execute("SELECT target, status FROM units WHERE uid='f001'").fetchone()
            assert uf["target"] is None
            assert uf["status"] == "new"
        finally:
            p_fr.close()

        # Project with auto_pretranslate_tm = False does not auto-fill
        xml_off = _make_bg3_xml(tmp_path / "off.xml", [("o001", "Welcome to the tavern.")])
        p_off = Project.create("Manual Only", "bg3", "Greek", "el", source_path=str(xml_off))
        try:
            p_off.update_settings({"auto_pretranslate_tm": False})
            res_off = p_off.import_source()
            assert res_off["pretranslated"] == 0
            uo = p_off.conn.execute("SELECT target FROM units WHERE uid='o001'").fetchone()
            assert uo["target"] is None
        finally:
            p_off.close()
    finally:
        p1.close()


def test_tmx_14b_export_and_import_workspace_and_project(tmp_path, isolated_projects, client):
    p = _create_project(tmp_path, "TMX Project", [
        ("h001", "Welcome to the tavern."),
        ("h002", "You gain [1] gold."),
        ("h003", "Farewell, traveler."),
    ])
    try:
        stamp = db.now()
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='h001'",
                ("Καλώς ήρθες στην ταβέρνα.", stamp),
            )
        tm.sync_project(p)

        # 1) Project TMX export via /api/p/{slug}/interchange/export?format=tmx
        exp = client.get(f"/api/p/{p.slug}/interchange/export?format=tmx&scope=translated", headers=_headers())
        assert exp.status_code == 200
        assert ".tmx" in exp.headers.get("content-disposition", "")
        root = ET.fromstring(exp.content.decode("utf-8"))
        assert root.tag == "tmx"
        assert root.attrib["version"] == "1.4"
        assert root.find("header") is not None
        tus = root.findall("./body/tu")
        assert len(tus) == 1
        tuvs = tus[0].findall("tuv")
        assert len(tuvs) == 2
        assert tuvs[0].find("seg").text == "Welcome to the tavern."
        assert tuvs[1].find("seg").text == "Καλώς ήρθες στην ταβέρνα."

        # 2) Workspace TMX import dry-run preview (1 matched, 1 new, 1 invalid missing target)
        tmx_upload = b"""<?xml version="1.0" encoding="UTF-8"?>
<tmx version="1.4">
  <header srclang="en" datatype="plaintext"/>
  <body>
    <tu tuid="ext-1">
      <tuv xml:lang="en-US"><seg>Welcome to the tavern.</seg></tuv>
      <tuv xml:lang="el-GR"><seg>\xce\x9a\xce\xb1\xce\xbb\xcf\x8e\xcf\x82 \xce\xae\xcf\x81\xce\xb8\xce\xb1\xcf\x84\xce\xb5 \xcf\x83\xcf\x84\xce\xb7\xce\xbd \xcf\x84\xce\xb1\xce\xb2\xce\xad\xcf\x81\xce\xbd\xce\xb1.</seg></tuv>
    </tu>
    <tu tuid="ext-2">
      <tuv xml:lang="en"><seg>You gain [1] gold.</seg></tuv>
      <tuv xml:lang="el"><seg>\xce\x9a\xce\xb5\xcf\x81\xce\xb4\xce\xaf\xce\xb6\xce\xb5\xce\xb9\xcf\x82 [1] \xcf\x87\xcf\x81\xcf\x85\xcf\x83\xcf\x8c.</seg></tuv>
    </tu>
    <tu tuid="ext-3">
      <tuv xml:lang="en"><seg>Missing Greek translation</seg></tuv>
      <tuv xml:lang="fr"><seg>Traduction fran\xc3\xa7aise</seg></tuv>
    </tu>
  </body>
</tmx>
"""
        dry = client.post(
            f"/api/p/{p.slug}/tm/import",
            files={"file": ("studio.tmx", tmx_upload, "application/x-tmx+xml")},
            data={"dry_run": "true"},
            headers=_headers(),
        )
        assert dry.status_code == 200
        d = dry.json()
        assert d["dry_run"] is True
        assert d["total"] == 3
        assert d["matched"] == 1
        assert d["new"] == 1
        assert d["invalid"] == 1
        # tm.db was NOT written during dry-run
        assert tm.workspace_stats(p)["total_segments"] == 1

        # 3) Apply workspace TMX import -> auto-pretranslates empty matching units immediately
        applied = client.post(
            f"/api/p/{p.slug}/tm/import",
            files={"file": ("studio.tmx", tmx_upload, "application/x-tmx+xml")},
            data={"dry_run": "false"},
            headers=_headers(),
        )
        assert applied.status_code == 200
        a_json = applied.json()
        assert a_json["imported"] == 2
        assert a_json["pretranslated"] == 1
        assert a_json["tm_invalid"] == 0
        assert tm.workspace_stats(p)["total_segments"] == 3  # 1 from project + 2 from tmx:studio
        h2_after_tm = p.conn.execute("SELECT target, status, origin FROM units WHERE uid='h002'").fetchone()
        assert h2_after_tm["target"] == "Κερδίζεις [1] χρυσό."
        assert h2_after_tm["status"] == "translated"
        assert h2_after_tm["origin"] == "tm:tmx:studio"

        # 4) Export workspace TM as TMX
        wexp = client.get(f"/api/p/{p.slug}/tm/export", headers=_headers())
        assert wexp.status_code == 200
        wroot = ET.fromstring(wexp.content.decode("utf-8"))
        assert wroot.tag == "tmx"
        assert wroot.attrib["version"] == "1.4"
        assert len(wroot.findall("./body/tu")) == 3

        # 5) Import TMX directly into project via /api/p/{slug}/interchange/import (source-matched)
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target=NULL, status='new', origin=NULL WHERE uid='h002'")
        imp = client.post(
            f"/api/p/{p.slug}/interchange/import",
            files={"file": ("studio.tmx", tmx_upload, "application/x-tmx+xml")},
            data={"conflict_mode": "fill_empty", "dry_run": "false"},
            headers=_headers(),
        )
        assert imp.status_code == 200
        assert imp.json()["format"] == "tmx"
        assert imp.json()["updated"] == 1  # h002 filled; h001 already reviewed & skipped
        assert p.conn.execute("SELECT target FROM units WHERE uid='h002'").fetchone()["target"] == "Κερδίζεις [1] χρυσό."

        # 6) Malformed TMX returns HTTP 400
        bad = client.post(
            f"/api/p/{p.slug}/tm/import",
            files={"file": ("broken.tmx", b"<tmx><broken", "application/x-tmx+xml")},
            data={"dry_run": "true"},
            headers=_headers(),
        )
        assert bad.status_code == 400
    finally:
        p.close()


def test_bulk_pretranslate_conflict_rules_locks_and_validation(tmp_path, isolated_projects, client):
    p_src = _create_project(tmp_path, "Donor", [
        ("d1", "Open the gate."),
        ("d2", "Drink the potion."),
        ("d3", "Take [1] damage."),
        ("d4", "Save the game."),
        ("d5", "Exit to menu."),
    ])
    p_dst = _create_project(tmp_path, "Target", [
        ("t1", "Open the gate."),       # new (empty) -> should fill
        ("t2", "Drink the potion."),    # translated (unapproved) -> fill_empty skips, overwrite_unapproved updates
        ("t3", "Take [1] damage."),     # new, but TM entry has broken placeholder -> invalid, skipped
        ("t4", "Save the game."),       # locked in open task -> never overwritten
        ("t5", "Exit to menu."),        # reviewed -> never overwritten
    ])
    try:
        stamp = db.now()
        with db.Tx(p_src.conn):
            p_src.conn.execute("UPDATE units SET target='Άνοιξε την πύλη.', status='reviewed', updated_at=? WHERE uid='d1'", (stamp,))
            p_src.conn.execute("UPDATE units SET target='Πιες το φίλτρο.', status='reviewed', updated_at=? WHERE uid='d2'", (stamp,))
            p_src.conn.execute("UPDATE units SET target='Πάρε ζημιά.', status='reviewed', updated_at=? WHERE uid='d3'", (stamp,))
            p_src.conn.execute("UPDATE units SET target='Αποθήκευσε το παιχνίδι.', status='reviewed', updated_at=? WHERE uid='d4'", (stamp,))
            p_src.conn.execute("UPDATE units SET target='Έξοδος στο μενού.', status='reviewed', updated_at=? WHERE uid='d5'", (stamp,))
        assert tm.sync_project(p_src) == 5

        ids = {r["uid"]: r["id"] for r in p_dst.conn.execute("SELECT id, uid FROM units").fetchall()}
        with db.Tx(p_dst.conn):
            p_dst.conn.execute("UPDATE units SET target='Παλιά μετάφραση.', status='translated', updated_at=? WHERE id=?", (stamp, ids["t2"]))
            p_dst.conn.execute("UPDATE units SET task_id='task-lock' WHERE id=?", (ids["t4"],))
            p_dst.conn.execute("UPDATE units SET target='Εγκεκριμένη έξοδος.', status='reviewed', updated_at=? WHERE id=?", (stamp, ids["t5"]))

        all_ids = list(ids.values())

        # Dry-run fill_empty: t1 valid, t3 invalid, t4 locked, t2 & t5 skipped_conflict
        r_dry = client.post(
            f"/api/p/{p_dst.slug}/units/bulk",
            json={"action": "pretranslate", "ids": all_ids, "conflict_mode": "fill_empty", "dry_run": True},
            headers=_headers(),
        )
        assert r_dry.status_code == 200
        d = r_dry.json()
        assert d["dry_run"] is True
        assert d["matched"] == 2  # t1 and t3
        assert d["valid"] == 1    # t1
        assert d["invalid"] == 1  # t3 missing [1]
        assert d["skipped_locked"] == 1  # t4
        assert p_dst.conn.execute("SELECT target FROM units WHERE id=?", (ids["t1"],)).fetchone()["target"] is None

        # Apply overwrite_unapproved: t1 and t2 updated; t3 invalid skipped; t4 locked skipped; t5 reviewed skipped
        r_apply = client.post(
            f"/api/p/{p_dst.slug}/units/bulk",
            json={"action": "pretranslate", "ids": all_ids, "conflict_mode": "overwrite_unapproved", "dry_run": False},
            headers=_headers(),
        )
        assert r_apply.status_code == 200
        a = r_apply.json()
        assert a["updated"] == 2
        assert a["invalid"] == 1
        assert a["skipped_locked"] == 1

        assert p_dst.conn.execute("SELECT target, origin FROM units WHERE id=?", (ids["t1"],)).fetchone()["target"] == "Άνοιξε την πύλη."
        assert p_dst.conn.execute("SELECT target, origin FROM units WHERE id=?", (ids["t2"],)).fetchone()["target"] == "Πιες το φίλτρο."
        assert p_dst.conn.execute("SELECT target FROM units WHERE id=?", (ids["t3"],)).fetchone()["target"] is None
        assert p_dst.conn.execute("SELECT target FROM units WHERE id=?", (ids["t4"],)).fetchone()["target"] is None
        assert p_dst.conn.execute("SELECT target, status FROM units WHERE id=?", (ids["t5"],)).fetchone()["target"] == "Εγκεκριμένη έξοδος."
    finally:
        p_src.close()
        p_dst.close()


def test_similar_examples_includes_cross_project_tm_prioritizing_local_reviewed(tmp_path, isolated_projects):
    p_sib = _create_project(tmp_path, "Sibling RPG", [
        ("s1", "The ancient warrior swings his silver blade."),
        ("s2", "The ancient dragon guards the golden treasure."),
    ])
    p_cur = _create_project(tmp_path, "Current RPG", [
        ("c1", "The ancient warrior raises his silver shield."),
        ("c2", "The ancient warrior sharpens his silver sword."),
    ])
    try:
        stamp = db.now()
        with db.Tx(p_sib.conn):
            p_sib.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='s1'",
                ("Ο αρχαίος πολεμιστής κραδαίνει την ασημένια λεπίδα του.", stamp),
            )
            p_sib.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='s2'",
                ("Ο αρχαίος δράκος φυλάει τον χρυσό θησαυρό.", stamp),
            )
        assert tm.sync_project(p_sib) == 2

        with db.Tx(p_cur.conn):
            p_cur.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='c1'",
                ("Ο αρχαίος πολεμιστής σηκώνει την ασημένια ασπίδα του.", stamp),
            )

        target_unit = p_cur.conn.execute("SELECT * FROM units WHERE uid='c2'").fetchone()
        examples = tasks.similar_examples(p_cur, [target_unit], limit=4)
        assert len(examples) >= 2
        # Active project's reviewed entry is prioritized first
        assert examples[0]["source"] == "The ancient warrior raises his silver shield."
        # Sibling project example from tm.db is included
        sources = [e["source"] for e in examples]
        assert "The ancient warrior swings his silver blade." in sources

        # Verify claiming a translation task includes the cross-project example in the brief
        claimed = tasks.claim(p_cur, kind="translate", agent="tester", max_units=5)
        brief = (Path(claimed["path"]) / tasks.BRIEF).read_text(encoding="utf-8")
        assert "Ο αρχαίος πολεμιστής κραδαίνει την ασημένια λεπίδα του." in brief
    finally:
        p_sib.close()
        p_cur.close()


def test_similar_examples_and_unit_api_expose_similarity_percentage(tmp_path, isolated_projects, client):
    p_sib = _create_project(tmp_path, "Sibling Similarity", [
        ("s1", "Keep your voice down. The relic reacts to magic."),
    ])
    p_cur = _create_project(tmp_path, "Current Similarity", [
        ("c1", "Keep your voice down. The Artefact reacts to magic."),
        ("c2", "Keep your voice down. The shard reacts to magic."),
    ])
    try:
        stamp = db.now()
        with db.Tx(p_sib.conn):
            p_sib.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='s1'",
                ("Χαμήλωσε τη φωνή σου. Το κειμήλιο αντιδρά στη μαγεία.", stamp),
            )
        assert tm.sync_project(p_sib) == 1

        with db.Tx(p_cur.conn):
            p_cur.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='c2'",
                ("Χαμήλωσε τη φωνή σου. Το θραύσμα αντιδρά στη μαγεία.", stamp),
            )

        target_unit = p_cur.conn.execute("SELECT * FROM units WHERE uid='c1'").fetchone()

        # Local + cross-project matches both carry 0..100 integer similarity
        examples = tasks.similar_examples(p_cur, [target_unit], limit=4)
        assert len(examples) == 2
        for ex in examples:
            assert isinstance(ex["similarity"], int)
            assert 30 <= ex["similarity"] <= 100

        # Direct tm.query_similar also carries similarity
        tm_only = tm.query_similar(p_cur, [target_unit], limit=4, max_chars=2000)
        assert len(tm_only) == 1
        assert isinstance(tm_only[0]["similarity"], int)
        assert 30 <= tm_only[0]["similarity"] <= 100

        # GET /api/p/{slug}/units/{uid} includes numeric similarity on similar entries
        res = client.get(f"/api/p/{p_cur.slug}/units/{target_unit['id']}", headers=_headers())
        assert res.status_code == 200
        body = res.json()
        assert len(body["similar"]) == 2
        for s in body["similar"]:
            assert isinstance(s["similarity"], int)
            assert 0 <= s["similarity"] <= 100

        # GET /api/p/{slug} includes length_expansion matching target language profile
        info_res = client.get(f"/api/p/{p_cur.slug}", headers=_headers())
        assert info_res.status_code == 200
        assert info_res.json()["length_expansion"] == pytest.approx(1.2)
    finally:
        p_sib.close()
        p_cur.close()


def test_tm_import_rejects_dtd_and_pretranslate_validates_exclude_ids(tmp_path, isolated_projects, client):
    p_src = _create_project(tmp_path, "TM Guard Donor", [
        ("g1", "Open the door."),
        ("g2", "Close the window."),
    ])
    p_dst = _create_project(tmp_path, "TM Guard Target", [
        ("t1", "Open the door."),
        ("t2", "Close the window."),
    ])
    try:
        stamp = db.now()
        with db.Tx(p_src.conn):
            p_src.conn.execute("UPDATE units SET target='Άνοιξε την πόρτα.', status='reviewed', updated_at=? WHERE uid='g1'", (stamp,))
            p_src.conn.execute("UPDATE units SET target='Κλείσε το παράθυρο.', status='reviewed', updated_at=? WHERE uid='g2'", (stamp,))
        assert tm.sync_project(p_src) == 2

        # 1) TMX with DTD / entity declaration is rejected with HTTP 400 on both TM and interchange import routes
        dtd_tmx = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<!DOCTYPE tmx [<!ENTITY e "boom">]>\n'
            b'<tmx version="1.4"><header srclang="en"/><body>'
            b'<tu><tuv xml:lang="en"><seg>Open the door.</seg></tuv>'
            b'<tuv xml:lang="el"><seg>&e;</seg></tuv></tu>'
            b'</body></tmx>'
        )
        r_tm_dtd = client.post(
            f"/api/p/{p_dst.slug}/tm/import",
            files={"file": ("dtd.tmx", dtd_tmx, "application/x-tmx+xml")},
            data={"dry_run": "true"},
            headers=_headers(),
        )
        assert r_tm_dtd.status_code == 400
        assert "DTD" in r_tm_dtd.json().get("detail", "")

        r_ic_dtd = client.post(
            f"/api/p/{p_dst.slug}/interchange/import",
            files={"file": ("dtd.tmx", dtd_tmx, "application/x-tmx+xml")},
            data={"conflict_mode": "fill_empty", "dry_run": "true"},
            headers=_headers(),
        )
        assert r_ic_dtd.status_code == 400
        assert "DTD" in r_ic_dtd.json().get("detail", "")

        # 2) Malformed exclude_ids returns HTTP 400 instead of 500 or iterating string chars
        for bad_excl in ("123", "", 123, True, False, {"a": 1}, [None], [True], [False], ["1"], ["abc"], [1.5]):
            r_bad = client.post(
                f"/api/p/{p_dst.slug}/tm/pretranslate",
                json={"conflict_mode": "fill_empty", "dry_run": True, "exclude_ids": bad_excl},
                headers=_headers(),
            )
            assert r_bad.status_code == 400, f"expected 400 for exclude_ids={bad_excl!r}, got {r_bad.status_code}"

        # 3) Omitted, null, empty, and valid integer exclude_ids succeed
        for valid_payload in (
            {"conflict_mode": "fill_empty", "dry_run": True},
            {"conflict_mode": "fill_empty", "dry_run": True, "exclude_ids": None},
            {"conflict_mode": "fill_empty", "dry_run": True, "exclude_ids": []},
        ):
            r_ok = client.post(
                f"/api/p/{p_dst.slug}/tm/pretranslate",
                json=valid_payload,
                headers=_headers(),
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["valid"] == 2

        ids = {r["uid"]: r["id"] for r in p_dst.conn.execute("SELECT id, uid FROM units").fetchall()}
        r_excl = client.post(
            f"/api/p/{p_dst.slug}/tm/pretranslate",
            json={"conflict_mode": "fill_empty", "dry_run": False, "exclude_ids": [ids["t1"]]},
            headers=_headers(),
        )
        assert r_excl.status_code == 200
        assert r_excl.json()["updated"] == 1
        assert p_dst.conn.execute("SELECT target FROM units WHERE id=?", (ids["t1"],)).fetchone()["target"] is None
        assert p_dst.conn.execute("SELECT target FROM units WHERE id=?", (ids["t2"],)).fetchone()["target"] == "Κλείσε το παράθυρο."
    finally:
        p_src.close()
        p_dst.close()


def test_sync_project_chunked_commits_and_source_hash_precedence(tmp_path, isolated_projects, monkeypatch):
    monkeypatch.setattr(tm, "TM_PAGE_SIZE", 2)
    monkeypatch.setattr(tm, "TM_WRITE_CHUNK", 2)

    p = _create_project(tmp_path, "Precedence Game", [
        ("u1", "Shared phrase A."),
        ("u2", "Shared phrase A."),
        ("u3", "Shared phrase B."),
        ("u4", "Shared phrase B."),
        ("u5", "Shared phrase C."),
        ("u6", "Shared phrase C."),
        ("u7", "Unique phrase D."),
    ])
    try:
        with db.Tx(p.conn):
            # A: checked (newer) comes before reviewed (older) -> reviewed must win
            p.conn.execute(
                "UPDATE units SET target='Ελεγμένο Α.', status='checked', updated_at='2026-12-31T00:00:00Z' WHERE uid='u1'"
            )
            p.conn.execute(
                "UPDATE units SET target='Εγκεκριμένο Α.', status='reviewed', updated_at='2026-01-01T00:00:00Z' WHERE uid='u2'"
            )
            # B: reviewed (older) comes before checked (newer) -> reviewed must still win
            p.conn.execute(
                "UPDATE units SET target='Εγκεκριμένο Β.', status='reviewed', updated_at='2026-01-01T00:00:00Z' WHERE uid='u3'"
            )
            p.conn.execute(
                "UPDATE units SET target='Ελεγμένο Β.', status='checked', updated_at='2026-12-31T00:00:00Z' WHERE uid='u4'"
            )
            # C: reviewed (newer) comes before reviewed (older) -> newer updated_at must win
            p.conn.execute(
                "UPDATE units SET target='Νεότερο Γ.', status='reviewed', updated_at='2026-06-01T00:00:00Z' WHERE uid='u5'"
            )
            p.conn.execute(
                "UPDATE units SET target='Παλαιότερο Γ.', status='reviewed', updated_at='2026-01-01T00:00:00Z' WHERE uid='u6'"
            )
            # D: unique reviewed entry
            p.conn.execute(
                "UPDATE units SET target='Μοναδικό Δ.', status='reviewed', updated_at='2026-03-01T00:00:00Z' WHERE uid='u7'"
            )

        orig_tx = db.Tx
        tx_count = 0

        class CountingTx(orig_tx):
            def __enter__(self):
                nonlocal tx_count
                tx_count += 1
                return super().__enter__()

        monkeypatch.setattr(db, "Tx", CountingTx)
        synced = tm.sync_project(p)
        assert synced == 7
        # 1 tx in init_tm + 4 chunked upsert txs (2+2+2+1)
        assert tx_count >= 4

        tm_path = tm.tm_db_path(p)
        with db.pooled(tm_path, initialize=False) as conn:
            rows = {
                r["source"]: (r["target"], r["status"], r["updated_at"])
                for r in conn.execute("SELECT source, target, status, updated_at FROM tm_entries").fetchall()
            }
        assert rows["Shared phrase A."] == ("Εγκεκριμένο Α.", "reviewed", "2026-01-01T00:00:00Z")
        assert rows["Shared phrase B."] == ("Εγκεκριμένο Β.", "reviewed", "2026-01-01T00:00:00Z")
        assert rows["Shared phrase C."] == ("Νεότερο Γ.", "reviewed", "2026-06-01T00:00:00Z")
        assert rows["Unique phrase D."] == ("Μοναδικό Δ.", "reviewed", "2026-03-01T00:00:00Z")
    finally:
        p.close()


def test_pretranslate_project_chunked_commits_and_exact_counts(tmp_path, isolated_projects, monkeypatch):
    monkeypatch.setattr(tm, "TM_PAGE_SIZE", 2)
    monkeypatch.setattr(tm, "TM_WRITE_CHUNK", 2)

    p_src = _create_project(tmp_path, "Chunk Donor", [
        ("d1", "Line one."),
        ("d2", "Line two."),
        ("d3", "Line three."),
        ("d4", "Line four."),
        ("d5", "Take [1] hit."),
        ("d6", "Already translated."),
        ("d7", "Locked line."),
        ("d8", "Reviewed line."),
        ("d9", "Excluded line."),
    ])
    p_dst = _create_project(tmp_path, "Chunk Target", [
        ("t1", "Line one."),
        ("t2", "Line two."),
        ("t3", "Line three."),
        ("t4", "Line four."),
        ("t5", "Take [1] hit."),
        ("t6", "Already translated."),
        ("t7", "Locked line."),
        ("t8", "Reviewed line."),
        ("t9", "Excluded line."),
        ("t10", "Unmatched line."),
    ])
    try:
        stamp = db.now()
        with db.Tx(p_src.conn):
            for uid, tgt in [
                ("d1", "Γραμμή ένα."),
                ("d2", "Γραμμή δύο."),
                ("d3", "Γραμμή τρία."),
                ("d4", "Γραμμή τέσσερα."),
                ("d5", "Πάρε χτύπημα."),  # missing [1] -> invalid
                ("d6", "Νέα μετάφραση."),
                ("d7", "Κλειδωμένη γραμμή."),
                ("d8", "Εγκεκριμένη γραμμή."),
                ("d9", "Εξαιρούμενη γραμμή."),
            ]:
                p_src.conn.execute(
                    "UPDATE units SET target=?, status='reviewed', updated_at=? WHERE uid=?",
                    (tgt, stamp, uid),
                )
        assert tm.sync_project(p_src) == 9

        ids = {r["uid"]: r["id"] for r in p_dst.conn.execute("SELECT id, uid FROM units").fetchall()}
        with db.Tx(p_dst.conn):
            p_dst.conn.execute("UPDATE units SET target='Υπάρχουσα.', status='translated', updated_at=? WHERE id=?", (stamp, ids["t6"]))
            p_dst.conn.execute("UPDATE units SET task_id='task-1' WHERE id=?", (ids["t7"],))
            p_dst.conn.execute("UPDATE units SET target='Εγκεκριμένη.', status='reviewed', updated_at=? WHERE id=?", (stamp, ids["t8"]))

        orig_tx = db.Tx
        tx_count = 0

        class CountingTx(orig_tx):
            def __enter__(self):
                nonlocal tx_count
                tx_count += 1
                return super().__enter__()

        monkeypatch.setattr(db, "Tx", CountingTx)

        # Dry run: 0 write transactions, exact counts and preview truncation
        dry = tm.pretranslate_project(
            p_dst,
            conflict_mode="fill_empty",
            dry_run=True,
            exclude_ids={ids["t9"]},
            preview_limit=2,
        )
        assert tx_count == 0
        assert dry["matched"] == 5
        assert dry["valid"] == 4
        assert dry["updated"] == 4
        assert dry["invalid"] == 1
        assert dry["skipped_locked"] == 1
        assert dry["skipped_conflict"] == 2  # t6 (translated) + t8 (reviewed)
        assert dry["skipped_no_match"] == 1  # t10
        assert dry["preview_truncated"] is True
        assert len(dry["rows"]) == 2

        # Apply: commits in 2-row chunks -> >= 2 transactions, atomic units + history
        applied = tm.pretranslate_project(
            p_dst,
            conflict_mode="fill_empty",
            dry_run=False,
            exclude_ids={ids["t9"]},
            preview_limit=2,
        )
        assert tx_count >= 2
        assert applied["updated"] == 4
        assert applied["valid"] == 4
        assert applied["invalid"] == 1
        assert applied["skipped_locked"] == 1
        assert applied["skipped_conflict"] == 2
        assert applied["skipped_no_match"] == 1
        assert p_dst.conn.execute("SELECT count(*) FROM history WHERE origin=?", (f"tm:{p_src.slug}",)).fetchone()[0] == 4
        assert p_dst.conn.execute("SELECT target FROM units WHERE id=?", (ids["t9"],)).fetchone()["target"] is None
    finally:
        p_src.close()
        p_dst.close()


def test_pretranslate_fill_empty_preserves_concurrent_edits_and_status_changes(tmp_path, isolated_projects, monkeypatch):
    p_src = _create_project(tmp_path, "Race Fill Donor", [
        ("d1", "Keep empty."),
        ("d2", "Ascii ws."),
        ("d3", "Nbsp ws."),
        ("d4", "Concurrent translated."),
        ("d5", "Concurrent checked."),
        ("d6", "Concurrent skip."),
        ("d7", "Concurrent obsolete."),
    ])
    p_dst = _create_project(tmp_path, "Race Fill Target", [
        ("u_keep", "Keep empty."),
        ("u_ws", "Ascii ws."),
        ("u_nbsp", "Nbsp ws."),
        ("u_translated", "Concurrent translated."),
        ("u_checked", "Concurrent checked."),
        ("u_skip", "Concurrent skip."),
        ("u_obsolete", "Concurrent obsolete."),
    ])
    try:
        stamp = db.now()
        with db.Tx(p_src.conn):
            for uid, tgt in [
                ("d1", "Νέα 1."),
                ("d2", "Νέα 2."),
                ("d3", "Νέα 3."),
                ("d4", "Νέα 4."),
                ("d5", "Νέα 5."),
                ("d6", "Νέα 6."),
                ("d7", "Νέα 7."),
            ]:
                p_src.conn.execute(
                    "UPDATE units SET target=?, status='reviewed', updated_at=? WHERE uid=?",
                    (tgt, stamp, uid),
                )
        assert tm.sync_project(p_src) == 7

        ids = {r["uid"]: r["id"] for r in p_dst.conn.execute("SELECT id, uid FROM units").fetchall()}
        orig_tx = db.Tx
        mutated = False

        class ConcurrentEditTx(orig_tx):
            def __enter__(self):
                nonlocal mutated
                if not mutated and self.conn is p_dst.conn:
                    mutated = True
                    with orig_tx(p_dst.conn):
                        p_dst.conn.execute(
                            "UPDATE units SET target='  \t\n  ', status='new', updated_at=? WHERE id=?",
                            (stamp, ids["u_ws"]),
                        )
                        p_dst.conn.execute(
                            "UPDATE units SET target='\u00a0', status='new', updated_at=? WHERE id=?",
                            (stamp, ids["u_nbsp"]),
                        )
                        p_dst.conn.execute(
                            "UPDATE units SET target='Χειροκίνητη.', status='translated', origin='human', updated_at=? WHERE id=?",
                            (stamp, ids["u_translated"]),
                        )
                        p_dst.conn.execute(
                            "UPDATE units SET target='Ελεγμένη.', status='checked', origin='human', updated_at=? WHERE id=?",
                            (stamp, ids["u_checked"]),
                        )
                        p_dst.conn.execute(
                            "UPDATE units SET status='skip', updated_at=? WHERE id=?",
                            (stamp, ids["u_skip"]),
                        )
                        p_dst.conn.execute(
                            "UPDATE units SET status='obsolete', updated_at=? WHERE id=?",
                            (stamp, ids["u_obsolete"]),
                        )
                return super().__enter__()

        monkeypatch.setattr(db, "Tx", ConcurrentEditTx)

        res = tm.pretranslate_project(p_dst, conflict_mode="fill_empty", dry_run=False)
        assert mutated is True
        assert res["updated"] == 2  # u_keep + u_ws
        assert res["skipped_conflict"] == 2  # u_translated + u_checked
        assert res["skipped_locked"] == 0

        rows = {
            r["uid"]: (r["target"], r["status"])
            for r in p_dst.conn.execute("SELECT uid, target, status FROM units").fetchall()
        }
        assert rows["u_keep"] == ("Νέα 1.", "checked")
        assert rows["u_ws"] == ("Νέα 2.", "checked")
        assert rows["u_nbsp"] == ("\u00a0", "new")
        assert rows["u_translated"] == ("Χειροκίνητη.", "translated")
        assert rows["u_checked"] == ("Ελεγμένη.", "checked")
        assert rows["u_skip"] == (None, "skip")
        assert rows["u_obsolete"] == (None, "obsolete")

        hist = p_dst.conn.execute(
            "SELECT unit_id FROM history WHERE origin=?", (f"tm:{p_src.slug}",)
        ).fetchall()
        assert {r["unit_id"] for r in hist} == {ids["u_keep"], ids["u_ws"]}
    finally:
        p_src.close()
        p_dst.close()


def test_pretranslate_overwrite_unapproved_preserves_concurrent_skip_obsolete_and_identical_target(
    tmp_path, isolated_projects, monkeypatch
):
    p_src = _create_project(tmp_path, "Race Overwrite Donor", [
        ("d1", "Stale line."),
        ("d2", "Line A\nLine B"),
        ("d3", "Reviewed line."),
        ("d4", "Skipped line."),
        ("d5", "Obsolete line."),
    ])
    p_dst = _create_project(tmp_path, "Race Overwrite Target", [
        ("u_stale", "Stale line."),
        ("u_same", "Line A\nLine B"),
        ("u_reviewed", "Reviewed line."),
        ("u_skip", "Skipped line."),
        ("u_obsolete", "Obsolete line."),
    ])
    try:
        stamp = db.now()
        with db.Tx(p_src.conn):
            for uid, tgt in [
                ("d1", "Νέα ενημερωμένη."),
                ("d2", "Γραμμή Α\nΓραμμή Β"),
                ("d3", "Από TM 3."),
                ("d4", "Από TM 4."),
                ("d5", "Από TM 5."),
            ]:
                p_src.conn.execute(
                    "UPDATE units SET target=?, status='reviewed', updated_at=? WHERE uid=?",
                    (tgt, stamp, uid),
                )
        assert tm.sync_project(p_src) == 5

        ids = {r["uid"]: r["id"] for r in p_dst.conn.execute("SELECT id, uid FROM units").fetchall()}
        with db.Tx(p_dst.conn):
            for uid in ("u_stale", "u_same", "u_reviewed", "u_skip", "u_obsolete"):
                p_dst.conn.execute(
                    "UPDATE units SET target='Παλιά.', status='translated', origin='human', updated_at=? WHERE id=?",
                    (stamp, ids[uid]),
                )

        orig_tx = db.Tx
        mutated = False

        class ConcurrentEditTx(orig_tx):
            def __enter__(self):
                nonlocal mutated
                if not mutated and self.conn is p_dst.conn:
                    mutated = True
                    with orig_tx(p_dst.conn):
                        p_dst.conn.execute(
                            "UPDATE units SET target='Άλλη παλιά.', status='checked', updated_at=? WHERE id=?",
                            (stamp, ids["u_stale"]),
                        )
                        p_dst.conn.execute(
                            "UPDATE units SET target='Γραμμή Α\r\nΓραμμή Β', status='translated', updated_at=? WHERE id=?",
                            (stamp, ids["u_same"]),
                        )
                        p_dst.conn.execute(
                            "UPDATE units SET target='Εγκεκριμένη.', status='reviewed', updated_at=? WHERE id=?",
                            (stamp, ids["u_reviewed"]),
                        )
                        p_dst.conn.execute(
                            "UPDATE units SET status='skip', updated_at=? WHERE id=?",
                            (stamp, ids["u_skip"]),
                        )
                        p_dst.conn.execute(
                            "UPDATE units SET status='obsolete', updated_at=? WHERE id=?",
                            (stamp, ids["u_obsolete"]),
                        )
                return super().__enter__()

        monkeypatch.setattr(db, "Tx", ConcurrentEditTx)

        res = tm.pretranslate_project(p_dst, conflict_mode="overwrite_unapproved", dry_run=False)
        assert mutated is True
        assert res["updated"] == 1  # u_stale
        assert res["skipped_conflict"] == 2  # u_same + u_reviewed
        assert res["skipped_locked"] == 0

        rows = {
            r["uid"]: (r["target"], r["status"])
            for r in p_dst.conn.execute("SELECT uid, target, status FROM units").fetchall()
        }
        assert rows["u_stale"] == ("Νέα ενημερωμένη.", "checked")
        assert rows["u_same"] == ("Γραμμή Α\r\nΓραμμή Β", "translated")
        assert rows["u_reviewed"] == ("Εγκεκριμένη.", "reviewed")
        assert rows["u_skip"] == ("Παλιά.", "skip")
        assert rows["u_obsolete"] == ("Παλιά.", "obsolete")

        hist = p_dst.conn.execute(
            "SELECT unit_id FROM history WHERE origin=?", (f"tm:{p_src.slug}",)
        ).fetchall()
        assert [r["unit_id"] for r in hist] == [ids["u_stale"]]
    finally:
        p_src.close()
        p_dst.close()


def test_pretranslate_batched_stored_as_generic_json_and_bulk_filter_stream(tmp_path, isolated_projects, monkeypatch, client):
    import json as _json
    from localie.adapters.generic import GenericAdapter

    monkeypatch.setattr(tm, "TM_PAGE_SIZE", 3)
    monkeypatch.setattr(tm, "TM_WRITE_CHUNK", 3)
    monkeypatch.setattr(server, "BULK_PAGE_SIZE", 3)

    # Create generic JSON project with 6 strings
    src_dir = tmp_path / "generic_src"
    (src_dir / "originals").mkdir(parents=True)
    entries = {f"k{i}": f"Generic string {i}." for i in range(1, 7)}
    (src_dir / "originals" / "en.json").write_text(_json.dumps(entries), encoding="utf-8")
    manifest = {
        "title": "Generic JSON Game",
        "resources": [{
            "id": "r1",
            "path": "text/en.json",
            "format": "json",
            "original": "originals/en.json",
            "options": {},
        }],
    }
    (src_dir / "manifest.json").write_text(_json.dumps(manifest), encoding="utf-8")

    # Donor project with matching translations
    p_src = _create_project(tmp_path, "Generic Donor", [
        (f"d{i}", f"Generic string {i}.") for i in range(1, 7)
    ])
    p_gen = Project.create("Generic JSON Game", "generic", "Greek", "el", source_path=str(src_dir / "manifest.json"))
    try:
        p_gen.update_settings({"auto_pretranslate_tm": False})
        p_gen.import_source()

        stamp = db.now()
        with db.Tx(p_src.conn):
            for i in range(1, 7):
                p_src.conn.execute(
                    "UPDATE units SET target=?, status='reviewed', updated_at=? WHERE uid=?",
                    (f"Γενική συμβολοσειρά {i}.", stamp, f"d{i}"),
                )
        assert tm.sync_project(p_src) == 6

        bad_uid = "r1:k4"
        calls: list[list[str]] = []

        def fake_stored_as(self, texts: dict[str, str]) -> dict[str, str | None]:
            calls.append(sorted(texts.keys()))
            if bad_uid in texts:
                return {bad_uid: None}
            return {}

        monkeypatch.setattr(GenericAdapter, "stored_as", fake_stored_as)

        # 1) pretranslate_project dry_run batches stored_as once per 3-unit chunk (2 calls, not 6)
        dry = tm.pretranslate_project(p_gen, conflict_mode="fill_empty", dry_run=True)
        assert dry["matched"] == 6
        assert dry["valid"] == 5
        assert dry["invalid"] == 1
        assert len(calls) == 2
        assert calls[0] == ["r1:k1", "r1:k2", "r1:k3"]
        assert calls[1] == ["r1:k4", "r1:k5", "r1:k6"]
        bad_row = next(r for r in dry["rows"] if r["uid"] == bad_uid)
        assert bad_row["has_error"] is True
        assert any(i["code"] == "format" for i in bad_row["issues"])

        # 2) POST /api/p/{slug}/units/bulk with action='pretranslate' & filter={} streams pages and batches stored_as
        calls.clear()
        resp = client.post(
            f"/api/p/{p_gen.slug}/units/bulk",
            json={"action": "pretranslate", "filter": {}, "conflict_mode": "fill_empty", "dry_run": False},
            headers=_headers(),
        )
        assert resp.status_code == 200
        out = resp.json()
        assert out["updated"] == 5
        assert out["invalid"] == 1
        assert len(calls) == 2
        assert p_gen.conn.execute("SELECT target FROM units WHERE uid=?", (bad_uid,)).fetchone()["target"] is None
        assert p_gen.conn.execute("SELECT count(*) FROM history WHERE origin=?", (f"tm:{p_src.slug}",)).fetchone()[0] == 5
    finally:
        p_src.close()
        p_gen.close()


def test_claim_time_pretranslate_sibling_sync_twins_invalid_and_runner_next(tmp_path, isolated_projects):
    p_a = _create_project(tmp_path, "Sibling A", [
        ("a1", "Open the iron door."),
        ("a2", "Press &lt;i&gt;Enter&lt;/i&gt; to continue."),
        ("a3", "Drink the healing potion."),
    ])
    # Project B is created BEFORE Project A syncs into tm.db
    p_b = _create_project(tmp_path, "Sibling B", [
        ("b1", "Open the iron door."),
        ("b1_twin", "Open the iron door."),  # unlocked twin sharing source_hash
        ("b2", "Press &lt;i&gt;Enter&lt;/i&gt; to continue."),  # invalid TM match (missing <i>)
        ("b3", "Drink the healing potion."),
        ("b4", "Explore the forgotten ruins."),  # unmatched -> must be claimed
    ])
    p_all_tm = _create_project(tmp_path, "All Matched", [
        ("m1", "Open the iron door."),
        ("m2", "Drink the healing potion."),
    ])
    try:
        stamp = db.now()
        with db.Tx(p_a.conn):
            p_a.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='a1'",
                ("Άνοιξε τη σιδερένια πόρτα.", stamp),
            )
            p_a.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='a2'",
                ("Πάτα Enter για συνέχεια.", stamp),  # broken <i> tag -> invalid
            )
            p_a.conn.execute(
                "UPDATE units SET target=?, status='checked', origin='agent:test', updated_at=? WHERE uid='a3'",
                ("Πιες το θεραπευτικό φίλτρο.", stamp),
            )
        assert tm.sync_project(p_a) == 3

        # Claim on Project B with small batch window (max_units=2) so the refill loop must run
        claimed = tasks.claim(p_b, kind="translate", agent="tester", max_units=2)
        assert claimed is not None
        claimed_uids = {
            r["uid"]
            for r in p_b.conn.execute(
                "SELECT u.uid FROM task_items ti JOIN units u ON u.id = ti.ref_id WHERE ti.task_id=?",
                (claimed["id"],),
            ).fetchall()
        }
        # Only the invalid-TM unit (b2) and the unmatched unit (b4) are claimed for LLM translation
        assert claimed_uids == {"b2", "b4"}

        # Valid matches and unlocked twin are pre-translated and marked checked with risk=0
        for uid, expected in (
            ("b1", "Άνοιξε τη σιδερένια πόρτα."),
            ("b1_twin", "Άνοιξε τη σιδερένια πόρτα."),
            ("b3", "Πιες το θεραπευτικό φίλτρο."),
        ):
            row = p_b.conn.execute("SELECT target, status, origin, risk, task_id FROM units WHERE uid=?", (uid,)).fetchone()
            assert row["target"] == expected
            assert row["status"] == "checked"
            assert row["origin"] == f"tm:{p_a.slug}"
            assert row["risk"] == 0
            assert row["task_id"] is None

        # Runner._next on a project where all units match TM claims zero tasks and fills all units
        runner = Runner(p_all_tm.folder, exe_override={"antigravity": ["fake-cli"]})
        runner.config["phases"] = ["translate"]
        task_row, phase, _wait, _model = runner._next(p_all_tm, lane=0)
        assert task_row is None
        assert phase is None
        for uid, expected in (
            ("m1", "Άνοιξε τη σιδερένια πόρτα."),
            ("m2", "Πιες το θεραπευτικό φίλτρο."),
        ):
            row = p_all_tm.conn.execute("SELECT target, status, origin, risk FROM units WHERE uid=?", (uid,)).fetchone()
            assert row["target"] == expected
            assert row["status"] == "checked"
            assert row["origin"] == f"tm:{p_a.slug}"
            assert row["risk"] == 0
    finally:
        p_a.close()
        p_b.close()
        p_all_tm.close()


def test_auto_pretranslate_disabled_skips_claim_and_tmx_import(tmp_path, isolated_projects, client):
    p_src = _create_project(tmp_path, "Donor Off", [
        ("d1", "Open the iron door."),
    ])
    p_dst = _create_project(tmp_path, "Opt Out", [
        ("u1", "Open the iron door."),
        ("u2", "Close the wooden chest."),
    ])
    try:
        p_dst.update_settings({"auto_pretranslate_tm": False})
        stamp = db.now()
        with db.Tx(p_src.conn):
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d1'",
                ("Άνοιξε τη σιδερένια πόρτα.", stamp),
            )
        assert tm.sync_project(p_src) == 1

        # TMX import with auto_pretranslate_tm=False leaves u2 untouched
        tmx_bytes = b"""<?xml version="1.0" encoding="UTF-8"?>
<tmx version="1.4">
  <header srclang="en" datatype="plaintext"/>
  <body>
    <tu tuid="ext-1">
      <tuv xml:lang="en"><seg>Close the wooden chest.</seg></tuv>
      <tuv xml:lang="el"><seg>\xce\x9a\xce\xbb\xce\xb5\xce\xaf\xcf\x83\xce\xb5 \xcf\x84\xce\xbf \xce\xbe\xcf\x8d\xce\xbb\xce\xb9\xce\xbd\xce\xbf \xcf\x83\xce\xb5\xce\xbd\xcf\x84\xce\xbf\xcf\x8d\xce\xba\xce\xb9.</seg></tuv>
    </tu>
  </body>
</tmx>
"""
        resp = client.post(
            f"/api/p/{p_dst.slug}/tm/import",
            files={"file": ("ext.tmx", tmx_bytes, "application/x-tmx+xml")},
            data={"dry_run": "false"},
            headers=_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["imported"] == 1
        assert resp.json()["pretranslated"] == 0
        assert resp.json()["tm_invalid"] == 0
        u2 = p_dst.conn.execute("SELECT target, status FROM units WHERE uid='u2'").fetchone()
        assert u2["target"] is None
        assert u2["status"] == "new"

        # tasks.claim with auto_pretranslate_tm=False claims both u1 and u2 without pre-translating
        claimed = tasks.claim(p_dst, kind="translate", agent="tester", max_units=10)
        assert claimed is not None
        assert claimed["unit_count"] == 2
        u1 = p_dst.conn.execute("SELECT target, status FROM units WHERE uid='u1'").fetchone()
        assert u1["target"] is None
        assert u1["status"] == "claimed"
    finally:
        p_src.close()
        p_dst.close()


def test_verified_tm_skips_review_while_tmx_and_warned_remain_reviewable(tmp_path, isolated_projects, client):
    p_src = _create_project(tmp_path, "Verified Donor", [
        ("v1", "Welcome to the tavern."),
        ("v2", "Close the wooden chest."),
        ("v3", "Are you ready for battle?"),  # Greek '?' instead of ';' triggers punctuation warning
    ])
    p_dst = _create_project(tmp_path, "Review Target", [
        ("r1", "Welcome to the tavern."),        # clean reviewed TM -> checked, risk=0, never reviewed
        ("r2", "Close the wooden chest."),       # clean checked TM -> checked, risk=0, never reviewed
        ("r3", "Are you ready for battle?"),     # reviewed TM with QA warning -> translated, risk>0, reviewable
        ("r4", "You gain [1] gold."),            # tmx TM entry -> translated, reviewable at review_share=100
    ])
    try:
        stamp = db.now()
        with db.Tx(p_src.conn):
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='v1'",
                ("Καλώς ήρθες στην ταβέρνα.", stamp),
            )
            p_src.conn.execute(
                "UPDATE units SET target=?, status='checked', origin='agent:test', updated_at=? WHERE uid='v2'",
                ("Κλείσε το ξύλινο σεντούκι.", stamp),
            )
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='v3'",
                ("Είσαι έτοιμος για μάχη?", stamp),  # Latin '?' in Greek produces warning
            )
        assert tm.sync_project(p_src) == 3

        # Add TMX entry for r4
        tmx_bytes = b"""<?xml version="1.0" encoding="UTF-8"?>
<tmx version="1.4">
  <header srclang="en" datatype="plaintext"/>
  <body>
    <tu tuid="tmx-1">
      <tuv xml:lang="en"><seg>You gain [1] gold.</seg></tuv>
      <tuv xml:lang="el"><seg>\xce\x9a\xce\xb5\xcf\x81\xce\xb4\xce\xaf\xce\xb6\xce\xb5\xce\xb9\xcf\x82 [1] \xcf\x87\xcf\x81\xcf\x85\xcf\x83\xcf\x8c.</seg></tuv>
    </tu>
  </body>
</tmx>
"""
        resp = client.post(
            f"/api/p/{p_dst.slug}/tm/import",
            files={"file": ("studio.tmx", tmx_bytes, "application/x-tmx+xml")},
            data={"dry_run": "false"},
            headers=_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["pretranslated"] == 4

        rows = {
            r["uid"]: r
            for r in p_dst.conn.execute("SELECT uid, status, risk, flags, origin FROM units").fetchall()
        }
        assert rows["r1"]["status"] == "checked"
        assert rows["r1"]["risk"] == 0
        assert rows["r2"]["status"] == "checked"
        assert rows["r2"]["risk"] == 0
        assert rows["r3"]["status"] == "translated"
        assert rows["r3"]["risk"] > 0
        assert rows["r3"]["flags"] is not None
        assert rows["r4"]["status"] == "translated"
        assert rows["r4"]["origin"] == "tm:tmx:studio"

        # Rescore and verify review claims at review_share=100 skip r1 and r2 completely
        with db.Tx(p_dst.conn):
            risk.rescore(p_dst.conn)
        min_risk_100 = risk.review_floor(p_dst.conn, 100)
        assert min_risk_100 == 0
        rev = tasks.claim(p_dst, kind="review", agent="tester", max_units=10, min_risk=min_risk_100)
        assert rev is not None
        rev_uids = {
            r["uid"]
            for r in p_dst.conn.execute(
                "SELECT u.uid FROM task_items ti JOIN units u ON u.id = ti.ref_id WHERE ti.task_id=?",
                (rev["id"],),
            ).fetchall()
        }
        assert rev_uids == {"r3", "r4"}

        # No further review batches remain for r1 or r2
        assert tasks.claim(p_dst, kind="review", agent="tester", max_units=10, min_risk=0) is None
    finally:
        p_src.close()
        p_dst.close()


def test_tm_resync_skips_tm_origin_units(tmp_path, isolated_projects):
    p_src = _create_project(tmp_path, "Original Game", [
        ("o1", "Welcome to the tavern."),
    ])
    try:
        stamp = db.now()
        with db.Tx(p_src.conn):
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='o1'",
                ("Καλώς ήρθες στην ταβέρνα.", stamp),
            )
        assert tm.sync_project(p_src) == 1

        p_dst = _create_project(tmp_path, "Sequel Copy", [
            ("c1", "Welcome to the tavern."),
        ])
        try:
            row = p_dst.conn.execute("SELECT id, status, origin FROM units WHERE uid='c1'").fetchone()
            assert row["status"] == "checked"
            assert row["origin"] == f"tm:{p_src.slug}"

            # Neither sync_project nor sync_unit_ids re-syncs tm:-origin units under p_dst.slug
            assert tm.sync_project(p_dst) == 0
            assert tm.sync_unit_ids(p_dst, [row["id"]]) == 0
            stats = tm.workspace_stats(p_dst)
            assert stats["total_segments"] == 1
            assert [p["slug"] for p in stats["projects"]] == [p_src.slug]
        finally:
            p_dst.close()
    finally:
        p_src.close()


def test_pretranslate_flags_glossary_rescores_risk_and_matches_qa(tmp_path, isolated_projects, client):
    p_src = _create_project(tmp_path, "Glossary Donor", [
        ("d1", "Enter the Shadowfell carefully."),
        ("d2", "Open the iron door."),
        ("d3", "Close the wooden chest."),
        ("d4", "Inspect the ancient statue."),
        ("d5", "Light the bronze brazier."),
    ])
    p_dst = _create_project(tmp_path, "Glossary Target", [
        ("t1", "Enter the Shadowfell carefully."),
        ("t2", "Open the iron door."),
        ("t3", "Close the wooden chest."),
        ("t4", "Inspect the ancient statue."),
        ("t5", "Light the bronze brazier."),
    ])
    try:
        stamp = db.now()
        with db.Tx(p_src.conn):
            # Uses "Σκιότοπο" instead of target project's approved glossary term "Σκοτεινός Κόσμος"
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d1'",
                ("Μπες στον Σκιότοπο προσεκτικά.", stamp),
            )
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d2'",
                ("Άνοιξε τη σιδερένια πόρτα.", stamp),
            )
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d3'",
                ("Κλείσε το ξύλινο σεντούκι.", stamp),
            )
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d4'",
                ("Εξέτασε το αρχαίο άγαλμα.", stamp),
            )
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d5'",
                ("Άναψε το χάλκινο μαγκάλι.", stamp),
            )
        assert tm.sync_project(p_src) == 5

        with db.Tx(p_dst.conn):
            p_dst.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, updated_at) VALUES (?,?,?,?,?)",
                ("Shadowfell", "Σκοτεινός Κόσμος", "place", "approved", stamp),
            )

        ids = {r["uid"]: r["id"] for r in p_dst.conn.execute("SELECT id, uid FROM units").fetchall()}

        # 1) Dry-run via POST /api/p/{slug}/tm/pretranslate includes glossary warning without mutating DB
        r_tm_dry = client.post(
            f"/api/p/{p_dst.slug}/tm/pretranslate",
            json={"conflict_mode": "fill_empty", "dry_run": True},
            headers=_headers(),
        )
        assert r_tm_dry.status_code == 200
        d_tm = r_tm_dry.json()
        assert d_tm["dry_run"] is True
        assert d_tm["matched"] == 5
        assert d_tm["valid"] == 5
        assert d_tm["invalid"] == 0
        row_t1 = next(row for row in d_tm["rows"] if row["uid"] == "t1")
        assert row_t1["has_error"] is False
        assert any(i["code"] == "glossary" and i["level"] == markup.WARNING for i in row_t1["issues"])
        assert p_dst.conn.execute("SELECT target FROM units WHERE id=?", (ids["t1"],)).fetchone()["target"] is None

        # 2) Dry-run via POST /api/p/{slug}/units/bulk (action=pretranslate) also includes glossary warning
        r_bulk_dry = client.post(
            f"/api/p/{p_dst.slug}/units/bulk",
            json={"action": "pretranslate", "ids": list(ids.values()), "conflict_mode": "fill_empty", "dry_run": True},
            headers=_headers(),
        )
        assert r_bulk_dry.status_code == 200
        d_bulk = r_bulk_dry.json()
        assert d_bulk["dry_run"] is True
        bulk_t1 = next(row for row in d_bulk["rows"] if row["uid"] == "t1")
        assert bulk_t1["has_error"] is False
        assert any(i["code"] == "glossary" and i["level"] == markup.WARNING for i in bulk_t1["issues"])
        assert p_dst.conn.execute("SELECT target FROM units WHERE id=?", (ids["t1"],)).fetchone()["target"] is None

        # 3) Apply pre-translation: stores glossary flag, computes non-zero risk, includes in review_floor
        res = tm.pretranslate_project(p_dst, conflict_mode="fill_empty", dry_run=False)
        assert res["updated"] == 5

        u1_before = p_dst.conn.execute("SELECT target, flags, risk FROM units WHERE id=?", (ids["t1"],)).fetchone()
        u2_before = p_dst.conn.execute("SELECT target, flags, risk FROM units WHERE id=?", (ids["t2"],)).fetchone()
        flags1_before = json.loads(u1_before["flags"])
        codes1_before = [f["code"] for f in flags1_before]
        assert "glossary" in codes1_before
        assert u1_before["risk"] > 0
        assert u2_before["flags"] is None
        assert u2_before["risk"] == 0

        # review_floor(20%) must include the warned pre-translated unit instead of returning 101
        # (99%: the four clean matches count as looked at, their translations were already checked elsewhere)
        floor_before = risk.review_floor(p_dst.conn, 99)
        assert floor_before < 101
        assert floor_before <= u1_before["risk"]

        # 4) Running qa.run() immediately produces identical flags and risk (no new glossary flags or risk jump)
        qa.run(p_dst)
        u1_after = p_dst.conn.execute("SELECT flags, risk FROM units WHERE id=?", (ids["t1"],)).fetchone()
        u2_after = p_dst.conn.execute("SELECT flags, risk FROM units WHERE id=?", (ids["t2"],)).fetchone()
        codes1_after = [f["code"] for f in json.loads(u1_after["flags"])]
        assert codes1_after == codes1_before
        assert u1_after["risk"] == u1_before["risk"]
        assert u2_after["flags"] is None
        assert u2_after["risk"] == 0

        # 5) Overwriting a risky unit with a clean TM match clears flags and recomputes risk (RETRANSLATED=20)
        with db.Tx(p_src.conn):
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d1'",
                ("Μπες στον Σκοτεινό Κόσμο προσεκτικά.", db.now()),
            )
        tm.sync_project(p_src)
        res_overwrite = tm.pretranslate_project(p_dst, conflict_mode="overwrite_unapproved", dry_run=False)
        assert res_overwrite["updated"] == 1
        u1_clean = p_dst.conn.execute("SELECT flags, risk FROM units WHERE id=?", (ids["t1"],)).fetchone()
        assert u1_clean["flags"] is None
        assert u1_clean["risk"] < u1_before["risk"]
        qa.run(p_dst)
        u1_clean_qa = p_dst.conn.execute("SELECT flags, risk FROM units WHERE id=?", (ids["t1"],)).fetchone()
        assert u1_clean_qa["flags"] is None
        assert u1_clean_qa["risk"] == u1_clean["risk"]
    finally:
        p_src.close()
        p_dst.close()


def test_auto_pretranslate_on_import_flags_glossary_and_scores_risk(tmp_path, isolated_projects):
    p_src = _create_project(tmp_path, "Auto Donor", [
        ("d1", "Enter the Shadowfell carefully."),
        ("d2", "Open the iron door."),
        ("d3", "Close the wooden chest."),
        ("d4", "Inspect the ancient statue."),
        ("d5", "Light the bronze brazier."),
    ])
    xml_dst = _make_bg3_xml(tmp_path / "auto_dst.xml", [
        ("t1", "Enter the Shadowfell carefully."),
        ("t2", "Open the iron door."),
        ("t3", "Close the wooden chest."),
        ("t4", "Inspect the ancient statue."),
        ("t5", "Light the bronze brazier."),
    ])
    p_dst = Project.create("Auto Target", "bg3", "Greek", "el", source_path=str(xml_dst))
    try:
        stamp = db.now()
        with db.Tx(p_src.conn):
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d1'",
                ("Μπες στον Σκιότοπο προσεκτικά.", stamp),
            )
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d2'",
                ("Άνοιξε τη σιδερένια πόρτα.", stamp),
            )
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d3'",
                ("Κλείσε το ξύλινο σεντούκι.", stamp),
            )
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d4'",
                ("Εξέτασε το αρχαίο άγαλμα.", stamp),
            )
            p_src.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human', updated_at=? WHERE uid='d5'",
                ("Άναψε το χάλκινο μαγκάλι.", stamp),
            )
        assert tm.sync_project(p_src) == 5

        with db.Tx(p_dst.conn):
            p_dst.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, updated_at) VALUES (?,?,?,?,?)",
                ("Shadowfell", "Σκοτεινός Κόσμος", "place", "approved", stamp),
            )

        res = p_dst.import_source()
        assert res["pretranslated"] == 5
        row = p_dst.conn.execute("SELECT target, flags, risk FROM units WHERE uid='t1'").fetchone()
        assert row["target"] == "Μπες στον Σκιότοπο προσεκτικά."
        flag_codes = [f["code"] for f in json.loads(row["flags"])]
        assert "glossary" in flag_codes
        assert row["risk"] > 0
        assert risk.review_floor(p_dst.conn, 99) <= row["risk"]
    finally:
        p_src.close()
        p_dst.close()


def test_normalize_source_lang_covers_all_builtin_profiles_and_aliases():
    assert len(langs.LANGUAGES) == 30
    for code, prof in langs.LANGUAGES.items():
        assert tm.normalize_source_lang(prof.name) == prof.code
        assert tm.normalize_source_lang(prof.name.upper()) == prof.code
        assert tm.normalize_source_lang(code) == prof.code
        assert tm.normalize_source_lang(code.upper()) == prof.code

    # Explicitly verify the 7 profiles that were previously unmapped
    assert tm.normalize_source_lang("Hebrew") == "he"
    assert tm.normalize_source_lang("Indonesian") == "id"
    assert tm.normalize_source_lang("Serbian") == "sr"
    assert tm.normalize_source_lang("Thai") == "th"
    assert tm.normalize_source_lang("Vietnamese") == "vi"
    assert tm.normalize_source_lang("Chinese (Simplified)") == "zh-hans"
    assert tm.normalize_source_lang("Chinese (Traditional)") == "zh-hant"

    # All profile aliases resolve to their canonical profile code
    for alias, expected_code in langs.ALIASES.items():
        assert tm.normalize_source_lang(alias) == expected_code
        assert tm.normalize_source_lang(alias.replace("-", "_").upper()) == expected_code

    # BCP-47 fallback, defaults, and unknown values
    assert tm.normalize_source_lang("en-AU") == "en"
    assert tm.normalize_source_lang("zh-Hans-CN") == "zh-hans"
    assert tm.normalize_source_lang("zh-Hant-TW") == "zh-hant"
    assert tm.normalize_source_lang("ca-ES") == "ca"
    assert tm.normalize_source_lang("") == "en"
    assert tm.normalize_source_lang(None) == "en"
    assert tm.normalize_source_lang("Klingon") == "klingon"


def test_source_lang_tag_preserves_bcp47_subtags():
    assert tm.source_lang_tag("English") == "en"
    assert tm.source_lang_tag("Chinese") == "zh"
    assert tm.source_lang_tag("") == "en"
    assert tm.source_lang_tag(None) == "en"
    assert tm.source_lang_tag("zh-CN") == "zh-cn"
    assert tm.source_lang_tag("zh_CN") == "zh-cn"
    assert tm.source_lang_tag("zh-Hans-CN") == "zh-hans-cn"
    assert tm.source_lang_tag("zh_Hans_CN") == "zh-hans-cn"
    assert tm.source_lang_tag("en-US") == "en-us"
    assert tm.source_lang_tag("pt-BR") == "pt-br"


@pytest.mark.parametrize(
    ("src_lang", "tgt_code", "expected_src", "expected_tgt", "src_text", "tgt_text"),
    [
        ("zh-CN", "zh-TW", "zh-cn", "zh-tw", "欢迎来到酒馆。", "歡迎來到酒館。"),
        ("en-US", "en-GB", "en-us", "en-gb", "Check your armor color.", "Check your armour colour."),
        ("pt-BR", "pt-PT", "pt-br", "pt-pt", "Você encontrou uma tela.", "Encontraste um ecrã."),
        ("en", "en-GB", "en", "en-gb", "Favorite harbor.", "Favourite harbour."),
        ("zh_Hans_CN", "zh_Hant_TW", "zh-hans-cn", "zh-hant-tw", "游戏开始", "遊戲開始"),
    ],
)
def test_tmx_roundtrip_preserves_regional_same_base_pairs(
    src_lang, tgt_code, expected_src, expected_tgt, src_text, tgt_text
):
    raw_tmx = interchange.build_tmx(
        [{"uid": "u1", "source": src_text, "target": tgt_text}],
        src_lang,
        tgt_code,
    )
    root = ET.fromstring(raw_tmx.decode("utf-8"))
    header = root.find("header")
    assert header is not None
    assert header.attrib["srclang"] == expected_src
    tuvs = root.findall("./body/tu/tuv")
    assert len(tuvs) == 2
    assert tuvs[0].attrib["{http://www.w3.org/XML/1998/namespace}lang"] == expected_src
    assert tuvs[1].attrib["{http://www.w3.org/XML/1998/namespace}lang"] == expected_tgt

    parsed = interchange.parse_tmx(raw_tmx, src_lang, tgt_code)
    assert len(parsed) == 1
    assert parsed[0]["uid"] == "u1"
    assert parsed[0]["source"] == src_text
    assert parsed[0]["target"] == tgt_text


def test_tmx_same_base_rejects_third_regional_variant_and_keeps_cross_base_fallback():
    # Same-base pair (zh-CN -> zh-TW): zh-HK must NOT match zh-TW when base fallback is disabled
    tmx_zh = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<tmx version="1.4"><header srclang="zh-CN" datatype="plaintext"/><body>'
        '<tu tuid="u1">'
        '<tuv xml:lang="zh-CN"><seg>欢迎</seg></tuv>'
        '<tuv xml:lang="zh-HK"><seg>歡迎光臨</seg></tuv>'
        '</tu>'
        '<tu tuid="u2">'
        '<tuv xml:lang="zh-CN"><seg>再见</seg></tuv>'
        '<tuv xml:lang="zh-TW"><seg>再見</seg></tuv>'
        '</tu>'
        '</body></tmx>'
    ).encode("utf-8")
    valid = interchange.parse_tmx(tmx_zh, "zh-CN", "zh-TW")
    assert len(valid) == 1
    assert valid[0]["uid"] == "u2"
    assert valid[0]["source"] == "再见"
    assert valid[0]["target"] == "再見"

    all_recs = interchange.parse_tmx(tmx_zh, "zh-CN", "zh-TW", include_invalid=True)
    assert len(all_recs) == 2
    assert all_recs[0]["uid"] == "u1"
    assert "Missing target segment (zh-tw)" in all_recs[0]["error"]

    # Cross-base pair (en -> el): regional tags en-US and el-GR still match via base-language fallback
    tmx_cross = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<tmx version="1.4"><header srclang="en" datatype="plaintext"/><body>'
        '<tu tuid="c1">'
        '<tuv xml:lang="en-US"><seg>Welcome</seg></tuv>'
        '<tuv xml:lang="el-GR"><seg>Καλώς ήρθες</seg></tuv>'
        '</tu>'
        '</body></tmx>'
    ).encode("utf-8")
    cross = interchange.parse_tmx(tmx_cross, "en", "el")
    assert len(cross) == 1
    assert cross[0]["source"] == "Welcome"
    assert cross[0]["target"] == "Καλώς ήρθες"


def test_tmx_regional_same_base_api_roundtrip_and_dtd_rejection(tmp_path, isolated_projects, client):
    p = Project.create(
        "Regional ZH",
        "bg3",
        "Traditional Chinese",
        "zh-TW",
        source_lang="zh-CN",
    )
    try:
        from localie.core.project import text_hash

        stamp = db.now()
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, target, status, origin, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("z1", 1, "欢迎来到酒馆。", text_hash("欢迎来到酒馆。"), "ui", "歡迎來到酒館。", "reviewed", "human", stamp),
            )
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, status, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                ("z2", 1, "再见，旅人。", text_hash("再见，旅人。"), "ui", "new", stamp),
            )
        tm.sync_project(p)

        exp = client.get(f"/api/p/{p.slug}/interchange/export?format=tmx&scope=translated", headers=_headers())
        assert exp.status_code == 200
        exp_root = ET.fromstring(exp.content.decode("utf-8"))
        assert exp_root.find("header").attrib["srclang"] == "zh-cn"

        upload_tmx = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<tmx version="1.4"><header srclang="zh-CN" datatype="plaintext"/><body>'
            '<tu tuid="z2">'
            '<tuv xml:lang="zh-CN"><seg>再见，旅人。</seg></tuv>'
            '<tuv xml:lang="zh-TW"><seg>再見，旅人。</seg></tuv>'
            '</tu>'
            '</body></tmx>'
        ).encode("utf-8")

        tm_imp = client.post(
            f"/api/p/{p.slug}/tm/import",
            files={"file": ("zh.tmx", upload_tmx, "application/x-tmx+xml")},
            data={"dry_run": "false"},
            headers=_headers(),
        )
        assert tm_imp.status_code == 200
        assert tm_imp.json()["imported"] == 1
        # the loaded memory fills the matching string at once; empty it again for the string import below
        assert tm_imp.json()["pretranslated"] == 1
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target=NULL, status='new', origin=NULL WHERE uid='z2'")

        str_imp = client.post(
            f"/api/p/{p.slug}/interchange/import",
            files={"file": ("zh.tmx", upload_tmx, "application/x-tmx+xml")},
            data={"conflict_mode": "fill_empty", "dry_run": "false"},
            headers=_headers(),
        )
        assert str_imp.status_code == 200
        assert str_imp.json()["updated"] == 1
        assert p.conn.execute("SELECT target FROM units WHERE uid='z2'").fetchone()["target"] == "再見，旅人。"

        dtd_tmx = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<!DOCTYPE tmx [<!ENTITY boom "PAYLOAD">]>\n'
            b'<tmx version="1.4"><header srclang="zh-CN" datatype="plaintext"/><body>'
            b'<tu tuid="z2"><tuv xml:lang="zh-CN"><seg>&boom;</seg></tuv>'
            b'<tuv xml:lang="zh-TW"><seg>ok</seg></tuv></tu></body></tmx>'
        )
        r_tm = client.post(
            f"/api/p/{p.slug}/tm/import",
            files={"file": ("dtd.tmx", dtd_tmx, "application/x-tmx+xml")},
            data={"dry_run": "true"},
            headers=_headers(),
        )
        assert r_tm.status_code == 400
        assert "DTD" in r_tm.json()["detail"]

        r_str = client.post(
            f"/api/p/{p.slug}/interchange/import",
            files={"file": ("dtd.tmx", dtd_tmx, "application/x-tmx+xml")},
            data={"conflict_mode": "fill_empty", "dry_run": "true"},
            headers=_headers(),
        )
        assert r_str.status_code == 400
        assert "DTD" in r_str.json()["detail"]
    finally:
        p.close()


def test_import_entries_uses_indexed_hash_lookup_not_full_scan(tmp_path, isolated_projects, monkeypatch):
    from localie.core.project import text_hash

    p = _create_project(tmp_path, "Hash Lookup", [("u1", "Keep moving.")])
    try:
        # Seed workspace tm.db with several unrelated entries plus two known entries
        seed_segments = [
            {"uid": f"seed-{i}", "source": f"Unrelated segment {i}.", "target": f"Άσχετο {i}."}
            for i in range(25)
        ] + [
            {"uid": "s-match-same", "source": "Keep moving.", "target": "Συνέχισε."},
            {"uid": "s-match-diff", "source": "Hold the line.", "target": "Κράτα τη γραμμή."},
        ]
        seeded = tm.import_entries(p, seed_segments, source_slug="tmx:seed", dry_run=False)
        assert seeded["imported"] == 27

        # Spy on _lookup_exact_conn to verify only unique valid incoming hashes are queried
        queried_batches: list[list[str]] = []
        orig_lookup = tm._lookup_exact_conn

        def _spy_lookup(conn, src_lang, tgt_code, hashes, **kwargs):
            h_list = list(hashes)
            queried_batches.append(h_list)
            # Verify the exact SQL plan uses ix_tm_lookup
            if h_list:
                placeholders = ",".join("?" * len(h_list))
                plan_rows = conn.execute(
                    f"EXPLAIN QUERY PLAN SELECT id, source_hash, source, target, project_slug, origin, status, updated_at "
                    f"FROM tm_entries WHERE source_lang=? AND target_code=? AND source_hash IN ({placeholders})",
                    [src_lang, tgt_code, *h_list],
                ).fetchall()
                plan_text = "\n".join(r[3] for r in plan_rows)
                assert "ix_tm_lookup" in plan_text
            return orig_lookup(conn, src_lang, tgt_code, h_list, **kwargs)

        monkeypatch.setattr(tm, "_lookup_exact_conn", _spy_lookup)

        incoming = [
            {"uid": "in-1", "source": "Keep moving.", "target": "Συνέχισε."},          # matched (same)
            {"uid": "in-2", "source": "Hold the line.", "target": "Κρατήστε τη γραμμή."},  # matched (updated)
            {"uid": "in-3", "source": "Brand new line.", "target": "Νέα γραμμή."},      # new
            {"uid": "in-4", "source": "Brand new line.", "target": "Διπλότυπο."},       # duplicate hash -> skipped
            {"uid": "in-5", "source": "   ", "target": "Κενή πηγή."},                   # invalid
            {"uid": "in-6", "source": "Bad row", "target": "Κακό", "error": "Missing target"},  # invalid
        ]

        dry = tm.import_entries(p, incoming, source_slug="tmx:incoming", dry_run=True)
        assert len(queried_batches) == 1
        assert queried_batches[0] == [
            text_hash("Keep moving."),
            text_hash("Hold the line."),
            text_hash("Brand new line."),
        ]
        assert dry["dry_run"] is True
        assert dry["total"] == 6
        assert dry["new"] == 1
        assert dry["matched"] == 2
        assert dry["imported"] == 3
        assert dry["invalid"] == 2
        assert dry["skipped"] == 3  # 2 invalid + 1 duplicate hash
        assert len(dry["errors"]) == 2
        assert [row["action"] for row in dry["preview"]] == ["matched", "matched", "new", "invalid", "invalid"]
        assert dry["preview"][0]["reason"] == "Already in workspace TM"
        assert dry["preview"][1]["reason"] == "Updates existing TM segment"
        assert dry["preview"][1]["old_target"] == "Κράτα τη γραμμή."

        committed = tm.import_entries(p, incoming, source_slug="tmx:incoming", dry_run=False)
        assert committed["dry_run"] is False
        assert committed["new"] == 1
        assert committed["matched"] == 2
        assert committed["imported"] == 3
        assert committed["invalid"] == 2
        assert committed["skipped"] == 3
        assert tm.workspace_stats(p)["total_segments"] == 30  # 27 from seed + 3 from tmx:incoming
    finally:
        p.close()


def test_tm_sync_gates_blocking_error_flags_across_sync_functions_and_api(tmp_path, isolated_projects, client):
    from localie.core.project import text_hash

    p = Project.create("Error Gate TM", "bg3", "German", "de")
    try:
        stamp = db.now()
        err_flags = json.dumps([{"level": "error", "code": "markup", "msg": "missing placeholder {0}"}])
        warn_flags = json.dumps([{"level": "warning", "code": "kept", "msg": "left unchanged"}])
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, target, status, origin, flags, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("e1", 1, "Deal {0} damage.", text_hash("Deal {0} damage."), "rules", "Verursache Schaden.", "checked", "agent:claude", err_flags, stamp),
            )
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, target, status, origin, flags, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("e2", 1, "Heal {0} HP.", text_hash("Heal {0} HP."), "rules", "Heile LP.", "reviewed", "human", err_flags, stamp),
            )
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, target, status, origin, flags, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("e3", 1, "Restore {0} MP.", text_hash("Restore {0} MP."), "rules", "Stelle MP wieder her.", "translated", "agent:claude", err_flags, stamp),
            )
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, target, status, origin, flags, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("e4", 1, "Gain [1] XP.", text_hash("Gain [1] XP."), "rules", None, "new", None, None, stamp),
            )

        rows = {
            r["uid"]: r
            for r in p.conn.execute("SELECT id, uid, source, source_hash, target, status, origin, flags, updated_at FROM units")
        }

        # 1. sync_project, sync_unit_ids, and sync_units all reject checked/reviewed rows with error flags
        assert tm.sync_project(p) == 0
        assert tm.sync_unit_ids(p, [rows["e1"]["id"], rows["e2"]["id"]]) == 0
        assert tm.sync_units(p, [rows["e1"], rows["e2"]]) == 0
        assert tm.lookup_exact(p, [rows["e1"]["source_hash"], rows["e2"]["source_hash"]]) == {}

        # 2. Bulk-approve on an errored unit must not sync it into tm.db
        res_bulk = client.post(
            f"/api/p/{p.slug}/units/bulk",
            json={"action": "approve", "ids": [rows["e3"]["id"]]},
            headers=_headers(),
        )
        assert res_bulk.status_code == 200
        assert tm.lookup_exact(p, [rows["e3"]["source_hash"]]) == {}

        # 3. Warning-only flags are still allowed to sync
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, target, status, origin, flags, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("w1", 1, "Shadowheart", text_hash("Shadowheart"), "name", "Shadowheart", "reviewed", "human", warn_flags, stamp),
            )
        assert tm.sync_project(p) == 1
        found = tm.lookup_exact(p, [text_hash("Shadowheart")])
        assert text_hash("Shadowheart") in found

        # 4. Single-unit force-save with approve=True on an errored translation must not sync it into tm.db
        res_save = client.put(
            f"/api/p/{p.slug}/units/{rows['e4']['id']}",
            json={"target": "Erhalte EP.", "approve": True, "force": True},
            headers=_headers(),
        )
        assert res_save.status_code == 200
        assert res_save.json()["ok"] is True
        assert tm.lookup_exact(p, [rows["e4"]["source_hash"]]) == {}
    finally:
        p.close()


def test_iter_workspace_entries_keyset_plan_and_streaming_export(tmp_path, isolated_projects):
    import asyncio

    p_el = _create_project(tmp_path, "Stream EL", [("e1", "One.")], target_lang="Greek", target_code="el")
    p_fr = _create_project(tmp_path, "Stream FR", [("f1", "One.")], target_lang="French", target_code="fr")
    slug = p_el.slug
    tm_path = tm.tm_db_path(p_el)
    try:
        # Interleave Greek and French segments so id gaps exist for each language pair
        for i in range(1, 6):
            tm.import_entries(
                p_el,
                [{"uid": f"el-{i}", "source": f"Greek line {i}", "target": f"Ελληνικά {i}"}],
                source_slug="tmx:el",
                dry_run=False,
            )
            tm.import_entries(
                p_fr,
                [{"uid": f"fr-{i}", "source": f"French line {i}", "target": f"Français {i}"}],
                source_slug="tmx:fr",
                dry_run=False,
            )

        # Verify EXPLAIN QUERY PLAN has no USE TEMP B-TREE FOR ORDER BY (before and after ANALYZE)
        with db.pooled(tm_path, initialize=False) as conn:
            tm.init_tm(conn)
            for run_analyze in (False, True):
                if run_analyze:
                    conn.execute("ANALYZE")
                plan = "\n".join(
                    r[3]
                    for r in conn.execute(
                        "EXPLAIN QUERY PLAN " + tm._WORKSPACE_EXPORT_PAGE_SQL,
                        ("en", "el", 0, 2),
                    ).fetchall()
                )
                assert "USE TEMP B-TREE FOR ORDER BY" not in plan.upper(), plan
                assert "INTEGER PRIMARY KEY" in plan.upper(), plan

        # Keyset pagination yields bounded pages in ascending id order for only en->el
        pages = list(tm.iter_workspace_entries(p_el, page_size=2))
        assert [len(pg) for pg in pages] == [2, 2, 1]
        flat = [row for pg in pages for row in pg]
        assert [r["id"] for r in flat] == sorted(r["id"] for r in flat)
        assert [r["source"] for r in flat] == [f"Greek line {i}" for i in range(1, 6)]

        # Streaming TMX export yields header + per-page chunks + footer and matches build_tmx for same order
        chunks, filename, media_type = interchange.stream_workspace_tm_tmx(p_el, page_size=2)
        chunk_list = list(chunks)
        assert len(chunk_list) == 5  # header + 3 pages + footer
        assert filename == "workspace-tm-en-el.tmx"
        assert media_type == "application/x-tmx+xml; charset=utf-8"
        streamed_bytes = b"".join(chunk_list)
        assert streamed_bytes == interchange.build_tmx(flat, "en", "el")
        root = ET.fromstring(streamed_bytes.decode("utf-8"))
        assert root.tag == "tmx"
        assert root.attrib["version"] == "1.4"
        assert len(root.findall("./body/tu")) == 5
    finally:
        p_el.close()
        p_fr.close()

    def _checked_out(path: Path) -> int:
        key = str(path.resolve())
        return sum(k == key for k, _ in db._CHECKED_OUT.values())

    # Mid-stream client disconnect must deterministically release both project DB and tm.db connections
    async def _check_disconnect():
        resp = server.tm_export(slug)
        it = resp.body_iterator
        header_chunk = await anext(it)
        assert b"<tmx" in header_chunk
        first_page = await anext(it)
        assert b"<tu" in first_page
        assert _checked_out(tm_path) >= 1
        await it.aclose()
        assert _checked_out(p_el.folder / "localie.db") == 0
        assert _checked_out(tm_path) == 0

    asyncio.run(_check_disconnect())


def test_tm_import_offloads_to_threadpool_without_blocking_event_loop(tmp_path, isolated_projects, monkeypatch):
    import asyncio
    import io
    import time
    from starlette.datastructures import UploadFile

    p = _create_project(tmp_path, "Async TM Import", [
        ("a1", "Open the door."),
        ("a2", "Close the window."),
    ])
    slug = p.slug
    p.close()

    tmx_payload = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<tmx version="1.4"><header srclang="en" datatype="plaintext"/><body>'
        '<tu tuid="a1">'
        '<tuv xml:lang="en"><seg>Open the door.</seg></tuv>'
        '<tuv xml:lang="el"><seg>Άνοιξε την πόρτα.</seg></tuv>'
        '</tu>'
        '</body></tmx>'
    ).encode("utf-8")

    orig_import = tm.import_entries
    orig_pretranslate = tm.pretranslate_project

    def _slow_import(*args, **kwargs):
        time.sleep(0.08)
        return orig_import(*args, **kwargs)

    def _slow_pretranslate(*args, **kwargs):
        time.sleep(0.08)
        return orig_pretranslate(*args, **kwargs)

    monkeypatch.setattr(tm, "import_entries", _slow_import)
    monkeypatch.setattr(tm, "pretranslate_project", _slow_pretranslate)

    async def _run_with_monitor(dry_run: bool) -> tuple[dict, int, float]:
        ticks = 0
        max_gap = 0.0
        stop = False

        async def _ticker():
            nonlocal ticks, max_gap
            last = time.monotonic()
            while not stop:
                await asyncio.sleep(0.01)
                now = time.monotonic()
                gap = now - last
                if gap > max_gap:
                    max_gap = gap
                last = now
                ticks += 1

        task = asyncio.create_task(_ticker())
        try:
            uf = UploadFile(filename="async.tmx", file=io.BytesIO(tmx_payload))
            res = await server.tm_import(slug, file=uf, dry_run=dry_run)
            return res, ticks, max_gap
        finally:
            stop = True
            await task

    dry_res, dry_ticks, dry_max_gap = asyncio.run(_run_with_monitor(dry_run=True))
    assert dry_res["dry_run"] is True
    assert dry_res["new"] == 1
    assert dry_ticks >= 3, f"event loop blocked during dry-run tm_import (ticks={dry_ticks})"
    assert dry_max_gap < 0.06, f"event loop stalled for {dry_max_gap:.3f}s during dry-run tm_import"

    commit_res, commit_ticks, commit_max_gap = asyncio.run(_run_with_monitor(dry_run=False))
    assert commit_res["dry_run"] is False
    assert commit_res["imported"] == 1
    assert commit_res["pretranslated"] == 1
    assert commit_ticks >= 6, f"event loop blocked during commit tm_import (ticks={commit_ticks})"
    assert commit_max_gap < 0.06, f"event loop stalled for {commit_max_gap:.3f}s during commit tm_import"


def test_pretranslate_accepts_kept_original_tm_match_with_kept_warning(tmp_path, isolated_projects):
    from localie.core.project import text_hash

    src_text = "The Watch of the Citadel"
    sh = text_hash(src_text)
    stamp = db.now()

    p_src = Project.create("Kept Source", "bg3", "German", "de")
    p_dst = Project.create("Kept Dest", "bg3", "German", "de")
    try:
        with db.Tx(p_src.conn):
            p_src.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, target, status, origin, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("k1", 1, src_text, sh, "name", src_text, "reviewed", "human", stamp),
            )
        assert tm.sync_project(p_src) == 1

        with db.Tx(p_dst.conn):
            p_dst.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, status, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                ("k1", 1, src_text, sh, "name", "new", stamp),
            )

        res = tm.pretranslate_project(p_dst, conflict_mode="fill_empty", dry_run=False)
        assert res["matched"] == 1
        assert res["valid"] == 1
        assert res["invalid"] == 0
        assert res["updated"] == 1

        row = p_dst.conn.execute("SELECT target, status, flags FROM units WHERE uid='k1'").fetchone()
        assert row["target"] == src_text
        assert row["status"] == "translated"
        flags = json.loads(row["flags"] or "[]")
        assert any(i["code"] == "kept" and i["level"] == "warning" for i in flags), flags
        assert not any(i["code"] == "untranslated" for i in flags), flags
    finally:
        p_src.close()
        p_dst.close()


