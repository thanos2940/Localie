"""The glossary's "where is it used" view counts every string, not the first few thousand candidates."""
from __future__ import annotations

import json

import pytest

from localie.core import db
from localie.core.project import Project
from localie.server import app as server

from .fixtures import make_english_pak
from .test_server_guard import GOOD, TOKEN, call

FILLER = 40          # strings that share the term's first word but not the term


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(server, "PROJECTS_DIR", tmp_path / "projects")
    strings = [(f"f{i:03}", f"The Emerald necklace number {i} is for sale.") for i in range(FILLER)]
    strings += [("g001", "The Emerald Grove is no longer safe."), ("g002", "Meet me at the Emerald Grove."),
                ("g003", "Emerald Grove"), ("g004", "Who guards the Emerald Grove?"),
                ("l001", "The ladies of the court are waiting."), ("l002", "A lady never tells.")]
    pak = make_english_pak(tmp_path / "English.pak", strings)
    p = Project.create("Usage Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    conn = p.conn
    with db.Tx(conn):
        conn.execute("INSERT INTO glossary(term, translation, type, status) VALUES "
                     "('Emerald Grove', 'Σμαραγδένιο Άλσος', 'location', 'approved')")
        conn.execute("INSERT INTO glossary(term, translation, type, status, sense) VALUES "
                     "('Lady', 'Αρχόντισσα', 'title', 'approved', 'a title')")
        for uid, target in (("g001", "Το Σμαραγδένιο Άλσος δεν είναι πια ασφαλές."),
                            ("g002", "Συνάντησέ με στο δάσος."), ("g003", "Πράσινο Δάσος")):
            conn.execute("UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid=?", (target, uid))
    yield p
    p.close()


def get(path: str) -> dict:
    status, body = call("GET", path, {**GOOD, **TOKEN})
    assert status == 200, body
    return json.loads(body)


def term_id(project, term: str) -> int:
    return project.conn.execute("SELECT id FROM glossary WHERE term=?", (term,)).fetchone()[0]


def test_usage_counts_every_string_and_shows_the_missing_first(project):
    gid = term_id(project, "Emerald Grove")
    r = get(f"/api/p/{project.slug}/glossary/{gid}/usage")
    assert r["total"] == 4                                   # the 40 necklaces are not uses of the term
    assert r["counts"] == {"used": 1, "missing": 2, "context": 0, "untranslated": 1}
    assert [x["uses_term"] for x in r["rows"][:2]] == [False, False]


def test_usage_finds_plural_forms(project):
    gid = term_id(project, "Lady")
    r = get(f"/api/p/{project.slug}/glossary/{gid}/usage")
    assert r["total"] == 2, r


def test_strings_can_be_listed_riskiest_first(project):
    conn = project.conn
    conn.execute("UPDATE units SET risk=40 WHERE uid='g002'")
    conn.execute("UPDATE units SET risk=90 WHERE uid='g003'")
    r = get(f"/api/p/{project.slug}/units")
    assert r["total"] == FILLER + 6
    status, body = call("GET", f"/api/p/{project.slug}/units", {**GOOD, **TOKEN})
    assert status == 200
    from localie.server.app import units
    r = units(project.slug, sort="risk")
    assert [x["uid"] for x in r["rows"]] == ["g003", "g002"] and r["rows"][0]["risk"] == 90


def test_storage_is_measured_and_cleaned(project):
    z = get(f"/api/p/{project.slug}/storage")
    assert z["total"] >= z["database"] > 0 and z["work"]["folders"] == 0
    from localie.core import retention
    r = retention.clean(project, vacuum=True)
    assert r["after"]["total"] > 0 and r["history_rows"] == 0


def test_requeue_sends_back_every_miss(project):
    gid = term_id(project, "Emerald Grove")
    status, body = call("POST", f"/api/p/{project.slug}/glossary/{gid}/requeue", {**GOOD, **TOKEN})
    assert status == 200 and json.loads(body) == {"count": 2}
    left = get(f"/api/p/{project.slug}/glossary/{gid}/usage")["counts"]
    assert left == {"used": 1, "missing": 0, "context": 0, "untranslated": 3}


def test_glossary_add_duplicate_returns_409_and_missing_edit_returns_404(project):
    headers = {**GOOD, **TOKEN, "Content-Type": "application/json"}
    status, body = call(
        "POST",
        f"/api/p/{project.slug}/glossary",
        headers,
        json.dumps({"term": "Emerald Grove", "translation": "Άλσος"}).encode(),
    )
    assert status == 409, body
    assert "Emerald Grove" in (json.loads(body).get("detail") or "")

    status, body = call(
        "PUT",
        f"/api/p/{project.slug}/glossary/999999",
        headers,
        json.dumps({"translation": "Νέο"}).encode(),
    )
    assert status == 404, body


def test_usage_get_is_strictly_read_only_and_succeeds_under_write_lock(project):
    import sqlite3

    from localie.core import glossary

    gid = term_id(project, "Emerald Grove")
    # Ensure stale_counts in meta is initially empty
    assert glossary.get_stale_counts(project.conn) == {}

    # Hold a SQLite write lock on a separate connection
    locker = sqlite3.connect(str(project.path("localie.db")), isolation_level=None, timeout=0.2)
    try:
        locker.execute("BEGIN IMMEDIATE")
        r = get(f"/api/p/{project.slug}/glossary/{gid}/usage")
        assert r["total"] == 4
        assert r["counts"] == {"used": 1, "missing": 2, "context": 0, "untranslated": 1}
        assert len(r["rows"]) == 4
        assert r["term"]["id"] == gid
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    # Verify zero writes to meta (stale_counts remains untouched)
    assert glossary.get_stale_counts(project.conn) == {}

    # Also verify total_changes delta is 0 on a direct connection call
    before_changes = project.conn.total_changes
    row = dict(project.conn.execute("SELECT * FROM glossary WHERE id=?", (gid,)).fetchone())
    _ = list(glossary.term_usage(project.conn, row, project.lang, project.vocab()))
    assert project.conn.total_changes == before_changes


def test_requeue_streams_in_bounded_transactions_and_updates_stale_count(project, monkeypatch):
    from localie.core import glossary, qa

    gid = term_id(project, "Emerald Grove")
    # Force chunk size of 1 so 2 stale units execute across 2 separate bounded transactions
    monkeypatch.setattr(server, "BULK_WRITE_CHUNK", 1)

    batch_sizes: list[int] = []
    orig_requeue = qa.requeue

    def spy_requeue(conn, ids):
        batch_sizes.append(len(ids))
        assert conn.in_transaction
        return orig_requeue(conn, ids)

    monkeypatch.setattr(qa, "requeue", spy_requeue)

    status, body = call("POST", f"/api/p/{project.slug}/glossary/{gid}/requeue", {**GOOD, **TOKEN})
    assert status == 200 and json.loads(body) == {"count": 2}
    assert batch_sizes == [1, 1]
    assert glossary.get_stale_counts(project.conn).get(str(gid), 0) == 0
    left = get(f"/api/p/{project.slug}/glossary/{gid}/usage")["counts"]
    assert left == {"used": 1, "missing": 0, "context": 0, "untranslated": 3}


