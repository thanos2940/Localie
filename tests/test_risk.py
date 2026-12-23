"""Tests for per-string translation risk scoring."""
from __future__ import annotations

import json

import pytest

from localie.core import db, langs, markup, risk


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


@pytest.mark.parametrize(
    ("code", "expected_exp", "clean_len", "truncated_len", "bloated_len"),
    [
        ("zh-hans", 0.45, 30, 20, 120),  # scaled band [0.225, 1.17]
        ("zh-hant", 0.45, 30, 20, 120),  # scaled band [0.225, 1.17]
        ("ja", 0.5, 35, 20, 135),        # scaled band [0.25, 1.30]
        ("ko", 0.65, 40, 30, 175),       # scaled band [0.325, 1.69]
        ("el", 1.2, 280, 55, 320),       # scaled band [0.60, 3.12]
    ],
)
def test_score_length_band_scales_by_language_expansion(
    code: str,
    expected_exp: float,
    clean_len: int,
    truncated_len: int,
    bloated_len: int,
):
    lang = langs.get(code)
    assert lang.expansion == pytest.approx(expected_exp)
    src = "a" * 100

    assert risk.score(None, src, "x" * clean_len, expansion=lang.expansion) == 0
    assert risk.score(None, src, "x" * truncated_len, expansion=lang.expansion) == 25
    assert risk.score(None, src, "x" * bloated_len, expansion=lang.expansion) == 25


def test_score_clamps_invalid_or_zero_expansion():
    src = "a" * 100

    # Zero or None falls back to 1.0 -> band [0.5, 2.6]
    for bad in (0, 0.0, None):
        assert risk.score(None, src, "x" * 30, expansion=bad) == 25
        assert risk.score(None, src, "x" * 60, expansion=bad) == 0

    # Values below 0.25 (including negative) clamp to 0.25 -> band [0.125, 0.65]
    for tiny in (0.1, -0.5):
        assert risk.score(None, src, "x" * 15, expansion=tiny) == 0
        assert risk.score(None, src, "x" * 10, expansion=tiny) == 25
        assert risk.score(None, src, "x" * 70, expansion=tiny) == 25


def test_rescore_ensure_and_rescore_with_copies_forward_expansion(conn):
    src = "a" * 100
    clean_cjk = "汉" * 30   # ratio 0.30: clean for zh-hans (0.45), OFF_LENGTH for default (1.0)
    short_cjk = "汉" * 15   # ratio 0.15: truncated even for zh-hans (0.45)

    u_clean = _add_unit(conn, "u_clean", source=src, target=clean_cjk)
    u_short = _add_unit(conn, "u_short", source=src, target=short_cjk)
    u_twin = conn.execute(
        "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, attempts, flags) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("u_twin", src, "u_clean", "dialogue", clean_cjk, "translated", "propagated", 0, None),
    ).lastrowid

    # ensure() forwards expansion on initial scoring
    assert risk.ensure(conn, expansion=0.45) is True
    assert _risk_of(conn, u_clean) == 0
    assert _risk_of(conn, u_twin) == 0
    assert _risk_of(conn, u_short) == 25

    # Inflate with default expansion (1.0), then verify rescore_with_copies() restores 0 for both unit and twin
    risk.rescore(conn)
    assert _risk_of(conn, u_clean) == 25
    assert _risk_of(conn, u_twin) == 25

    risk.rescore_with_copies(conn, [u_clean], expansion=0.45)
    assert _risk_of(conn, u_clean) == 0
    assert _risk_of(conn, u_twin) == 0

