"""Glossary update propagation: background flagging, risk rescoring, task hooks, coalescing, and stale counts."""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import pytest

from localie.core import db, glossary, risk, tasks, workspace_glossary
from localie.core.project import Project
from localie.server import app as server
from localie.server import jobs

from .fixtures import make_english_pak
from .test_server_guard import GOOD, TOKEN, call


def wait_job(job_id: str, seconds: float = 10.0) -> dict:
    end = time.time() + seconds
    while time.time() < end:
        j = jobs.get(job_id)
        if j and j["status"] != "running":
            return j
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish")


def api_json(method: str, path: str, body: dict | None = None) -> dict:
    payload = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = {**GOOD, **TOKEN}
    if body is not None:
        headers["content-type"] = "application/json"
    status, raw = call(method, path, headers, payload)
    assert status == 200, (status, raw)
    return json.loads(raw)


def _flags(conn, uid: str) -> list[dict]:
    raw = conn.execute("SELECT flags FROM units WHERE uid=?", (uid,)).fetchone()[0]
    return json.loads(raw) if raw else []


def _risk(conn, uid: str) -> int:
    return int(conn.execute("SELECT risk FROM units WHERE uid=?", (uid,)).fetchone()[0])


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(server, "PROJECTS_DIR", tmp_path / "projects")
    strings = [
        ("u01", "The Emerald Grove is no longer safe."),
        ("u02", "Meet me at the Emerald Grove tonight."),
        ("u03", "Emerald Grove"),
        ("u04", "Shadowheart guards the Emerald Grove."),
        ("u05", "Dedicated to Lady Shar."),
        ("u06", 'Cast <LSTag Tooltip="X">Hold</LSTag> on the enemy.'),
        ("u07", "Hold on, wait for me."),
        ("u08", "Speak to Withers at camp."),
        ("u09", "The Goblin Camp lies to the west."),
        ("u10", "Watch the Moonrise Towers from afar."),
    ]
    pak = make_english_pak(tmp_path / "English.pak", strings)
    p = Project.create("Prop Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    conn = p.conn
    with db.Tx(conn):
        # u01: uses Σμαραγδένιο Άλσος; u02: stale ("δάσος"); u03: kept identical to source;
        # u04: has non-glossary flag (punctuation) + missing both terms;
        # u05: ambiguous term with sense ("Lady"); u06: ambiguous term inside <LSTag>;
        # u07: ordinary sentence-start "Hold"; u08: human-reviewed translation;
        # u09: translated without Goblin Camp rendering; u10: translated without Moonrise Towers rendering.
        translations = [
            ("u01", "Το Σμαραγδένιο Άλσος δεν είναι πια ασφαλές.", "translated", "agent:test", None),
            ("u02", "Συνάντησέ με στο δάσος απόψε.", "translated", "agent:test", None),
            ("u03", "Emerald Grove", "translated", "agent:test", None),
            (
                "u04",
                "Η Σκιά φυλάει το δάσος?",
                "translated",
                "agent:test",
                json.dumps([{"level": "warning", "code": "punctuation", "msg": "Latin question mark"}]),
            ),
            ("u05", "Αφιερωμένο στην Κυρά Σαρ.", "translated", "agent:test", None),
            ("u06", "Ρίξε Ξόρκι στον εχθρό.", "translated", "agent:test", None),
            ("u07", "Περίμενε με λίγο.", "translated", "agent:test", None),
            ("u08", "Μίλησε στον γέρο στην κατασκήνωση.", "reviewed", "human", None),
            ("u09", "Το στρατόπεδο βρίσκεται δυτικά.", "translated", "agent:test", None),
            ("u10", "Κοίτα τους πύργους από μακριά.", "translated", "agent:test", None),
        ]
        for uid, target, status, origin, flags in translations:
            conn.execute(
                "UPDATE units SET target=?, status=?, origin=?, flags=? WHERE uid=?",
                (target, status, origin, flags, uid),
            )
        risk.rescore(conn)
    yield p
    p.close()


def test_propagate_flags_preserves_other_flags_skips_kept_and_respects_ambiguous(project):
    conn = project.conn
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Emerald Grove', 'Σμαραγδένιο Άλσος', 'location', 'approved')"
        )
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Shadowheart', 'Σάντοουχαρτ', 'character', 'approved')"
        )
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status, sense) VALUES "
            "('Lady', 'Αρχόντισσα', 'title', 'approved', 'a noblewoman title')"
        )
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status, sense) VALUES "
            "('Hold', 'Ακινητοποίηση', 'mechanic', 'approved', 'the spell effect')"
        )
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Withers', 'Γουίδερς', 'character', 'approved')"
        )

    res = glossary.propagate(
        conn,
        project.lang,
        ordinary={"hold", "lady"},
        terms=["Emerald Grove", "Shadowheart", "Lady", "Hold", "Withers"],
    )
    assert res["updated"] >= 3

    # u01 uses the rendering -> no glossary flag, risk 0
    assert _flags(conn, "u01") == []
    assert _risk(conn, "u01") == 0

    # u02 misses Emerald Grove -> glossary flag added, risk raised to 40
    assert [f["code"] for f in _flags(conn, "u02")] == ["glossary"]
    assert _risk(conn, "u02") == 40

    # u03 kept identical to source -> skipped (no glossary flag)
    assert _flags(conn, "u03") == []
    assert _risk(conn, "u03") == 0

    # u04 preserves existing punctuation flag AND adds glossary warnings
    u04_codes = [f["code"] for f in _flags(conn, "u04")]
    assert "punctuation" in u04_codes
    assert u04_codes.count("glossary") == 2
    assert _risk(conn, "u04") > 40

    # u05 has ambiguous "Lady" outside <LSTag> -> no glossary flag
    assert _flags(conn, "u05") == []
    # u06 has ambiguous "Hold" inside <LSTag> -> flagged (risk includes glossary + short length)
    assert [f["code"] for f in _flags(conn, "u06")] == ["glossary"]
    assert _risk(conn, "u06") >= 40
    # u07 has ordinary "Hold" at sentence start -> no glossary flag
    assert _flags(conn, "u07") == []

    # u08 is human/reviewed -> text/status/origin untouched and risk stays 0
    u08 = conn.execute("SELECT target, status, origin, risk FROM units WHERE uid='u08'").fetchone()
    assert u08["target"] == "Μίλησε στον γέρο στην κατασκήνωση."
    assert u08["status"] == "reviewed" and u08["origin"] == "human" and u08["risk"] == 0

    # Rejecting Shadowheart clears only Shadowheart's warning on u04 while keeping Emerald Grove & punctuation
    with db.Tx(conn):
        conn.execute("UPDATE glossary SET status='rejected' WHERE term='Shadowheart'")
    glossary.propagate(conn, project.lang, ordinary={"hold", "lady"}, terms=["Shadowheart"])
    u04_flags = _flags(conn, "u04")
    assert [f["code"] for f in u04_flags].count("punctuation") == 1
    assert [f["code"] for f in u04_flags].count("glossary") == 1
    assert "Emerald Grove" in next(f["msg"] for f in u04_flags if f["code"] == "glossary")


def test_api_edit_and_bulk_trigger_background_propagation_and_stale_counts(project):
    conn = project.conn
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Emerald Grove', 'Δάσος', 'location', 'proposed')"
        )
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Goblin Camp', 'Καταυλισμός Γκόμπλιν', 'location', 'proposed')"
        )
    eg_id = conn.execute("SELECT id FROM glossary WHERE term='Emerald Grove'").fetchone()[0]
    gc_id = conn.execute("SELECT id FROM glossary WHERE term='Goblin Camp'").fetchone()[0]

    # Non-propagating edit (note only) does not start a propagation job
    r_note = api_json("PUT", f"/api/p/{project.slug}/glossary/{eg_id}", {"note": "druids"})
    assert "propagation_job" not in r_note

    # Editing translation triggers background propagation
    r_edit = api_json(
        "PUT",
        f"/api/p/{project.slug}/glossary/{eg_id}",
        {"translation": "Σμαραγδένιο Άλσος", "status": "approved"},
    )
    assert r_edit.get("propagation_job")
    j = wait_job(r_edit["propagation_job"])
    assert j["status"] == "done"

    # u02 and u04 are missing Σμαραγδένιο Άλσος -> flagged and risk >= 40
    assert _risk(conn, "u02") == 40
    assert any(f["code"] == "glossary" for f in _flags(conn, "u02"))
    assert any(f["code"] == "glossary" for f in _flags(conn, "u04"))

    # GET /glossary exposes cached stale_count = 2 for Emerald Grove
    listing = api_json("GET", f"/api/p/{project.slug}/glossary")
    eg_row = next(r for r in listing["rows"] if r["id"] == eg_id)
    assert eg_row["stale_count"] == 2

    # Bulk approve_all_proposed flags Goblin Camp's stale translation (u09)
    r_all = api_json("POST", f"/api/p/{project.slug}/glossary/bulk", {"action": "approve_all_proposed"})
    assert r_all["count"] == 1 and r_all.get("propagation_job")
    assert wait_job(r_all["propagation_job"])["status"] == "done"
    assert _risk(conn, "u09") == 40
    assert [f["code"] for f in _flags(conn, "u09")] == ["glossary"]

    # Bulk reject clears Goblin Camp's glossary flag and lowers risk back to 0
    r_rej = api_json("POST", f"/api/p/{project.slug}/glossary/bulk", {"ids": [gc_id], "action": "rejected"})
    assert wait_job(r_rej["propagation_job"])["status"] == "done"
    assert _flags(conn, "u09") == []
    assert _risk(conn, "u09") == 0

    # Requeueing Emerald Grove sends back the 2 stale lines and updates stale_count to 0
    r_req = api_json("POST", f"/api/p/{project.slug}/glossary/{eg_id}/requeue")
    assert r_req == {"count": 2}
    listing_after = api_json("GET", f"/api/p/{project.slug}/glossary")
    eg_after = next(r for r in listing_after["rows"] if r["id"] == eg_id)
    assert eg_after["stale_count"] == 0


def test_api_add_and_delete_propagate_flags_and_risk(project):
    conn = project.conn
    r_add = api_json(
        "POST",
        f"/api/p/{project.slug}/glossary",
        {"term": "Moonrise Towers", "translation": "Πύργοι της Σεληνανατολής", "type": "location", "status": "approved"},
    )
    assert r_add.get("propagation_job")
    assert wait_job(r_add["propagation_job"])["status"] == "done"
    assert [f["code"] for f in _flags(conn, "u10")] == ["glossary"]
    assert _risk(conn, "u10") == 40

    mt_id = conn.execute("SELECT id FROM glossary WHERE term='Moonrise Towers'").fetchone()[0]
    r_del = api_json("POST", f"/api/p/{project.slug}/glossary/bulk", {"ids": [mt_id], "action": "delete"})
    assert wait_job(r_del["propagation_job"])["status"] == "done"
    assert _flags(conn, "u10") == []
    assert _risk(conn, "u10") == 0
    assert str(mt_id) not in glossary.get_stale_counts(conn)


def test_tasks_submit_glossary_and_new_terms_propagate_before_review_claim(project):
    conn = project.conn
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO glossary(term, type, status, freq) VALUES ('Goblin Camp', 'location', 'candidate', 5)"
        )

    # 1) Submit a glossary task proposing a translation for Goblin Camp
    info = tasks.claim(project, kind="glossary", agent="test", commands=False)
    work = Path(info["path"]) / tasks.GLOSSARY_WORK
    text = work.read_text(encoding="utf-8")
    out = []
    for line in text.splitlines():
        m = re.match(r"^(\d+)\| (.+)$", line)
        if m and m.group(2) == "Goblin Camp":
            line = f"{m.group(1)}| Καταυλισμός Γκόμπλιν | location | masculine | |"
        out.append(line)
    work.write_text("\n".join(out) + "\n", encoding="utf-8")
    report = tasks.submit(project, info["id"], agent="test")
    assert report["ok"]

    # Immediately flagged and rescored before next review claim
    assert [f["code"] for f in _flags(conn, "u09")] == ["glossary"]
    assert _risk(conn, "u09") == 40

    # 2) Direct ingest_new_terms with lang propagates immediately and preserves return shape
    res = glossary.ingest_new_terms(
        conn,
        [{"term": "Moonrise Towers", "translation": "Πύργοι της Σεληνανατολής", "type": "location"}],
        "agent:test",
        project.vocab(),
        lang=project.lang,
    )
    assert res == {"added": 1, "changed": 0, "conflicts": 0, "skipped": 0}
    assert [f["code"] for f in _flags(conn, "u10")] == ["glossary"]
    assert _risk(conn, "u10") == 40

    # Risk-ordered review claim picks up u09 and u10 via review_floor
    floor = risk.review_floor(conn, 20)
    assert floor > 0
    rev = tasks.claim(project, kind="review", agent="test", min_risk=floor, commands=False)
    assert rev is not None
    claimed = {
        r[0]
        for r in conn.execute(
            "SELECT u.uid FROM task_items ti JOIN units u ON u.id=ti.ref_id WHERE ti.task_id=?",
            (rev["id"],),
        )
    }
    assert {"u09", "u10"}.issubset(claimed)


def test_rapid_sequential_edits_coalesce_without_locks_or_lost_updates(project):
    conn = project.conn
    terms = [
        ("Emerald Grove", "Σμαραγδένιο Άλσος"),
        ("Goblin Camp", "Καταυλισμός Γκόμπλιν"),
        ("Moonrise Towers", "Πύργοι της Σεληνανατολής"),
    ]
    gids = []
    with db.Tx(conn):
        for t, _ in terms:
            conn.execute(
                "INSERT INTO glossary(term, translation, type, status) VALUES (?, '', 'location', 'approved')",
                (t,),
            )
            gids.append(conn.execute("SELECT id FROM glossary WHERE term=?", (t,)).fetchone()[0])

    # Fire rapid edits back-to-back across all three terms
    job_ids = []
    for gid, (_, tr) in zip(gids, terms):
        r = api_json("PUT", f"/api/p/{project.slug}/glossary/{gid}", {"translation": tr})
        if r.get("propagation_job"):
            job_ids.append(r["propagation_job"])
    assert job_ids
    for jid in dict.fromkeys(job_ids):
        j = wait_job(jid)
        assert j["status"] == "done", j

    # All three edits were propagated with zero lost updates
    assert _risk(conn, "u02") == 40
    assert _risk(conn, "u09") == 40
    assert _risk(conn, "u10") == 40


def test_coalesce_runs_at_most_one_worker_per_key():
    active = 0
    max_active = 0
    seen: list[str] = []
    lock = threading.Lock()
    gate = threading.Event()

    def fn(batch, progress):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        gate.wait(2)
        with lock:
            seen.extend(batch)
            active -= 1
        return {"count": len(batch)}

    j1 = jobs.coalesce("proj-x", "glossary-propagate", ["a"], fn)
    j2 = jobs.coalesce("proj-x", "glossary-propagate", ["b", "c"], fn)
    j3 = jobs.coalesce("proj-x", "glossary-propagate", ["d"], fn)
    assert j1 == j2 == j3
    assert jobs.active_job("proj-x") == j1
    gate.set()
    res = wait_job(j1)
    assert res["status"] == "done"
    assert max_active == 1
    assert set(seen) == {"a", "b", "c", "d"}
    assert jobs.active_job("proj-x") is None


def test_translate_submit_with_new_terms_json_propagates_to_earlier_translations(project):
    conn = project.conn
    with db.Tx(conn):
        # Seed a proposed term that already matches u09's old translation ("στρατόπεδο")
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Goblin Camp', 'Στρατόπεδο', 'location', 'proposed')"
        )
        # Add an untranslated string so we can claim and submit a translate task
        conn.execute(
            "INSERT INTO units(uid, version, source, source_hash, kind, status, updated_at) "
            "VALUES ('u99', 1, 'Hello traveller.', 'h99', 'dialogue', 'new', ?)",
            (db.now(),),
        )
    info = tasks.claim(project, kind="translate", agent="test", max_units=1, commands=False)
    folder = Path(info["path"])
    (folder / tasks.WORK).write_text("1| Γεια σου ταξιδιώτη.\n", encoding="utf-8")
    (folder / tasks.TERMS).write_text(
        json.dumps([
            {"term": "Goblin Camp", "translation": "Καταυλισμός Γκόμπλιν", "type": "location", "update": True},
        ], ensure_ascii=False),
        encoding="utf-8",
    )
    report = tasks.submit(project, info["id"], agent="test")
    assert report["ok"] and report["terms"]["changed"] == 1
    assert [f["code"] for f in _flags(conn, "u09")] == ["glossary"]
    assert _risk(conn, "u09") == 40


def test_renaming_term_clears_old_flags_and_flags_new_matches(project):
    conn = project.conn
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Goblin Camp', 'Καταυλισμός Γκόμπλιν', 'location', 'approved')"
        )
    gid = conn.execute("SELECT id FROM glossary WHERE term='Goblin Camp'").fetchone()[0]
    glossary.propagate(conn, project.lang, ordinary=project.vocab(), terms=["Goblin Camp"])
    assert [f["code"] for f in _flags(conn, "u09")] == ["glossary"]
    assert _risk(conn, "u09") == 40

    r = api_json(
        "PUT",
        f"/api/p/{project.slug}/glossary/{gid}",
        {"term": "Moonrise Towers", "translation": "Πύργοι της Σεληνανατολής"},
    )
    assert r.get("propagation_job")
    assert wait_job(r["propagation_job"])["status"] == "done"
    assert _flags(conn, "u09") == []
    assert _risk(conn, "u09") == 0
    assert [f["code"] for f in _flags(conn, "u10")] == ["glossary"]
    assert _risk(conn, "u10") == 40


def test_schema_version_matches_current_without_extra_migration(project):
    assert db.schema_version(project.conn) == db.SCHEMA_VERSION


def test_propagate_tracks_negative_workspace_ids_and_surfaces_stale_count(project):
    ws_entry = workspace_glossary.add_entry(
        {
            "source_lang": "en",
            "target_code": "el",
            "term": "Emerald Grove",
            "translation": "Σμαραγδένιο Άλσος",
            "type": "location",
        },
        projects_dir=project.folder.parent,
    )
    neg_key = str(-int(ws_entry["id"]))

    res = glossary.propagate(
        project.conn,
        project.lang,
        ordinary=project.vocab(),
        terms=["Emerald Grove"],
        project=project,
    )
    assert res["stale"] == {neg_key: 2}
    assert glossary.get_stale_counts(project.conn).get(neg_key) == 2
    assert [f["code"] for f in _flags(project.conn, "u02")] == ["glossary"]
    assert _risk(project.conn, "u02") == 40

    # Inherited workspace listing surfaces cached stale_count for negative workspace ID
    ws_listing = api_json("GET", f"/api/p/{project.slug}/glossary/workspace")
    row = next(r for r in ws_listing["rows"] if r["id"] == ws_entry["id"])
    assert row["override_state"] == "inherited"
    assert row["stale_count"] == 2


def test_workspace_mutations_and_settings_fanout_coalesced_propagation(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)

    def _make_proj(name: str, target_lang: str = "Greek", target_code: str = "el", *, use_ws: bool = True) -> Project:
        pak = make_english_pak(
            tmp_path / f"{name.lower().replace(' ', '_')}.pak",
            [
                ("u01", "Meet me at the Emerald Grove tonight."),
                ("u02", "Watch the Moonrise Towers from afar."),
            ],
        )
        p = Project.create(name, "bg3", target_lang, target_code, source_path=str(pak))
        p.import_source()
        if not use_ws:
            p.update_settings({"use_workspace_glossary": False})
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid='u01'",
                ("Συνάντησέ με στο δάσος απόψε.",),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid='u02'",
                ("Κοίτα τους πύργους από μακριά.",),
            )
            risk.rescore(p.conn)
        return p

    p_inherit = _make_proj("Inherit Alpha")
    p_opt_out = _make_proj("Opt Out Beta", use_ws=False)
    p_french = _make_proj("French Gamma", target_lang="French", target_code="fr")
    p_deleting = _make_proj("Deleting Delta")
    # Folder missing project.json must be skipped silently
    (projects_dir / "broken-folder").mkdir(parents=True, exist_ok=True)
    server._DELETING_SLUGS.add(p_deleting.slug)

    try:
        # 1) Add workspace term -> fans out only to p_inherit
        r_add = api_json(
            "POST",
            "/api/workspace/glossary",
            {
                "source_lang": "en",
                "target_code": "el",
                "term": "Emerald Grove",
                "translation": "Σμαραγδένιο Άλσος",
                "type": "location",
            },
        )
        ws_id = r_add["row"]["id"]
        neg_key = str(-int(ws_id))
        assert set(r_add.get("propagation_jobs", {}).keys()) == {p_inherit.slug}
        assert wait_job(r_add["propagation_jobs"][p_inherit.slug])["status"] == "done"

        assert [f["code"] for f in _flags(p_inherit.conn, "u01")] == ["glossary"]
        assert _risk(p_inherit.conn, "u01") == 40
        assert glossary.get_stale_counts(p_inherit.conn).get(neg_key) == 1
        assert _flags(p_opt_out.conn, "u01") == [] and _risk(p_opt_out.conn, "u01") == 0
        assert _flags(p_french.conn, "u01") == [] and _risk(p_french.conn, "u01") == 0
        assert _flags(p_deleting.conn, "u01") == [] and _risk(p_deleting.conn, "u01") == 0

        # 2) Non-propagating workspace edit (note only) does not schedule propagation
        r_note = api_json("PUT", f"/api/workspace/glossary/{ws_id}", {"note": "druids"})
        assert "propagation_jobs" not in r_note

        # 3) Editing translation to match u01 clears flag and stale count in p_inherit
        r_edit = api_json("PUT", f"/api/workspace/glossary/{ws_id}", {"translation": "δάσος"})
        assert set(r_edit.get("propagation_jobs", {}).keys()) == {p_inherit.slug}
        assert wait_job(r_edit["propagation_jobs"][p_inherit.slug])["status"] == "done"
        assert _flags(p_inherit.conn, "u01") == []
        assert _risk(p_inherit.conn, "u01") == 0
        assert neg_key not in glossary.get_stale_counts(p_inherit.conn)

        # Edit back to mismatch, then delete -> clears flag and prunes negative ID
        r_edit2 = api_json("PUT", f"/api/workspace/glossary/{ws_id}", {"translation": "Σμαραγδένιο Άλσος"})
        assert wait_job(r_edit2["propagation_jobs"][p_inherit.slug])["status"] == "done"
        assert _risk(p_inherit.conn, "u01") == 40
        assert glossary.get_stale_counts(p_inherit.conn).get(neg_key) == 1

        r_del = api_json("DELETE", f"/api/workspace/glossary/{ws_id}")
        assert set(r_del.get("propagation_jobs", {}).keys()) == {p_inherit.slug}
        assert wait_job(r_del["propagation_jobs"][p_inherit.slug])["status"] == "done"
        assert _flags(p_inherit.conn, "u01") == []
        assert _risk(p_inherit.conn, "u01") == 0
        assert neg_key not in glossary.get_stale_counts(p_inherit.conn)

        # 4) Workspace sync fans out to inheriting projects
        with db.Tx(p_opt_out.conn):
            p_opt_out.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, origin, updated_at) VALUES (?,?,?,?,?,?)",
                ("Moonrise Towers", "Πύργοι της Σεληνανατολής", "location", "approved", "human", db.now()),
            )
        r_sync = api_json("POST", "/api/workspace/glossary/sync")
        assert set(r_sync.get("propagation_jobs", {}).keys()) == {p_inherit.slug}
        assert wait_job(r_sync["propagation_jobs"][p_inherit.slug])["status"] == "done"
        assert [f["code"] for f in _flags(p_inherit.conn, "u02")] == ["glossary"]
        assert _risk(p_inherit.conn, "u02") == 40
        ws_stale_before = glossary.get_stale_counts(p_inherit.conn)
        assert any(k.startswith("-") and v == 1 for k, v in ws_stale_before.items())

        # 5) Toggling use_workspace_glossary off clears workspace flags & stale counts; toggling back on restores them
        r_off = api_json(
            "PUT",
            f"/api/p/{p_inherit.slug}/glossary/workspace/settings",
            {"use_workspace_glossary": False},
        )
        assert r_off.get("propagation_job")
        assert wait_job(r_off["propagation_job"])["status"] == "done"
        assert _flags(p_inherit.conn, "u02") == []
        assert _risk(p_inherit.conn, "u02") == 0
        assert not any(k.startswith("-") for k in glossary.get_stale_counts(p_inherit.conn))

        r_on = api_json(
            "PUT",
            f"/api/p/{p_inherit.slug}/glossary/workspace/settings",
            {"use_workspace_glossary": True},
        )
        assert r_on.get("propagation_job")
        assert wait_job(r_on["propagation_job"])["status"] == "done"
        assert [f["code"] for f in _flags(p_inherit.conn, "u02")] == ["glossary"]
        assert _risk(p_inherit.conn, "u02") == 40
        assert any(k.startswith("-") and v == 1 for k, v in glossary.get_stale_counts(p_inherit.conn).items())
    finally:
        server._DELETING_SLUGS.discard(p_deleting.slug)
        p_inherit.close()
        p_opt_out.close()
        p_french.close()
        p_deleting.close()
        db.close_all_pools()


def test_tasks_submit_defer_propagation_persists_meta_and_skips_inline(project, monkeypatch):
    conn = project.conn
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO glossary(term, type, status, freq) VALUES ('Goblin Camp', 'location', 'candidate', 5)"
        )

    called = []
    orig_propagate = glossary.propagate

    def spy_propagate(*args, **kwargs):
        called.append((args, kwargs))
        return orig_propagate(*args, **kwargs)

    monkeypatch.setattr(glossary, "propagate", spy_propagate)

    info = tasks.claim(project, kind="glossary", agent="test", commands=False)
    work = Path(info["path"]) / tasks.GLOSSARY_WORK
    out = []
    for line in work.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^(\d+)\| (.+)$", line)
        if m and m.group(2) == "Goblin Camp":
            line = f"{m.group(1)}| Καταυλισμός Γκόμπλιν | location | masculine | |"
        out.append(line)
    work.write_text("\n".join(out) + "\n", encoding="utf-8")

    report = tasks.submit(project, info["id"], agent="test", defer_propagation=True)
    assert report["ok"]
    assert report["affected_terms"] == ["Goblin Camp"]
    assert called == []
    # Persisted in meta inside submit transaction; flags not yet applied inline
    assert glossary.get_pending_propagation(conn) == ["Goblin Camp"]
    assert _flags(conn, "u09") == []
    assert _risk(conn, "u09") == 0

    # Scheduling coalesced worker completes propagation and clears pending meta
    jid = jobs.schedule_glossary_propagation(project.folder, project.slug, report["affected_terms"], persist=False)
    assert jid
    assert wait_job(jid)["status"] == "done"
    assert len(called) == 1
    assert [f["code"] for f in _flags(conn, "u09")] == ["glossary"]
    assert _risk(conn, "u09") == 40
    assert glossary.get_pending_propagation(conn) == []


def test_http_task_submit_defers_propagation_to_coalesced_job(project):
    conn = project.conn
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO glossary(term, type, status, freq) VALUES ('Goblin Camp', 'location', 'candidate', 5)"
        )
    info = tasks.claim(project, kind="glossary", agent="test", commands=False)
    work = Path(info["path"]) / tasks.GLOSSARY_WORK
    out = []
    for line in work.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^(\d+)\| (.+)$", line)
        if m and m.group(2) == "Goblin Camp":
            line = f"{m.group(1)}| Καταυλισμός Γκόμπλιν | location | masculine | |"
        out.append(line)
    work.write_text("\n".join(out) + "\n", encoding="utf-8")

    res = api_json("POST", f"/api/p/{project.slug}/tasks/{info['id']}/submit", {"agent": "test"})
    assert res["ok"] is True
    assert res.get("affected_terms") == ["Goblin Camp"]
    assert res.get("propagation_job")
    j = wait_job(res["propagation_job"])
    assert j["status"] == "done"

    assert [f["code"] for f in _flags(conn, "u09")] == ["glossary"]
    assert _risk(conn, "u09") == 40
    assert glossary.get_pending_propagation(conn) == []


def test_deferred_propagation_durability_resumes_on_project_open_and_after_cancel(project, monkeypatch):
    conn = project.conn
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Goblin Camp', 'Καταυλισμός Γκόμπλιν', 'location', 'approved')"
        )
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Moonrise Towers', 'Πύργοι της Σεληνανατολής', 'location', 'approved')"
        )
        glossary.add_pending_propagation(conn, ["Goblin Camp"])

    # 1) Simulate interrupted/cancelled propagation: pending term must stay in meta
    orig_propagate = glossary.propagate

    def cancel_propagate(*args, **kwargs):
        raise jobs.Cancelled()

    monkeypatch.setattr(glossary, "propagate", cancel_propagate)
    jid = jobs.resume_pending_glossary_propagation(project.folder, project.slug)
    assert jid
    assert wait_job(jid)["status"] == "cancelled"
    assert glossary.get_pending_propagation(conn) == ["Goblin Camp"]
    assert _flags(conn, "u09") == []

    # 2) Restore propagate and open project via GET /api/p/{slug} -> resumes and completes
    monkeypatch.setattr(glossary, "propagate", orig_propagate)
    api_json("GET", f"/api/p/{project.slug}")
    resumed_job = jobs.active_job(f"glossary_propagate:{project.slug}")
    if resumed_job:
        assert wait_job(resumed_job)["status"] == "done"
    else:
        # Job may already have finished before active_job check; poll briefly if needed
        deadline = time.time() + 5.0
        while time.time() < deadline and glossary.get_pending_propagation(conn):
            time.sleep(0.01)
    assert [f["code"] for f in _flags(conn, "u09")] == ["glossary"]
    assert _risk(conn, "u09") == 40
    assert glossary.get_pending_propagation(conn) == []

    # 3) Opening glossary list also resumes leftover pending terms
    with db.Tx(conn):
        glossary.add_pending_propagation(conn, ["Moonrise Towers"])
    listing = api_json("GET", f"/api/p/{project.slug}/glossary")
    assert listing.get("propagation_job")
    assert wait_job(listing["propagation_job"])["status"] == "done"
    assert [f["code"] for f in _flags(conn, "u10")] == ["glossary"]
    assert _risk(conn, "u10") == 40
    assert glossary.get_pending_propagation(conn) == []


def test_propagate_single_pass_no_redundant_check_terms_and_chunked_streaming(project, monkeypatch):
    conn = project.conn
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Emerald Grove', 'Σμαραγδένιο Άλσος', 'location', 'approved')"
        )
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Shadowheart', 'Σάντοουχαρτ', 'character', 'approved')"
        )
    eg_id = conn.execute("SELECT id FROM glossary WHERE term='Emerald Grove'").fetchone()[0]
    sh_id = conn.execute("SELECT id FROM glossary WHERE term='Shadowheart'").fetchone()[0]

    # Spy on check_terms and _check_terms_detailed
    check_terms_calls = 0
    detailed_calls = 0
    orig_check_terms = glossary.check_terms
    orig_detailed = glossary._check_terms_detailed

    def spy_check_terms(*args, **kwargs):
        nonlocal check_terms_calls
        check_terms_calls += 1
        return orig_check_terms(*args, **kwargs)

    def spy_detailed(*args, **kwargs):
        nonlocal detailed_calls
        detailed_calls += 1
        return orig_detailed(*args, **kwargs)

    monkeypatch.setattr(glossary, "check_terms", spy_check_terms)
    monkeypatch.setattr(glossary, "_check_terms_detailed", spy_detailed)

    messages: list[str] = []
    res = glossary.propagate(
        conn,
        project.lang,
        ordinary=project.vocab(),
        terms=["Emerald Grove", "Shadowheart"],
        progress=messages.append,
        chunk_size=2,
    )

    # Zero redundant check_terms calls; _check_terms_detailed called once per non-identical candidate
    # Candidates for Emerald Grove + Shadowheart are u01, u02, u03 (identical -> skipped), u04 -> 3 detailed calls
    assert check_terms_calls == 0
    assert detailed_calls == 3
    assert res["checked"] == 4
    assert res["stale"] == {str(eg_id): 2, str(sh_id): 1}
    assert any("Checking 2 / 4" in m for m in messages)
    assert [f["code"] for f in _flags(conn, "u02")] == ["glossary"]
    assert [f["code"] for f in _flags(conn, "u04")].count("glossary") == 2
    assert _flags(conn, "u03") == []


def test_term_usage_streams_in_bounded_chunks_preserving_order(project):
    conn = project.conn
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO glossary(term, translation, type, status) VALUES "
            "('Emerald Grove', 'Σμαραγδένιο Άλσος', 'location', 'approved')"
        )
    row = dict(conn.execute("SELECT * FROM glossary WHERE term='Emerald Grove'").fetchone())
    full = [(r["uid"], used) for r, used in glossary.term_usage(conn, row, project.lang, project.vocab(), chunk_size=500)]
    chunked = [(r["uid"], used) for r, used in glossary.term_usage(conn, row, project.lang, project.vocab(), chunk_size=1)]
    assert chunked == full
    assert [uid for uid, _ in chunked] == ["u01", "u02", "u03", "u04"]
