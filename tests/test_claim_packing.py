"""Claim packing: balanced tail splitting, conversation-group preservation, and dedicated review_chars cap."""
from __future__ import annotations

import pytest

from localie.core import db, tasks
from localie.core.project import DEFAULT_SETTINGS, Project

from .fixtures import make_english_pak


def _make_project(tmp_path, monkeypatch, entries: list[tuple[str, str]], name: str = "Packing Test") -> Project:
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / f"{name.replace(' ', '_')}.pak", entries)
    p = Project.create(name, "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    return p


def _claimed_rows(project: Project, info: dict):
    return project.conn.execute(
        "SELECT u.uid, u.grp, u.source, u.target FROM task_items t JOIN units u ON u.id=t.ref_id "
        "WHERE t.task_id=? ORDER BY t.n",
        (info["id"],),
    ).fetchall()


def test_standalone_small_tail_splits_evenly(tmp_path, monkeypatch):
    entries = [(f"u{i:04}", f"Short standalone line number {i:04}.") for i in range(305)]
    p = _make_project(tmp_path, monkeypatch, entries)
    try:
        # Force all units into the same standalone lane ("ui")
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET kind='ui', grp=NULL")
        b1 = tasks.claim(p, kind="translate", agent="test", max_units=300, commands=False)
        b2 = tasks.claim(p, kind="translate", agent="test", max_units=300, commands=False)
        b3 = tasks.claim(p, kind="translate", agent="test", max_units=300, commands=False)
        assert b1 is not None and b2 is not None and b3 is None
        assert [b1["unit_count"], b2["unit_count"]] == [153, 152]
    finally:
        p.close()


def test_multi_batch_queue_balances_only_final_tail(tmp_path, monkeypatch):
    entries = [(f"u{i:04}", f"Line {i:04}.") for i in range(605)]
    p = _make_project(tmp_path, monkeypatch, entries)
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET kind='ui', grp=NULL")
        counts = []
        while (info := tasks.claim(p, kind="translate", agent="test", max_units=300, commands=False)) is not None:
            counts.append(info["unit_count"])
        assert counts == [300, 153, 152]
    finally:
        p.close()


def test_tail_at_or_above_twenty_percent_is_not_split(tmp_path, monkeypatch):
    entries = [(f"u{i:04}", f"Line {i:04}.") for i in range(360)]
    p = _make_project(tmp_path, monkeypatch, entries)
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET kind='ui', grp=NULL")
        b1 = tasks.claim(p, kind="translate", agent="test", max_units=300, commands=False)
        b2 = tasks.claim(p, kind="translate", agent="test", max_units=300, commands=False)
        assert [b1["unit_count"], b2["unit_count"]] == [300, 60]
    finally:
        p.close()


def test_tail_balancing_preserves_conversation_groups(tmp_path, monkeypatch):
    # grp_a: 150 lines, grp_b: 10 lines (straddles the 153 midpoint), grp_c: 145 lines -> total 305
    entries = [(f"d{i:04}", f"Dialogue line {i:04}.") for i in range(305)]
    p = _make_project(tmp_path, monkeypatch, entries)
    try:
        with db.Tx(p.conn):
            for i in range(305):
                if i < 150:
                    grp, order = "grp_a", i
                elif i < 160:
                    grp, order = "grp_b", i - 150
                else:
                    grp, order = "grp_c", i - 160
                p.conn.execute("UPDATE units SET kind='dialog', grp=?, ord=? WHERE uid=?", (grp, order, f"d{i:04}"))
        b1 = tasks.claim(p, kind="translate", agent="test", max_units=300, commands=False)
        b2 = tasks.claim(p, kind="translate", agent="test", max_units=300, commands=False)
        assert tasks.claim(p, kind="translate", agent="test", max_units=300, commands=False) is None
        g1 = {r["grp"] for r in _claimed_rows(p, b1)}
        g2 = {r["grp"] for r in _claimed_rows(p, b2)}
        assert g1 == {"grp_a", "grp_b"}
        assert g2 == {"grp_c"}
        assert [b1["unit_count"], b2["unit_count"]] == [160, 145]
    finally:
        p.close()


def test_large_conversation_absorbs_tiny_trailing_group_within_caps(tmp_path, monkeypatch):
    # grp_a: 295 lines, grp_b: 10 lines -> total 305 (<= 1.1 * 300), within max_chars
    entries = [(f"d{i:04}", f"Dialogue line {i:04}.") for i in range(305)]
    p = _make_project(tmp_path, monkeypatch, entries)
    try:
        with db.Tx(p.conn):
            for i in range(305):
                grp, order = ("grp_a", i) if i < 295 else ("grp_b", i - 295)
                p.conn.execute("UPDATE units SET kind='dialog', grp=?, ord=? WHERE uid=?", (grp, order, f"d{i:04}"))
        b1 = tasks.claim(p, kind="translate", agent="test", max_units=300, commands=False)
        b2 = tasks.claim(p, kind="translate", agent="test", max_units=300, commands=False)
        assert b1["unit_count"] == 305
        assert b2 is None
    finally:
        p.close()


def test_review_uses_dedicated_review_chars_cap(tmp_path, monkeypatch):
    assert DEFAULT_SETTINGS["review_chars"] == 50000
    assert DEFAULT_SETTINGS["batch_chars"] == 20000

    # 300 lines with ~55-char source and ~105-char target = 160 chars/line (48,000 total <= 50,000).
    # Under batch_chars=20000 this would stop at 125 lines; under review_chars=50000 all 300 pack in one batch.
    entries = [(f"r{i:04}", f"Line {i:04}: " + "a" * 44) for i in range(300)]
    p = _make_project(tmp_path, monkeypatch, entries)
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET kind='ui', grp=NULL")
            for i in range(300):
                target = f"Μετάφραση {i:04}: " + "α" * 89
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='agent:test', risk=50 WHERE uid=?",
                    (target, f"r{i:04}"),
                )
        info = tasks.claim(p, kind="review", agent="test", commands=False)
        assert info is not None
        assert info["unit_count"] == 300
        rows = _claimed_rows(p, info)
        total_chars = sum(len(r["source"]) + len(r["target"]) for r in rows)
        assert total_chars <= DEFAULT_SETTINGS["review_chars"]
        assert tasks.claim(p, kind="review", agent="test", commands=False) is None
    finally:
        p.close()


def test_review_never_exceeds_review_chars_and_translate_keeps_batch_chars(tmp_path, monkeypatch):
    # 300 lines with 60-char source and 120-char target = 180 chars/line (54,000 total > 50,000 review_chars)
    entries = [(f"r{i:04}", f"S{i:04}:" + "x" * 54) for i in range(300)]
    p = _make_project(tmp_path, monkeypatch, entries)
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET kind='ui', grp=NULL")
            for i in range(300):
                target = f"T{i:04}:" + "ω" * 114
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='agent:test', risk=50 WHERE uid=?",
                    (target, f"r{i:04}"),
                )
        info = tasks.claim(p, kind="review", agent="test", commands=False)
        assert info is not None
        rows = _claimed_rows(p, info)
        total_chars = sum(len(r["source"]) + len(r["target"]) for r in rows)
        assert total_chars <= DEFAULT_SETTINGS["review_chars"]
        assert info["unit_count"] == 50000 // 180  # 277 lines (close to 300, strictly within 50,000 chars)
    finally:
        p.close()

    # Translate batches still enforce batch_chars = 20000 (200 chars/line -> 100 lines max)
    entries_t = [(f"t{i:04}", f"S{i:04}:" + "y" * 194) for i in range(150)]
    p2 = _make_project(tmp_path, monkeypatch, entries_t, name="Translate Cap Test")
    try:
        with db.Tx(p2.conn):
            p2.conn.execute("UPDATE units SET kind='ui', grp=NULL")
        info_t = tasks.claim(p2, kind="translate", agent="test", commands=False)
        assert info_t is not None
        assert info_t["unit_count"] == 100
    finally:
        p2.close()


def test_review_fills_same_lane_across_risk_bands_skipping_other_lanes(tmp_path, monkeypatch):
    # 2 high-risk dialog units in band 0 + 298 lower-risk dialog units in bands 1 & 2,
    # plus name units in band 1 and rules units in band 0.
    entries = [(f"d{i:04}", f"Dialog line {i:04}.") for i in range(300)]
    entries += [(f"n{i:02}", f"Name {i:02}") for i in range(5)]
    entries += [(f"r{i:02}", f"Rule {i:02}.") for i in range(3)]
    p = _make_project(tmp_path, monkeypatch, entries, name="CrossBandReview")
    try:
        with db.Tx(p.conn):
            for i in range(300):
                band_risk = 85 if i < 2 else (50 if i < 150 else 15)
                p.conn.execute(
                    "UPDATE units SET kind='dialogue', grp=?, ord=?, target=?, status='translated', "
                    "origin='agent:test', risk=? WHERE uid=?",
                    (f"conv_{i // 20:02d}", i % 20, f"Διάλογος {i:04}.", band_risk, f"d{i:04}"),
                )
            for i in range(5):
                p.conn.execute(
                    "UPDATE units SET kind='name', grp=NULL, ord=NULL, target=?, status='translated', "
                    "origin='agent:test', risk=55 WHERE uid=?",
                    (f"Όνομα {i:02}", f"n{i:02}"),
                )
            for i in range(3):
                p.conn.execute(
                    "UPDATE units SET kind='rules', grp=NULL, ord=NULL, target=?, status='translated', "
                    "origin='agent:test', risk=80 WHERE uid=?",
                    (f"Κανόνας {i:02}.", f"r{i:02}"),
                )

        info = tasks.claim(p, kind="review", agent="test", commands=False)
        assert info is not None
        assert info["unit_count"] == 300
        rows = _claimed_rows(p, info)
        assert all(r["grp"] is not None for r in rows)
        assert {r["uid"] for r in rows[:2]} == {"d0000", "d0001"}
    finally:
        p.close()

