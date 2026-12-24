"""Unified multi-form QA, glossary propagation, dismissals, FTS, and requeue tests."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from localie import formats
from localie.core import db, gamefolder, glossary, interchange, plurals, project as proj_mod, qa, tasks
from localie.core.project import unit_hash
from localie.server import app as server

AUTH = {"X-Localie-Token": server.API_TOKEN}


def _seed_russian_po_project(
    tmp_path: Path,
    monkeypatch,
    po_text: str,
    name: str = "Russian Quest",
) -> tuple[proj_mod.Project, Path]:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    loc = game_dir / "locale"
    loc.mkdir(parents=True, exist_ok=True)
    rel = "locale/en.po"
    po_bytes = po_text.encode("utf-8")
    (game_dir / rel).write_bytes(po_bytes)
    fmt = formats.get("po")
    opts = fmt.detect(po_bytes, rel, "en")
    resources = [{
        "id": "r00",
        "path": rel,
        "format": "po",
        "options": opts,
        "language": "en",
        "install": "replace",
        "strings": 1,
    }]
    created = gamefolder.create_project(
        name, "Russian", "ru", str(game_dir), resources, name, {"id": "custom"}
    )
    p = proj_mod.Project(projects_dir / created["slug"])
    p.update_settings({"auto_pretranslate_tm": False, "share_tm": False, "use_workspace_glossary": False})
    return p, game_dir


BASE_RU_PO = (
    'msgid ""\n'
    'msgstr ""\n'
    '"Content-Type: text/plain; charset=UTF-8\\n"\n'
    '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
    'msgid "One iron sword"\n'
    'msgid_plural "%d iron swords"\n'
    'msgstr[0] ""\n'
    'msgstr[1] ""\n\n'
    'msgid "Ready for battle, %s!"\n'
    'msgstr ""\n'
)


def test_qa_run_russian_valid_slavic_one_passes_and_flags_non_primary_and_feminine_errors(tmp_path: Path, monkeypatch):
    p, _ = _seed_russian_po_project(tmp_path, monkeypatch, BASE_RU_PO)
    try:
        u_plural = p.conn.execute("SELECT * FROM units WHERE source='One iron sword'").fetchone()
        u_fem = p.conn.execute("SELECT * FROM units WHERE source='Ready for battle, %s!'").fetchone()

        # 1. Valid Russian plural where "one" includes %d (covers 21, 31, ...) despite English singular omitting %d
        valid_forms = {
            "one": "%d железный меч",
            "few": "%d железных меча",
            "many": "%d железных мечей",
            "other": "%d железного меча",
        }
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, plural_forms=?, status='translated' WHERE id=?",
                (valid_forms["one"], json.dumps(valid_forms, ensure_ascii=False), u_plural["id"]),
            )
            p.conn.execute(
                "UPDATE units SET target=?, target_f=?, status='translated' WHERE id=?",
                ("Готов к бою, %s!", "Готова к бою, %s!", u_fem["id"]),
            )

        summary = qa.run(p)
        assert summary["errors"] == 0
        assert summary["by_code"].get("markup", 0) == 0
        assert p.conn.execute("SELECT flags FROM units WHERE id=?", (u_plural["id"],)).fetchone()["flags"] is None

        # 2. Inject broken placeholder in 'few', mixed script in 'many', missing 'other' category,
        #    and broken placeholder + mixed script in target_f
        broken_forms = {
            "one": "%d железный меч",
            "few": "%s железных меча",        # wrong placeholder (%s instead of %d)
            "many": "%d жeлезных мечей",      # Latin 'e' mixed into Cyrillic word
            # 'other' intentionally omitted!
        }
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, plural_forms=?, status='translated' WHERE id=?",
                (broken_forms["one"], json.dumps(broken_forms, ensure_ascii=False), u_plural["id"]),
            )
            p.conn.execute(
                "UPDATE units SET target=?, target_f=?, status='translated' WHERE id=?",
                ("Готов к бою, %s!", "Гoтова к бою!", u_fem["id"]),  # Latin 'o' + missing %s
            )

        summary2 = qa.run(p)
        assert summary2["errors"] == 2
        plural_flags = json.loads(p.conn.execute("SELECT flags FROM units WHERE id=?", (u_plural["id"],)).fetchone()["flags"])
        fem_flags = json.loads(p.conn.execute("SELECT flags FROM units WHERE id=?", (u_fem["id"],)).fetchone()["flags"])

        # Missing CLDR category 'other'
        assert any(f["code"] == "plural" and f["level"] == "error" and "other" in f["msg"] for f in plural_flags)
        # Missing placeholder in 'few'
        assert any(f["code"] == "markup" and f["msg"].startswith("few: ") for f in plural_flags)
        # Mixed script in 'many'
        assert any(f["code"] == "script" and f["msg"].startswith("many: ") for f in plural_flags)

        # Feminine variant issues prefixed clearly
        assert any(f["code"] == "markup" and f["msg"].startswith("feminine: ") for f in fem_flags)
        assert any(f["code"] == "script" and f["msg"].startswith("feminine: ") for f in fem_flags)

        # Re-running qa.run does not erase flags
        qa.run(p)
        plural_flags_after = json.loads(p.conn.execute("SELECT flags FROM units WHERE id=?", (u_plural["id"],)).fetchone()["flags"])
        assert plural_flags_after == plural_flags
    finally:
        p.close()


def test_qa_run_passes_completed_plural_dict_to_stored_as(tmp_path: Path, monkeypatch):
    p, _ = _seed_russian_po_project(tmp_path, monkeypatch, BASE_RU_PO)
    try:
        u_plural = p.conn.execute("SELECT * FROM units WHERE source='One iron sword'").fetchone()
        forms = {
            "one": "%d железный меч",
            "few": "%d железных меча",
            "many": "%d железных мечей",
            "other": "%d железного меча",
        }
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, plural_forms=?, status='translated' WHERE id=?",
                (forms["one"], json.dumps(forms, ensure_ascii=False), u_plural["id"]),
            )

        seen_payloads: list[dict] = []

        def fake_stored_as(texts: dict):
            seen_payloads.append(dict(texts))
            # Simulate a format error triggered by the 'other' plural form
            out = {}
            for uid, val in texts.items():
                if isinstance(val, dict) and val.get("other") == "%d железного меча":
                    out[uid] = None
            return out

        monkeypatch.setattr(p.adapter, "stored_as", fake_stored_as)
        summary = qa.run(p)
        assert summary["by_code"].get("format") == 1
        assert seen_payloads and isinstance(seen_payloads[0][u_plural["uid"]], dict)
        assert set(seen_payloads[0][u_plural["uid"]].keys()) == {"one", "few", "many", "other"}
        flags = json.loads(p.conn.execute("SELECT flags FROM units WHERE id=?", (u_plural["id"],)).fetchone()["flags"])
        assert any(f["code"] == "format" for f in flags)
    finally:
        p.close()


def test_inconsistent_counts_detects_plural_forms_and_target_f_divergence(tmp_path: Path, monkeypatch):
    p, _ = _seed_russian_po_project(tmp_path, monkeypatch, BASE_RU_PO)
    try:
        sh = unit_hash("One iron sword", "%d iron swords")
        forms_a = {"one": "%d железный меч", "few": "%d железных меча", "many": "%d железных мечей", "other": "%d железного меча"}
        forms_b = {"one": "%d железный меч", "few": "%d стальных меча", "many": "%d железных мечей", "other": "%d железного меча"}
        forms_a_reordered = {"other": "%d железного меча", "many": "%d железных мечей", "few": "%d железных меча", "one": "%d железный меч"}

        with db.Tx(p.conn):
            p.conn.execute("DELETE FROM units")
            # Pair 1: identical primary target, divergent 'few' plural form -> inconsistent
            p.conn.execute(
                "INSERT INTO units(uid, kind, source, source_plural, source_hash, target, plural_forms, status) "
                "VALUES (?,?,?,?,?,?,?,'translated')",
                ("p1", "ui", "One iron sword", "%d iron swords", sh, forms_a["one"], json.dumps(forms_a, ensure_ascii=False)),
            )
            p.conn.execute(
                "INSERT INTO units(uid, kind, source, source_plural, source_hash, target, plural_forms, status) "
                "VALUES (?,?,?,?,?,?,?,'translated')",
                ("p2", "ui", "One iron sword", "%d iron swords", sh, forms_b["one"], json.dumps(forms_b, ensure_ascii=False)),
            )
            # Pair 2: identical plural_forms with different JSON key order -> NOT inconsistent
            sh2 = unit_hash("One shield", "%d shields")
            p.conn.execute(
                "INSERT INTO units(uid, kind, source, source_plural, source_hash, target, plural_forms, status) "
                "VALUES (?,?,?,?,?,?,?,'translated')",
                ("p3", "ui", "One shield", "%d shields", sh2, forms_a["one"], json.dumps(forms_a, ensure_ascii=False)),
            )
            p.conn.execute(
                "INSERT INTO units(uid, kind, source, source_plural, source_hash, target, plural_forms, status) "
                "VALUES (?,?,?,?,?,?,?,'translated')",
                ("p4", "ui", "One shield", "%d shields", sh2, forms_a["one"], json.dumps(forms_a_reordered, ensure_ascii=False)),
            )
            # Pair 3: identical target, divergent target_f -> inconsistent
            sh3 = unit_hash("Ready!")
            p.conn.execute(
                "INSERT INTO units(uid, kind, source, source_hash, target, target_f, status) "
                "VALUES (?,?,?,?,?,?,'translated')",
                ("f1", "ui", "Ready!", sh3, "Готов!", "Готова!"),
            )
            p.conn.execute(
                "INSERT INTO units(uid, kind, source, source_hash, target, target_f, status) "
                "VALUES (?,?,?,?,?,?,'translated')",
                ("f2", "ui", "Ready!", sh3, "Готов!", "Готовая!"),
            )

        total, inconsistent = qa._inconsistent_counts(p.conn)
        assert total == 6
        assert inconsistent.get(sh) == 2
        assert sh2 not in inconsistent
        assert inconsistent.get(sh3) == 2
    finally:
        p.close()


def test_send_back_archives_plural_forms_and_target_f_and_clears_columns(tmp_path: Path, monkeypatch):
    p, _ = _seed_russian_po_project(tmp_path, monkeypatch, BASE_RU_PO)
    try:
        u_plural = p.conn.execute("SELECT * FROM units WHERE source='One iron sword'").fetchone()
        forms = {
            "one": "%d железный меч",
            "few": "%s железных меча",
            "many": "%d железных мечей",
            "other": "%d железного меча",
        }
        pf_json = json.dumps(forms, ensure_ascii=False)
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, target_f=?, plural_forms=?, status='translated', origin='agent:test' WHERE id=?",
                (forms["one"], "женская форма", pf_json, u_plural["id"]),
            )
        qa.run(p)
        res = qa.send_back(p, ["markup"])
        assert res["count"] == 1

        after = p.conn.execute("SELECT status, target, target_f, plural_forms, flags FROM units WHERE id=?", (u_plural["id"],)).fetchone()
        assert after["status"] == "new"
        assert after["target"] is None
        assert after["target_f"] is None
        assert after["plural_forms"] is None
        assert after["flags"] is None

        hist = p.conn.execute(
            "SELECT target, target_f, plural_forms, origin FROM history WHERE unit_id=? ORDER BY id DESC LIMIT 1",
            (u_plural["id"],),
        ).fetchone()
        assert hist["target"] == forms["one"]
        assert hist["target_f"] == "женская форма"
        assert json.loads(hist["plural_forms"]) == forms
        assert hist["origin"] == "agent:test"
    finally:
        p.close()


def test_dismissal_invalidation_on_plural_and_feminine_edits_and_migration_idempotency(tmp_path: Path):
    db_path = tmp_path / "legacy_dismissals.db"
    conn = db.connect(db_path)
    conn.executescript(db.SCHEMA)
    before = db.MIGRATIONS.index(db._plural_fts_and_dismissals)
    for step in db.MIGRATIONS[:before]:
        step(conn)
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)", (str(before),))

    forms = {"one": "%d меч", "few": "%d меча", "many": "%d мечей", "other": "%d меча"}
    pf_json = json.dumps(forms, ensure_ascii=False)
    stamp = db.now()
    with db.Tx(conn):
        # 1. Plain non-plural unit with legacy dismissal -> MUST survive migration
        u_plain = conn.execute(
            "INSERT INTO units(uid, kind, source, source_hash, target, status) VALUES ('u1','ui','Hello','h1','Привет','translated')"
        ).lastrowid
        conn.execute(
            "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
            (u_plain, "latin", db.target_hash("Привет"), stamp),
        )
        # 2. Plural unit with legacy single-target dismissal -> MUST be invalidated by migration
        u_pl = conn.execute(
            "INSERT INTO units(uid, kind, source, source_plural, source_hash, target, plural_forms, status) "
            "VALUES ('u2','ui','One item','%d Shadowheart relics','h2',?,?,'translated')",
            (forms["one"], pf_json),
        ).lastrowid
        conn.execute(
            "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
            (u_pl, "glossary", db.target_hash(forms["one"]), stamp),
        )
        # 3. Feminine unit with legacy single-target dismissal -> MUST be invalidated by migration
        u_fem = conn.execute(
            "INSERT INTO units(uid, kind, source, source_hash, target, target_f, status) "
            "VALUES ('u3','ui','Ready','h3','Готов','Готова','translated')"
        ).lastrowid
        conn.execute(
            "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
            (u_fem, "length", db.target_hash("Готов"), stamp),
        )
    conn.close()

    migrated = db.connect(db_path)
    try:
        db.init(migrated)
        assert db.schema_version(migrated) == db.SCHEMA_VERSION

        # Legacy non-plural dismissal preserved; legacy plural & feminine dismissals invalidated
        assert migrated.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_plain,)).fetchone()[0] == 1
        assert migrated.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_pl,)).fetchone()[0] == 0
        assert migrated.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_fem,)).fetchone()[0] == 0

        # FTS5 indexes source_plural
        hits = migrated.execute(
            "SELECT u.uid FROM units_fts f JOIN units u ON u.id=f.rowid WHERE units_fts MATCH ?",
            (glossary._fts_query("Shadowheart"),),
        ).fetchall()
        assert [r["uid"] for r in hits] == ["u2"]

        # Running migration again is idempotent
        db._plural_fts_and_dismissals(migrated)
        assert migrated.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_plain,)).fetchone()[0] == 1

        # Insert v2 dismissals for plural and feminine units, then edit non-primary plural form and target_f
        with db.Tx(migrated):
            migrated.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (u_pl, "glossary", db.target_hash(forms["one"], pf_json, None), stamp),
            )
            migrated.execute(
                "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (u_fem, "length", db.target_hash("Готов", None, "Готова"), stamp),
            )
        assert migrated.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_pl,)).fetchone()[0] == 1
        assert migrated.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_fem,)).fetchone()[0] == 1

        # Edit non-primary plural form 'few' while keeping primary 'target' unchanged -> invalidates dismissal
        forms_edited = {**forms, "few": "%d клинка"}
        with db.Tx(migrated):
            migrated.execute(
                "UPDATE units SET plural_forms=? WHERE id=?",
                (json.dumps(forms_edited, ensure_ascii=False), u_pl),
            )
        assert migrated.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_pl,)).fetchone()[0] == 0

        # Edit target_f while keeping 'target' unchanged -> invalidates dismissal
        with db.Tx(migrated):
            migrated.execute("UPDATE units SET target_f='Готовая' WHERE id=?", (u_fem,))
        assert migrated.execute("SELECT count(*) FROM dismissed_flags WHERE unit_id=?", (u_fem,)).fetchone()[0] == 0
    finally:
        migrated.close()


def test_glossary_propagate_finds_source_plural_and_flags_missing_non_primary_forms(tmp_path: Path, monkeypatch):
    po_text = (
        'msgid ""\n'
        'msgstr ""\n'
        '"Content-Type: text/plain; charset=UTF-8\\n"\n'
        '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
        'msgid "One relic"\n'
        'msgid_plural "%d Shadowheart relics"\n'
        'msgstr[0] ""\n'
        'msgstr[1] ""\n\n'
        'msgid "Follow Shadowheart"\n'
        'msgstr ""\n'
    )
    p, _ = _seed_russian_po_project(tmp_path, monkeypatch, po_text)
    try:
        u_pl = p.conn.execute("SELECT * FROM units WHERE source='One relic'").fetchone()
        u_fem = p.conn.execute("SELECT * FROM units WHERE source='Follow Shadowheart'").fetchone()

        with db.Tx(p.conn):
            gid = p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, origin, updated_at) "
                "VALUES ('Shadowheart', 'Шэдоухарт', 'character', 'approved', 'human', ?)",
                (db.now(),),
            ).lastrowid
            # Primary 'one' uses term, 'few' omits it
            forms_missing_few = {
                "one": "%d реликвия Шэдоухарт",
                "few": "%d древние реликвии",
                "many": "%d реликвий Шэдоухарт",
                "other": "%d реликвии Шэдоухарт",
            }
            p.conn.execute(
                "UPDATE units SET target=?, plural_forms=?, status='translated' WHERE id=?",
                (forms_missing_few["one"], json.dumps(forms_missing_few, ensure_ascii=False), u_pl["id"]),
            )
            # Primary target uses term, target_f omits it
            p.conn.execute(
                "UPDATE units SET target=?, target_f=?, status='translated' WHERE id=?",
                ("Следуй за Шэдоухарт", "Следуй за подругой", u_fem["id"]),
            )

        res = glossary.propagate(p.conn, p.lang, p.vocab(), term_ids=[gid], project=p)
        assert res["checked"] == 2
        assert res["flagged"] == 2
        assert res["stale"][str(gid)] == 2

        pl_flags = json.loads(p.conn.execute("SELECT flags FROM units WHERE id=?", (u_pl["id"],)).fetchone()["flags"])
        fem_flags = json.loads(p.conn.execute("SELECT flags FROM units WHERE id=?", (u_fem["id"],)).fetchone()["flags"])
        assert any(f["code"] == "glossary" and f["msg"].startswith("few: ") for f in pl_flags)
        assert any(f["code"] == "glossary" and f["msg"].startswith("feminine: ") for f in fem_flags)

        # Fix 'few' and 'target_f' -> propagate clears glossary flags
        forms_fixed = {**forms_missing_few, "few": "%d реликвии Шэдоухарт"}
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET plural_forms=? WHERE id=?",
                (json.dumps(forms_fixed, ensure_ascii=False), u_pl["id"]),
            )
            p.conn.execute(
                "UPDATE units SET target_f=? WHERE id=?",
                ("Следуй за Шэдоухарт!", u_fem["id"]),
            )
        res2 = glossary.propagate(p.conn, p.lang, p.vocab(), term_ids=[gid], project=p)
        assert res2["cleared"] == 2
        assert p.conn.execute("SELECT flags FROM units WHERE id=?", (u_pl["id"],)).fetchone()["flags"] is None
        assert p.conn.execute("SELECT flags FROM units WHERE id=?", (u_fem["id"],)).fetchone()["flags"] is None
    finally:
        p.close()


def test_qa_run_optimistic_write_guard_checks_plural_forms_and_target_f(tmp_path: Path, monkeypatch):
    p, _ = _seed_russian_po_project(tmp_path, monkeypatch, BASE_RU_PO)
    try:
        u_pl = p.conn.execute("SELECT * FROM units WHERE source='One iron sword'").fetchone()
        broken = {"one": "%d железный меч", "few": "%s железных меча", "many": "%d железных мечей", "other": "%d железного меча"}
        fixed = {**broken, "few": "%d железных меча"}
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, plural_forms=?, status='translated', flags=NULL WHERE id=?",
                (broken["one"], json.dumps(broken, ensure_ascii=False), u_pl["id"]),
            )

        # Simulate concurrent edit to plural_forms right before qa.run writes pending updates
        orig_alignment = qa.alignment

        def mutate_mid_run(project, *args, **kwargs):
            with db.Tx(project.conn):
                project.conn.execute(
                    "UPDATE units SET plural_forms=?, flags=NULL WHERE id=?",
                    (json.dumps(fixed, ensure_ascii=False), u_pl["id"]),
                )
            return orig_alignment(project, *args, **kwargs)

        monkeypatch.setattr(qa, "alignment", mutate_mid_run)
        qa.run(p)
        # Because plural_forms changed concurrently, qa.run must NOT overwrite flags with stale errors
        assert p.conn.execute("SELECT flags FROM units WHERE id=?", (u_pl["id"],)).fetchone()["flags"] is None
    finally:
        p.close()


def test_all_validation_entry_points_produce_consistent_issues(tmp_path: Path, monkeypatch):
    p, game_dir = _seed_russian_po_project(tmp_path, monkeypatch, BASE_RU_PO)
    try:
        u_pl = p.conn.execute("SELECT * FROM units WHERE source='One iron sword'").fetchone()
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, origin, updated_at) "
                "VALUES ('iron sword', 'железный меч', 'item', 'approved', 'human', ?)",
                (db.now(),),
            )

        # A plural + feminine unit with:
        # - broken placeholder in 'few' (error: markup)
        # - missing glossary term in 'many' (warning: glossary)
        # - broken placeholder in target_f (error: markup, feminine)
        forms = {
            "one": "%d железный меч",
            "few": "%s железных меча",        # wrong placeholder (%s instead of %d)
            "many": "%d стальных клинков",    # missing glossary term
            "other": "%d железного меча",
        }
        target_f = "Один железный меч"        # valid against "One iron sword", let's inject mixed script!
        target_f = "Один жeлезный меч"        # Latin 'e' in Cyrillic word -> feminine script error
        pf_json = json.dumps(forms, ensure_ascii=False)

        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, target_f=?, plural_forms=?, status='translated' WHERE id=?",
                (forms["one"], target_f, pf_json, u_pl["id"]),
            )
        row = p.conn.execute("SELECT * FROM units WHERE id=?", (u_pl["id"],)).fetchone()

        # 1. qa.run
        qa.run(p)
        qa_flags = json.loads(p.conn.execute("SELECT flags FROM units WHERE id=?", (u_pl["id"],)).fetchone()["flags"])
        expected = sorted((i["level"], i["code"], i["msg"]) for i in qa_flags)
        assert ("error", "markup", next(i["msg"] for i in qa_flags if i["code"] == "markup")) in expected
        assert any(c == "glossary" and m.startswith("many: ") for _, c, m in expected)
        assert any(c == "script" and m.startswith("feminine: ") for _, c, m in expected)

        # 2. server/app.py: _unit_raw_issues and POST /validate
        raw_server = server._unit_raw_issues(p, row)
        assert sorted((i["level"], i["code"], i["msg"]) for i in raw_server) == expected

        client = TestClient(server.app, base_url="http://localhost")
        rv = client.post(
            f"/api/p/{p.slug}/units/{u_pl['id']}/validate",
            headers=AUTH,
            json={"target": forms["one"], "plural_forms": forms, "target_f": target_f},
        )
        assert rv.status_code == 200
        assert sorted((i["level"], i["code"], i["msg"]) for i in rv.json()["issues"]) == expected

        # 3. interchange.BulkImportValidator.validate_unit
        validator = interchange.BulkImportValidator(p)
        ic_issues = validator.validate_unit(row, forms["one"], plural_forms=forms, target_f=target_f, stored=True)
        assert sorted((i["level"], i["code"], i["msg"]) for i in ic_issues) == expected

        # 4. tasks.check (batch validation)
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET status='new' WHERE id=?", (u_pl["id"],))
        info = tasks.claim(p, agent="test")
        work = Path(info["path"]) / tasks.WORK
        lines = []
        for line in work.read_text(encoding="utf-8").splitlines():
            num, sep, body = line.partition("| ")
            if sep and num.isdigit() and body == plurals.source_line(row):
                lines.append(f"{num}| {plurals.join(forms, p.lang)}")
                lines.append(f"{num}.f| {target_f}")
            else:
                lines.append(line)
        work.write_text("\n".join(lines) + "\n", encoding="utf-8")
        report = tasks.check(p, info["id"])
        n_int = p.conn.execute(
            "SELECT n FROM task_items WHERE task_id=? AND ref_id=?",
            (info["id"], u_pl["id"]),
        ).fetchone()[0]
        task_issues = list(report["errors"].get(n_int, [])) + list(report["warnings"].get(n_int, []))
        assert sorted((i["level"], i["code"], i["msg"]) for i in task_issues) == expected
        tasks.release(p, info["id"])

        # 5. project.import_source (source refresh validation)
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET status='translated' WHERE id=?", (u_pl["id"],))
        po_path = game_dir / "locale" / "en.po"
        po_path.write_text(BASE_RU_PO.replace('msgid_plural "%d iron swords"', 'msgid_plural "%d iron swords!"'), encoding="utf-8")
        diff_res = gamefolder.refresh(p, dry_run=True)
        diffs = diff_res["import"]["diffs"]
        assert len(diffs) == 1
        # dry_run omits glossary (include_glossary=False), so compare non-glossary issues
        expected_no_glossary = [x for x in expected if x[1] != "glossary"]
        # Refresh checks against new source_plural ("%d iron swords!"), so verify markup/script/feminine parity
        refresh_codes = {(i["level"], i["code"], i["msg"].split(":")[0]) for i in diffs[0]["qa_issues"]}
        assert ("error", "markup", "few") in refresh_codes
        assert ("error", "script", "feminine") in refresh_codes
    finally:
        p.close()
