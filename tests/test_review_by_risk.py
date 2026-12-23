"""Review takes the riskiest translations first and stops at the share the user set; saving a batch scores
its lines and drops the files nobody reads again."""
from __future__ import annotations

import json

import pytest

from localie.core import db, risk, tasks
from localie.core.project import Project

from .fixtures import make_english_pak

SOURCES = [(f"s{i:02}", f"The quiet road number {i} leads to the old harbour town.") for i in range(10)]


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / "English.pak", SOURCES)
    p = Project.create("Risk Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    yield p
    p.close()


def translate_all(project, flagged: dict[str, list[str]]) -> None:
    """Every string translated by a model; ``flagged``: uid -> issue codes."""
    with db.Tx(project.conn):
        for uid, _ in SOURCES:
            flags = [{"level": "warning", "code": c, "msg": c} for c in flagged.get(uid, [])]
            project.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test', flags=? WHERE uid=?",
                (f"Ο ήσυχος δρόμος {uid} οδηγεί στην παλιά πόλη του λιμανιού.", json.dumps(flags) if flags else None, uid))
        risk.rescore(project.conn)


def claimed_uids(project, info) -> list[str]:
    return [r[0] for r in project.conn.execute(
        "SELECT u.uid FROM task_items t JOIN units u ON u.id=t.ref_id WHERE t.task_id=? ORDER BY t.n", (info["id"],))]


def test_review_takes_the_riskiest_first(project):
    translate_all(project, {"s07": ["shifted"], "s03": ["glossary"], "s05": ["punctuation"]})
    info = tasks.claim(project, kind="review", agent="test", max_units=3, commands=False)
    assert claimed_uids(project, info) == ["s07", "s03", "s05"]          # 90, 40, 15


def test_min_risk_leaves_the_rest_alone(project):
    translate_all(project, {"s07": ["shifted"], "s03": ["glossary"]})
    info = tasks.claim(project, kind="review", agent="test", commands=False, min_risk=40)
    assert sorted(claimed_uids(project, info)) == ["s03", "s07"]
    assert tasks.claim(project, kind="review", agent="test", commands=False, min_risk=40) is None


def test_review_floor_follows_the_share(project):
    translate_all(project, {"s07": ["shifted"], "s03": ["glossary"], "s05": ["punctuation"]})
    conn = project.conn
    assert risk.review_floor(conn, 100) == 0
    assert risk.review_floor(conn, 0) == 101
    assert risk.review_floor(conn, 20) == 40             # two of ten: the 90 and the 40
    assert risk.review_floor(conn, 50) == 1              # five of ten, but only three have any signal
    conn.execute("UPDATE units SET status='checked' WHERE uid='s07'")
    assert risk.review_floor(conn, 20) == 40             # one looked at, one more to go
    conn.execute("UPDATE units SET status='reviewed', origin='human' WHERE uid='s03'")
    assert risk.review_floor(conn, 20) == 101            # the share is reached


def test_submit_scores_the_saved_lines_and_trims_the_folder(project):
    info = tasks.claim(project, kind="translate", agent="test", max_units=10, commands=False)
    folder = project.path("work", info["id"])
    assert (folder / tasks.BRIEF).is_file() and (folder / tasks.CONTEXT).is_file()
    sources = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))["sources"]
    lines = []
    for n in range(1, info["unit_count"] + 1):
        number = sources[str(n)].split("number ")[1].split()[0]
        text = f"Δρόμος {number}." if n == 1 else f"Ο ήσυχος δρόμος {number} οδηγεί στην παλιά πόλη του λιμανιού."
        lines.append(f"{n}| {text}")                      # line 1 is far too short for its original
    (folder / tasks.WORK).write_text("\n".join(lines) + "\n", encoding="utf-8")
    report = tasks.submit(project, info["id"], agent="test")
    assert report["ok"], report
    risks = [r[0] for r in project.conn.execute(
        "SELECT u.risk FROM task_items t JOIN units u ON u.id=t.ref_id WHERE t.task_id=? ORDER BY t.n", (info["id"],))]
    assert risks[0] >= 25 and all(r == 0 for r in risks[1:]), risks
    assert not (folder / tasks.BRIEF).exists() and not (folder / tasks.CONTEXT).exists()
    assert (folder / tasks.WORK).is_file() and (folder / tasks.MANIFEST).is_file()


def test_translating_again_clears_the_score(project):
    from localie.core import qa

    translate_all(project, {"s07": ["shifted"]})
    uid = project.conn.execute("SELECT id FROM units WHERE uid='s07'").fetchone()[0]
    with db.Tx(project.conn):
        assert qa.requeue(project.conn, [uid]) == 1
    assert project.conn.execute("SELECT risk, status FROM units WHERE id=?", (uid,)).fetchone()[:] == (0, "new")


def _make_project(tmp_path, monkeypatch, name: str, sources: list[tuple[str, str]]) -> Project:
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / f"{name}.pak", sources)
    p = Project.create(name, "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    return p


def test_review_unchanged_propagates_checked_and_halves_risk(tmp_path, monkeypatch):
    risky_src = "The quiet road leads to the old harbour town by the sea."
    other_src = "Another quiet road leads to the distant mountain pass."
    sources = [
        ("r0", risky_src),
        ("r1", risky_src),
        ("r2", risky_src),
        ("r_new", risky_src),
        ("r_chk", risky_src),
        ("o0", other_src),
        ("o1", "Yet another calm path across the green valley floor."),
        ("o2", "One more winding trail along the rocky northern coast."),
    ]
    p = _make_project(tmp_path, monkeypatch, "Twin Unchanged", sources)
    try:
        short_tgt = "Δρόμος."  # triggers OFF_LENGTH (25) and length warning without blocking errors
        ok_tgt = "Ένα ήσυχο μονοπάτι που οδηγεί μακριά από το παλιό λιμάνι."
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test', updated_at='2026-01-01' WHERE uid='r0'",
                (short_tgt,),
            )
            p.conn.executemany(
                "UPDATE units SET target=?, status='translated', origin='propagated', updated_at='2026-01-01' WHERE uid=?",
                [(short_tgt, "r1"), (short_tgt, "r2")],
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='checked', origin='propagated', updated_at='2026-01-01' WHERE uid='r_chk'",
                ("Παλιά εκδοχή.",),
            )
            p.conn.executemany(
                "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid=?",
                [(ok_tgt, "o0"), (ok_tgt, "o1"), (ok_tgt, "o2")],
            )
            risk.rescore(p.conn)

        before = {
            r["uid"]: dict(r)
            for r in p.conn.execute("SELECT uid, status, origin, target, flags, risk, updated_at FROM units")
        }
        assert before["r0"]["risk"] > 0
        assert before["r1"]["risk"] == before["r0"]["risk"]
        assert before["r2"]["risk"] == before["r0"]["risk"]
        # 7 translated/checked units total, 1 already checked (r_chk), so 50% share (4 units) still needs review
        assert risk.review_floor(p.conn, 50) > 0 and risk.review_floor(p.conn, 50) <= before["r0"]["risk"]

        hist_before = p.conn.execute("SELECT count(*) FROM history").fetchone()[0]
        info = tasks.claim(p, kind="review", agent="test", min_risk=1, commands=False)
        assert info is not None
        assert claimed_uids(p, info) == ["r0"]

        # Submit unchanged (OK)
        report = tasks.submit(p, info["id"], agent="test")
        assert report["ok"] and report["saved"] == 1
        assert p.conn.execute("SELECT count(*) FROM history").fetchone()[0] == hist_before

        after = {
            r["uid"]: dict(r)
            for r in p.conn.execute("SELECT uid, status, origin, target, flags, risk, updated_at FROM units")
        }
        expected_risk = risk.score(
            json.loads(after["r0"]["flags"]) if after["r0"]["flags"] else None,
            risky_src,
            short_tgt,
            origin="propagated",
            status="checked",
        )
        expected_translated_risk = risk.score(
            json.loads(after["r0"]["flags"]) if after["r0"]["flags"] else None,
            risky_src,
            short_tgt,
            origin="propagated",
            status="translated",
        )
        assert expected_translated_risk > 0
        assert expected_risk == round(expected_translated_risk / 2)

        for uid in ("r0", "r1", "r2", "r_new"):
            assert after[uid]["status"] == "checked"
            assert after[uid]["target"] == short_tgt
            assert after[uid]["flags"] == after["r0"]["flags"]
            assert after[uid]["updated_at"] == after["r0"]["updated_at"]
            assert after[uid]["risk"] == expected_risk
        for uid in ("r1", "r2", "r_new"):
            assert after[uid]["origin"] == "propagated"
        # Unchanged review must not overwrite already-checked propagated twins
        assert after["r_chk"]["target"] == "Παλιά εκδοχή."
        assert after["r_chk"]["updated_at"] == "2026-01-01"

        # Review queue no longer reclaims propagated twins
        assert tasks.claim(p, kind="review", agent="test", min_risk=1, commands=False) is None
        # review_floor counts all 5 checked units (r0, r1, r2, r_new, r_chk) out of 8 (> 50%) as reviewed
        assert risk.review_floor(p.conn, 50) == 101
    finally:
        p.close()


def test_review_failed_submits_cap_attempts_and_stop_reclaiming(tmp_path, monkeypatch):
    from localie.core.project import STUCK_AFTER

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("bad1", "Deal <LSTag>Fire</LSTag> damage to the target."),
            ("ok1", "The quiet road leads to the old harbour town."),
        ],
    )
    p = Project.create("Review Retry Cap", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        with db.Tx(p.conn):
            # bad1 is missing the <LSTag> markup, so check() always reports a validation error
            p.conn.execute(
                "UPDATE units SET target='Προκαλεί ζημιά φωτιάς στον στόχο.', status='translated', "
                "origin='agent:test', risk=80 WHERE uid='bad1'"
            )
            p.conn.execute(
                "UPDATE units SET target='Ο ήσυχος δρόμος οδηγεί στην παλιά πόλη του λιμανιού.', "
                "status='translated', origin='agent:test', risk=20 WHERE uid='ok1'"
            )

        for expected_attempt in range(1, STUCK_AFTER + 1):
            info = tasks.claim(p, kind="review", agent="test", max_units=1, max_attempts=STUCK_AFTER, commands=False)
            assert info is not None
            assert claimed_uids(p, info) == ["bad1"]
            res = tasks.submit(p, info["id"], partial=True, agent="test")
            assert res["ok"] and res["saved"] == 0 and res["released"] == 1
            row = p.conn.execute("SELECT status, attempts, flags FROM units WHERE uid='bad1'").fetchone()
            assert row["status"] == "translated"
            assert row["attempts"] == expected_attempt
            assert row["flags"] is not None

        # After STUCK_AFTER failed review batches, bad1 is skipped and ok1 is claimed instead
        next_info = tasks.claim(p, kind="review", agent="test", max_attempts=STUCK_AFTER, commands=False)
        assert next_info is not None
        assert claimed_uids(p, next_info) == ["ok1"]
    finally:
        p.close()


def test_review_interrupted_submit_does_not_increment_attempts(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / "English.pak", [("bad1", "Deal <LSTag>Fire</LSTag> damage.")])
    p = Project.create("Review Interrupt", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target='Προκαλεί ζημιά φωτιάς.', status='translated', "
                "origin='agent:test', risk=80 WHERE uid='bad1'"
            )
        info = tasks.claim(p, kind="review", agent="test", max_attempts=3, commands=False)
        assert info is not None
        res = tasks.submit(p, info["id"], partial=True, agent="test", count_untranslated=False)
        assert res["ok"] and res["released"] == 1
        row = p.conn.execute("SELECT status, attempts FROM units WHERE uid='bad1'").fetchone()
        assert row["status"] == "translated" and row["attempts"] == 0
    finally:
        p.close()


def test_review_changed_propagates_edit_checked_and_halves_risk(tmp_path, monkeypatch):
    risky_src = "The quiet road leads to the old harbour town by the sea."
    sources = [
        ("r0", risky_src),
        ("r1", risky_src),
        ("r_new", risky_src),
        ("r_chk", risky_src),
    ]
    p = _make_project(tmp_path, monkeypatch, "Twin Changed", sources)
    try:
        old_tgt = "Δρόμος."
        new_tgt = "Μικρός δρόμος."  # still short enough to keep positive risk so we verify halving
        new_tgt_f = "Μικρή οδός."
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid='r0'",
                (old_tgt,),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='propagated' WHERE uid='r1'",
                (old_tgt,),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='checked', origin='propagated' WHERE uid='r_chk'",
                ("Παλιά εκδοχή.",),
            )
            risk.rescore(p.conn)

        info = tasks.claim(p, kind="review", agent="test", min_risk=1, commands=False)
        assert info is not None and claimed_uids(p, info) == ["r0"]
        folder = p.path("work", info["id"])
        (folder / tasks.WORK).write_text(f"1| {new_tgt}\n1.f| {new_tgt_f}\n", encoding="utf-8")

        report = tasks.submit(p, info["id"], agent="test")
        assert report["ok"] and report["saved"] == 1
        assert p.conn.execute("SELECT count(*) FROM history").fetchone()[0] == 1

        after = {
            r["uid"]: dict(r)
            for r in p.conn.execute("SELECT uid, status, origin, target, target_f, flags, risk, updated_at FROM units")
        }
        expected_translated_risk = risk.score(
            json.loads(after["r0"]["flags"]) if after["r0"]["flags"] else None,
            risky_src,
            new_tgt,
            origin="propagated",
            status="translated",
        )
        assert expected_translated_risk > 0
        expected_checked_risk = round(expected_translated_risk / 2)

        for uid in ("r0", "r1", "r_new", "r_chk"):
            assert after[uid]["status"] == "checked"
            assert after[uid]["target"] == new_tgt
            assert after[uid]["target_f"] == new_tgt_f
            assert after[uid]["flags"] == after["r0"]["flags"]
            assert after[uid]["updated_at"] == after["r0"]["updated_at"]
            assert after[uid]["risk"] == expected_checked_risk
        for uid in ("r1", "r_new", "r_chk"):
            assert after[uid]["origin"] == "propagated"

        assert tasks.claim(p, kind="review", agent="test", min_risk=1, commands=False) is None
    finally:
        p.close()


def test_max_attempts_exclusion_is_scoped_to_phase_status(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("t1", "Identical twin line."),
            ("t2", "Identical twin line."),
        ],
    )
    p = Project.create("Twin Phase Scope", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        with db.Tx(p.conn):
            # t1 is stuck in review (translated, attempts=3), t2 is still new (attempts=0)
            p.conn.execute(
                "UPDATE units SET target='Ίδια γραμμή.', status='translated', origin='agent:test', "
                "attempts=3, risk=80 WHERE uid='t1'"
            )
        # Translate claim must NOT be blocked by the stuck review twin
        tr = tasks.claim(p, kind="translate", agent="test", max_attempts=3, commands=False)
        assert tr is not None and claimed_uids(p, tr) == ["t2"]
        tasks.release(p, tr["id"])

        # Flip: t2 stuck in translate (new, attempts=3), t1 waiting in review (translated, attempts=0)
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET attempts=0 WHERE uid='t1'")
            p.conn.execute("UPDATE units SET attempts=3 WHERE uid='t2'")
        rv = tasks.claim(p, kind="review", agent="test", max_attempts=3, commands=False)
        assert rv is not None and claimed_uids(p, rv) == ["t1"]
    finally:
        p.close()


def test_review_twin_propagation_protects_human_reviewed_and_locked(tmp_path, monkeypatch):
    src_a = "The quiet road leads to the old harbour town by the sea."
    src_b = "The narrow bridge crosses the deep canyon before the gate."
    sources = [
        ("a0", src_a), ("a_prop", src_a), ("a_human", src_a), ("a_rev", src_a), ("a_agent", src_a), ("a_lock", src_a),
        ("b0", src_b), ("b_prop", src_b), ("b_human", src_b), ("b_rev", src_b), ("b_agent", src_b), ("b_lock", src_b),
    ]
    p = _make_project(tmp_path, monkeypatch, "Twin Protection", sources)
    try:
        short_tgt = "Δρόμος."
        with db.Tx(p.conn):
            for prefix in ("a", "b"):
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='agent:test', updated_at='2026-01-01' WHERE uid=?",
                    (short_tgt, f"{prefix}0"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='propagated', updated_at='2026-01-01' WHERE uid=?",
                    (short_tgt, f"{prefix}_prop"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='human', updated_at='2026-01-01' WHERE uid=?",
                    ("Ανθρώπινη μετάφραση.", f"{prefix}_human"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, status='reviewed', origin='propagated', updated_at='2026-01-01' WHERE uid=?",
                    ("Εγκεκριμένη μετάφραση.", f"{prefix}_rev"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='agent:other', updated_at='2026-01-01' WHERE uid=?",
                    ("Άλλη μετάφραση.", f"{prefix}_agent"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='propagated', task_id='other-open', "
                    "updated_at='2026-01-01' WHERE uid=?",
                    ("Κλειδωμένη μετάφραση.", f"{prefix}_lock"),
                )
            risk.rescore(p.conn)

        # Claim only a0 and b0 manually in one review task (a_lock/b_lock keep task_id='other-open')
        ids = {r["uid"]: r["id"] for r in p.conn.execute("SELECT id, uid FROM units WHERE uid IN ('a0','b0')")}
        task_id = "manual-protect-review"
        folder = p.path("work", task_id)
        folder.mkdir(parents=True, exist_ok=True)
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO tasks(id, kind, status, agent, unit_count, path, created_at) VALUES (?,?,?,?,?,?,?)",
                (task_id, "review", "open", "test", 2, str(folder), "2026-01-02T00:00:00+00:00"),
            )
            p.conn.executemany(
                "UPDATE units SET task_id=? WHERE id=?",
                [(task_id, ids["a0"]), (task_id, ids["b0"])],
            )
        (folder / tasks.MANIFEST).write_text(json.dumps({
            "task_id": task_id,
            "kind": "review",
            "items": {"1": ids["a0"], "2": ids["b0"]},
            "sources": {"1": src_a, "2": src_b},
            "before": {"1": short_tgt, "2": short_tgt},
        }), encoding="utf-8")
        # Line 1 unchanged, line 2 changed
        (folder / tasks.WORK).write_text(f"1| {short_tgt}\n2| Νέα γέφυρα.\n", encoding="utf-8")

        report = tasks.submit(p, task_id, agent="test")
        assert report["ok"] and report["saved"] == 2

        rows = {
            r["uid"]: dict(r)
            for r in p.conn.execute("SELECT uid, status, origin, target, task_id, updated_at FROM units")
        }
        # Unlocked propagated twins updated for both unchanged (a) and changed (b)
        assert rows["a_prop"]["status"] == "checked" and rows["a_prop"]["target"] == short_tgt
        assert rows["b_prop"]["status"] == "checked" and rows["b_prop"]["target"] == "Νέα γέφυρα."

        # Protected rows remain untouched for both unchanged (a) and changed (b)
        for prefix in ("a", "b"):
            assert rows[f"{prefix}_human"]["status"] == "translated"
            assert rows[f"{prefix}_human"]["origin"] == "human"
            assert rows[f"{prefix}_human"]["target"] == "Ανθρώπινη μετάφραση."
            assert rows[f"{prefix}_human"]["updated_at"] == "2026-01-01"

            assert rows[f"{prefix}_rev"]["status"] == "reviewed"
            assert rows[f"{prefix}_rev"]["target"] == "Εγκεκριμένη μετάφραση."
            assert rows[f"{prefix}_rev"]["updated_at"] == "2026-01-01"

            assert rows[f"{prefix}_agent"]["status"] == "translated"
            assert rows[f"{prefix}_agent"]["origin"] == "agent:other"
            assert rows[f"{prefix}_agent"]["target"] == "Άλλη μετάφραση."
            assert rows[f"{prefix}_agent"]["updated_at"] == "2026-01-01"

            assert rows[f"{prefix}_lock"]["status"] == "translated"
            assert rows[f"{prefix}_lock"]["task_id"] == "other-open"
            assert rows[f"{prefix}_lock"]["target"] == "Κλειδωμένη μετάφραση."
            assert rows[f"{prefix}_lock"]["updated_at"] == "2026-01-01"
    finally:
        p.close()


def test_review_duplicate_twins_complete_in_single_batch(tmp_path, monkeypatch):
    # Part 1: 5 risky strings with copy counts [1, 2, 4, 8, 15] approved unchanged -> 1 batch
    counts = [1, 2, 4, 8, 15]
    sources_unchanged: list[tuple[str, str]] = []
    for i, cnt in enumerate(counts):
        src = f"The quiet road number {i} leads to the old harbour town by the sea."
        for c in range(cnt):
            sources_unchanged.append((f"u{i}_{c}", src))

    p1 = _make_project(tmp_path, monkeypatch, "Sim Unchanged", sources_unchanged)
    try:
        with db.Tx(p1.conn):
            for i, cnt in enumerate(counts):
                for c in range(cnt):
                    origin = "agent:test" if c == 0 else "propagated"
                    p1.conn.execute(
                        "UPDATE units SET target=?, status='translated', origin=? WHERE uid=?",
                        (f"Δρόμος {i}.", origin, f"u{i}_{c}"),
                    )
            risk.rescore(p1.conn)

        batches = 0
        while True:
            info = tasks.claim(p1, kind="review", agent="test", min_risk=1, commands=False)
            if info is None:
                break
            batches += 1
            rep = tasks.submit(p1, info["id"], agent="test")
            assert rep["ok"]
        assert batches == 1
        statuses = {r[0] for r in p1.conn.execute("SELECT DISTINCT status FROM units")}
        assert statuses == {"checked"}
    finally:
        p1.close()

    # Part 2: 1 risky string repeated 10 times edited on review -> 1 batch
    sources_changed = [(f"c{i}", "The ancient gate opens onto the misty harbour square.") for i in range(10)]
    p2 = _make_project(tmp_path, monkeypatch, "Sim Changed", sources_changed)
    try:
        with db.Tx(p2.conn):
            for i in range(10):
                origin = "agent:test" if i == 0 else "propagated"
                p2.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin=? WHERE uid=?",
                    ("Πύλη.", origin, f"c{i}"),
                )
            risk.rescore(p2.conn)

        batches = 0
        while True:
            info = tasks.claim(p2, kind="review", agent="test", min_risk=1, commands=False)
            if info is None:
                break
            batches += 1
            folder = p2.path("work", info["id"])
            (folder / tasks.WORK).write_text("1| Η αρχαία πύλη.\n", encoding="utf-8")
            rep = tasks.submit(p2, info["id"], agent="test")
            assert rep["ok"]
        assert batches == 1
        rows = p2.conn.execute("SELECT status, target FROM units").fetchall()
        assert all(r["status"] == "checked" and r["target"] == "Η αρχαία πύλη." for r in rows)
    finally:
        p2.close()
def test_review_floor_ignores_stuck_review_strings(project):
    from localie.core.project import STUCK_AFTER

    translate_all(project, {"s07": ["shifted"], "s03": ["glossary"], "s05": ["punctuation"]})
    conn = project.conn
    # Initially 20% of 10 = 2 strings: s07 (90) and s03 (40) -> floor is 40
    assert risk.review_floor(conn, 20) == 40
    # Mark s07 as stuck (attempts = STUCK_AFTER): it no longer pins the floor or stalls completion
    with db.Tx(conn):
        conn.execute("UPDATE units SET attempts=? WHERE uid='s07'", (STUCK_AFTER,))
    assert risk.review_floor(conn, 20) == 40
    # Once s03 is also stuck (or checked), share is reached -> 101
    with db.Tx(conn):
        conn.execute("UPDATE units SET attempts=? WHERE uid='s03'", (STUCK_AFTER,))
    assert risk.review_floor(conn, 20) == 101


def test_review_identical_non_human_twins_complete_in_single_batch(tmp_path, monkeypatch):
    risky_src = "The quiet road leads to the old harbour town by the sea."
    origins = [
        ("t0", "tm:other-game"),
        ("t1", "import:tmx"),
        ("t2", "import:reference"),
        ("t3", "agent:gemini-3.7-flash-low"),
        ("t4", "tm:other-game"),
    ]
    sources = [(uid, risky_src) for uid, _ in origins]
    short_tgt = "Δρόμος."

    # Part 1: Unchanged review approval completes in 1 batch, preserves origins, and halves risk
    p1_dir = tmp_path / "p1"
    p1_dir.mkdir()
    p1 = _make_project(p1_dir, monkeypatch, "Identical Non-Human Unchanged", sources)
    try:
        with db.Tx(p1.conn):
            for uid, origin in origins:
                p1.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin=?, updated_at='2026-01-01' WHERE uid=?",
                    (short_tgt, origin, uid),
                )
            risk.rescore(p1.conn)

        before = {
            r["uid"]: dict(r)
            for r in p1.conn.execute("SELECT uid, risk FROM units")
        }
        assert all(before[uid]["risk"] > 0 for uid, _ in origins)

        batches = 0
        while True:
            info = tasks.claim(p1, kind="review", agent="test", min_risk=1, commands=False)
            if info is None:
                break
            batches += 1
            rep = tasks.submit(p1, info["id"], agent="test")
            assert rep["ok"] and rep["saved"] == 1
        assert batches == 1

        after = {
            r["uid"]: dict(r)
            for r in p1.conn.execute("SELECT uid, status, origin, target, flags, risk, updated_at FROM units")
        }
        expected_risk = risk.score(
            json.loads(after["t0"]["flags"]) if after["t0"]["flags"] else None,
            risky_src,
            short_tgt,
            origin="tm:other-game",
            status="checked",
        )
        expected_translated_risk = risk.score(
            json.loads(after["t0"]["flags"]) if after["t0"]["flags"] else None,
            risky_src,
            short_tgt,
            origin="tm:other-game",
            status="translated",
        )
        assert expected_translated_risk > 0
        assert expected_risk == round(expected_translated_risk / 2)
        for uid, expected_origin in origins:
            assert after[uid]["status"] == "checked"
            assert after[uid]["origin"] == expected_origin
            assert after[uid]["target"] == short_tgt
            assert after[uid]["flags"] == after["t0"]["flags"]
            assert after[uid]["risk"] == expected_risk
    finally:
        p1.close()

    # Part 2: Edited review submission completes in 1 batch, propagates edit, sets origin='propagated', updates risk
    p2_dir = tmp_path / "p2"
    p2_dir.mkdir()
    p2 = _make_project(p2_dir, monkeypatch, "Identical Non-Human Changed", sources)
    try:
        new_tgt = "Μικρός δρόμος."
        new_tgt_f = "Μικρή οδός."
        with db.Tx(p2.conn):
            for uid, origin in origins:
                p2.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin=?, updated_at='2026-01-01' WHERE uid=?",
                    (short_tgt, origin, uid),
                )
            risk.rescore(p2.conn)

        batches = 0
        reviewed_uid = None
        while True:
            info = tasks.claim(p2, kind="review", agent="test", min_risk=1, commands=False)
            if info is None:
                break
            batches += 1
            reviewed_uid = claimed_uids(p2, info)[0]
            folder = p2.path("work", info["id"])
            (folder / tasks.WORK).write_text(f"1| {new_tgt}\n1.f| {new_tgt_f}\n", encoding="utf-8")
            rep = tasks.submit(p2, info["id"], agent="test")
            assert rep["ok"] and rep["saved"] == 1
        assert batches == 1
        assert reviewed_uid is not None

        after = {
            r["uid"]: dict(r)
            for r in p2.conn.execute("SELECT uid, status, origin, target, target_f, flags, risk FROM units")
        }
        expected_checked_risk = risk.score(
            json.loads(after[reviewed_uid]["flags"]) if after[reviewed_uid]["flags"] else None,
            risky_src,
            new_tgt,
            origin="propagated",
            status="checked",
        )
        assert expected_checked_risk > 0
        for uid, _ in origins:
            assert after[uid]["status"] == "checked"
            assert after[uid]["target"] == new_tgt
            assert after[uid]["target_f"] == new_tgt_f
            assert after[uid]["flags"] == after[reviewed_uid]["flags"]
            assert after[uid]["risk"] == expected_checked_risk
            if uid == reviewed_uid:
                assert after[uid]["origin"] == "review:test"
            else:
                assert after[uid]["origin"] == "propagated"
    finally:
        p2.close()


def test_review_identical_twin_propagation_guardrails(tmp_path, monkeypatch):
    src_a = "The quiet road leads to the old harbour town by the sea."
    src_b = "The narrow bridge crosses the deep canyon before the gate."
    suffixes = [
        "0", "tm_match", "imp_empty_f", "custom_f", "divergent",
        "human_same", "rev_same", "chk_same", "lock_same",
    ]
    sources = [(f"{p}_{s}", src) for p, src in (("a", src_a), ("b", src_b)) for s in suffixes]
    p = _make_project(tmp_path, monkeypatch, "Identical Twin Guardrails", sources)
    try:
        old_tgt = "Δρόμος."
        old_tgt_f = "Οδός."
        new_tgt = "Μικρός δρόμος."
        new_tgt_f = "Μικρή οδός."
        with db.Tx(p.conn):
            for prefix in ("a", "b"):
                p.conn.execute(
                    "UPDATE units SET target=?, target_f=?, status='translated', origin='tm:other-game', "
                    "updated_at='2026-01-01' WHERE uid=?",
                    (old_tgt, old_tgt_f, f"{prefix}_0"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, target_f=?, status='translated', origin='tm:other-game', "
                    "updated_at='2026-01-01' WHERE uid=?",
                    (old_tgt, old_tgt_f, f"{prefix}_tm_match"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, target_f=NULL, status='translated', origin='import:tmx', "
                    "updated_at='2026-01-01' WHERE uid=?",
                    (old_tgt, f"{prefix}_imp_empty_f"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, target_f=?, status='translated', origin='tm:other-game', "
                    "updated_at='2026-01-01' WHERE uid=?",
                    (old_tgt, "Προσαρμοσμένη οδός.", f"{prefix}_custom_f"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, target_f=NULL, status='translated', origin='import:reference', "
                    "updated_at='2026-01-01' WHERE uid=?",
                    ("Διαφορετική μετάφραση.", f"{prefix}_divergent"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, target_f=?, status='translated', origin='human', "
                    "updated_at='2026-01-01' WHERE uid=?",
                    (old_tgt, old_tgt_f, f"{prefix}_human_same"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, target_f=?, status='reviewed', origin='tm:other-game', "
                    "updated_at='2026-01-01' WHERE uid=?",
                    (old_tgt, old_tgt_f, f"{prefix}_rev_same"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, target_f=?, status='checked', origin='agent:gemini-3.7-flash-low', "
                    "updated_at='2026-01-01' WHERE uid=?",
                    (old_tgt, old_tgt_f, f"{prefix}_chk_same"),
                )
                p.conn.execute(
                    "UPDATE units SET target=?, target_f=?, status='translated', origin='import:tmx', "
                    "task_id='other-open', updated_at='2026-01-01' WHERE uid=?",
                    (old_tgt, old_tgt_f, f"{prefix}_lock_same"),
                )
            risk.rescore(p.conn)

        ids = {r["uid"]: r["id"] for r in p.conn.execute("SELECT id, uid FROM units WHERE uid IN ('a_0','b_0')")}
        task_id = "manual-identical-guardrails"
        folder = p.path("work", task_id)
        folder.mkdir(parents=True, exist_ok=True)
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO tasks(id, kind, status, agent, unit_count, path, created_at) VALUES (?,?,?,?,?,?,?)",
                (task_id, "review", "open", "test", 2, str(folder), "2026-01-02T00:00:00+00:00"),
            )
            p.conn.executemany(
                "UPDATE units SET task_id=? WHERE id=?",
                [(task_id, ids["a_0"]), (task_id, ids["b_0"])],
            )
        (folder / tasks.MANIFEST).write_text(json.dumps({
            "task_id": task_id,
            "kind": "review",
            "items": {"1": ids["a_0"], "2": ids["b_0"]},
            "sources": {"1": src_a, "2": src_b},
            "before": {"1": old_tgt, "2": old_tgt},
        }), encoding="utf-8")
        # Line 1 unchanged, line 2 edited
        (folder / tasks.WORK).write_text(
            f"1| {old_tgt}\n1.f| {old_tgt_f}\n2| {new_tgt}\n2.f| {new_tgt_f}\n",
            encoding="utf-8",
        )

        report = tasks.submit(p, task_id, agent="test")
        assert report["ok"] and report["saved"] == 2

        rows = {
            r["uid"]: dict(r)
            for r in p.conn.execute(
                "SELECT uid, status, origin, target, target_f, task_id, updated_at FROM units"
            )
        }
        # Unchanged matching twins: marked checked, origin preserved
        assert rows["a_tm_match"]["status"] == "checked"
        assert rows["a_tm_match"]["origin"] == "tm:other-game"
        assert rows["a_imp_empty_f"]["status"] == "checked"
        assert rows["a_imp_empty_f"]["origin"] == "import:tmx"

        # Changed matching twins: updated target/target_f, status='checked', origin='propagated'
        for uid in ("b_tm_match", "b_imp_empty_f"):
            assert rows[uid]["status"] == "checked"
            assert rows[uid]["origin"] == "propagated"
            assert rows[uid]["target"] == new_tgt
            assert rows[uid]["target_f"] == new_tgt_f

        # Protected twins stay completely untouched for both unchanged (a) and changed (b)
        for prefix in ("a", "b"):
            assert rows[f"{prefix}_custom_f"]["status"] == "translated"
            assert rows[f"{prefix}_custom_f"]["origin"] == "tm:other-game"
            assert rows[f"{prefix}_custom_f"]["target"] == old_tgt
            assert rows[f"{prefix}_custom_f"]["target_f"] == "Προσαρμοσμένη οδός."
            assert rows[f"{prefix}_custom_f"]["updated_at"] == "2026-01-01"

            assert rows[f"{prefix}_divergent"]["status"] == "translated"
            assert rows[f"{prefix}_divergent"]["origin"] == "import:reference"
            assert rows[f"{prefix}_divergent"]["target"] == "Διαφορετική μετάφραση."
            assert rows[f"{prefix}_divergent"]["updated_at"] == "2026-01-01"

            assert rows[f"{prefix}_human_same"]["status"] == "translated"
            assert rows[f"{prefix}_human_same"]["origin"] == "human"
            assert rows[f"{prefix}_human_same"]["target"] == old_tgt
            assert rows[f"{prefix}_human_same"]["updated_at"] == "2026-01-01"

            assert rows[f"{prefix}_rev_same"]["status"] == "reviewed"
            assert rows[f"{prefix}_rev_same"]["origin"] == "tm:other-game"
            assert rows[f"{prefix}_rev_same"]["target"] == old_tgt
            assert rows[f"{prefix}_rev_same"]["updated_at"] == "2026-01-01"

            assert rows[f"{prefix}_chk_same"]["status"] == "checked"
            assert rows[f"{prefix}_chk_same"]["origin"] == "agent:gemini-3.7-flash-low"
            assert rows[f"{prefix}_chk_same"]["target"] == old_tgt
            assert rows[f"{prefix}_chk_same"]["updated_at"] == "2026-01-01"

            assert rows[f"{prefix}_lock_same"]["status"] == "translated"
            assert rows[f"{prefix}_lock_same"]["origin"] == "import:tmx"
            assert rows[f"{prefix}_lock_same"]["task_id"] == "other-open"
            assert rows[f"{prefix}_lock_same"]["target"] == old_tgt
            assert rows[f"{prefix}_lock_same"]["updated_at"] == "2026-01-01"
    finally:
        p.close()


def test_review_twin_propagation_skips_non_propagated_when_before_empty(tmp_path, monkeypatch):
    src = "The quiet road leads to the old harbour town by the sea."
    sources = [("u0", src), ("u_tm", src), ("u_prop", src), ("u_new", src)]
    p = _make_project(tmp_path, monkeypatch, "Missing Before Guard", sources)
    try:
        tgt = "Δρόμος."
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='tm:other-game', updated_at='2026-01-01' WHERE uid='u0'",
                (tgt,),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='tm:other-game', updated_at='2026-01-01' WHERE uid='u_tm'",
                (tgt,),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='propagated', updated_at='2026-01-01' WHERE uid='u_prop'",
                (tgt,),
            )
            risk.rescore(p.conn)

        u0_id = p.conn.execute("SELECT id FROM units WHERE uid='u0'").fetchone()[0]
        task_id = "manual-empty-before"
        folder = p.path("work", task_id)
        folder.mkdir(parents=True, exist_ok=True)
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO tasks(id, kind, status, agent, unit_count, path, created_at) VALUES (?,?,?,?,?,?,?)",
                (task_id, "review", "open", "test", 1, str(folder), "2026-01-02T00:00:00+00:00"),
            )
            p.conn.execute("UPDATE units SET task_id=? WHERE id=?", (task_id, u0_id))
        (folder / tasks.MANIFEST).write_text(json.dumps({
            "task_id": task_id,
            "kind": "review",
            "items": {"1": u0_id},
            "sources": {"1": src},
            "before": {"1": ""},
        }), encoding="utf-8")
        (folder / tasks.WORK).write_text(f"1| {tgt}\n", encoding="utf-8")

        report = tasks.submit(p, task_id, agent="test")
        assert report["ok"] and report["saved"] == 1

        rows = {
            r["uid"]: dict(r)
            for r in p.conn.execute("SELECT uid, status, origin, target, updated_at FROM units")
        }
        # Existing new/propagated twin behavior still works
        assert rows["u_prop"]["status"] == "checked"
        assert rows["u_new"]["status"] == "checked" and rows["u_new"]["origin"] == "propagated"
        # Non-propagated twin is NOT modified when manifest['before'] is empty
        assert rows["u_tm"]["status"] == "translated"
        assert rows["u_tm"]["origin"] == "tm:other-game"
        assert rows["u_tm"]["updated_at"] == "2026-01-01"
    finally:
        p.close()


def test_cjk_review_floor_stops_after_flagged_strings(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    sources = [
        (f"c{i:02}", f"The quiet winding road number {i} leads safely to the old harbour town.")
        for i in range(10)
    ]
    pak = make_english_pak(tmp_path / "English.pak", sources)
    p = Project.create("CJK Risk Test", "bg3", "Chinese (Simplified)", "zh-hans", source_path=str(pak))
    try:
        p.import_source()
        exp = p.lang.expansion
        assert exp == pytest.approx(0.45)

        # Clean ~20-char Chinese translations for ~69-char English sources (ratio ~0.29:
        # below unscaled 0.5, well inside zh-hans scaled band [0.225, 1.17]).
        with db.Tx(p.conn):
            for i, (uid, _) in enumerate(sources):
                flags = json.dumps([{"level": "warning", "code": "glossary", "msg": "glossary"}]) if i == 0 else None
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='agent:test', flags=? WHERE uid=?",
                    (f"宁静蜿蜒的道路第{i}号安稳地通向那座古老的港口小镇。", flags, uid),
                )
            risk.rescore(p.conn, expansion=exp)

        risks = {r["uid"]: r["risk"] for r in p.conn.execute("SELECT uid, risk FROM units")}
        assert risks["c00"] == 40
        assert all(risks[f"c{i:02}"] == 0 for i in range(1, 10)), risks

        # 20% share of 10 = 2 strings, but only c00 has a real warning sign.
        assert risk.review_floor(p.conn, 20) == 1
        info = tasks.claim(p, kind="review", agent="test", min_risk=1, commands=False)
        assert info is not None
        assert claimed_uids(p, info) == ["c00"]

        # Once c00 is reviewed (checked), review_floor stops at 101 instead of claiming clean strings.
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET status='checked', task_id=NULL WHERE uid='c00'")
        assert risk.review_floor(p.conn, 20) == 101
        assert tasks.claim(p, kind="review", agent="test", min_risk=101, commands=False) is None
    finally:
        p.close()


def test_submit_uses_project_lang_expansion_for_cjk(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    sources = [
        ("c00", "The quiet winding road number 0 leads safely to the old harbour town."),
        ("c01", "The quiet winding road number 1 leads safely to the old harbour town."),
    ]
    pak = make_english_pak(tmp_path / "English.pak", sources)
    p = Project.create("CJK Submit Test", "bg3", "Chinese (Simplified)", "zh-hans", source_path=str(pak))
    try:
        p.import_source()
        info = tasks.claim(p, kind="translate", agent="test", max_units=2, commands=False)
        folder = p.path("work", info["id"])
        # Line 1: clean ~22-char Chinese translation (ratio ~0.32, clean for zh-hans).
        # Line 2: truncated 5-char translation (ratio ~0.07, below 0.225 -> OFF_LENGTH / length).
        (folder / tasks.WORK).write_text(
            "1| 宁静蜿蜒的道路零号安稳地通向那座古老的港口小镇。\n"
            "2| 港口小镇。\n",
            encoding="utf-8",
        )
        report = tasks.submit(p, info["id"], agent="test")
        assert report["ok"], report
        risks = [
            r[0]
            for r in p.conn.execute(
                "SELECT u.risk FROM task_items t JOIN units u ON u.id=t.ref_id WHERE t.task_id=? ORDER BY t.n",
                (info["id"],),
            )
        ]
        assert risks[0] == 0
        assert risks[1] >= 25
    finally:
        p.close()


