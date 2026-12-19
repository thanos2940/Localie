"""Unit tests for cache-aligned prompt layout, lossless speaker header compaction, and TM char budgets."""
from __future__ import annotations

import re

import pytest

from localie.core import db, glossary, project as project_mod, prompts, tasks
from localie.core.project import DEFAULT_SETTINGS, Project

from .fixtures import make_english_pak


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(project_mod, "PROJECTS_DIR", tmp_path / "projects")
    src = make_english_pak(tmp_path / "English.pak")
    p = Project.create("PromptTest", "bg3", "Greek", "el", source_path=str(src))
    p.import_source()
    yield p
    p.close()


def _sample_glossary(term: str, translation: str) -> dict:
    return {
        "term": term,
        "translation": translation,
        "type": "character",
        "gender": "feminine",
        "status": "approved",
        "keep_original": 0,
        "note": "",
        "sense": "",
    }


def test_translate_prompt_cacheable_prefix_and_section_order(project):
    """Two dialogue batches share a byte-identical static prefix containing context, style, and notes."""
    static = prompts._static(project, "translate")
    expected_prefix = static + "\n\n"

    assert "## Game context" in static
    assert "## Greek style rules" in static
    assert prompts.CONVERSATION_NOTES in static
    assert "## Kinds of text\n" in static
    assert static.index("## Game context") < static.index("## Greek style rules")
    assert static.index("## Greek style rules") < static.index("## How to translate")
    assert static.index("## How to translate") < static.index("## Conversations")
    assert static.index("## Conversations") < static.index("## Kinds of text")
    assert static.index("## Kinds of text") < static.index("## Answer format")

    ctx_a = {
        "kinds": ["dialogue", "dialogue"],
        "speakers": ["Shadowheart", "Astarion"],
        "groups": ["dlg_camp_a", "dlg_camp_a"],
        "genders": {"Shadowheart": "feminine", "Astarion": "masculine"},
        "glossary": [_sample_glossary("Absolute", "Απόλυτο")],
        "examples": [{"source": "Watch your step.", "target": "Πρόσεχε πού πατάς."}],
    }
    ctx_b = {
        "kinds": ["dialogue", "narration"],
        "speakers": ["Gale", "Narrator"],
        "groups": ["dlg_camp_b", "dlg_camp_b"],
        "genders": {"Gale": "masculine"},
        "glossary": [_sample_glossary("Shar", "Σαρ"), _sample_glossary("Weave", "Ύφανση")],
        "examples": [{"source": "The tower stands tall.", "target": "Ο πύργος στέκει ψηλός."}],
    }

    parts_a = prompts.translate_prompt_parts(project, ctx_a, [1, 2], {1: "Hello there.", 2: "Indeed."})
    parts_b = prompts.translate_prompt_parts(project, ctx_b, [1, 2], {1: "Magic awaits.", 2: "*Silence falls.*"})
    prompt_a = parts_a.combined
    prompt_b = parts_b.combined

    assert parts_a.static == parts_b.static == static
    assert prompt_a.startswith(expected_prefix)
    assert prompt_b.startswith(expected_prefix)
    assert prompt_a[:len(expected_prefix)] == prompt_b[:len(expected_prefix)]

    # Static notes must not leak into uncached dynamic batch payloads
    assert prompts.CONVERSATION_NOTES not in parts_a.batch
    assert prompts.SECTION_NOTES not in parts_a.batch
    assert "## Kinds of text" not in parts_a.batch

    # Static sections appear before dynamic sections
    assert prompt_a.index("## Conversations") < prompt_a.index("## Kinds of text")
    assert prompt_a.index("## Kinds of text") < prompt_a.index("## Glossary terms in these lines")
    assert prompt_a.index("## Glossary terms in these lines") < prompt_a.index("## Lines translated earlier")


def test_review_prompt_cacheable_prefix_and_section_order(project):
    """Two review dialogue batches share a byte-identical static prefix containing context, style, and notes."""
    static = prompts._static(project, "review")
    expected_prefix = static + "\n\n"

    assert "## Game context" in static
    assert "## Greek style rules" in static
    assert prompts.CONVERSATION_NOTES in static
    assert static.index("## Game context") < static.index("## Greek style rules")
    assert static.index("## Greek style rules") < static.index("## How to translate")
    assert static.index("## How to translate") < static.index("## Conversations")
    assert static.index("## Conversations") < static.index("## Answer format")

    ctx_a = {
        "kinds": ["dialogue"],
        "speakers": ["Shadowheart"],
        "groups": ["dlg_a"],
        "genders": {"Shadowheart": "feminine"},
        "glossary": [_sample_glossary("Absolute", "Απόλυτο")],
    }
    ctx_b = {
        "kinds": ["dialogue"],
        "speakers": ["Astarion"],
        "groups": ["dlg_b"],
        "genders": {"Astarion": "masculine"},
        "glossary": [_sample_glossary("Shar", "Σαρ")],
    }

    parts_a = prompts.review_prompt_parts(project, ctx_a, [1], {1: "Hello."}, {1: "Γεια."}, {})
    parts_b = prompts.review_prompt_parts(project, ctx_b, [1], {1: "Goodbye."}, {1: "Αντίο."}, {})
    prompt_a = parts_a.combined
    prompt_b = parts_b.combined

    assert parts_a.static == parts_b.static == static
    assert prompt_a.startswith(expected_prefix)
    assert prompt_b.startswith(expected_prefix)
    assert prompt_a[:len(expected_prefix)] == prompt_b[:len(expected_prefix)]
    assert prompts.CONVERSATION_NOTES not in parts_a.batch
    assert prompts.SECTION_NOTES not in parts_a.batch
    assert prompt_a.index("## Conversations") < prompt_a.index("## Glossary terms in these lines")


def test_section_notes_placement_and_speaker_header_wording(tmp_path, monkeypatch):
    """SECTION_NOTES is placed inside _static for section-grouped adapters, and both note blocks explain speaker header persistence."""
    for notes in (prompts.CONVERSATION_NOTES, prompts.SECTION_NOTES):
        assert "following lines" in notes
        assert "until the next" in notes
        assert "section boundary" in notes

    monkeypatch.setattr(project_mod, "PROJECTS_DIR", tmp_path / "projects")
    gen = Project.create("GenericPromptTest", "generic", "Greek", "el")
    try:
        ctx = {
            "kinds": ["dialogue"],
            "speakers": ["Hero"],
            "groups": ["r1:attic"],
            "group_label": "Section",
            "glossary": [_sample_glossary("Attic", "Σοφίτα")],
        }
        t_parts = prompts.translate_prompt_parts(gen, ctx, [1], {1: "Up the stairs."})
        r_parts = prompts.review_prompt_parts(gen, ctx, [1], {1: "Up the stairs."}, {1: "Πάνω στις σκάλες."}, {})

        assert prompts.SECTION_NOTES in t_parts.static
        assert prompts.SECTION_NOTES in r_parts.static
        assert prompts.CONVERSATION_NOTES not in t_parts.static
        assert prompts.CONVERSATION_NOTES not in r_parts.static
        assert prompts.SECTION_NOTES not in t_parts.batch
        assert prompts.SECTION_NOTES not in r_parts.batch

        t_prompt = t_parts.combined
        r_prompt = r_parts.combined
        assert t_prompt.index("## Sections") < t_prompt.index("## Kinds of text")
        assert t_prompt.index("## Kinds of text") < t_prompt.index("## Glossary terms in these lines")
        assert r_prompt.index("## Sections") < r_prompt.index("## Glossary terms in these lines")
    finally:
        gen.close()


def test_line_block_200_line_40_turns_compaction():
    """200-line dialogue with 40 speaker turns and no around_lines emits exactly 40 speaker headers."""
    turn_speakers = ["Shadowheart", "Astarion", "Gale", "Lae'zel"]
    genders = {"Shadowheart": "feminine", "Astarion": "masculine", "Gale": "masculine", "Lae'zel": "feminine"}

    speakers = []
    for turn in range(40):
        sp = turn_speakers[turn % len(turn_speakers)]
        speakers.extend([sp] * 5)  # 40 turns * 5 consecutive lines = 200 lines

    items = list(range(1, 201))
    sources = {n: f"Dialogue line number {n}." for n in items}
    ctx = {
        "kinds": ["dialogue"] * 200,
        "speakers": speakers,
        "groups": ["dlg_long"] * 200,
        "genders": genders,
    }

    block = prompts._line_block(ctx, items, sources)
    speaker_headers = [line for line in block if re.match(r"^# (?:Shadowheart|Astarion|Gale|Lae'zel) \([mf]\):$", line)]
    assert len(speaker_headers) == 40
    # Every line is still present
    assert sum(1 for line in block if re.match(r"^\d+\| ", line)) == 200


def test_line_block_resets_speaker_on_boundaries_and_around_lines():
    """Speaker header is re-emitted after group change, kind change, around_lines (before/after), or unattributed line."""
    # 1-2: same group, same speaker -> 1 header
    # 3: new group, same speaker -> re-emit
    # 4: same group, around.before intervenes -> re-emit
    # 5: same group, line 4 had around.after -> re-emit
    # 6: ungrouped dialogue, same speaker -> re-emit
    # 7: ungrouped narration, same speaker -> re-emit
    # 8: ungrouped narration, speaker=None -> no header, resets cur_speaker
    # 9: ungrouped narration, same speaker again -> re-emit
    items = list(range(1, 10))
    sources = {n: f"Line {n}." for n in items}
    ctx = {
        "kinds": ["dialogue", "dialogue", "dialogue", "dialogue", "dialogue", "dialogue", "narration", "narration", "narration"],
        "speakers": ["Shadowheart", "Shadowheart", "Shadowheart", "Shadowheart", "Shadowheart", "Shadowheart", "Shadowheart", None, "Shadowheart"],
        "groups": ["g1", "g1", "g2", "g2", "g2", None, None, None, None],
        "genders": {"Shadowheart": "feminine"},
        "around": {
            "4": {
                "before": [("Astarion", "Earlier line.", "Προηγούμενη.")],
                "after": [("Astarion", "Intervening line.", "Ενδιάμεση.")],
            }
        },
    }

    block = prompts._line_block(ctx, items, sources)
    header = "# Shadowheart (f):"
    # Expected headers before lines: 1, 3, 4, 5, 6, 7, 9 -> 7 total (omitted only on line 2, absent on line 8)
    assert block.count(header) == 7

    # Check exact re-emission around the intervening context lines on line 4 and line 5
    idx_before = next(i for i, line in enumerate(block) if "Earlier line." in line)
    idx_line4 = next(i for i, line in enumerate(block) if line == "4| Line 4.")
    idx_after = next(i for i, line in enumerate(block) if "Intervening line." in line)
    idx_line5 = next(i for i, line in enumerate(block) if line == "5| Line 5.")
    assert header in block[idx_before:idx_line4]
    assert header in block[idx_after:idx_line5]


def test_glossary_section_omits_duplicate_instructions(project):
    """_glossary_section emits only heading + brief_lines, with no duplicate usage instructions."""
    matches = [_sample_glossary("Absolute", "Απόλυτο"), _sample_glossary("Shar", "Σαρ")]
    section = prompts._glossary_section(matches)
    expected = "## Glossary terms in these lines\n" + "\n".join(glossary.brief_lines(matches))
    assert section == expected
    assert "Use these renderings" not in section
    assert "translate it by context" not in section

    # Empty matches still return empty string
    assert prompts._glossary_section([]) == ""

    # Both translate_prompt and review_prompt include glossary instructions only once (in _static)
    ctx = {"kinds": ["dialogue"], "speakers": ["Shadowheart"], "groups": ["g1"], "glossary": matches}
    for prompt in (
        prompts.translate_prompt(project, ctx, [1], {1: "The Absolute calls."}),
        prompts.review_prompt(project, ctx, [1], {1: "The Absolute calls."}, {1: "Το Απόλυτο καλεί."}, {}),
    ):
        assert prompt.count("The glossary gives the agreed rendering") == 1
        assert "Use these renderings where a line uses the word as this game term" not in prompt


def test_similar_examples_character_budget_and_scoring(project):
    """similar_examples caps total source+target characters, keeping higher-scoring examples first."""
    assert DEFAULT_SETTINGS["tm_example_chars"] == 4000
    assert project.settings["tm_example_chars"] == 4000

    conn = project.conn
    stamp = db.now()
    # Insert 18 already-translated units each approaching 400 chars in source + 400 chars in target (~760 chars each)
    # Use shared domain words so FTS matches all of them against our query unit
    shared = "ancient temple shadowheart gauntlet ritual darkness prophecy sanctuary "
    rows_to_insert = []
    for i in range(1, 19):
        # Give higher-numbered items reviewed status or higher overlap so scoring is differentiated
        extra = f"unique{i:02d} " + ("x" * (380 - len(shared) - 10))
        src = shared + extra
        tgt = f"μετάφραση{i:02d} " + ("α" * 370)
        status = "reviewed" if i <= 3 else "translated"
        rows_to_insert.append((
            f"tm_{i:02d}", 1, src, project_mod.text_hash(src), "dialogue", status, tgt, stamp
        ))
    with db.Tx(conn):
        conn.executemany(
            "INSERT INTO units(uid, version, source, source_hash, kind, status, target, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            rows_to_insert,
        )

    # Query unit shares the exact common vocabulary
    query_unit = {"id": -1, "kind": "dialogue", "source": shared + "whispering shadows"}

    # With default 4000-char budget and limit=18: 18 * ~760 = ~13,680 chars, so it MUST cap <= 4000
    picked = tasks.similar_examples(project, [query_unit], limit=18)
    total_chars = sum(len(e["source"]) + len(e["target"]) for e in picked)
    assert len(picked) > 0
    assert len(picked) < 18
    assert total_chars <= 4000

    # Higher-scoring reviewed items (tm_01..tm_03) must appear before lower-scoring translated items
    picked_statuses = [e["status"] for e in picked]
    assert picked_statuses[:3] == ["reviewed", "reviewed", "reviewed"]

    # Custom project setting overrides the budget
    project.update_settings({"tm_example_chars": 1600})
    picked_small = tasks.similar_examples(project, [query_unit], limit=18)
    small_chars = sum(len(e["source"]) + len(e["target"]) for e in picked_small)
    assert len(picked_small) > 0
    assert small_chars <= 1600
    assert len(picked_small) < len(picked)

    # Explicit max_chars=0 returns empty list
    assert tasks.similar_examples(project, [query_unit], limit=18, max_chars=0) == []


def test_qa_and_alignment_unaffected_on_dialogue_batch(project):
    """tasks.check on a sample dialogue batch passes with zero errors and zero glossary warnings."""
    with db.Tx(project.conn):
        project.conn.execute(
            "INSERT INTO glossary(term, translation, type, gender, status, keep_original, note, sense, freq, examples) "
            "VALUES ('Absolute', 'Απόλυτο', 'faction', 'neuter', 'approved', 0, '', '', 2, '[]')"
        )
        project.conn.execute(
            "UPDATE units SET grp='dlg_qa', ord=1, speaker='Shadowheart', kind='dialogue' WHERE uid='h0001'"
        )
        project.conn.execute(
            "UPDATE units SET grp='dlg_qa', ord=2, speaker='Shadowheart', kind='dialogue' WHERE uid='h0018'"
        )
        project.conn.execute("UPDATE units SET status='skip' WHERE uid NOT IN ('h0001', 'h0018')")

    info = tasks.claim(project, kind="translate", agent="test", commands=False)
    assert info is not None and info["unit_count"] == 2

    folder = project.path("work", info["id"])
    work_path = folder / tasks.WORK
    work_path.write_text(
        "1| Σάντοουχαρτ, περίμενε! Πρέπει να μιλήσουμε για το Απόλυτο.\n"
        "2| Το Απόλυτο απαιτεί υπακοή. Η Σάντοουχαρτ αρνείται.\n",
        encoding="utf-8",
    )
    report = tasks.check(project, info["id"])
    assert report["errors"] == {}
    assert report["warnings"] == {}
    assert report["remaining"] == []
    assert report["done"] == 2
