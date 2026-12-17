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
