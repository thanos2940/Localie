"""Tests for workspace shared Translation Memory (tm.db), TMX 1.4b interchange, and TM pre-translation."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from localie.core import db, interchange, tasks, tm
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
            u1 = p2.conn.execute("SELECT target, status, origin FROM units WHERE uid='s001'").fetchone()
            assert u1["target"] == "Καλώς ήρθες στην ταβέρνα."
            assert u1["status"] == "translated"
            assert u1["origin"] == f"tm:{p1.slug}"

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

        # 3) Apply workspace TMX import
        applied = client.post(
            f"/api/p/{p.slug}/tm/import",
            files={"file": ("studio.tmx", tmx_upload, "application/x-tmx+xml")},
            data={"dry_run": "false"},
            headers=_headers(),
        )
        assert applied.status_code == 200
        assert applied.json()["imported"] == 2
        assert tm.workspace_stats(p)["total_segments"] == 3  # 1 from project + 2 from tmx:studio

        # 4) Export workspace TM as TMX
        wexp = client.get(f"/api/p/{p.slug}/tm/export", headers=_headers())
        assert wexp.status_code == 200
        wroot = ET.fromstring(wexp.content.decode("utf-8"))
        assert wroot.tag == "tmx"
        assert wroot.attrib["version"] == "1.4"
        assert len(wroot.findall("./body/tu")) == 3

        # 5) Import TMX directly into project via /api/p/{slug}/interchange/import (source-matched)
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

