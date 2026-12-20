"""Tests for workspace shared Translation Memory (tm.db), TMX 1.4b interchange, and TM pre-translation."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from localie.core import db, interchange, risk, tasks, tm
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
