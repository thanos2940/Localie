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

