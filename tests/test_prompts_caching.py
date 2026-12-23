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


def test_cross_phase_static_prefix_alignment(project):
    import os
    from localie.server import runner as runner_mod

    t_static = prompts._static(project, "translate")
    r_static = prompts._static(project, "review")
    g_static = prompts._static(project, "glossary")

    # All three phases share a byte-identical leading prefix containing header, game context, and style rules.
    shared_all = os.path.commonprefix([t_static, r_static, g_static])
    assert "You are an expert video-game localizer working on" in shared_all
    assert "## Game context\n" in shared_all
    assert "## Greek style rules\n" in shared_all
    assert "## Answer format" not in shared_all

    # Translate and review also share How to translate and project group notes before diverging.
    shared_tr = os.path.commonprefix([t_static, r_static])
    assert len(shared_tr) > len(shared_all)
    assert shared_tr.startswith(shared_all)
    assert "## How to translate\n" in shared_tr
    assert prompts.CONVERSATION_NOTES in shared_tr
    assert "## Answer format" not in shared_tr

    # All static prefixes stay safely under the Claude CLI --system-prompt character limit.
    for static in (t_static, r_static, g_static):
        assert len(static) < runner_mod.CLAUDE_SYSTEM_PROMPT_MAX_CHARS


def test_review_fix_prompt_preserves_review_static_prefix_and_clarifies_format(project):
    info = tasks.claim(project, agent="test", unit_kind="rules", max_units=2, commands=False)
    ctx = tasks.batch_context(project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone())
    src = {int(k): v for k, v in json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))["sources"].items()}
    cur = {n: "Μετάφραση" for n in src}

    rev = prompts.review_prompt_parts(project, ctx, sorted(src), src, cur, {})
    fix = prompts.fix_prompt_parts(
        project,
        "review",
        ctx,
        {"remaining": [], "errors": {1: [{"msg": "missing tag"}]}},
        src,
        {1: "broken"},
    )

    assert rev.static == fix.static == prompts._static(project, "review")
    assert rev.static.encode("utf-8") == fix.static.encode("utf-8")
    assert "## Lines to fix" in fix.dynamic
    assert "N| corrected translation" in fix.dynamic
    assert "`OK`" in fix.dynamic


def test_generic_french_review_static_exceeds_cache_floor_and_excludes_notes_from_batch(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    p = Project.create("Generic FR Cache", "generic", "French", "fr")
    try:
        ctx = {
            "kinds": ["dialogue", "rules"],
            "speakers": ["Hero", None],
            "groups": ["sec_1", "sec_1"],
            "group_label": "Section",
            "glossary": [],
        }
        t_parts = prompts.translate_prompt_parts(p, ctx, [1, 2], {1: "Hello!", 2: "Deal [1] damage."})
        r_parts = prompts.review_prompt_parts(p, ctx, [1, 2], {1: "Hello!", 2: "Deal [1] damage."}, {1: "Salut !", 2: "Inflige [1] dégâts."}, {})

        assert prompts.SECTION_NOTES in t_parts.static
        assert prompts.SECTION_NOTES in r_parts.static
        assert "## Kinds of text\n" in t_parts.static
        for parts in (t_parts, r_parts):
            assert prompts.SECTION_NOTES not in parts.batch
            assert prompts.CONVERSATION_NOTES not in parts.batch
            assert "## Kinds of text" not in parts.batch

        # Generic French review static prompt exceeds the 1024-token cache minimum (4 chars/token heuristic).
        assert len(r_parts.static) / 4.0 > 1024
    finally:
        p.close()


def test_suggest_prompt_parts_is_compact_and_scoped_to_single_kind(project):
    ctx = {
        "glossary": [],
        "examples": [{"source": "Watch your step.", "target": "Πρόσεχε πού πατάς."}],
        "kinds": ["dialogue"],
        "speakers": ["Shadowheart"],
        "groups": ["conv_1"],
        "notes": ["whispers"],
        "note_label": "stage",
        "dialogs": {},
        "group_label": "Conversation",
        "group_titles": {"conv_1": "Camp"},
        "genders": {"Shadowheart": "feminine"},
        "refs": [],
        "around": {},
    }
    source = "Careful now, the shadows are moving."
    s_parts = prompts.suggest_prompt_parts(project, ctx, source, "dialogue")
    t_parts = prompts.translate_prompt_parts(project, ctx, [1], {1: source})

    # Compact prompt includes language pair, game name, context guide, style rules, markup, and ONLY dialogue kind note
    assert project.adapter.GAME_NAME in s_parts.static
    assert "English" in s_parts.static and "Greek" in s_parts.static
    assert "## Game context\n" in s_parts.static
    assert "## Greek style rules\n" in s_parts.static
    assert project.adapter.MARKUP_HELP in s_parts.static
    assert project.adapter.KIND_NOTES["dialogue"] in s_parts.static
    assert "1.f|" in s_parts.static or "N.f|" in s_parts.static

    # Omits the other five KIND_NOTES, bulk conversation/section notes, multi-line alignment rules, and + term
    for other_kind in ("name", "rules", "description", "narration", "book"):
        assert project.adapter.KIND_NOTES[other_kind] not in s_parts.static
    assert prompts.CONVERSATION_NOTES not in s_parts.static
    assert prompts.SECTION_NOTES not in s_parts.static
    assert "+ term |" not in s_parts.static
    assert "Never skip, merge, split or reorder lines" not in s_parts.static

    # Dynamic part contains examples and the single line
    assert "Watch your step." in s_parts.dynamic
    assert "1| Careful now, the shadows are moving." in s_parts.dynamic

    # Static prompt is strictly smaller than batch translate prompt
    assert len(s_parts.static) < len(t_parts.static)


def test_prompt_parts_shared_prefix_in_combined_and_joined():
    parts = PromptParts(static="STATIC", batch="BATCH", shared="SHARED")
    assert parts.static == "STATIC"
    assert parts.shared == "SHARED"
    assert parts.batch == "BATCH"
    assert parts.dynamic == "BATCH\n"
    assert parts.combined == "STATIC\n\nSHARED\n\nBATCH\n"
    assert parts.joined() == "STATIC\n\nSHARED\n\nBATCH\n"
    assert str(parts) == parts.joined()


def test_glossary_prompt_parts_places_decided_terms_in_shared_and_supports_snapshot(project):
    project.conn.execute(
        "INSERT OR REPLACE INTO glossary(term, translation, type, gender, status, freq) VALUES (?, ?, ?, ?, ?, ?)",
        ("Shadowheart", "Σκιόκαρδη", "name", "feminine", "approved", 40),
    )
    project.conn.commit()
    rows = project.conn.execute("SELECT * FROM glossary ORDER BY id LIMIT 2").fetchall()
    assert rows
    items = list(range(1, len(rows) + 1))

    gl = prompts.glossary_prompt_parts(project, rows, items)
    assert gl.static == prompts._static(project, "glossary")
    assert "## Terms already decided (keep the same style)" in gl.shared
    assert "Shadowheart" in gl.shared
    assert "## Terms already decided (keep the same style)" not in gl.static
    assert "## Terms already decided (keep the same style)" not in gl.batch
    assert "## Terms already decided (keep the same style)" not in gl.dynamic
    assert "## Candidate terms" in gl.batch
    assert prompts.glossary_prompt(project, rows, items) == gl.combined == gl.joined()

    # Explicit empty snapshot does not re-query DB
    gl_empty = prompts.glossary_prompt_parts(project, rows, items, decided_terms="")
    assert gl_empty.shared == ""
    assert "## Terms already decided (keep the same style)" not in gl_empty.combined
    assert "Σκιόκαρδη" not in gl_empty.combined


def test_runner_snapshots_glossary_shared_prefix_across_chunks(project):
    from localie.engines import api as api_engine
    from localie.server import runner as runner_mod

    project.conn.execute(
        "INSERT INTO glossary(term, translation, type, gender, status, freq) VALUES (?, ?, ?, ?, ?, ?)",
        ("BaldursGate", "Πύλη του Μπάλντουρ", "place", "feminine", "approved", 50),
    )
    project.conn.commit()

    rows = project.conn.execute("SELECT * FROM glossary WHERE status='candidate' ORDER BY id LIMIT 2").fetchall()
    if len(rows) < 2:
        for term in ("CandAlpha", "CandBeta"):
            project.conn.execute(
                "INSERT OR IGNORE INTO glossary(term, status, freq) VALUES (?, 'candidate', 5)",
                (term,),
            )
        project.conn.commit()
        rows = project.conn.execute("SELECT * FROM glossary WHERE status='candidate' ORDER BY id LIMIT 2").fetchall()

    manifest = {"items": {str(i + 1): r["id"] for i, r in enumerate(rows)}}
    report = {"remaining": [1, 2], "errors": {}, "lines": {}}
    r = runner_mod.Runner(project.folder)

    p1 = r._prompt(project, "glossary", 0, [1], {}, {}, report, manifest, project.folder)
    assert "## Terms already decided (keep the same style)" in p1.shared
    assert "BaldursGate" in p1.shared

    # Simulate batch 1 saving a newly proposed term into DB before chunk 2 runs
    project.conn.execute(
        "INSERT INTO glossary(term, translation, type, gender, status, freq) VALUES (?, ?, ?, ?, ?, ?)",
        ("NewlyProposedTerm", "ΝέοςΌρος", "term", "masculine", "proposed", 99),
    )
    project.conn.commit()

    p2 = r._prompt(project, "glossary", 0, [2], {}, {}, report, manifest, project.folder)
    assert p2.shared == p1.shared
    assert "NewlyProposedTerm" not in p2.shared

    # Anthropic system blocks stay byte-identical across sequential chunks
    req1 = json.loads(api_engine._build_request("anthropic", "claude-sonnet-4-5", p1, "k").data.decode("utf-8"))
    req2 = json.loads(api_engine._build_request("anthropic", "claude-sonnet-4-5", p2, "k").data.decode("utf-8"))
    assert req1["system"] == req2["system"]

    # CLI engines keep --system-prompt strictly equal to static (< 24,000 chars) and keep shared in stdin
    cmd, stdin, _ = runner_mod.build_command("claude", ["claude"], "claude-sonnet-4-5", p1)
    sys_idx = cmd.index("--system-prompt") + 1
    assert cmd[sys_idx] == p1.static
    assert len(cmd[sys_idx]) < runner_mod.CLAUDE_SYSTEM_PROMPT_MAX_CHARS
    assert "## Terms already decided (keep the same style)" in stdin
    assert "## Candidate terms" in stdin

