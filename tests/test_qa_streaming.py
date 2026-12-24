"""Tests for streaming QA sweeps, diffed chunked writes, concurrency guards, and compiled validators."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from localie import formats
from localie.adapters import bg3
from localie.core import db, gamefolder, glossary, langs, markup, qa, risk, tasks
from localie.core.project import Project

from .fixtures import DIALOGUE, fake_greek, make_english_pak


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / "English.pak", [(f"d{i:03d}", t) for i, t in enumerate(DIALOGUE)])
    p = Project.create("QA Stream", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    yield p
    p.close()


def _trace_sql(conn: sqlite3.Connection):
    """Capture executed SQL statements on ``conn``."""
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    return statements


def test_qa_parity_and_zero_updates_when_unchanged(project):
    conn = project.conn
    glossary.ingest_new_terms(conn, [
        {"term": "Astarion", "translation": "Αστάριον", "type": "character", "gender": "masculine"},
    ], "test")

    # Translate via a real task so alignment() also has a submitted batch to inspect.
    info = tasks.claim(project, agent="test", unit_kind="dialogue")
    manifest = json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    nums = sorted(int(n) for n in manifest["sources"])
    work = Path(info["path"]) / tasks.WORK
    work.write_text(
        "\n".join(f"{n}| {tasks.escape(fake_greek(manifest['sources'][str(n)]))}" for n in nums) + "\n",
        encoding="utf-8",
    )
    assert tasks.submit(project, info["id"])["ok"]

    ids = [manifest["items"][str(n)] for n in nums]
    # Introduce a shifted run (alignment), a punctuation warning, a human edit, a reviewed row,
    # an inconsistent duplicate, a retranslated history>=2 row, and a stale risk on a non-translated row.
    targets = {i: t for i, t in conn.execute("SELECT id, target FROM units WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)}
    for a, b in zip(ids[8:], ids[11:]):
        conn.execute("UPDATE units SET target=? WHERE id=?", (targets[b], a))
    conn.execute("UPDATE units SET target=? WHERE id=?", ("Ποιος είσαι?", ids[0]))
    conn.execute("UPDATE units SET origin='human' WHERE id=?", (ids[1],))
    conn.execute("UPDATE units SET status='reviewed' WHERE id=?", (ids[2],))
    conn.execute("UPDATE units SET status='checked' WHERE id=?", (ids[3],))
    conn.execute("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                 (ids[4], "Πρώτη", "agent:test", "2026-01-01T00:00:00Z"))
    conn.execute("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                 (ids[4], "Δεύτερη", "agent:test", "2026-01-01T00:01:00Z"))
    # Add two duplicate source_hash rows with different translations (inconsistent) and one stale-risk 'new' row.
    conn.execute(
        "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, risk) VALUES "
        "('dup1', 'Hello there.', 'hash_dup', 'dialogue', 'Γεια σου.', 'translated', 'agent:test', 0),"
        "('dup2', 'Hello there.', 'hash_dup', 'dialogue', 'Καλησπέρα.', 'translated', 'agent:test', 0),"
        "('stale1', 'Unused line.', 'hash_stale', 'dialogue', NULL, 'new', NULL, 55)"
    )

    summary1 = qa.run(project)
    assert summary1["by_code"].get("shifted", 0) >= len(ids) - 14
    assert summary1["by_code"].get("inconsistent") == 2
    assert summary1["by_code"].get("punctuation", 0) >= 1
    assert db.get_meta(conn, "risk_scored") is not None
    assert qa.last(project) == summary1

    # Stale risk on non-translated row must be cleared.
    assert conn.execute("SELECT risk FROM units WHERE uid='stale1'").fetchone()[0] == 0

    # Exact parity with risk.summary() and risk.rescore() (0 changed rows).
    assert summary1["risk"] == risk.summary(conn)["bands"]
    rescore_res = risk.rescore(conn)
    assert rescore_res["changed"] == 0

    # Second qa.run() with zero changes must execute ZERO UPDATE units statements
    # and only a single BEGIN IMMEDIATE transaction (for meta).
    stmts = _trace_sql(conn)
    try:
        summary2 = qa.run(project)
    finally:
        conn.set_trace_callback(None)

    assert {k: v for k, v in summary2.items() if k != "at"} == {k: v for k, v in summary1.items() if k != "at"}
    unit_updates = [s for s in stmts if s.strip().upper().startswith("UPDATE UNITS")]
    tx_begins = [s for s in stmts if s.strip().upper() == "BEGIN IMMEDIATE"]
    assert unit_updates == []
    assert len(tx_begins) == 1


def test_qa_zero_updates_when_stored_as_format_flag_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game_a"
    rel = "Localization/INT/Core.int"
    file_path = game_dir / rel
    file_path.parent.mkdir(parents=True, exist_ok=True)
    data = '[Errors]\nBad=Something went wrong here\nWorse="It is very bad today"\n'.encode("utf-16")
    file_path.write_bytes(data)
    fmt = formats.get("ini")
    resource = {
        "id": "r01", "path": rel, "format": "ini",
        "options": fmt.detect(data, rel, "en"), "language": "en",
        "install": "replace", "strings": 2,
    }
    res = gamefolder.create_project("Game A", "Greek", "el", str(game_dir), [resource], "Test",
                                    {"id": "unknown", "name": "Test"})
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='test' WHERE uid=?",
                ("Κάτι πήγε στραβά εδώ ", "r01:Errors/Bad"),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='test' WHERE uid=?",
                ("Είναι πολύ άσχημα σήμερα", "r01:Errors/Worse"),
            )
        summary1 = qa.run(p)
        assert summary1["by_code"]["format"] == 1
        assert summary1["errors"] == 1
        assert summary1["risk"] == risk.summary(p.conn)["bands"]
        assert risk.rescore(p.conn)["changed"] == 0

        stmts = _trace_sql(p.conn)
        try:
            summary2 = qa.run(p)
        finally:
            p.conn.set_trace_callback(None)

        assert {k: v for k, v in summary2.items() if k != "at"} == {k: v for k, v in summary1.items() if k != "at"}
        assert [s for s in stmts if s.strip().upper().startswith("UPDATE UNITS")] == []
        assert [s for s in stmts if s.strip().upper() == "BEGIN IMMEDIATE"] == ["BEGIN IMMEDIATE"]
    finally:
        p.close()


def test_qa_commits_changes_in_bounded_chunks(project):
    conn = project.conn
    # Insert 1,250 translated rows with a punctuation warning so every row needs flags & risk written.
    n_rows = 1250
    with db.Tx(conn):
        conn.executemany(
            "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, flags, risk) "
            "VALUES (?, ?, ?, 'dialogue', ?, 'translated', 'agent:test', NULL, 0)",
            [(f"bulk_{i}", f"Question {i}?", f"h_bulk_{i}", f"Ερώτηση {i}?") for i in range(n_rows)],
        )

    stmts = _trace_sql(conn)
    try:
        summary = qa.run(project)
    finally:
        conn.set_trace_callback(None)

    assert summary["checked"] == n_rows
    assert summary["by_code"]["punctuation"] == n_rows
    assert summary["risk"] == risk.summary(conn)["bands"]
    assert risk.rescore(conn)["changed"] == 0

    # Group distinct UPDATE units statements by transaction (SQLite's trace callback
    # emits duplicate outer SQL strings when AFTER UPDATE triggers fire per row).
    tx_update_counts: list[int] = []
    in_tx = False
    cur_updates: set[str] = set()
    for s in stmts:
        up = s.strip().upper()
        if up == "BEGIN IMMEDIATE":
            in_tx = True
            cur_updates = set()
        elif up == "COMMIT":
            if in_tx:
                tx_update_counts.append(len(cur_updates))
            in_tx = False
        elif in_tx and up.startswith("UPDATE UNITS"):
            cur_updates.add(s)

    # 1250 / 500 => 3 write chunks (500, 500, 250) + 1 final meta tx (0 unit updates)
    expected_chunks = (n_rows + qa.WRITE_CHUNK - 1) // qa.WRITE_CHUNK
    assert len(tx_update_counts) == expected_chunks + 1
    assert sum(tx_update_counts) == n_rows
    assert all(c <= qa.WRITE_CHUNK for c in tx_update_counts)
    assert tx_update_counts[-1] == 0


def test_qa_concurrency_guard_preserves_mid_sweep_edits(project, monkeypatch):
    conn = project.conn
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, flags, risk) VALUES "
            "('c1', 'Who are you?', 'hc1', 'dialogue', 'Ποιος είσαι?', 'translated', 'agent:test', NULL, 0),"
            "('c2', 'Where are you?', 'hc2', 'dialogue', 'Πού είσαι?', 'translated', 'agent:test', NULL, 0),"
            "('c3', 'What is this?', 'hc3', 'dialogue', 'Τι είναι αυτό?', 'translated', 'agent:test', NULL, 0)"
        )

    # Open a second independent connection to simulate a concurrent UI save and runner/review update
    # arriving mid-sweep (after QA reads the units, before QA commits its chunked UPDATEs).
    other = db.connect(project.folder / "localie.db")
    orig_alignment = qa.alignment
    fired = False

    def hooked_alignment(proj, flags=None, progress=lambda m: None, *, error_ids=None):
        nonlocal fired
        if not fired:
            fired = True
            with db.Tx(other):
                # Human edits c1 in the UI (fixes punctuation, sets origin='human', flags=NULL, risk=0)
                other.execute(
                    "UPDATE units SET target='Ποιος είσαι;', origin='human', flags=NULL, risk=0 WHERE uid='c1'"
                )
                # Human approves c2 (status changes to 'reviewed', risk=0, target unchanged)
                other.execute(
                    "UPDATE units SET status='reviewed', flags=NULL, risk=0 WHERE uid='c2'"
                )
        return orig_alignment(proj, flags, progress, error_ids=error_ids)

    monkeypatch.setattr(qa, "alignment", hooked_alignment)
    try:
        qa.run(project)
    finally:
        other.close()

    assert fired
    rows = {r["uid"]: dict(r) for r in conn.execute("SELECT uid, target, status, origin, flags, risk FROM units WHERE uid IN ('c1','c2','c3')")}
    # c1 was concurrently edited: QA must NOT overwrite its flags/risk with stale punctuation warning.
    assert rows["c1"]["target"] == "Ποιος είσαι;"
    assert rows["c1"]["origin"] == "human"
    assert rows["c1"]["flags"] is None
    assert rows["c1"]["risk"] == 0
    # c2 was concurrently approved: QA must NOT overwrite its flags/risk.
    assert rows["c2"]["status"] == "reviewed"
    assert rows["c2"]["flags"] is None
    assert rows["c2"]["risk"] == 0
    # c3 was untouched: QA wrote its punctuation warning and risk score normally.
    assert rows["c3"]["flags"] is not None
    assert any(f["code"] == "punctuation" for f in json.loads(rows["c3"]["flags"]))
    assert rows["c3"]["risk"] == 15


def test_validator_context_and_langs_backward_compatibility():
    el = langs.get("el")
    vocab = {"sword", "shield", "dragon", "traveler"}
    allow = {"Astarion", "Baldur's Gate"}
    ctx = markup.context(bg3, el, allow_latin=allow, vocab=vocab)

    cases = [
        ("Talk to Astarion.", "Μίλα στον Astarion.", "dialogue"),
        ("Talk to the guard.", "Μίλα στον guard.", "dialogue"),
        ("<i>Vis medicatrix...</i>", "<i>Vis medicatrix...</i>", "dialogue"),
        ("Go away", "Go away", "dialogue"),
        ("Who are you?", "Ποιος είσαι?", "dialogue"),
        ("Lae'zel went to find a Crèche.", "Η Λάεζελ πήγε να βρει μια κρεèche.", "dialogue"),
        ('Attackers have <LSTag Tooltip="X">Disadvantage</LSTag>.', 'Οι επιτιθέμενοι έχουν <LSTag Tooltip="X"> </LSTag>.', "rules"),
        ("One\nTwo", "Ένα Δύο", "dialogue"),
    ]
    for src, tgt, kind in cases:
        direct = markup.validate(src, tgt, bg3, el, kind, allow_latin=allow, vocab=vocab)
        with_ctx = markup.validate(src, tgt, bg3, el, kind, ctx=ctx)
        assert with_ctx == direct, (src, tgt)

    known = langs.english_known_set(vocab)
    for phrase in ("Ctrl", "Numpad Enter", "Go away", "Draw your sword", "Demerge in carne", ""):
        assert langs.looks_like_english(phrase, vocab) == langs.looks_like_english(phrase, vocab, known_set=known)
    assert langs.mixed_script_pattern(el) is langs.mixed_script_pattern(el)
    assert langs.mixed_script_words("κρεèche", el) == ["κρεèche"]
    assert langs.mixed_script_words("hello", langs.get("fr")) == []


def test_alignment_legacy_flags_dict_signature(project):
    # Verify direct callers passing a flags dict to qa.alignment() still work.
    found = qa.alignment(project, {})
    assert found == {}


def test_qa_run_streams_stored_as_per_resource_and_uses_uid_and_history_indexes(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game_multi"
    fmt = formats.get("ini")
    resources = []
    files = [
        ("r01", "Localization/INT/Core.int", '[Errors]\nBad=Something went wrong\nGood=All good here\n'),
        ("r02", "Localization/INT/Menu.int", '[Menu]\nPlay=Start game\nQuit=Exit game\n'),
        ("r03", "Localization/INT/Shop.int", '[Shop]\nBuy=Buy item\nSell=Sell item\n'),
    ]
    for rid, rel, content in files:
        fpath = game_dir / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-16")
        fpath.write_bytes(data)
        resources.append({
            "id": rid,
            "path": rel,
            "format": "ini",
            "options": fmt.detect(data, rel, "en"),
            "language": "en",
            "install": "replace",
            "strings": 2,
        })

    res = gamefolder.create_project(
        "Game Multi", "Greek", "el", str(game_dir), resources, "Test",
        {"id": "unknown", "name": "Test"},
    )
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        with db.Tx(p.conn):
            # r01: trailing space fails INI round-trip; Good is clean
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid=?",
                ("Κάτι πήγε στραβά ", "r01:Errors/Bad"),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid=?",
                ("Όλα καλά εδώ", "r01:Errors/Good"),
            )
            # r02: both clean
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid=?",
                ("Έναρξη παιχνιδιού", "r02:Menu/Play"),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid=?",
                ("Έξοδος παιχνιδιού", "r02:Menu/Quit"),
            )
            # r03: Buy has trailing space (format error); Sell is clean
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid=?",
                ("Αγορά αντικειμένου ", "r03:Shop/Buy"),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid=?",
                ("Πώληση αντικειμένου", "r03:Shop/Sell"),
            )

        # Verify SQLite query plans use sqlite_autoindex_units_1 (units.uid) and ix_history_unit
        uid_plan = " ".join(
            str(r[3]) for r in p.conn.execute(
                f"EXPLAIN QUERY PLAN SELECT uid, source, target FROM units "
                f"WHERE uid >= ? AND uid < ? AND +status IN {qa._TRANSLATED_SQL} AND target IS NOT NULL",
                ("r01:", "r01;"),
            )
        )
        assert "sqlite_autoindex_units_1" in uid_plan, uid_plan

        hist_plan = " ".join(
            str(r[3]) for r in p.conn.execute(
                "EXPLAIN QUERY PLAN SELECT unit_id FROM history WHERE unit_id IN (1, 2) "
                "GROUP BY unit_id HAVING count(*) >= 2"
            )
        )
        assert "ix_history_unit" in hist_plan, hist_plan

        # Ensure stored_as (full-corpus dict) is NOT called; stored_as_stream IS called once per resource
        def fail_stored_as(texts):
            raise AssertionError("qa.run must use stored_as_stream, not full-corpus stored_as")

        seen_prefixes: list[tuple[str, str]] = []
        orig_stream = p.adapter.stored_as_stream

        def spy_stream(fetch_prefix):
            def wrapped_fetch(lower: str, upper: str):
                seen_prefixes.append((lower, upper))
                return fetch_prefix(lower, upper)
            return orig_stream(wrapped_fetch)

        monkeypatch.setattr(p.adapter, "stored_as", fail_stored_as)
        monkeypatch.setattr(p.adapter, "stored_as_stream", spy_stream)

        summary1 = qa.run(p)
        assert seen_prefixes == [("r01:", "r01;"), ("r02:", "r02;"), ("r03:", "r03;")]
        assert summary1["checked"] == 6
        assert summary1["by_code"]["format"] == 2
        assert summary1["errors"] == 2
        assert summary1["risk"] == risk.summary(p.conn)["bands"]
        assert risk.rescore(p.conn)["changed"] == 0

        # Second run with no changes must do zero UPDATE units and one BEGIN IMMEDIATE
        stmts = _trace_sql(p.conn)
        try:
            summary2 = qa.run(p)
        finally:
            p.conn.set_trace_callback(None)
        assert {k: v for k, v in summary2.items() if k != "at"} == {k: v for k, v in summary1.items() if k != "at"}
        assert [s for s in stmts if s.strip().upper().startswith("UPDATE UNITS")] == []
        assert [s for s in stmts if s.strip().upper() == "BEGIN IMMEDIATE"] == ["BEGIN IMMEDIATE"]

        # Fix r01:Errors/Bad and re-run -> its deferred 'format' flag must clear while r03 keeps its flag
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=? WHERE uid=?",
                ("Κάτι πήγε στραβά", "r01:Errors/Bad"),
            )
        summary3 = qa.run(p)
        assert summary3["by_code"].get("format") == 1
        assert summary3["errors"] == 1
        assert p.conn.execute("SELECT flags FROM units WHERE uid='r01:Errors/Bad'").fetchone()[0] is None
        assert p.conn.execute("SELECT flags FROM units WHERE uid='r03:Shop/Buy'").fetchone()[0] is not None
        assert summary3["risk"] == risk.summary(p.conn)["bands"]
        assert risk.rescore(p.conn)["changed"] == 0
    finally:
        p.close()


def test_qa_run_falls_back_to_stored_as_for_adapters_without_stream(project, monkeypatch):
    conn = project.conn
    with db.Tx(conn):
        conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, risk) VALUES "
            "('fb_1', 'Save game.', 'h_fb1', 'dialogue', 'Αποθήκευση.', 'translated', 'agent:test', 0),"
            "('fb_2', 'Load game.', 'h_fb2', 'dialogue', 'Φόρτωση.', 'translated', 'agent:test', 0)"
        )

    called_with: list[dict[str, str]] = []

    class LegacyStoredAsAdapter:
        def __init__(self, wrapped):
            self._wrapped = wrapped

        def __getattr__(self, name):
            if name == "stored_as_stream":
                raise AttributeError(name)
            return getattr(self._wrapped, name)

        def stored_as(self, texts: dict[str, str]) -> dict[str, str | None]:
            called_with.append(dict(texts))
            return {"fb_1": "Αποθήκευση"} if "fb_1" in texts else {}

    monkeypatch.setattr(project, "adapter", LegacyStoredAsAdapter(project.adapter))
    summary = qa.run(project)
    assert len(called_with) == 1
    assert set(called_with[0]) == {"fb_1", "fb_2"}
    assert summary["by_code"].get("format") == 1
    assert summary["errors"] == 1
    assert summary["risk"] == risk.summary(conn)["bands"]
    assert risk.rescore(conn)["changed"] == 0


def test_qa_run_per_page_history_and_mid_paging_flush_across_pages(project):
    conn = project.conn
    n_rows = qa.PAGE_SIZE + 250  # crosses PAGE_SIZE=2000 boundary
    with db.Tx(conn):
        conn.executemany(
            "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, flags, risk) "
            "VALUES (?, ?, ?, 'dialogue', ?, 'translated', 'agent:test', NULL, 0)",
            [(f"pg_{i}", f"Question {i}?", f"h_pg_{i}", f"Ερώτηση {i}?") for i in range(n_rows)],
        )
        # Add >=2 history entries to units on BOTH page 1 and page 2
        first_id = conn.execute("SELECT id FROM units WHERE uid='pg_0'").fetchone()[0]
        last_id = conn.execute("SELECT id FROM units WHERE uid=?", (f"pg_{n_rows - 1}",)).fetchone()[0]
        conn.executemany(
            "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
            [
                (first_id, "Πρώτη", "agent:test", "2026-01-01T00:00:00Z"),
                (first_id, "Δεύτερη", "agent:test", "2026-01-01T00:01:00Z"),
                (last_id, "Πρώτη", "agent:test", "2026-01-01T00:00:00Z"),
                (last_id, "Δεύτερη", "agent:test", "2026-01-01T00:01:00Z"),
            ],
        )

    summary = qa.run(project)
    assert summary["checked"] == n_rows
    assert summary["by_code"]["punctuation"] == n_rows
    assert summary["risk"] == risk.summary(conn)["bands"]
    assert risk.rescore(conn)["changed"] == 0

    # Both page-1 and page-2 retranslated rows must include the retranslated risk bump
    r_first = conn.execute("SELECT risk FROM units WHERE id=?", (first_id,)).fetchone()[0]
    r_last = conn.execute("SELECT risk FROM units WHERE id=?", (last_id,)).fetchone()[0]
    r_plain = conn.execute("SELECT risk FROM units WHERE uid='pg_1'").fetchone()[0]
    assert r_first == r_last > r_plain

