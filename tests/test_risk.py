"""Tests for per-string translation risk scoring."""
from __future__ import annotations

import json

import pytest

from localie.core import db, markup, risk


@pytest.fixture()
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    db.init(c)
    yield c
    c.close()


def _flag(code: str) -> dict:
    return markup.issue(markup.WARNING, code, code)


def _add_unit(
    conn,
    uid: str,
    source: str = "Hello",
    target: str | None = "Γεια",
    status: str = "translated",
    origin: str | None = "agent:claude",
    attempts: int = 0,
    flags: list[dict] | str | None = None,
    kind: str = "dialogue",
) -> int:
    raw_flags = flags if isinstance(flags, str) else (json.dumps(flags) if flags is not None else None)
    cur = conn.execute(
        "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, attempts, flags) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (uid, source, uid, kind, target, status, origin, attempts, raw_flags),
    )
    return cur.lastrowid


def _risk_of(conn, unit_id: int) -> int:
    return conn.execute("SELECT risk FROM units WHERE id=?", (unit_id,)).fetchone()[0]


def test_score_table():
    assert risk.score(None, "Hello there, traveller.", "Γεια σου, ταξιδιώτη.") == 0
    assert risk.score([_flag("glossary")], "Hello", "Γεια") == 40
    assert risk.score([_flag("glossary"), _flag("glossary")], "Hello", "Γεια") == 40
    assert risk.score([_flag("glossary"), _flag("length")], "Hello", "Γεια") == 58
    assert risk.score([_flag("shifted")], "Hello", "Γεια") == 90
    assert risk.score([_flag("empty")], "Hello", "") == 100
    assert risk.score([{"code": "something-new"}], "Hello", "Γεια") == 30
    assert risk.score(None, "Hello", "Γεια", attempts=2) == 28
    assert risk.score(None, "Hello", "Γεια", attempts=9) == 39
    assert risk.score(None, "Hello", "Γεια", history=2) == 20
    assert risk.score(None, "Hello", "Γεια", history=1) == 0
    assert risk.score(None, "a" * 40, "β" * 10) == 25
    assert risk.score([_flag("length")], "a" * 40, "β" * 10) == 30
    assert risk.score(None, "OK", "β" * 30) == 0
    assert risk.score([_flag("shifted")], "Hello", "Γεια", origin="human") == 0
    assert risk.score([_flag("shifted")], "Hello", "Γεια", status="reviewed") == 0
    assert risk.score([_flag("shifted")], "Hello", "Γεια", status="checked") == 45


def test_rescore_writes_only_what_changed(conn):
    a = _add_unit(conn, "u1", flags=[_flag("shifted")])
    b = _add_unit(conn, "u2")
    c = _add_unit(conn, "u3", target=None, status="new", origin=None)
    d = _add_unit(conn, "u4", origin="human", flags=[_flag("markup")])
    conn.execute("UPDATE units SET risk=50 WHERE id=?", (c,))

    res = risk.rescore(conn)
    assert res == {"scored": 3, "changed": 1, "risky": 1}
    assert _risk_of(conn, a) == 90
    assert _risk_of(conn, b) == 0
    assert _risk_of(conn, c) == 0
    assert _risk_of(conn, d) == 0

    again = risk.rescore(conn)
    assert again["changed"] == 0


def test_rescore_counts_history(conn):
    uid = _add_unit(conn, "u1")
    conn.execute("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                 (uid, "Πρώτη", "agent:claude", "2026-01-01T00:00:00Z"))
    conn.execute("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                 (uid, "Δεύτερη", "agent:claude", "2026-01-01T00:01:00Z"))

    risk.rescore(conn)
    assert _risk_of(conn, uid) == 20


def test_rescore_some_ids(conn):
    first_id = _add_unit(conn, "u1", flags=[_flag("shifted")])
    second_id = _add_unit(conn, "u2", flags=[_flag("shifted")])
    new_id = _add_unit(conn, "u3", target=None, status="new", origin=None)
    conn.execute("UPDATE units SET risk=50 WHERE id=?", (new_id,))

    res = risk.rescore(conn, ids=[first_id])
    assert res == {"scored": 1, "changed": 1, "risky": 1}
    assert _risk_of(conn, first_id) == 90
    assert _risk_of(conn, second_id) == 0
    assert _risk_of(conn, new_id) == 50


def test_rescore_survives_bad_flags(conn):
    uid = _add_unit(conn, "u1", flags="not json")

    res = risk.rescore(conn)
    assert res == {"scored": 1, "changed": 0, "risky": 0}
    assert _risk_of(conn, uid) == 0


def test_threshold(conn):
    assert risk.threshold(conn, 20) == 0

    for i, r in enumerate([90, 80, 70, 60, 50, 40, 30, 0, 0, 0]):
        uid = _add_unit(conn, f"u{i}")
        conn.execute("UPDATE units SET risk=? WHERE id=?", (r, uid))

    assert risk.threshold(conn, 20) == 80
    assert risk.threshold(conn, 50) == 50
    assert risk.threshold(conn, 90) == 1
    assert risk.threshold(conn, 100) == 0
    assert risk.threshold(conn, 0) == 101


def test_summary(conn):
    assert risk.summary(conn) == {"total": 0, "bands": {"high": 0, "medium": 0, "low": 0, "none": 0}}

    for i, r in enumerate([90, 80, 70, 60, 50, 40, 30, 0, 0, 0]):
        uid = _add_unit(conn, f"u{i}")
        conn.execute("UPDATE units SET risk=? WHERE id=?", (r, uid))

    assert risk.summary(conn) == {"total": 10, "bands": {"high": 3, "medium": 3, "low": 1, "none": 3}}
