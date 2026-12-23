"""Tests for kept glossary metadata parsing/persistence and glossary attempt limits."""
from __future__ import annotations

from pathlib import Path

import pytest

from localie.core import db, prompts, tasks
from localie.core.project import Project, STUCK_AFTER
from localie.server import runner as runner_mod

from .fixtures import make_english_pak


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    src = make_english_pak(tmp_path / "English.pak")
    p = Project.create("KeptGlossary", "bg3", "French", "fr", source_path=str(src))
    p.import_source()
    yield p
    p.close()
    db.close_all_pools()


def _seed_candidates(project: Project, terms: list[tuple[str, int]]) -> None:
    with db.Tx(project.conn):
        project.conn.execute("DELETE FROM glossary")
        for term, freq in terms:
            project.conn.execute(
                "INSERT INTO glossary(term, status, freq, examples) VALUES (?, 'candidate', ?, '[]')",
                (term, freq),
            )


def _replace_work_lines(work: Path, mapping: dict[int, str]) -> None:
    out = []
    for line in work.read_text(encoding="utf-8").splitlines():
        replaced = False
        for n, body in mapping.items():
            if line.startswith(f"{n}| "):
                out.append(f"{n}| {body}")
                replaced = True
                break
        if not replaced:
            out.append(line)
    work.write_text("\n".join(out) + "\n", encoding="utf-8")


def test_kept_term_with_metadata_passes_check_and_saves_in_round_1(project):
    _seed_candidates(project, [("Astarion", 10)])
    info = tasks.claim_glossary(project, agent="runner:test")
    assert info is not None
    work = Path(info["path"]) / tasks.GLOSSARY_WORK
    _replace_work_lines(work, {1: "Astarion | character | masculine | High Elf vampire spawn"})

    report = tasks.check(project, info["id"])
    assert report["done"] == 1
    assert report["remaining"] == []
    assert report["errors"] == {}
    assert report["lines"][1]["keep"] is True

    res = tasks.submit(project, info["id"])
    assert res["ok"] is True
    assert res["saved"] == 1
    assert res["released"] == 0

    row = dict(project.conn.execute("SELECT * FROM glossary WHERE term='Astarion'").fetchone())
    assert row["translation"] == "Astarion"
    assert row["keep_original"] == 1
    assert row["status"] == "proposed"
    assert row["type"] == "character"
    assert row["gender"] == "masculine"
    assert row["note"] == "High Elf vampire spawn"
    assert row["case_sensitive"] == 1


def test_equals_with_metadata_produces_identical_row(project):
    _seed_candidates(project, [("Astarion", 20), ("Shadowheart", 10)])
    info = tasks.claim_glossary(project, agent="runner:test")
    assert info is not None
    work = Path(info["path"]) / tasks.GLOSSARY_WORK
    _replace_work_lines(
        work,
        {
            1: "Astarion | character | masculine | High Elf vampire spawn | companion name",
            2: "= | character | masculine | High Elf vampire spawn | companion name",
        },
    )

    report = tasks.check(project, info["id"])
    assert report["done"] == 2
    assert report["remaining"] == []
    assert report["errors"] == {}

    res = tasks.submit(project, info["id"])
    assert res["ok"] is True

    row_term = dict(project.conn.execute("SELECT * FROM glossary WHERE term='Astarion'").fetchone())
    row_eq = dict(project.conn.execute("SELECT * FROM glossary WHERE term='Shadowheart'").fetchone())
    for col in ("keep_original", "status", "type", "gender", "note", "sense", "case_sensitive"):
        assert row_eq[col] == row_term[col], f"mismatch on {col}"
    assert row_term["translation"] == "Astarion"
    assert row_eq["translation"] == "Shadowheart"
    assert row_eq["sense"] == "companion name"


def test_plain_equals_and_reject_remain_backward_compatible(project):
    _seed_candidates(project, [("Baldur's Gate", 20), ("However", 10)])
    info = tasks.claim_glossary(project, agent="runner:test")
    assert info is not None
    work = Path(info["path"]) / tasks.GLOSSARY_WORK
    _replace_work_lines(work, {1: "=", 2: "-"})

    report = tasks.check(project, info["id"])
    assert report["done"] == 2
    assert report["remaining"] == []
    assert report["errors"] == {}

    res = tasks.submit(project, info["id"])
    assert res["ok"] is True

    kept = dict(project.conn.execute("SELECT * FROM glossary WHERE term=?", ("Baldur's Gate",)).fetchone())
    rejected = dict(project.conn.execute("SELECT * FROM glossary WHERE term='However'").fetchone())
    assert kept["translation"] == "Baldur's Gate"
    assert kept["keep_original"] == 1
    assert kept["status"] == "proposed"
    assert rejected["status"] == "rejected"


def test_bare_unchanged_line_stays_in_remaining(project):
    _seed_candidates(project, [("Astarion", 20), ("Shadowheart", 10)])
    info = tasks.claim_glossary(project, agent="runner:test")
    assert info is not None
    work = Path(info["path"]) / tasks.GLOSSARY_WORK
    # Line 1 left completely untouched ("1| Astarion"), line 2 has empty metadata pipes
    _replace_work_lines(work, {2: "Shadowheart | | |"})

    report = tasks.check(project, info["id"])
    assert report["done"] == 0
    assert report["remaining"] == [1, 2]


def test_glossary_attempts_migration_on_existing_database(tmp_path):
    conn = db.connect(tmp_path / "pre_attempts.db")
    try:
        conn.executescript(db.SCHEMA)
        before = db.MIGRATIONS.index(db._glossary_attempts_and_flags)
        for step in db.MIGRATIONS[:before]:
            step(conn)
        db.set_meta(conn, "schema_version", before)
        conn.execute("INSERT INTO glossary(term, status, freq) VALUES ('Astarion', 'candidate', 5)")
        cols_before = {r[1] for r in conn.execute("PRAGMA table_info(glossary)")}
        assert "attempts" not in cols_before

        db.init(conn)
        db.init(conn)  # idempotent
        assert db.schema_version(conn) == db.SCHEMA_VERSION
        cols_after = {r[1] for r in conn.execute("PRAGMA table_info(glossary)")}
        assert "attempts" in cols_after
        row = conn.execute("SELECT attempts FROM glossary WHERE term='Astarion'").fetchone()
        assert row["attempts"] == 0
    finally:
        conn.close()


def test_glossary_attempts_cap_persists_across_restarts_and_allows_manual_claim(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    src = make_english_pak(tmp_path / "English.pak")
    p = Project.create("StuckGlossary", "bg3", "French", "fr", source_path=str(src))
    p.import_source()
    _seed_candidates(p, [("Astarion", 10)])

    for expected_attempt in range(1, STUCK_AFTER + 1):
        info = tasks.claim_glossary(p, agent="runner:test", max_attempts=STUCK_AFTER)
        assert info is not None
        res = tasks.submit(p, info["id"], partial=True, count_untranslated=True)
        assert res["ok"] is True
        assert res["saved"] == 0
        assert res["released"] == 1
        attempts = p.conn.execute("SELECT attempts FROM glossary WHERE term='Astarion'").fetchone()[0]
        assert attempts == expected_attempt

    # Excluded by max_attempts on same connection
    assert tasks.claim_glossary(p, agent="runner:test", max_attempts=STUCK_AFTER) is None
    folder = p.folder
    p.close()
    db.close_all_pools()

    # Still excluded after reopening project (simulating server restart)
    reopened = Project(folder)
    try:
        assert tasks.claim_glossary(reopened, agent="runner:test", max_attempts=STUCK_AFTER) is None
        # Manual CLI claim (default max_attempts=None) still allows claiming stuck candidates
        manual = tasks.claim_glossary(reopened, agent="manual")
        assert manual is not None
        assert manual["unit_count"] == 1
    finally:
        reopened.close()
        db.close_all_pools()


def test_interrupted_glossary_batch_does_not_increment_attempts(project):
    _seed_candidates(project, [("Astarion", 10)])
    info = tasks.claim_glossary(project, agent="runner:test", max_attempts=STUCK_AFTER)
    assert info is not None

    res = tasks.submit(project, info["id"], partial=True, count_untranslated=False)
    assert res["ok"] is True
    assert res["saved"] == 0
    assert res["released"] == 1
    attempts = project.conn.execute("SELECT attempts FROM glossary WHERE term='Astarion'").fetchone()[0]
    assert attempts == 0


def test_glossary_prompts_and_fix_prompt_explain_kept_syntax(project):
    _seed_candidates(project, [("Astarion", 10)])
    info = tasks.claim_glossary(project, agent="runner:test")
    assert info is not None

    brief_text = (Path(info["path"]) / tasks.BRIEF).read_text(encoding="utf-8")
    assert "N| = | type | gender | note | used as" in brief_text

    static = prompts._static(project, "glossary")
    assert "N| = | type | gender | note | used as" in static

    report = {"remaining": [1], "errors": {}}
    fix = prompts.fix_prompt_parts(project, "glossary", {}, report, {1: "Astarion"}, {})
    assert "N| = | type | gender | note | used as" in fix.batch
    assert "#   problem: not translated yet" not in fix.batch


def test_runner_next_passes_max_attempts_for_glossary(project, monkeypatch):
    _seed_candidates(project, [("Astarion", 10)])
    project.conn.execute("UPDATE glossary SET attempts=? WHERE term='Astarion'", (STUCK_AFTER,))

    seen_calls: list[dict] = []
    orig_claim = tasks.claim_glossary

    def spy_claim(*args, **kwargs):
        seen_calls.append(kwargs)
        return orig_claim(*args, **kwargs)

    monkeypatch.setattr(tasks, "claim_glossary", spy_claim)
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", project.folder.parent)

    r = runner_mod.Runner(project.folder)
    r.config.update({"engine": "api", "phases": ["glossary"], "models": {"glossary": ["api:openai:gpt-4o-mini"]}})
    monkeypatch.setattr(r, "_pick", lambda phase, lane, **kw: ("api:openai:gpt-4o-mini", 0.0))
    monkeypatch.setattr(r, "_release_probe", lambda model, lane: None)

    task, phase, wait, model = r._next(project, lane=0)
    assert task is None
    assert len(seen_calls) == 1
    assert seen_calls[0]["max_attempts"] == runner_mod.MAX_ATTEMPTS
