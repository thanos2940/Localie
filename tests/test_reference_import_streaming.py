"""Regression tests for bounded single-pass streaming reference and source imports."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import pytest

from localie.core import db, gamefolder, interchange, project as project_mod
from localie.core.project import Project


def _make_bg3_xml(path: Path, rows: list[tuple[str, str]]) -> Path:
    body = "\n".join(
        f'  <content contentuid="{xml_escape(uid)}" version="1">{xml_escape(text)}</content>'
        for uid, text in rows
    )
    path.write_text(f'<?xml version="1.0" encoding="utf-8"?>\n<contentList>\n{body}\n</contentList>\n', encoding="utf-8")
    return path


def _fts_search(conn: sqlite3.Connection, query: str, col: str) -> list[int]:
    expr = db.fts_query(query, (col,))
    assert expr is not None
    return [
        r[0]
        for r in conn.execute(
            "SELECT rowid FROM units_fts WHERE units_fts MATCH ? ORDER BY rowid",
            (expr,),
        )
    ]


@pytest.fixture()
def isolated_projects(tmp_path, monkeypatch):
    pdir = tmp_path / "projects"
    pdir.mkdir()
    monkeypatch.setattr(project_mod, "PROJECTS_DIR", pdir)
    return pdir


def test_extract_reference_texts_no_key_duplication_and_prefix_matching(tmp_path, isolated_projects):
    """50,000 entries across 50 manifest resources must store 50,000 entries (not 2,550,000),
    and resolve exact uid first, then valid <resource_id>: prefixes only."""
    game_dir = tmp_path / "game50"
    game_dir.mkdir()
    resources = []
    for i in range(1, 51):
        rid = f"r{i:02d}"
        fname = f"res_{i:02d}.csv"
        (game_dir / fname).write_text(f"key,en\nSHARED_{i},Hello {i}\nCOMMON,Common text\n", encoding="utf-8")
        resources.append({
            "id": rid,
            "path": fname,
            "format": "csv",
            "options": {"delimiter": ",", "quoting": True, "header": True, "key_col": 0, "text_col": 1},
            "language": "en",
            "install": "replace",
            "strings": 2,
        })

    res = gamefolder.create_project(
        name="Many Resources",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=resources,
        title="Many Resources",
        engine={"name": "Custom"},
        source_lang="en",
    )

    # Build a 50,000-entry reference CSV
    ref_csv = tmp_path / "ref_50k.csv"
    lines = ["key,el", "r01:COMMON,Ακριβές ταίριασμα", "COMMON,Κοινό κείμενο"]
    lines.extend(f"KEY_{i},Κείμενο {i}" for i in range(49_998))
    ref_csv.write_text("\n".join(lines) + "\n", encoding="utf-8")

    p = Project(isolated_projects / res["slug"])
    try:
        # Insert an unlisted resource prefix row to verify invalid prefixes are NOT matched
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, status, updated_at) "
                "VALUES ('r99:COMMON', 1, 'Common text', 'h99', 'dialogue', 'new', ?)",
                (db.now(),),
            )

        extracted = p._extract_reference_texts(str(ref_csv))
        assert len(extracted) == 50_000

        imp = p.import_reference(str(ref_csv), as_editable=True)
        assert imp["reference_total"] == 50_000
        # 50 valid resources have COMMON -> 50 matched; r99:COMMON must NOT match
        assert imp["matched"] == 50
        assert imp["editable_imported"] == 50

        r01 = p.conn.execute("SELECT ref, target FROM units WHERE uid='r01:COMMON'").fetchone()
        r02 = p.conn.execute("SELECT ref, target FROM units WHERE uid='r02:COMMON'").fetchone()
        r99 = p.conn.execute("SELECT ref, target FROM units WHERE uid='r99:COMMON'").fetchone()
        assert r01["ref"] == "Ακριβές ταίριασμα"
        assert r01["target"] == "Ακριβές ταίριασμα"
        assert r02["ref"] == "Κοινό κείμενο"
        assert r02["target"] == "Κοινό κείμενο"
        assert r99["ref"] is None
        assert r99["target"] is None
    finally:
        p.close()


def test_single_update_and_single_fts_trigger_per_row(tmp_path, isolated_projects):
    """as_editable=True executes at most one UPDATE units statement per matched row
    and fires units_au once per row instead of twice, even when risk > 0."""
    src_xml = _make_bg3_xml(
        tmp_path / "en.xml",
        [
            ("u1", "Shadowheart is here."),
            ("u2", "Will you stay?"),
            ("u3", "Farewell traveler."),
            ("u4", "Skipped line."),
        ],
    )
    ref_xml = _make_bg3_xml(
        tmp_path / "el.xml",
        [
            ("u1", "Η Σαντόουχαρτ είναι εδώ."),  # glossary warning -> risk >= 40
            ("u2", "Θα μείνεις?"),                # punctuation warning -> risk > 0
            ("u3", "Αντίο ταξιδιώτη."),           # clean -> risk == 0
            ("u4", "Παραλειπόμενη γραμμή."),      # skipped -> ref-only update
        ],
    )
    p = Project.create("Single Pass", "bg3", "Greek", "el", source_path=str(src_xml))
    p.import_source()
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET status='skip' WHERE uid='u4'")
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, case_sensitive, keep_original, origin, updated_at) "
                "VALUES ('Shadowheart', 'Σκιόκαρδη', 'character', 'approved', 1, 0, 'human', ?)",
                (db.now(),),
            )
            p.conn.execute("CREATE TEMP TABLE _audit_updates(unit_id INTEGER NOT NULL)")
            p.conn.execute(
                "CREATE TEMP TRIGGER _audit_units_update AFTER UPDATE ON units BEGIN "
                "INSERT INTO _audit_updates(unit_id) VALUES (new.id); END"
            )

        from localie.core.langs import fold as orig_fold
        fold_calls = 0

        def counting_fold(s):
            nonlocal fold_calls
            fold_calls += 1
            return orig_fold(s) if s else ""

        p.conn.create_function("fold", 1, counting_fold, deterministic=True)
        try:
            res = p.import_reference(str(ref_xml), as_editable=True)
        finally:
            p.conn.create_function("fold", 1, lambda s: orig_fold(s) if s else "", deterministic=True)

        assert res["matched"] == 4
        assert res["editable_imported"] == 3

        update_rows = p.conn.execute("SELECT unit_id FROM _audit_updates ORDER BY unit_id").fetchall()
        # Exactly 4 matched rows -> exactly 1 UPDATE units per matched row (3 editable + 1 ref-only)
        assert len(update_rows) == 4
        assert len({r[0] for r in update_rows}) == 4
        # units_au invokes fold() 3 times per firing -> 4 * 3 == 12 calls (would be 21 if fired twice on editable rows)
        assert fold_calls == 12

        # Verify risk scores were still persisted accurately without a second UPDATE pass
        r1 = p.conn.execute("SELECT risk, target, ref FROM units WHERE uid='u1'").fetchone()
        r2 = p.conn.execute("SELECT risk, target, ref FROM units WHERE uid='u2'").fetchone()
        r4 = p.conn.execute("SELECT risk, target, ref, status FROM units WHERE uid='u4'").fetchone()
        assert r1["risk"] >= 40
        assert r2["risk"] > 0
        assert r4["ref"] == "Παραλειπόμενη γραμμή."
        assert r4["target"] is None
        assert r4["status"] == "skip"

        # Verify units_au trigger is still active
        trig = p.conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name='units_au'").fetchone()
        assert trig is not None
    finally:
        p.close()


def test_chunked_transactions_wal_checkpoint_and_progress(tmp_path, isolated_projects, monkeypatch):
    """Both Project.import_reference() and gamefolder.import_reference_resources()
    commit in bounded chunks, run passive WAL checkpoints, and report progress."""
    monkeypatch.setattr(interchange, "REF_IMPORT_CHUNK", 4)
    monkeypatch.setattr(interchange, "WAL_CHECKPOINT_ROWS", 8)

    # 1) Project.import_reference
    rows = [(f"u{i:02d}", f"English line {i}") for i in range(1, 14)]
    ref_rows = [(f"u{i:02d}", f"Ελληνική γραμμή {i}") for i in range(1, 14)]
    src_xml = _make_bg3_xml(tmp_path / "en_chunk.xml", rows)
    ref_xml = _make_bg3_xml(tmp_path / "el_chunk.xml", ref_rows)

    p = Project.create("Chunked BG3", "bg3", "Greek", "el", source_path=str(src_xml))
    p.import_source()
    try:
        traced: list[str] = []
        progress_msgs: list[str] = []
        p.conn.set_trace_callback(traced.append)
        try:
            res = p.import_reference(str(ref_xml), progress=progress_msgs.append, as_editable=True)
        finally:
            p.conn.set_trace_callback(None)

        assert res["matched"] == 13
        assert res["editable_imported"] == 13
        commits = [s for s in traced if s.strip().upper() == "COMMIT"]
        checkpoints = [s for s in traced if "WAL_CHECKPOINT(PASSIVE)" in s.upper()]
        # 13 rows / chunk_size 4 -> 4 chunks -> 4 commits
        assert len(commits) == 4
        # 13 rows / checkpoint_every 8 -> at least 1 passive checkpoint
        assert len(checkpoints) >= 1
        assert any("Importing reference" in m for m in progress_msgs)

        # FTS5 parity check across source, target, ref
        assert len(_fts_search(p.conn, "English", "source")) == 13
        assert len(_fts_search(p.conn, "Ελληνική", "target")) == 13
        assert len(_fts_search(p.conn, "Ελληνική", "ref")) == 13
    finally:
        p.close()

    # 2) gamefolder.import_reference_resources
    game_dir = tmp_path / "game_chunk"
    game_dir.mkdir()
    en_lines = ["key,en"] + [f"K{i:02d},Source text {i}" for i in range(1, 12)]
    el_lines = ["key,el"] + [f"K{i:02d},Μετάφραση {i}" for i in range(1, 12)]
    (game_dir / "en.csv").write_text("\n".join(en_lines) + "\n", encoding="utf-8")
    (game_dir / "el.csv").write_text("\n".join(el_lines) + "\n", encoding="utf-8")

    created = gamefolder.create_project(
        name="Chunked Generic",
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
            "strings": 11,
        }],
        title="Chunked Generic",
        engine={"name": "Custom"},
        source_lang="en",
    )
    p_gen = Project(isolated_projects / created["slug"])
    try:
        traced_gen: list[str] = []
        p_gen.conn.set_trace_callback(traced_gen.append)
        try:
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
        finally:
            p_gen.conn.set_trace_callback(None)

        assert ref_res == {"matched": 11, "editable_imported": 11}
        commits_gen = [s for s in traced_gen if s.strip().upper() == "COMMIT"]
        checkpoints_gen = [s for s in traced_gen if "WAL_CHECKPOINT(PASSIVE)" in s.upper()]
        assert len(commits_gen) == 3  # 11 / 4 -> 3 chunks
        assert len(checkpoints_gen) >= 1
        assert len(_fts_search(p_gen.conn, "Μετάφραση", "target")) == 11
        assert len(_fts_search(p_gen.conn, "Μετάφραση", "ref")) == 11
    finally:
        p_gen.close()


def test_import_reference_retry_is_idempotent_no_duplicate_history(tmp_path, isolated_projects):
    """Running import_reference(..., as_editable=True) twice produces identical units,
    no duplicate history rows for unchanged targets, and identical FTS5 results."""
    src_xml = _make_bg3_xml(
        tmp_path / "en_retry.xml",
        [("u1", "Hello world."), ("u2", "Goodbye world.")],
    )
    ref_xml = _make_bg3_xml(
        tmp_path / "el_retry.xml",
        [("u1", "Γεια σου κόσμε."), ("u2", "Αντίο κόσμε.")],
    )
    p = Project.create("Retry BG3", "bg3", "Greek", "el", source_path=str(src_xml))
    p.import_source()
    try:
        r1 = p.import_reference(str(ref_xml), as_editable=True)
        assert r1["matched"] == 2
        assert r1["editable_imported"] == 2

        snap1 = [dict(r) for r in p.conn.execute("SELECT * FROM units ORDER BY id").fetchall()]
        hist1 = p.conn.execute("SELECT unit_id, target, origin FROM history ORDER BY id").fetchall()
        fts1 = {
            col: _fts_search(p.conn, q, col)
            for col, q in (("source", "world"), ("target", "κόσμε"), ("ref", "κόσμε"))
        }
        assert len(hist1) == 2

        # Second identical run
        r2 = p.import_reference(str(ref_xml), as_editable=True)
        assert r2["matched"] == 2
        assert r2["editable_imported"] == 2

        snap2 = [dict(r) for r in p.conn.execute("SELECT * FROM units ORDER BY id").fetchall()]
        hist2 = p.conn.execute("SELECT unit_id, target, origin FROM history ORDER BY id").fetchall()
        fts2 = {
            col: _fts_search(p.conn, q, col)
            for col, q in (("source", "world"), ("target", "κόσμε"), ("ref", "κόσμε"))
        }
        assert snap2 == snap1
        assert len(hist2) == 2  # No duplicate history rows!
        assert fts2 == fts1

        # Third run with one changed translation -> only the changed unit gets a new history row
        _make_bg3_xml(
            ref_xml,
            [("u1", "Γεια σου κόσμε."), ("u2", "Καληνύχτα κόσμε.")],
        )
        r3 = p.import_reference(str(ref_xml), as_editable=True)
        assert r3["matched"] == 2
        assert r3["editable_imported"] == 2
        hist3 = p.conn.execute("SELECT unit_id, target, origin FROM history ORDER BY id").fetchall()
        assert len(hist3) == 3
        assert hist3[-1]["target"] == "Καληνύχτα κόσμε."
        assert len(_fts_search(p.conn, "Καληνύχτα", "target")) == 1
        assert len(_fts_search(p.conn, "Καληνύχτα", "ref")) == 1
    finally:
        p.close()


def test_concurrent_writer_succeeds_during_chunked_reference_import(tmp_path, isolated_projects, monkeypatch):
    """A concurrent writer thread completes without OperationalError: database is locked."""
    monkeypatch.setattr(interchange, "REF_IMPORT_CHUNK", 200)
    monkeypatch.setattr(interchange, "WAL_CHECKPOINT_ROWS", 600)

    n = 1500
    src_xml = _make_bg3_xml(tmp_path / "en_conc.xml", [(f"u{i:05d}", f"Source sentence {i}.") for i in range(n)])
    ref_xml = _make_bg3_xml(tmp_path / "el_conc.xml", [(f"u{i:05d}", f"Πρόταση {i}.") for i in range(n)])

    p = Project.create("Concurrent BG3", "bg3", "Greek", "el", source_path=str(src_xml))
    p.import_source()
    db_path = p.folder / "localie.db"
    errors: list[Exception] = []
    writes_done = 0
    stop = threading.Event()

    def writer_thread():
        nonlocal writes_done
        conn2 = db.connect(db_path)
        try:
            idx = 0
            while not stop.is_set() and idx < 20:
                try:
                    with db.Tx(conn2):
                        conn2.execute(
                            "INSERT OR REPLACE INTO glossary(term, translation, type, status, origin, updated_at) "
                            "VALUES (?, ?, 'other', 'approved', 'human', ?)",
                            (f"Term{idx}", f"Όρος{idx}", db.now()),
                        )
                    writes_done += 1
                    idx += 1
                except Exception as exc:
                    errors.append(exc)
                    break
        finally:
            conn2.close()

    try:
        t = threading.Thread(target=writer_thread)
        t.start()
        res = p.import_reference(str(ref_xml), as_editable=True)
        stop.set()
        t.join(timeout=15)

        assert not errors, f"Concurrent writer failed: {errors}"
        assert writes_done > 0
        assert res["matched"] == n
        assert res["editable_imported"] == n
    finally:
        p.close()


def test_import_source_chunks_large_changes_with_fts_parity(tmp_path, isolated_projects, monkeypatch):
    """Project.import_source() chunks changes updates when len(changes) > SOURCE_CHANGE_CHUNK,
    keeping units_au active and FTS5 consistent."""
    monkeypatch.setattr(project_mod, "SOURCE_CHANGE_CHUNK", 5)
    monkeypatch.setattr(project_mod, "WAL_CHECKPOINT_ROWS", 10)

    src_xml = _make_bg3_xml(
        tmp_path / "en_src.xml",
        [(f"u{i:02d}", f"Original alpha {i}.") for i in range(1, 14)],
    )
    p = Project.create("Source Chunk BG3", "bg3", "Greek", "el", source_path=str(src_xml))
    p.import_source()
    try:
        # Add dismissed flags on a couple of units so we verify they are cleared in chunked updates
        with db.Tx(p.conn):
            for row in p.conn.execute("SELECT id FROM units LIMIT 6").fetchall():
                p.conn.execute(
                    "INSERT INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?, 'punctuation', 'h', ?)",
                    (row["id"], db.now()),
                )

        # Rewrite all 13 source strings
        _make_bg3_xml(
            src_xml,
            [(f"u{i:02d}", f"Updated omega {i}.") for i in range(1, 14)],
        )

        traced: list[str] = []
        p.conn.set_trace_callback(traced.append)
        try:
            res = p.import_source(str(src_xml))
        finally:
            p.conn.set_trace_callback(None)

        assert res["changed"] == 13
        commits = [s for s in traced if s.strip().upper() == "COMMIT"]
        checkpoints = [s for s in traced if "WAL_CHECKPOINT(PASSIVE)" in s.upper()]
        # 13 changes / chunk 5 -> 3 chunk commits
        assert len(commits) >= 3
        assert len(checkpoints) >= 1

        # Dismissed flags must be cleared
        assert p.conn.execute("SELECT count(*) FROM dismissed_flags").fetchone()[0] == 0

        # units_au must still be active and FTS5 must reflect the new source text
        trig = p.conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name='units_au'").fetchone()
        assert trig is not None
        assert len(_fts_search(p.conn, "omega", "source")) == 13
        assert len(_fts_search(p.conn, "alpha", "source")) == 0
    finally:
        p.close()
