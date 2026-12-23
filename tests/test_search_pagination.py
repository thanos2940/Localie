"""Tests for folded FTS5 indexes (units_fts, glossary_fts) and keyset cursor pagination."""
from __future__ import annotations

import json
from urllib.parse import urlencode

import pytest

from localie.core import db, tasks
from localie.core.project import Project
from localie.server import app as server

from .fixtures import make_english_pak
from .test_server_guard import GOOD, TOKEN, call


def api_get(path: str, **params) -> tuple[int, dict]:
    qs = urlencode({k: v for k, v in params.items() if v is not None})
    full = f"{path}?{qs}" if qs else path
    # call() passes query string via raw path? Let's check: test_server_guard.call splits nothing,
    # so use ASGI scope with explicit query_string for query params.
    import asyncio
    hdrs = [(k.lower().encode(), v.encode()) for k, v in {**GOOD, **TOKEN}.items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": full.encode(),
        "query_string": qs.encode(),
        "headers": hdrs,
        "scheme": "http",
        "server": ("127.0.0.1", 8765),
        "client": ("127.0.0.1", 50000),
        "http_version": "1.1",
        "asgi": {"version": "3.0"},
        "root_path": "",
    }
    sent: list[dict] = []
    done = False

    async def receive():
        nonlocal done
        if done:
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(body)


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(server, "PROJECTS_DIR", tmp_path / "projects")
    strings = [
        ("u001", "The Emerald Grove is peaceful."),
        ("u002", "Shadowheart guards the artifact."),
        ("u003", "Wait... what is that?!"),
        ("u004", "A single symbol: Ω"),
        ("u005", "The iron sword gleams in the dark."),
        ("u006", "The silver sword gleams in the night."),
        ("u007", "Enter the Goblin Camp carefully."),
        ("u008", "Speak with Halsin in the grove."),
        ("u009", "Baldur's Gate awaits the heroes."),
    ]
    pak = make_english_pak(tmp_path / "English.pak", strings)
    p = Project.create("Search Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    with db.Tx(p.conn):
        updates = [
            ("u001", "Το Σμαραγδένιο Άλσος είναι ήσυχο.", "Αναφορά παλιού δάσους", "translated", 80),
            ("u002", "Η Σκιοκαρδιά φυλάει το τεχνούργημα.", "Σκιά του ναού", "checked", 80),
            ("u003", "Περίμενε... τι είναι αυτό;", "Παλιά αναφορά...", "translated", 50),
            ("u004", "Ένα μόνο σύμβολο: Ω", None, "translated", 20),
            ("u005", "Το σιδερένιο σπαθί λάμπει στο σκοτάδι.", "Ξίφος σιδήρου", "reviewed", 0),
            ("u006", "Το ασημένιο σπαθί λάμπει τη νύχτα.", None, "translated", 50),
            ("u007", "Μπες στο Στρατόπεδο των Γκόμπλιν προσεκτικά.", "Κάμπινγκ τεράτων", "checked", 10),
            ("u008", "Μίλησε με τον Χάλσιν στο άλσος.", None, "translated", 80),
            ("u009", None, "Πύλη του Μπάλντουρ", "new", 0),
        ]
        for uid, target, ref, status, risk in updates:
            p.conn.execute(
                "UPDATE units SET target=?, ref=?, status=?, risk=?, origin='agent:test' WHERE uid=?",
                (target, ref, status, risk, uid),
            )
        glossary_rows = [
            ("Emerald Grove", "Σμαραγδένιο Άλσος", "location", "approved", 50, "Δασική περιοχή", "2026-05-05T10:00:00+00:00"),
            ("Shadowheart", "Σκιοκαρδιά", "character", "approved", 50, "Κληρικός της Σαρ", "2026-05-05T10:00:00+00:00"),
            ("goblin", "γκόμπλιν", "creature", "approved", 30, "Μικρό τέρας...", "2026-05-04T09:00:00+00:00"),
            ("Goblin Camp", "Στρατόπεδο Γκόμπλιν", "location", "approved", 30, "Βάση εχθρών", "2026-05-03T08:00:00+00:00"),
            ("Halsin", "Χάλσιν", "character", "approved", 20, "Δρυΐδης", None),
            ("Baldur's Gate", "Πύλη του Μπάλντουρ", "location", "approved", 10, "Μεγάλη πόλη", None),
            ("alpha", "άλφα", "other", "approved", 5, "Σημείωση α", "2026-05-01T00:00:00+00:00"),
        ]
        for term, tr, typ, st, freq, note, upd in glossary_rows:
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, freq, note, updated_at) VALUES (?,?,?,?,?,?,?)",
                (term, tr, typ, st, freq, note, upd),
            )
    yield p
    p.close()


def test_migration_upgrades_existing_db_and_is_idempotent(tmp_path):
    conn = db.connect(tmp_path / "legacy.db")
    conn.executescript(db.SCHEMA)
    # Simulate a v4 database (before _folded_fts)
    for step in db.MIGRATIONS[:4]:
        step(conn)
    db.set_meta(conn, "schema_version", 4)
    conn.execute(
        "INSERT INTO units(uid, source, source_hash, kind, target, ref) VALUES (?, ?, ?, ?, ?, ?)",
        ("u1", "Ancient Grove", "h1", "dialogue", "Αρχαίο Άλσος", "Παλιό δάσος"),
    )
    conn.execute(
        "INSERT INTO glossary(term, translation, note, status) VALUES (?, ?, ?, 'approved')",
        ("Grove", "Άλσος", "Δασική σημείωση"),
    )

    db.init(conn)
    assert db.schema_version(conn) == db.SCHEMA_VERSION

    # Both FTS tables are populated with folded Greek text
    u_hits = conn.execute(
        "SELECT rowid FROM units_fts WHERE units_fts MATCH ?",
        (db.fts_query("αλσος", ("target",)),),
    ).fetchall()
    assert len(u_hits) == 1
    ref_hits = conn.execute(
        "SELECT rowid FROM units_fts WHERE units_fts MATCH ?",
        (db.fts_query("δασος", ("ref",)),),
    ).fetchall()
    assert len(ref_hits) == 1
    g_hits = conn.execute(
        "SELECT rowid FROM glossary_fts WHERE glossary_fts MATCH ?",
        (db.fts_query("αλσος", ("term", "translation", "note")),),
    ).fetchall()
    assert len(g_hits) == 1

    # Running _folded_fts again is idempotent
    db._folded_fts(conn)
    assert conn.execute("SELECT count(*) FROM units_fts").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM glossary_fts").fetchone()[0] == 1
    conn.close()


def test_bulk_import_populates_folded_fts_and_restores_trigger(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    strings = [(f"b{i:05}", f"Line number {i} in the Emerald Grove") for i in range(5005)]
    strings.append(("b99999", "Σμαραγδένιο Άλσος"))
    pak = make_english_pak(tmp_path / "Bulk.pak", strings)
    p = Project.create("Bulk Test", "bg3", "Greek", "el", source_path=str(pak))
    try:
        res = p.import_source()
        assert res["added"] == 5006
        # Bulk-inserted folded Greek source is searchable via FTS5
        rows = p.conn.execute(
            "SELECT u.uid FROM units_fts f JOIN units u ON u.id=f.rowid WHERE units_fts MATCH ?",
            (db.fts_query("αλσος", ("source",)),),
        ).fetchall()
        assert [r["uid"] for r in rows] == ["b99999"]

        # Restored units_ai trigger indexes new rows with 3 folded columns (including ref)
        p.conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, target, ref) VALUES (?, ?, ?, 'dialogue', ?, ?)",
            ("after_bulk", "After Bulk", "hb", "Νέο Κείμενο", "Αναφορά Κειμένου"),
        )
        rows = p.conn.execute(
            "SELECT u.uid FROM units_fts f JOIN units u ON u.id=f.rowid WHERE units_fts MATCH ?",
            (db.fts_query("αναφορα", ("ref",)),),
        ).fetchall()
        assert [r["uid"] for r in rows] == ["after_bulk"]
    finally:
        p.close()


def test_units_fts_greek_folding_and_column_scoping(project):
    # Unaccented Greek query with final sigma matches accented target
    status, r = api_get(f"/api/p/{project.slug}/units", q="αλσος", field="target")
    assert status == 200
    assert {row["uid"] for row in r["rows"]} == {"u001", "u008"}

    # Unaccented Greek query matches ref
    status, r = api_get(f"/api/p/{project.slug}/units", q="δασους", field="ref")
    assert status == 200
    assert [row["uid"] for row in r["rows"]] == ["u001"]

    # Column scoping: "δασους" is only in ref, not target
    status, r = api_get(f"/api/p/{project.slug}/units", q="δασους", field="target")
    assert status == 200
    assert r["rows"] == []

    # field="both" matches across source, target, and ref
    status, r = api_get(f"/api/p/{project.slug}/units", q="μπαλντουρ", field="both")
    assert status == 200
    assert [row["uid"] for row in r["rows"]] == ["u009"]

    status, r = api_get(f"/api/p/{project.slug}/units", q="emerald", field="source")
    assert status == 200
    assert [row["uid"] for row in r["rows"]] == ["u001"]

    # uid prefix search remains unchanged
    status, r = api_get(f"/api/p/{project.slug}/units", q="u00", field="uid")
    assert status == 200
    assert r["total"] == 9


def test_units_and_glossary_fallback_and_fts_sanitization(project):
    # Punctuation-only query falls back to LIKE
    status, r = api_get(f"/api/p/{project.slug}/units", q="...", field="both")
    assert status == 200
    assert [row["uid"] for row in r["rows"]] == ["u003"]

    # Single-character query falls back to LIKE (matches Ω in u004 and των in u007)
    status, r = api_get(f"/api/p/{project.slug}/units", q="ω", field="target")
    assert status == 200
    assert {row["uid"] for row in r["rows"]} == {"u004", "u007"}

    # Glossary punctuation-only and single-character fallback
    status, r = api_get(f"/api/p/{project.slug}/glossary", q="...")
    assert status == 200
    assert [row["term"] for row in r["rows"]] == ["goblin"]

    # Arbitrary FTS5 syntax characters never raise 500
    for nasty in ['"unterminated', 'OR NOT (foo*) : ^ - +', 'AND NEAR/3 "x"', '***', '():^']:
        st_u, _ = api_get(f"/api/p/{project.slug}/units", q=nasty)
        st_g, _ = api_get(f"/api/p/{project.slug}/glossary", q=nasty)
        assert st_u == 200, nasty
        assert st_g == 200, nasty


def test_glossary_fts_greek_and_all_sorts(project):
    for sort in ("freq", "term", "updated"):
        # Unaccented Greek translation
        st, r = api_get(f"/api/p/{project.slug}/glossary", q="αλσος", sort=sort)
        assert st == 200
        assert [row["term"] for row in r["rows"]] == ["Emerald Grove"]

        # English term prefix
        st, r = api_get(f"/api/p/{project.slug}/glossary", q="gobl", sort=sort)
        assert st == 200
        assert {row["term"] for row in r["rows"]} == {"goblin", "Goblin Camp"}

        # Greek note
        st, r = api_get(f"/api/p/{project.slug}/glossary", q="δρυιδης", sort=sort)
        assert st == 200
        assert [row["term"] for row in r["rows"]] == ["Halsin"]


def _walk_pages(path: str, page_size: int, **params) -> tuple[list[int], list[int]]:
    """Walk all pages forward with next_cursor, then all pages backward with prev_cursor."""
    pages: list[list[int]] = []
    st, r = api_get(path, limit=page_size, include_total="true", **params)
    assert st == 200
    assert isinstance(r["total"], int)
    assert r["prev_cursor"] is None
    pages.append([row["id"] for row in r["rows"]])
    last_resp = r
    while last_resp["next_cursor"]:
        st, last_resp = api_get(
            path,
            limit=page_size,
            cursor=last_resp["next_cursor"],
            direction="next",
            include_total="false",
            **params,
        )
        assert st == 200
        assert last_resp["total"] is None
        pages.append([row["id"] for row in last_resp["rows"]])
    assert last_resp["has_more"] is False
    forward_ids = [i for page in pages for i in page]

    # Walk backward from the last page to page 1
    back_pages: list[list[int]] = [pages[-1]]
    cur = last_resp["prev_cursor"]
    while cur:
        st, resp = api_get(
            path,
            limit=page_size,
            cursor=cur,
            direction="prev",
            include_total="false",
            **params,
        )
        assert st == 200
        assert resp["total"] is None
        back_pages.append([row["id"] for row in resp["rows"]])
        cur = resp["prev_cursor"]
    back_pages.reverse()
    backward_ids = [i for page in back_pages for i in page]
    return forward_ids, backward_ids


def test_units_keyset_pagination_id_and_risk(project):
    # id sort (default)
    st, full = api_get(f"/api/p/{project.slug}/units", limit=100)
    assert st == 200
    expected_id_order = [row["id"] for row in full["rows"]]
    fwd, bwd = _walk_pages(f"/api/p/{project.slug}/units", page_size=3)
    assert fwd == expected_id_order
    assert bwd == expected_id_order
    assert len(set(fwd)) == len(expected_id_order)

    # risk sort (has ties: risk=80 x3, risk=50 x2, risk=20, risk=10)
    st, full_risk = api_get(f"/api/p/{project.slug}/units", limit=100, sort="risk")
    assert st == 200
    expected_risk_order = [row["id"] for row in full_risk["rows"]]
    assert len(expected_risk_order) == 7
    fwd, bwd = _walk_pages(f"/api/p/{project.slug}/units", page_size=2, sort="risk")
    assert fwd == expected_risk_order
    assert bwd == expected_risk_order


def test_glossary_keyset_pagination_all_sorts(project):
    for sort in ("freq", "term", "updated"):
        st, full = api_get(f"/api/p/{project.slug}/glossary", limit=100, sort=sort)
        assert st == 200
        expected = [row["id"] for row in full["rows"]]
        assert len(expected) == 7
        fwd, bwd = _walk_pages(f"/api/p/{project.slug}/glossary", page_size=2, sort=sort)
        assert fwd == expected, f"forward mismatch for sort={sort}"
        assert bwd == expected, f"backward mismatch for sort={sort}"


def test_legacy_offset_and_invalid_cursor(project):
    st, p1 = api_get(f"/api/p/{project.slug}/units", offset=2, limit=3)
    assert st == 200
    assert p1["total"] == 9
    assert [r["uid"] for r in p1["rows"]] == ["u003", "u004", "u005"]
    assert p1["prev_cursor"] is not None
    assert p1["next_cursor"] is not None
    assert p1["has_more"] is True

    st, bad = api_get(f"/api/p/{project.slug}/units", cursor="not-valid-base64!")
    assert st == 400
    st, bad_dir = api_get(f"/api/p/{project.slug}/glossary", direction="sideways")
    assert st == 400


def test_similar_examples_and_term_usage_with_folded_fts(project):
    # similar_examples uses units_fts MATCH + f.rank
    u = project.conn.execute("SELECT * FROM units WHERE uid='u005'").fetchone()
    examples = tasks.similar_examples(project, [u], limit=4)
    assert any(ex["source"] == "The silver sword gleams in the night." for ex in examples)

    # _term_usage uses units_fts MATCH with source : (...)
    gid = project.conn.execute("SELECT id FROM glossary WHERE term='Emerald Grove'").fetchone()[0]
    st, usage = api_get(f"/api/p/{project.slug}/glossary/{gid}/usage")
    assert st == 200
    assert usage["total"] == 1
    assert usage["counts"]["used"] == 1


def test_concordance_fts_ranking_field_and_filters(project):
    with db.Tx(project.conn):
        # Add a name unit, an obsolete unit, and extra status variants for ranking checks
        project.conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, speaker, target, status, origin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("u_name", "Emerald Grove", "h_name", "name", None, "Σμαραγδένιο Άλσος", "reviewed", "human"),
        )
        project.conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, speaker, target, status, origin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("u_obs", "Obsolete Emerald Grove line", "h_obs", "dialogue", "Halsin", "Παλιό Άλσος", "obsolete", "human"),
        )
        project.conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, speaker, target, status, origin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("u_chk", "Path to the Emerald Grove", "h_chk", "dialogue", "Shadowheart", "Μονοπάτι προς το Άλσος", "checked", "agent:test"),
        )

    # FTS5 query matches English source, includes name unit, excludes obsolete, ranks reviewed > checked > translated
    st, res = api_get(f"/api/p/{project.slug}/concordance", q="Emerald Grove")
    assert st == 200
    assert res["has_more"] is False
    assert [r["uid"] for r in res["rows"]] == ["u_name", "u_chk", "u001"]
    assert set(res["rows"][0].keys()) == {"id", "uid", "kind", "status", "source", "target", "speaker"}
    assert res["rows"][0]["kind"] == "name"
    assert res["rows"][1]["speaker"] == "Shadowheart"

    # Unaccented Greek query matches accented target via folded FTS5
    st, res_el = api_get(f"/api/p/{project.slug}/concordance", q="αλσος", field="target")
    assert st == 200
    assert {r["uid"] for r in res_el["rows"]} == {"u_name", "u_chk", "u001", "u008"}
    assert res_el["rows"][0]["status"] == "reviewed"

    # Field scoping: source-only does not match target-only query; ref is never matched by concordance
    st, res_src = api_get(f"/api/p/{project.slug}/concordance", q="αλσος", field="source")
    assert st == 200
    assert res_src["rows"] == []

    st, res_ref = api_get(f"/api/p/{project.slug}/concordance", q="δασους", field="both")
    assert st == 200
    assert res_ref["rows"] == []

    # exclude_id omits the active unit
    u_name_id = project.conn.execute("SELECT id FROM units WHERE uid='u_name'").fetchone()[0]
    st, res_excl = api_get(f"/api/p/{project.slug}/concordance", q="Emerald Grove", exclude_id=u_name_id)
    assert st == 200
    assert [r["uid"] for r in res_excl["rows"]] == ["u_chk", "u001"]

    # translated_only defaults to true (excludes untranslated u009); false includes u009
    st, res_tr = api_get(f"/api/p/{project.slug}/concordance", q="Baldur")
    assert st == 200
    assert res_tr["rows"] == []

    st, res_all = api_get(f"/api/p/{project.slug}/concordance", q="Baldur", translated_only="false")
    assert st == 200
    assert [r["uid"] for r in res_all["rows"]] == ["u009"]
    assert res_all["rows"][0]["target"] is None

    # limit & has_more
    st, res_lim = api_get(f"/api/p/{project.slug}/concordance", q="Emerald Grove", limit=2)
    assert st == 200
    assert len(res_lim["rows"]) == 2
    assert res_lim["has_more"] is True


def test_concordance_like_fallback_and_edge_queries(project):
    # Empty and whitespace-only queries return empty without error
    for empty in ("", "   "):
        st, res = api_get(f"/api/p/{project.slug}/concordance", q=empty)
        assert st == 200
        assert res == {"rows": [], "has_more": False}

    # Punctuation-only query falls back to folded LIKE
    st, res = api_get(f"/api/p/{project.slug}/concordance", q="...")
    assert st == 200
    assert [r["uid"] for r in res["rows"]] == ["u003"]

    # Single-character query falls back to folded LIKE with field scoping
    st, res = api_get(f"/api/p/{project.slug}/concordance", q="ω", field="target")
    assert st == 200
    assert {r["uid"] for r in res["rows"]} == {"u004", "u007"}

    # FTS5 syntax characters never raise 500
    for nasty in ['"unterminated', 'OR NOT (foo*) : ^ - +', 'AND NEAR/3 "x"', '***', '():^', '%_\\']:
        st, res = api_get(f"/api/p/{project.slug}/concordance", q=nasty)
        assert st == 200, nasty
        assert "rows" in res and "has_more" in res

