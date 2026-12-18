"""Tests for split static/dynamic prompt construction and prefix stability."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from localie.core import glossary, prompts, tasks
from localie.core.project import Project
from localie.core.prompts import PromptParts

from .fixtures import make_english_pak


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / "English.pak")
    p = Project.create("Prompt Cache Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    glossary.bootstrap(p.conn, min_freq=2)
    yield p
    p.close()


def test_prompt_parts_joined_helpers():
    assert PromptParts("STATIC", "DYNAMIC\n").joined() == "STATIC\n\nDYNAMIC\n"
    assert PromptParts("", "DYNAMIC\n").joined() == "DYNAMIC\n"
    assert PromptParts("STATIC", "").joined() == "STATIC"
    assert str(PromptParts("STATIC", "DYNAMIC\n")) == "STATIC\n\nDYNAMIC\n"


def test_static_prefix_is_byte_identical_across_batches_and_fix_rounds(project):
    info1 = tasks.claim(project, agent="test", unit_kind="rules", max_units=2, commands=False)
    info2 = tasks.claim(project, agent="test", unit_kind="rules", max_units=2, commands=False)
    assert info1 and info2

    ctx1 = tasks.batch_context(project.conn.execute("SELECT * FROM tasks WHERE id=?", (info1["id"],)).fetchone())
    ctx2 = tasks.batch_context(project.conn.execute("SELECT * FROM tasks WHERE id=?", (info2["id"],)).fetchone())
    src1 = {int(k): v for k, v in json.loads((Path(info1["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))["sources"].items()}
    src2 = {int(k): v for k, v in json.loads((Path(info2["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))["sources"].items()}

    parts1 = prompts.translate_prompt_parts(project, ctx1, sorted(src1), src1)
    parts2 = prompts.translate_prompt_parts(project, ctx2, sorted(src2), src2)
    fix_parts = prompts.fix_prompt_parts(
        project,
        "translate",
        ctx1,
        {"remaining": [1], "errors": {2: [{"msg": "missing tag"}]}},
        src1,
        {2: "bad"},
    )

    assert parts1.static == parts2.static == fix_parts.static
    assert parts1.static.encode("utf-8") == parts2.static.encode("utf-8") == fix_parts.static.encode("utf-8")
    assert "## Lines to translate" not in parts1.static
    assert "## Glossary terms in these lines" not in parts1.static
    assert "## Lines to translate" in parts1.dynamic
    assert "## Lines to fix" in fix_parts.dynamic

    # Flat string helpers remain byte-identical to joined()
    assert prompts.translate_prompt(project, ctx1, sorted(src1), src1) == parts1.joined()
    assert prompts.fix_prompt(
        project,
        "translate",
        ctx1,
        {"remaining": [1], "errors": {2: [{"msg": "missing tag"}]}},
        src1,
        {2: "bad"},
    ) == fix_parts.joined()


def test_review_and_glossary_prompt_parts(project):
    info = tasks.claim(project, agent="test", unit_kind="rules", max_units=2, commands=False)
    ctx = tasks.batch_context(project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone())
    src = {int(k): v for k, v in json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))["sources"].items()}
    cur = {n: "Μετάφραση" for n in src}
    flags = {1: [{"msg": "check term"}]}

    rev = prompts.review_prompt_parts(project, ctx, sorted(src), src, cur, flags)
    assert rev.static == prompts._static(project, "review")
    assert "## Items to review" in rev.dynamic
    assert "## Items to review" not in rev.static
    assert prompts.review_prompt(project, ctx, sorted(src), src, cur, flags) == rev.joined()

    rows = project.conn.execute("SELECT * FROM glossary ORDER BY id LIMIT 2").fetchall()
    if rows:
        items = list(range(1, len(rows) + 1))
        gl = prompts.glossary_prompt_parts(project, rows, items)
        assert gl.static == prompts._static(project, "glossary")
        assert "## Candidate terms" in gl.dynamic
        assert "## Candidate terms" not in gl.static
        assert prompts.glossary_prompt(project, rows, items) == gl.joined()
