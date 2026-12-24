"""Claim packing: balanced tail splitting, conversation-group preservation, and dedicated review_chars cap."""
from __future__ import annotations

import json
import pytest

from localie.core import db, prompts, tasks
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
        assert 100 <= info["unit_count"] <= 300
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


def test_review_sparse_dialogue_prompt_budget_counts_neighbors_synopses_notes_and_flags(tmp_path, monkeypatch):
    """150 sparse dialogue units with 4 neighbors each, synopses, notes, and flags stay within review_chars."""
    # Each conversation has 5 lines: ord 0, 1, 2 (flagged for review), 3, 4 (all translated, 0/1/3/4 human-reviewed)
    entries = []
    for c in range(150):
        for o in range(5):
            entries.append((f"c{c:03}_o{o}", f"Conv {c:03} line {o}: " + "spoken dialogue text " * 4))
    p = _make_project(tmp_path, monkeypatch, entries, name="Sparse Dialogue Budget")
    try:
        synopsis = "A tense negotiation inside the tavern cellar where both sides distrust each other. " * 4
        stage_note = "Character speaks quietly while glancing toward the locked cellar door. " * 2
        qa_flags = json.dumps([{"level": "warning", "code": "glossary", "msg": "Glossary term mismatch on tavern keeper title"}])
        with db.Tx(p.conn):
            for c in range(150):
                grp = f"conv_{c:03}"
                p.conn.execute("INSERT OR REPLACE INTO dialogs(grp, synopsis, lines) VALUES (?, ?, 5)", (grp, synopsis))
                for o in range(5):
                    uid = f"c{c:03}_o{o}"
                    tgt = f"Συνομιλία {c:03} γραμμή {o}: " + "μεταφρασμένος διάλογος " * 4
                    if o == 2:
                        p.conn.execute(
                            "UPDATE units SET kind='dialogue', grp=?, ord=?, speaker='Astarion', context=?, "
                            "target=?, status='translated', origin='agent:test', risk=80, flags=? WHERE uid=?",
                            (grp, o, stage_note, tgt, qa_flags, uid),
                        )
                    else:
                        p.conn.execute(
                            "UPDATE units SET kind='dialogue', grp=?, ord=?, speaker='Shadowheart', "
                            "target=?, status='reviewed', origin='human', risk=0 WHERE uid=?",
                            (grp, o, tgt, uid),
                        )

        review_chars = DEFAULT_SETTINGS["review_chars"]
        total_claimed = 0
        batch_count = 0
        while (info := tasks.claim(p, kind="review", agent="test", commands=False)) is not None:
            batch_count += 1
            total_claimed += info["unit_count"]
            assert info["id"].endswith("-review-dialog")
            # Render the actual review prompt dynamic block and verify it stays close to review_chars
            folder = p.path("work", info["id"])
            manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
            ctx = json.loads((folder / tasks.CONTEXT).read_text(encoding="utf-8"))
            sources = {int(k): v for k, v in manifest["sources"].items()}
            current = {int(k): v for k, v in manifest["before"].items()}
            items = sorted(sources)
            flags_by_n = {n: json.loads(qa_flags) for n in items}
            parts = prompts.review_prompt_parts(p, ctx, items, sources, current, flags_by_n)
            # Dynamic prompt must stay within review_chars plus small static/per-line header overhead (< 10%)
            assert len(parts.batch) <= review_chars + 4000, (
                f"batch {batch_count}: {info['unit_count']} units produced {len(parts.batch)} dynamic chars"
            )
            assert info["unit_count"] < 60  # far fewer than all 150 in one overflowing batch
        assert total_claimed == 150
        assert batch_count >= 3
    finally:
        p.close()


def test_review_packs_across_risk_bands_and_lanes_in_priority_order(tmp_path, monkeypatch):
    """168 units across 3 risk bands and 7 lanes pack into consolidated batches in strict risk-band order."""
    lanes = [
        ("name", None),
        ("dialogue", "conv_band"),
        ("rules", None),
        ("description", None),
        ("dialogue", None),
        ("narration", None),
        ("book", None),
    ]
    bands = [(0, 80), (1, 50), (2, 15)]  # 3 risk bands * 7 lanes * 8 units = 168 units
    entries = []
    meta = []
    idx = 0
    for band_idx, risk_score in bands:
        for lane_idx, (ukind, grp_prefix) in enumerate(lanes):
            for k in range(8):
                uid = f"m{idx:03}"
                entries.append((uid, f"Band {band_idx} lane {lane_idx} line {k}."))
                grp = f"{grp_prefix}_{band_idx}" if grp_prefix else None
                meta.append((uid, ukind, grp, k if grp else None, risk_score, band_idx))
                idx += 1

    p = _make_project(tmp_path, monkeypatch, entries, name="Cross Lane Review")
    try:
        with db.Tx(p.conn):
            for uid, ukind, grp, order, risk_score, _ in meta:
                p.conn.execute(
                    "UPDATE units SET kind=?, grp=?, ord=?, target=?, status='translated', origin='agent:test', risk=? "
                    "WHERE uid=?",
                    (ukind, grp, order, f"Μετάφραση {uid}.", risk_score, uid),
                )

        # With default review_units=300 and review_chars=50000, all 168 pack into 1 consolidated mixed batch
        info = tasks.claim(p, kind="review", agent="test", commands=False)
        assert info is not None
        assert info["unit_count"] == 168
        assert info["id"].endswith("-review-mixed")
        assert tasks.claim(p, kind="review", agent="test", commands=False) is None

        # Verify strict highest-risk-band-first ordering across all 168 items
        risks = [
            r[0]
            for r in p.conn.execute(
                "SELECT u.risk FROM task_items t JOIN units u ON u.id=t.ref_id WHERE t.task_id=? ORDER BY t.n",
                (info["id"],),
            ).fetchall()
        ]
        assert risks == [80] * 56 + [50] * 56 + [15] * 56
    finally:
        p.close()

    # Translate batches also pack across lanes on the same multi-lane queue
    p2 = _make_project(tmp_path, monkeypatch, entries[:24], name="Cross Lane Translate")
    try:
        with db.Tx(p2.conn):
            for uid, ukind, grp, order, _, _ in meta[:24]:
                p2.conn.execute("UPDATE units SET kind=?, grp=?, ord=? WHERE uid=?", (ukind, grp, order, uid))
        t1 = tasks.claim(p2, kind="translate", agent="test", commands=False)
        assert t1 is not None
        assert t1["unit_count"] == 24
        assert t1["id"].endswith("-mixed")
        assert tasks.claim(p2, kind="translate", agent="test", commands=False) is None
    finally:
        p2.close()


def test_translate_packs_all_seven_lanes_in_strict_tier_order(tmp_path, monkeypatch):
    """35 new strings across all 7 standard lanes claim as 1 mixed translate batch in strict tier order."""
    lanes = [
        ("name", None),
        ("dialogue", "conv_1"),
        ("rules", None),
        ("description", None),
        ("dialogue", None),
        ("narration", None),
        ("book", None),
    ]
    entries = []
    meta = []
    idx = 0
    for lane_idx, (ukind, grp) in enumerate(lanes):
        for k in range(5):
            uid = f"l{idx:03}"
            entries.append((uid, f"Lane {lane_idx} ({ukind}) line {k}."))
            meta.append((uid, ukind, grp, k if grp else None))
            idx += 1

    p = _make_project(tmp_path, monkeypatch, entries, name="Seven Lanes Translate")
    try:
        with db.Tx(p.conn):
            for uid, ukind, grp, order in meta:
                p.conn.execute("UPDATE units SET kind=?, grp=?, ord=? WHERE uid=?", (ukind, grp, order, uid))

        info = tasks.claim(p, kind="translate", agent="test", commands=False)
        assert info is not None
        assert info["unit_count"] == 35
        assert info["id"].endswith("-mixed")
        assert tasks.claim(p, kind="translate", agent="test", commands=False) is None

        rows = p.conn.execute(
            "SELECT u.kind, u.grp FROM task_items t JOIN units u ON u.id=t.ref_id "
            "WHERE t.task_id=? ORDER BY t.n",
            (info["id"],),
        ).fetchall()
        got_lanes = [("dialog" if r["grp"] else r["kind"]) for r in rows]
        expected_lanes = (
            ["name"] * 5
            + ["dialog"] * 5
            + ["rules"] * 5
            + ["description"] * 5
            + ["dialogue"] * 5
            + ["narration"] * 5
            + ["book"] * 5
        )
        assert got_lanes == expected_lanes

        # Verify prompt and workspace emit inline kind and conversation headers
        folder = p.path("work", info["id"])
        work_text = (folder / tasks.WORK).read_text(encoding="utf-8")
        assert "# === Conversation: conv_1 ===" in work_text
        assert "# ===== " in work_text
        manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        ctx = json.loads((folder / tasks.CONTEXT).read_text(encoding="utf-8"))
        sources = {int(k): v for k, v in manifest["sources"].items()}
        prompt_text = prompts.translate_prompt(p, ctx, sorted(sources), sources)
        assert "# === Conversation: conv_1 ===" in prompt_text
        assert f"# {tasks.KIND_LABEL['name']}" in prompt_text
        assert f"# {tasks.KIND_LABEL['book']}" in prompt_text
    finally:
        p.close()


def test_translate_packs_twenty_mixed_custom_and_standard_lanes(tmp_path, monkeypatch):
    """20 new strings across ui, item, dialogue, and description claim as 1 mixed translate batch."""
    kinds = ["ui", "item", "dialogue", "description"]
    entries = []
    meta = []
    idx = 0
    for k in kinds:
        for i in range(5):
            uid = f"x{idx:03}"
            entries.append((uid, f"{k} string {i}."))
            meta.append((uid, k))
            idx += 1

    p = _make_project(tmp_path, monkeypatch, entries, name="Four Lanes Translate")
    try:
        with db.Tx(p.conn):
            for uid, k in meta:
                p.conn.execute("UPDATE units SET kind=?, grp=NULL, ord=NULL WHERE uid=?", (k, uid))

        info = tasks.claim(p, kind="translate", agent="test", commands=False)
        assert info is not None
        assert info["unit_count"] == 20
        assert info["id"].endswith("-mixed")
        assert tasks.claim(p, kind="translate", agent="test", commands=False) is None
    finally:
        p.close()


def test_translate_explicit_unit_kind_stays_strict_with_single_kind_suffix(tmp_path, monkeypatch):
    """Explicit unit_kind claims only matching units and keeps a single-kind task ID suffix."""
    entries = []
    meta = []
    for i in range(4):
        entries.append((f"n{i}", f"Name {i}"))
        meta.append((f"n{i}", "name", None, None))
    for i in range(4):
        entries.append((f"dg{i}", f"Grouped dialogue {i}."))
        meta.append((f"dg{i}", "dialogue", "conv_d", i))
    for i in range(4):
        entries.append((f"ds{i}", f"Standalone dialogue {i}."))
        meta.append((f"ds{i}", "dialogue", None, None))
    for i in range(4):
        entries.append((f"b{i}", f"Book line {i}."))
        meta.append((f"b{i}", "book", None, None))

    p = _make_project(tmp_path, monkeypatch, entries, name="Strict Unit Kind")
    try:
        with db.Tx(p.conn):
            for uid, ukind, grp, order in meta:
                p.conn.execute("UPDATE units SET kind=?, grp=?, ord=? WHERE uid=?", (ukind, grp, order, uid))

        b_book = tasks.claim(p, kind="translate", unit_kind="book", agent="test", commands=False)
        assert b_book is not None
        assert b_book["unit_count"] == 4
        assert b_book["id"].endswith("-book")
        assert {
            r[0]
            for r in p.conn.execute(
                "SELECT u.kind FROM task_items t JOIN units u ON u.id=t.ref_id WHERE t.task_id=?",
                (b_book["id"],),
            ).fetchall()
        } == {"book"}

        b_dlg = tasks.claim(p, kind="translate", unit_kind="dialogue", agent="test", commands=False)
        assert b_dlg is not None
        assert b_dlg["unit_count"] == 8
        assert b_dlg["id"].endswith("-dialogue")
        assert {
            r[0]
            for r in p.conn.execute(
                "SELECT u.kind FROM task_items t JOIN units u ON u.id=t.ref_id WHERE t.task_id=?",
                (b_dlg["id"],),
            ).fetchall()
        } == {"dialogue"}
    finally:
        p.close()


def test_translate_char_cap_small_tail_splits_evenly(tmp_path, monkeypatch):
    """105 book lines of 200 chars (21,000 chars) under batch_chars=20000 split into two balanced batches."""
    entries = [(f"b{i:04}", f"B{i:04}:" + "x" * 194) for i in range(105)]
    assert all(len(text) == 200 for _, text in entries)
    p = _make_project(tmp_path, monkeypatch, entries, name="Char Balance 105")
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET kind='book', grp=NULL")
        b1 = tasks.claim(p, kind="translate", agent="test", commands=False)
        b2 = tasks.claim(p, kind="translate", agent="test", commands=False)
        b3 = tasks.claim(p, kind="translate", agent="test", commands=False)
        assert b1 is not None and b2 is not None and b3 is None
        assert b1["id"].endswith("-book") and b2["id"].endswith("-book")
        assert sorted([b1["unit_count"], b2["unit_count"]]) == [52, 53]
        for b in (b1, b2):
            total_c = sum(len(r["source"]) for r in _claimed_rows(p, b))
            assert total_c <= DEFAULT_SETTINGS["batch_chars"]
    finally:
        p.close()


def test_translate_char_cap_multi_batch_balances_only_final_tail_and_respects_twenty_percent(tmp_path, monkeypatch):
    """205 lines (41,000 chars) -> [100, 52, 53]; 120 lines (24,000 chars = 1.2x cap) -> [100, 20]."""
    entries_205 = [(f"b{i:04}", f"B{i:04}:" + "x" * 194) for i in range(205)]
    p = _make_project(tmp_path, monkeypatch, entries_205, name="Char Balance Multi")
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET kind='book', grp=NULL")
        counts = []
        while (info := tasks.claim(p, kind="translate", agent="test", commands=False)) is not None:
            counts.append(info["unit_count"])
        assert counts[0] == 100
        assert sorted(counts[1:]) == [52, 53]
    finally:
        p.close()

    entries_120 = [(f"c{i:04}", f"C{i:04}:" + "y" * 194) for i in range(120)]
    p2 = _make_project(tmp_path, monkeypatch, entries_120, name="Char Balance At 20Pct")
    try:
        with db.Tx(p2.conn):
            p2.conn.execute("UPDATE units SET kind='book', grp=NULL")
        b1 = tasks.claim(p2, kind="translate", agent="test", commands=False)
        b2 = tasks.claim(p2, kind="translate", agent="test", commands=False)
        assert [b1["unit_count"], b2["unit_count"]] == [100, 20]
    finally:
        p2.close()


def test_translate_char_cap_balancing_preserves_groups_and_absorbs_tiny_trailing_group(tmp_path, monkeypatch):
    """Grouped dialogue lines stay unbroken across char-balanced splits, and tiny tails after huge groups absorb."""
    # grp_a: 50 lines (10,000 chars), grp_b: 10 lines (2,000 chars, straddles 10,500), grp_c: 45 lines (9,000 chars)
    entries = [(f"d{i:04}", f"D{i:04}:" + "z" * 194) for i in range(105)]
    p = _make_project(tmp_path, monkeypatch, entries, name="Char Balance Groups")
    try:
        with db.Tx(p.conn):
            for i in range(105):
                if i < 50:
                    grp, order = "grp_a", i
                elif i < 60:
                    grp, order = "grp_b", i - 50
                else:
                    grp, order = "grp_c", i - 60
                p.conn.execute("UPDATE units SET kind='dialogue', grp=?, ord=? WHERE uid=?", (grp, order, f"d{i:04}"))
        b1 = tasks.claim(p, kind="translate", agent="test", commands=False)
        b2 = tasks.claim(p, kind="translate", agent="test", commands=False)
        assert tasks.claim(p, kind="translate", agent="test", commands=False) is None
        assert {r["grp"] for r in _claimed_rows(p, b1)} == {"grp_a", "grp_b"}
        assert {r["grp"] for r in _claimed_rows(p, b2)} == {"grp_c"}
        assert [b1["unit_count"], b2["unit_count"]] == [60, 45]
    finally:
        p.close()

    # grp_a: 98 lines (19,600 chars), grp_b: 7 lines (1,400 chars) -> total 21,000 <= 1.1 * 20,000 -> absorbed into 1 batch
    p2 = _make_project(tmp_path, monkeypatch, entries, name="Char Tail Absorb")
    try:
        with db.Tx(p2.conn):
            for i in range(105):
                grp, order = ("grp_a", i) if i < 98 else ("grp_b", i - 98)
                p2.conn.execute("UPDATE units SET kind='dialogue', grp=?, ord=? WHERE uid=?", (grp, order, f"d{i:04}"))
        b1 = tasks.claim(p2, kind="translate", agent="test", commands=False)
        b2 = tasks.claim(p2, kind="translate", agent="test", commands=False)
        assert b1 is not None and b1["unit_count"] == 105
        assert b2 is None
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
        assert 100 <= info["unit_count"] <= 300
        rows = _claimed_rows(p, info)
        assert {r["uid"] for r in rows[:2]} == {"d0000", "d0001"}
    finally:
        p.close()


def test_sparse_translate_dialogue_and_book_batches_stay_within_around_and_batch_chars(tmp_path, monkeypatch):
    """80 sparse 120-char dialogue units and 20 sparse 800-char book units respect around_chars and batch_chars."""
    # Scenario A: 80 sparse 120-char dialogue units across 80 separate conversations, each with 4 translated neighbors
    dlg_entries = []
    for c in range(80):
        for o in range(5):
            dlg_entries.append((f"d{c:03}_o{o}", f"Dlg {c:03} line {o}: " + "a" * 105))
    p_dlg = _make_project(tmp_path, monkeypatch, dlg_entries, name="Sparse Translate Dialogue")
    try:
        with db.Tx(p_dlg.conn):
            for c in range(80):
                grp = f"dlg_{c:03}"
                for o in range(5):
                    uid = f"d{c:03}_o{o}"
                    if o == 2:
                        p_dlg.conn.execute(
                            "UPDATE units SET kind='dialogue', grp=?, ord=?, speaker='Astarion', status='new' WHERE uid=?",
                            (grp, o, uid),
                        )
                    else:
                        tgt = f"Διάλογος {c:03} γρ {o}: " + "ω" * 102
                        p_dlg.conn.execute(
                            "UPDATE units SET kind='dialogue', grp=?, ord=?, speaker='Shadowheart', "
                            "target=?, status='translated', origin='agent:test' WHERE uid=?",
                            (grp, o, tgt, uid),
                        )

        around_cap = DEFAULT_SETTINGS["around_chars"]
        batch_cap = DEFAULT_SETTINGS["batch_chars"]
        claimed = 0
        while (info := tasks.claim(p_dlg, kind="translate", agent="test", commands=False)) is not None:
            claimed += info["unit_count"]
            folder = p_dlg.path("work", info["id"])
            manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
            ctx = json.loads((folder / tasks.CONTEXT).read_text(encoding="utf-8"))
            sources = {int(k): v for k, v in manifest["sources"].items()}
            items = sorted(sources)
            parts = prompts.translate_prompt_parts(p_dlg, ctx, items, sources)
            around_chars_used = sum(
                tasks._around_line_chars(sp, src, tgt)
                for entry in ctx["around"].values()
                for side in ("before", "after")
                for sp, src, tgt in entry.get(side, [])
            )
            assert around_chars_used <= around_cap
            # Dynamic prompt stays aligned with batch_chars (+ small headers/TM overhead, not 5x-7x bloat)
            assert len(parts.batch) <= batch_cap + 6000
        assert claimed == 80
    finally:
        p_dlg.close()

    # Scenario B: 20 sparse 800-char book units across 20 separate sections, each with 4 translated 800-char neighbors
    book_entries = []
    for s in range(20):
        for o in range(5):
            book_entries.append((f"b{s:02}_o{o}", f"Book {s:02} para {o}: " + "p" * 785))
    p_book = _make_project(tmp_path, monkeypatch, book_entries, name="Sparse Translate Book")
    try:
        with db.Tx(p_book.conn):
            for s in range(20):
                grp = f"book_{s:02}"
                for o in range(5):
                    uid = f"b{s:02}_o{o}"
                    if o == 2:
                        p_book.conn.execute(
                            "UPDATE units SET kind='book', grp=?, ord=?, status='new' WHERE uid=?",
                            (grp, o, uid),
                        )
                    else:
                        tgt = f"Βιβλίο {s:02} παρ {o}: " + "β" * 785
                        p_book.conn.execute(
                            "UPDATE units SET kind='book', grp=?, ord=?, target=?, status='translated', "
                            "origin='agent:test' WHERE uid=?",
                            (grp, o, tgt, uid),
                        )

        around_cap = DEFAULT_SETTINGS["around_chars"]
        batch_cap = DEFAULT_SETTINGS["batch_chars"]
        claimed = 0
        batches = 0
        while (info := tasks.claim(p_book, kind="translate", agent="test", commands=False)) is not None:
            batches += 1
            claimed += info["unit_count"]
            folder = p_book.path("work", info["id"])
            manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
            ctx = json.loads((folder / tasks.CONTEXT).read_text(encoding="utf-8"))
            sources = {int(k): v for k, v in manifest["sources"].items()}
            items = sorted(sources)
            parts = prompts.translate_prompt_parts(p_book, ctx, items, sources)
            around_chars_used = sum(
                tasks._around_line_chars(sp, src, tgt)
                for entry in ctx["around"].values()
                for side in ("before", "after")
                for sp, src, tgt in entry.get(side, [])
            )
            assert around_chars_used <= around_cap
            # Aligned packing splits the 20*800 + 8000 workload so dynamic prompt stays near batch_chars
            assert len(parts.batch) <= batch_cap + 4000
        assert claimed == 20
        assert batches >= 2
    finally:
        p_book.close()


def test_sparse_book_review_increases_batch_density_within_review_chars(tmp_path, monkeypatch):
    """Sparse 800-char book review workload packs > 20 units/batch within review_chars instead of collapsing to ~6."""
    entries = []
    for s in range(40):
        for o in range(5):
            entries.append((f"rb{s:02}_o{o}", f"Chronicle {s:02} entry {o}: " + "n" * 778))
    p = _make_project(tmp_path, monkeypatch, entries, name="Sparse Book Review")
    try:
        with db.Tx(p.conn):
            for s in range(40):
                grp = f"chronicle_{s:02}"
                for o in range(5):
                    uid = f"rb{s:02}_o{o}"
                    tgt = f"Χρονικό {s:02} λήμμα {o}: " + "χ" * 780
                    if o == 2:
                        p.conn.execute(
                            "UPDATE units SET kind='book', grp=?, ord=?, target=?, status='translated', "
                            "origin='agent:test', risk=85 WHERE uid=?",
                            (grp, o, tgt, uid),
                        )
                    else:
                        p.conn.execute(
                            "UPDATE units SET kind='book', grp=?, ord=?, target=?, status='reviewed', "
                            "origin='human', risk=0 WHERE uid=?",
                            (grp, o, tgt, uid),
                        )

        review_cap = DEFAULT_SETTINGS["review_chars"]
        unit_counts = []
        while (info := tasks.claim(p, kind="review", agent="test", commands=False)) is not None:
            unit_counts.append(info["unit_count"])
            folder = p.path("work", info["id"])
            manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
            ctx = json.loads((folder / tasks.CONTEXT).read_text(encoding="utf-8"))
            sources = {int(k): v for k, v in manifest["sources"].items()}
            current = {int(k): v for k, v in manifest["before"].items()}
            items = sorted(sources)
            parts = prompts.review_prompt_parts(p, ctx, items, sources, current, {})
            assert len(parts.batch) <= review_cap + 4000
        assert sum(unit_counts) == 40
        # First batch packs substantially more than the uncapped 6-unit baseline
        assert unit_counts[0] >= 20
        assert len(unit_counts) <= 2
    finally:
        p.close()


def test_review_row_delta_caps_cumulative_around_chars_and_refunds_picked_neighbors():
    """_review_row_delta charges zero extra neighbor chars past around_chars and refunds picked neighbors cleanly."""
    nb_len = tasks._around_line_chars("Guide", "x" * 500, "y" * 500)
    # Truncated _around_line_chars must stay bounded by AROUND_LINE_MAX * 2 + overhead
    assert nb_len == len(tasks.around_lines([("Guide", "x" * 500, "y" * 500)])[0]) + 1
    assert nb_len < 420

    grp_headers = {"g1": 30, "g2": 30}
    neighbors_by_id = {
        10: [(101, 300), (102, 300)],
        20: [(201, 300), (202, 300)],
        102: [(10, 300), (103, 150)],
    }
    r1 = {"id": 10, "grp": "g1", "ord": 2, "source": "hello", "target": "γεια", "context": None, "flags": None}
    r2 = {"id": 20, "grp": "g2", "ord": 2, "source": "world", "target": "κόσμε", "context": None, "flags": None}
    r3 = {"id": 102, "grp": "g1", "ord": 3, "source": "next", "target": "επόμενο", "context": None, "flags": None}

    counted: dict[int, int] = {}
    picked_ids: set[int] = set()

    # With around_chars=500, r1 has 600 raw neighbor chars -> only 500 charged
    d1, new1 = tasks._review_row_delta(
        r1, None, picked_ids, counted, grp_headers, neighbors_by_id,
        counted_around_total=0, around_chars=500,
    )
    assert d1 == len("hello") + len("γεια") + 30 + 500
    for nb_id, l in new1:
        counted[nb_id] = l
    picked_ids.add(r1["id"])

    # Already past around_chars=500 (raw=600) -> r2 charges 0 extra neighbor chars
    d2, new2 = tasks._review_row_delta(
        r2, "g1", picked_ids, counted, grp_headers, neighbors_by_id,
        counted_around_total=600, around_chars=500,
    )
    assert d2 == len("world") + len("κόσμε") + 30 + 0
    assert len(new2) == 2

    # Picking r3 (previously counted as neighbor 102 with 300 chars) refunds 300, skips picked id 10,
    # and adds new neighbor 103 (150): net total drops 400 -> 250, so around delta is -150
    counted_refund = {101: 100, 102: 300}
    d3, new3 = tasks._review_row_delta(
        r3, "g1", {10}, counted_refund, grp_headers, neighbors_by_id,
        counted_around_total=400, around_chars=500,
    )
    assert d3 == len("next") + len("επόμενο") - 150
    assert new3 == [(103, 150)]

    # With around_chars=0, zero neighbor chars are charged from the start
    d_zero, new_zero = tasks._review_row_delta(
        r1, None, set(), {}, grp_headers, neighbors_by_id,
        counted_around_total=0, around_chars=0,
    )
    assert d_zero == len("hello") + len("γεια") + 30
    assert new_zero == []


def test_claim_packing_positional_neighbors_sparse_duplicate_and_null_ords(tmp_path, monkeypatch):
    """Positional neighbor prefetching and packing work accurately for sparse, duplicate, and null ord groups."""
    # 1. Sparse ord gaps (Ren'Py-style script line numbers: 10, 20, 30, 40, 50)
    sparse_entries = []
    for s in range(20):
        for k in range(5):
            sparse_entries.append((f"sp{s:02}_{k}", f"Sparse {s:02} line {k}: " + "p" * 782))
    p_sparse = _make_project(tmp_path, monkeypatch, sparse_entries, name="Sparse Ord Packing")
    try:
        with db.Tx(p_sparse.conn):
            for s in range(20):
                grp = f"renpy_{s:02}"
                for k in range(5):
                    uid = f"sp{s:02}_{k}"
                    ord_val = (k + 1) * 10
                    if k == 2:
                        p_sparse.conn.execute(
                            "UPDATE units SET kind='dialogue', grp=?, ord=?, speaker='Alice', status='new' WHERE uid=?",
                            (grp, ord_val, uid),
                        )
                    else:
                        tgt = f"Σκηνή {s:02} γραμμή {k}: " + "β" * 780
                        p_sparse.conn.execute(
                            "UPDATE units SET kind='dialogue', grp=?, ord=?, speaker='Bob', "
                            "target=?, status='translated', origin='agent:test' WHERE uid=?",
                            (grp, ord_val, tgt, uid),
                        )

        cand_rows = p_sparse.conn.execute("SELECT * FROM units WHERE status='new' ORDER BY grp, ord, id").fetchall()
        prefetched = tasks._prefetch_around_neighbors(p_sparse.conn, cand_rows)
        assert len(prefetched) == 20
        assert all(len(nbs) == 4 for nbs in prefetched.values())

        batch_cap = DEFAULT_SETTINGS["batch_chars"]
        around_cap = DEFAULT_SETTINGS["around_chars"]
        batches = 0
        claimed = 0
        while (info := tasks.claim(p_sparse, kind="translate", agent="test", commands=False)) is not None:
            batches += 1
            claimed += info["unit_count"]
            folder = p_sparse.path("work", info["id"])
            manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
            ctx = json.loads((folder / tasks.CONTEXT).read_text(encoding="utf-8"))
            sources = {int(k): v for k, v in manifest["sources"].items()}
            parts = prompts.translate_prompt_parts(p_sparse, ctx, sorted(sources), sources)
            around_used = sum(
                tasks._around_line_chars(sp, src, tgt)
                for entry in ctx["around"].values()
                for side in ("before", "after")
                for sp, src, tgt in entry.get(side, [])
            )
            assert around_used <= around_cap
            assert len(parts.batch) <= batch_cap + 4000
        assert claimed == 20
        assert batches >= 2
    finally:
        p_sparse.close()

    # 2. Duplicate ord values in the same group (translate + review refund without ord suppression)
    dup_entries = [(f"dup_{k}", f"Duplicate ord line {k}: " + "d" * 60) for k in range(4)]
    p_dup = _make_project(tmp_path, monkeypatch, dup_entries, name="Duplicate Ord Packing")
    try:
        with db.Tx(p_dup.conn):
            for k in range(4):
                uid = f"dup_{k}"
                if k == 2:
                    p_dup.conn.execute(
                        "UPDATE units SET kind='dialogue', grp='grp_dup', ord=4, speaker='Hero', status='new' WHERE uid=?",
                        (uid,),
                    )
                else:
                    p_dup.conn.execute(
                        "UPDATE units SET kind='dialogue', grp='grp_dup', ord=4, speaker='Hero', "
                        "target=?, status='translated', origin='agent:test', risk=80 WHERE uid=?",
                        (f"Διπλή γραμμή {k}: " + "δ" * 60, uid),
                    )

        # Translate: candidate dup_2 (ord=4) gets all 3 duplicate-ord translated siblings counted
        new_row = p_dup.conn.execute("SELECT * FROM units WHERE uid='dup_2'").fetchone()
        dup_nbs = tasks._prefetch_around_neighbors(p_dup.conn, [new_row])
        assert len(dup_nbs[new_row["id"]]) == 3
        delta, new_nbs, next_total = tasks._translate_row_delta(
            new_row, set(), {}, 0, dup_nbs, around_chars=tasks.DEFAULT_AROUND_CHARS,
        )
        assert len(new_nbs) == 3
        assert delta == len(new_row["source"]) + next_total
        assert next_total > 0

        # Review: dup_0 and dup_1 share ord=4; picking dup_0 counts dup_1 & dup_3, then picking dup_1 refunds dup_1
        # without suppressing dup_3 (which also has ord=4)
        rev_rows = p_dup.conn.execute(
            "SELECT * FROM units WHERE uid IN ('dup_0', 'dup_1') ORDER BY id"
        ).fetchall()
        grp_hdrs, rev_nbs = tasks._prefetch_review_context(p_dup.conn, rev_rows)
        r_a, r_b = rev_rows
        picked_ids: set[int] = set()
        counted: dict[int, int] = {}
        d_a, nbs_a = tasks._review_row_delta(r_a, None, picked_ids, counted, grp_hdrs, rev_nbs)
        assert any(nb_id == r_b["id"] for nb_id, _ in nbs_a)
        picked_ids.add(r_a["id"])
        for nb_id, nb_len in nbs_a:
            counted[nb_id] = nb_len
        dup3_id = p_dup.conn.execute("SELECT id FROM units WHERE uid='dup_3'").fetchone()["id"]
        d_b, nbs_b = tasks._review_row_delta(r_b, "grp_dup", picked_ids, counted, grp_hdrs, rev_nbs)
        # dup_3 (same ord=4) is newly counted when dup_1 is picked, while dup_1 itself was refunded
        assert [nb_id for nb_id, _ in nbs_b] == [dup3_id]
        assert d_b == tasks._review_base_chars(r_b) - counted[r_b["id"]] + nbs_b[0][1]
    finally:
        p_dup.close()

    # 3. ord IS NULL groups
    null_entries = []
    for s in range(20):
        for k in range(5):
            null_entries.append((f"nl{s:02}_{k}", f"Null ord {s:02} line {k}: " + "n" * 780))
    p_null = _make_project(tmp_path, monkeypatch, null_entries, name="Null Ord Packing")
    try:
        with db.Tx(p_null.conn):
            for s in range(20):
                grp = f"nullgrp_{s:02}"
                for k in range(5):
                    uid = f"nl{s:02}_{k}"
                    if k == 2:
                        p_null.conn.execute(
                            "UPDATE units SET kind='dialogue', grp=?, ord=NULL, speaker='Guide', status='new' WHERE uid=?",
                            (grp, uid),
                        )
                    else:
                        tgt = f"Κενή σειρά {s:02} γρ {k}: " + "ν" * 780
                        p_null.conn.execute(
                            "UPDATE units SET kind='dialogue', grp=?, ord=NULL, speaker='Guide', "
                            "target=?, status='translated', origin='agent:test' WHERE uid=?",
                            (grp, tgt, uid),
                        )

        null_cands = p_null.conn.execute("SELECT * FROM units WHERE status='new' ORDER BY grp, id").fetchall()
        null_nbs = tasks._prefetch_around_neighbors(p_null.conn, null_cands)
        assert len(null_nbs) == 20
        assert all(len(nbs) == 4 for nbs in null_nbs.values())

        batch_cap = DEFAULT_SETTINGS["batch_chars"]
        around_cap = DEFAULT_SETTINGS["around_chars"]
        batches = 0
        claimed = 0
        while (info := tasks.claim(p_null, kind="translate", agent="test", commands=False)) is not None:
            batches += 1
            claimed += info["unit_count"]
            folder = p_null.path("work", info["id"])
            manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
            ctx = json.loads((folder / tasks.CONTEXT).read_text(encoding="utf-8"))
            sources = {int(k): v for k, v in manifest["sources"].items()}
            parts = prompts.translate_prompt_parts(p_null, ctx, sorted(sources), sources)
            around_used = sum(
                tasks._around_line_chars(sp, src, tgt)
                for entry in ctx["around"].values()
                for side in ("before", "after")
                for sp, src, tgt in entry.get(side, [])
            )
            assert around_used <= around_cap
            assert len(parts.batch) <= batch_cap + 4000
        assert claimed == 20
        assert batches >= 2
    finally:
        p_null.close()



