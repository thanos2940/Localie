"""Unit tests for cache-aligned prompt layout, lossless speaker header compaction, and TM char budgets."""
from __future__ import annotations

import json
import re

import pytest

from localie.core import db, glossary, project as project_mod, prompts, tasks
from localie.core.project import DEFAULT_SETTINGS, Project
from localie.server.runner import Runner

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


def test_similar_examples_deduplicates_source_hash_and_excludes_propagated(project):
    """similar_examples skips propagated twins, deduplicates by source_hash keeping highest score, and skips batch hashes."""
    conn = project.conn
    stamp = db.now()
    dup_src = "Ancient citadel guardians protect the obsidian vault."
    dup_hash = project_mod.text_hash(dup_src)
    other_src = "Ancient citadel guardians patrol the obsidian gate."
    other_hash = project_mod.text_hash(other_src)
    batch_src = "Ancient citadel guardians defend the obsidian hall."
    batch_hash = project_mod.text_hash(batch_src)

    rows = [
        # Two non-propagated rows with identical source_hash; reviewed should win over translated
        ("dup_t", 1, dup_src, dup_hash, "dialogue", "translated", "agent:test", "Μετάφραση θόλου.", stamp),
        ("dup_r", 1, dup_src, dup_hash, "dialogue", "reviewed", "human", "Ελεγμένη μετάφραση θόλου.", stamp),
        # Four propagated twins that would previously fill LIMIT 4 FTS slots
        ("prop_1", 1, dup_src, dup_hash, "dialogue", "translated", "propagated", "Δίδυμο 1.", stamp),
        ("prop_2", 1, dup_src, dup_hash, "dialogue", "translated", "propagated", "Δίδυμο 2.", stamp),
        ("prop_3", 1, dup_src, dup_hash, "dialogue", "translated", "propagated", "Δίδυμο 3.", stamp),
        ("prop_4", 1, dup_src, dup_hash, "dialogue", "translated", "propagated", "Δίδυμο 4.", stamp),
        # A propagated-only distinct source should also be excluded
        ("prop_only", 1, "Ancient citadel guardians watch the obsidian bridge.",
         project_mod.text_hash("Ancient citadel guardians watch the obsidian bridge."),
         "dialogue", "translated", "propagated", "Γέφυρα.", stamp),
        # A distinct non-propagated example
        ("other_1", 1, other_src, other_hash, "dialogue", "translated", "agent:test", "Πύλη οψιδιανού.", stamp),
        # A non-propagated row with the exact same source_hash as the query/batch unit
        ("same_batch", 1, batch_src, batch_hash, "dialogue", "reviewed", "human", "Αίθουσα οψιδιανού.", stamp),
    ]
    with db.Tx(conn):
        conn.executemany(
            "INSERT INTO units(uid, version, source, source_hash, kind, status, origin, target, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )

    query_unit = {"id": -1, "kind": "dialogue", "source": batch_src, "source_hash": batch_hash}
    picked = tasks.similar_examples(project, [query_unit], limit=10)

    picked_hashes = [e["source_hash"] for e in picked]
    # No duplicate source_hashes, no propagated rows, no match for batch_hash
    assert len(picked_hashes) == len(set(picked_hashes))
    assert batch_hash not in picked_hashes
    assert dup_hash in picked_hashes
    assert other_hash in picked_hashes
    assert all("Δίδυμο" not in e["target"] and e["target"] != "Γέφυρα." for e in picked)
    # Highest-scoring (reviewed) row won for dup_hash
    dup_entry = next(e for e in picked if e["source_hash"] == dup_hash)
    assert dup_entry["status"] == "reviewed"
    assert dup_entry["target"] == "Ελεγμένη μετάφραση θόλου."


def test_write_workspace_excludes_around_neighbors_from_similar_examples(project):
    """_write_workspace computes _around first and excludes shown neighbor IDs from similar_examples."""
    conn = project.conn
    stamp = db.now()
    neighbor_before = "Crimson lantern flickers inside the cavern passage."
    batch_line = "Crimson lantern flickers inside the cavern chamber."
    neighbor_after = "Crimson lantern flickers inside the cavern tunnel."
    distant_similar = "Crimson lantern flickers inside the cavern vault."

    with db.Tx(conn):
        conn.execute("UPDATE units SET status='skip'")
        conn.executemany(
            "INSERT INTO units(uid, version, source, source_hash, kind, grp, ord, speaker, status, origin, target, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("nb_1", 1, neighbor_before, project_mod.text_hash(neighbor_before), "dialogue",
                 "dlg_cavern", 1, "Guide", "translated", "agent:test", "Πέρασμα σπηλιάς.", stamp),
                ("nb_2", 1, batch_line, project_mod.text_hash(batch_line), "dialogue",
                 "dlg_cavern", 2, "Guide", "new", None, None, stamp),
                ("nb_3", 1, neighbor_after, project_mod.text_hash(neighbor_after), "dialogue",
                 "dlg_cavern", 3, "Guide", "translated", "agent:test", "Σήραγγα σπηλιάς.", stamp),
                ("dist_1", 1, distant_similar, project_mod.text_hash(distant_similar), "dialogue",
                 "dlg_other", 1, "Scout", "translated", "agent:test", "Θόλος σπηλιάς.", stamp),
            ],
        )

    info = tasks.claim(project, kind="translate", agent="test", commands=False)
    assert info is not None and info["unit_count"] == 1
    ctx = json.loads((project.path("work", info["id"]) / tasks.CONTEXT).read_text(encoding="utf-8"))

    # _around output format is unchanged and includes both neighbors
    assert "1" in ctx["around"]
    assert ctx["around"]["1"]["before"] == [["Guide", neighbor_before, "Πέρασμα σπηλιάς."]]
    assert ctx["around"]["1"]["after"] == [["Guide", neighbor_after, "Σήραγγα σπηλιάς."]]

    # Neighbors shown in _around must not be duplicated in examples, while distant similar line is kept
    example_sources = {e["source"] for e in ctx["examples"]}
    assert neighbor_before not in example_sources
    assert neighbor_after not in example_sources
    assert distant_similar in example_sources

    # Direct exclude_ids parameter also works on similar_examples
    dist_id = conn.execute("SELECT id FROM units WHERE uid='dist_1'").fetchone()["id"]
    nb2_row = conn.execute("SELECT * FROM units WHERE uid='nb_2'").fetchone()
    direct = tasks.similar_examples(project, [nb2_row], limit=10, exclude_ids={dist_id})
    assert all(e["id"] != dist_id for e in direct)


def test_content_words_and_filtering_reject_stopwords_and_placeholders(project):
    """Stopwords and tag/bracket/brace placeholders are stripped so unrelated lines do not match."""
    assert tasks._content_words("The and you for are not that this with have") == set()
    assert tasks._content_words("<LSTag Type='Image'>[PlayerName]</LSTag> {speaker} [1]") == set()
    assert tasks._content_words("The [PlayerName] forged {weapon} <i/> silver blade!") == {"forged", "silver", "blade"}

    conn = project.conn
    stamp = db.now()
    stop_src = "You are not the ones for this and that with them, apples orchard."
    placeholder_src = "[PlayerName] {target_name} [ActionValue] <LSTag Info='Combat'/> forge anvil."
    unrelated_stop = "You are not the ones for this and that with her, bananas jungle."
    unrelated_placeholder = "[PlayerName] {target_name} [ActionValue] <LSTag Info='Combat'/> sleep pillow."
    related_src = "Silver blade glows beneath moonlight."

    with db.Tx(conn):
        conn.execute("UPDATE units SET status='skip'")
        conn.executemany(
            "INSERT INTO units(uid, version, source, source_hash, kind, status, origin, target, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            [
                ("sw_1", 1, stop_src, project_mod.text_hash(stop_src), "dialogue",
                 "translated", "agent:test", "Άσχετο 1.", stamp),
                ("ph_1", 1, placeholder_src, project_mod.text_hash(placeholder_src), "dialogue",
                 "translated", "agent:test", "Άσχετο 2.", stamp),
                ("rel_1", 1, related_src, project_mod.text_hash(related_src), "dialogue",
                 "translated", "agent:test", "Ασημένια λεπίδα λάμπει.", stamp),
            ],
        )

    # Stopword-only and placeholder-heavy queries must not return false positives or divide by zero
    assert tasks.similar_examples(project, [{"id": -1, "kind": "dialogue", "source": unrelated_stop}], limit=5) == []
    assert tasks.similar_examples(project, [{"id": -2, "kind": "dialogue", "source": unrelated_placeholder}], limit=5) == []
    assert tasks.similar_examples(project, [{"id": -3, "kind": "dialogue", "source": "[PlayerName] {0} the and"}], limit=5) == []

    # Real content-word match still succeeds
    rel = tasks.similar_examples(
        project,
        [{"id": -4, "kind": "dialogue", "source": "The silver blade glows brightly."}],
        limit=5,
    )
    assert [e["source"] for e in rel] == [related_src]

    # Runner._filter_examples also rejects stopword/placeholder-only overlap and handles empty sets safely
    examples = [
        {"source": stop_src, "target": "Άσχετο 1."},
        {"source": placeholder_src, "target": "Άσχετο 2."},
        {"source": "[PlayerName] {0} the and", "target": "Κενό."},
        {"source": related_src, "target": "Ασημένια λεπίδα λάμπει."},
    ]
    assert Runner._filter_examples(examples, [1], {1: unrelated_stop}) == []
    assert Runner._filter_examples(examples, [1], {1: unrelated_placeholder}) == []
    assert Runner._filter_examples(examples, [1], {1: "The and you [1] {x}"}) == []
    kept = Runner._filter_examples(examples, [1], {1: "The silver blade glows brightly."})
    assert kept == [{"source": related_src, "target": "Ασημένια λεπίδα λάμπει."}]


def test_fix_prompt_translate_renders_line_block_metadata_and_omits_examples(project):
    """fix_prompt_parts for translate renders full _line_block metadata, attaches error notes after N|, and omits examples."""
    ctx = {
        "glossary": [
            _sample_glossary("Absolute", "Απόλυτο"),
            _sample_glossary("UnrelatedTerm", "ΆσχετοςΌρος"),
        ],
        "examples": [
            {"source": "Old TM example that must stay out of retries.", "target": "Παλιό παράδειγμα."}
        ],
        "kinds": ["dialogue", "dialogue", "ui"],
        "speakers": ["Shadowheart", "Astarion", None],
        "groups": ["dlg_camp", "dlg_camp", None],
        "group_label": "Conversation",
        "group_titles": {"dlg_camp": "Campfire Talk"},
        "dialogs": {"dlg_camp": {"synopsis": "Companions discuss the Absolute at dusk."}},
        "genders": {"Shadowheart": "feminine", "Astarion": "masculine"},
        "notes": ["whispers urgently", "smirks", None],
        "note_label": "stage note",
        "refs": ["παλιά αυτόματη μετάφραση", None, None],
        "around": {
            "1": {
                "before": [["Gale", "Careful now.", "Πρόσεχε τώρα."]],
                "after": [["Lae'zel", "Enough talk.", "Αρκετά λόγια."]],
            }
        },
    }
    sources = {
        1: "The Absolute watches us.",
        2: "Let it watch.",
        3: "Open inventory",
    }
    report = {
        "remaining": [3],
        "errors": {1: [{"msg": "missing tag"}]},
    }
    current = {1: "Το Απόλυτο μας βλέπει", 2: "Ας κοιτάζει."}

    orig_around = json.dumps(ctx["around"], sort_keys=True)
    parts = prompts.fix_prompt_parts(project, "translate", ctx, report, sources, current)
    combined = parts.combined

    # Original ctx must not be mutated
    assert json.dumps(ctx["around"], sort_keys=True) == orig_around

    # Static prefix preserves conversation and kind notes; batch omits TM examples and unrelated glossary terms
    assert prompts.CONVERSATION_NOTES in parts.static
    assert "## Kinds of text\n" in parts.static
    assert "Old TM example that must stay out of retries." not in combined
    assert "- Absolute → Απόλυτο" in parts.batch
    assert "UnrelatedTerm" not in parts.batch

    # _line_block metadata rendered in batch
    assert "# === Conversation: Campfire Talk ===" in parts.batch
    assert "# About: Companions discuss the Absolute at dusk." in parts.batch
    assert "# Shadowheart (f):" in parts.batch
    assert "#   stage note: whispers urgently" in parts.batch
    assert "#   old machine translation (often wrong): παλιά αυτόματη μετάφραση" in parts.batch
    assert "#   (already translated) Gale: Careful now. → Πρόσεχε τώρα." in parts.batch
    assert "#   (already translated) Lae'zel: Enough talk. → Αρκετά λόγια." in parts.batch

    # Error notes appear immediately after the N| line and before after-context lines
    batch_lines = parts.batch.splitlines()
    idx_line1 = batch_lines.index("1| The Absolute watches us.")
    assert batch_lines[idx_line1 + 1] == "#   your answer: Το Απόλυτο μας βλέπει"
    assert batch_lines[idx_line1 + 2] == "#   problem: missing tag"
    idx_after = next(i for i, line in enumerate(batch_lines) if "Enough talk." in line)
    assert idx_after > idx_line1 + 2

    # Missing ungrouped item renders kind header and not-translated problem note
    idx_line3 = batch_lines.index("3| Open inventory")
    assert batch_lines[idx_line3 + 1] == "#   problem: not translated yet"


def test_fix_prompt_synthesizes_live_in_batch_neighbors_and_deduplicates(project):
    """In a 20-line conversation batch, failing line 10 gets valid round-0 lines 8, 9, 11, 12 as context."""
    n_lines = 20
    speakers = ["Shadowheart" if i % 2 else "Astarion" for i in range(1, n_lines + 1)]
    ctx = {
        "kinds": ["dialogue"] * n_lines,
        "speakers": speakers,
        "groups": ["dlg_long"] * n_lines,
        "group_label": "Conversation",
        "group_titles": {"dlg_long": "Long Exchange"},
        "genders": {"Shadowheart": "feminine", "Astarion": "masculine"},
        "around": {
            "1": {"before": [["Gale", "Before batch 1.", "Πριν 1."], ["Gale", "Before batch 2.", "Πριν 2."]], "after": []},
        },
    }
    sources = {i: f"Line {i} text." for i in range(1, n_lines + 1)}
    current = {i: f"Γραμμή {i}." for i in range(1, n_lines + 1)}
    current[10] = "Σπασμένη 10"

    report = {"remaining": [], "errors": {10: [{"msg": "missing tag"}]}}
    parts = prompts.fix_prompt_parts(project, "translate", ctx, report, sources, current)
    batch_lines = parts.batch.splitlines()

    # Lines 8, 9 appear before line 10; lines 11, 12 appear after line 10; lines 7 and 13 are excluded
    assert any("Line 8 text. → Γραμμή 8." in ln for ln in batch_lines)
    assert any("Line 9 text. → Γραμμή 9." in ln for ln in batch_lines)
    assert any("Line 11 text. → Γραμμή 11." in ln for ln in batch_lines)
    assert any("Line 12 text. → Γραμμή 12." in ln for ln in batch_lines)
    assert not any("Line 7 text." in ln for ln in batch_lines)
    assert not any("Line 13 text." in ln for ln in batch_lines)

    idx_8 = next(i for i, ln in enumerate(batch_lines) if "Line 8 text." in ln)
    idx_9 = next(i for i, ln in enumerate(batch_lines) if "Line 9 text." in ln)
    idx_10 = batch_lines.index("10| Line 10 text.")
    idx_ans = batch_lines.index("#   your answer: Σπασμένη 10")
    idx_prob = batch_lines.index("#   problem: missing tag")
    idx_11 = next(i for i, ln in enumerate(batch_lines) if "Line 11 text." in ln)
    idx_12 = next(i for i, ln in enumerate(batch_lines) if "Line 12 text." in ln)
    assert idx_8 < idx_9 < idx_10 < idx_ans < idx_prob < idx_11 < idx_12

    # Multiple close failing lines (5 and 7) must not duplicate line 6 between them
    multi_report = {"remaining": [], "errors": {5: [{"msg": "bad 5"}], 7: [{"msg": "bad 7"}]}}
    multi_parts = prompts.fix_prompt_parts(project, "translate", ctx, multi_report, sources, current)
    assert multi_parts.batch.count("Line 6 text. → Γραμμή 6.") == 1
    assert "Line 3 text. → Γραμμή 3." in multi_parts.batch
    assert "Line 4 text. → Γραμμή 4." in multi_parts.batch
    assert "Line 8 text. → Γραμμή 8." in multi_parts.batch
    assert "Line 9 text. → Γραμμή 9." in multi_parts.batch

    # Claim-time around merges with live siblings and stays capped at AROUND (2) per side
    first_report = {"remaining": [], "errors": {1: [{"msg": "bad 1"}]}}
    first_parts = prompts.fix_prompt_parts(project, "translate", ctx, first_report, sources, current)
    assert "Before batch 1. → Πριν 1." in first_parts.batch
    assert "Before batch 2. → Πριν 2." in first_parts.batch
    assert "Line 2 text. → Γραμμή 2." in first_parts.batch
    assert "Line 3 text. → Γραμμή 3." in first_parts.batch
    assert "Line 4 text." not in first_parts.batch

    # Review fix round also reuses _line_block + live siblings while keeping CONVERSATION_NOTES only in static
    rev_parts = prompts.fix_prompt_parts(project, "review", ctx, report, sources, current)
    assert rev_parts.static == prompts._static(project, "review")
    assert prompts.CONVERSATION_NOTES in rev_parts.static
    assert prompts.CONVERSATION_NOTES not in rev_parts.batch
    assert "# === Conversation: Long Exchange ===" in rev_parts.batch
    assert "Line 9 text. → Γραμμή 9." in rev_parts.batch
    assert "Line 11 text. → Γραμμή 11." in rev_parts.batch


def test_fix_prompt_glossary_omits_line_block_and_conversation_headers(project):
    """fix_prompt_parts for kind=='glossary' preserves plain glossary retry format with no dialogue metadata."""
    ctx = {
        "kinds": ["dialogue"],
        "speakers": ["Shadowheart"],
        "groups": ["dlg_should_not_appear"],
        "group_titles": {"dlg_should_not_appear": "Hidden Scene"},
        "genders": {"Shadowheart": "feminine"},
        "notes": ["stage note"],
        "around": {"1": {"before": [["Gale", "Hi", "Γεια"]], "after": []}},
    }
    sources = {1: "Absolute", 2: "Shadowheart"}
    report = {"remaining": [2], "errors": {1: [{"msg": "bad format"}]}}
    current = {1: "broken"}

    parts = prompts.fix_prompt_parts(project, "glossary", ctx, report, sources, current)
    assert parts.static == prompts._static(project, "glossary")
    assert prompts.CONVERSATION_NOTES not in parts.combined
    assert prompts.SECTION_NOTES not in parts.combined
    assert "## Kinds of text" not in parts.combined
    assert "# === Conversation:" not in parts.batch
    assert "# Shadowheart" not in parts.batch
    assert "(already translated)" not in parts.batch
    assert "1| Absolute\n#   your answer: broken\n#   problem: bad format" in parts.batch
    assert "2| Shadowheart\n#   problem: unresolved term" in parts.batch


def test_around_positional_sparse_and_duplicate_ords(project):
    """_around uses positional (ord, id) sequence indexing for sparse gaps and duplicate ord siblings."""
    conn = project.conn
    stamp = db.now()

    def _insert(rows):
        with db.Tx(conn):
            conn.executemany(
                "INSERT INTO units(uid, version, source, source_hash, kind, grp, ord, speaker, status, target, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (uid, 1, uid, project_mod.text_hash(uid), "dialogue", grp, ord_val, sp, status, tgt, stamp)
                    for uid, grp, ord_val, sp, status, tgt in rows
                ],
            )

    # 1. Ren'Py-style sparse script line numbers: ord 4, 8, 12
    _insert([
        ("rp_1", "grp_renpy", 4, "Alice", "translated", "Γραμμή 4."),
        ("rp_2", "grp_renpy", 8, "Bob", "new", None),
        ("rp_3", "grp_renpy", 12, "Alice", "translated", "Γραμμή 12."),
    ])
    rp_batch = [conn.execute("SELECT * FROM units WHERE uid='rp_2'").fetchone()]
    seen: set[int] = set()
    rp_around = tasks._around(project, rp_batch, seen_ids=seen)
    assert rp_around == {
        "1": {
            "before": [["Alice", "rp_1", "Γραμμή 4."]],
            "after": [["Alice", "rp_3", "Γραμμή 12."]],
        }
    }
    assert len(seen) == 2

    # 2. BG3-style graph node indices with duplicate ord (TagText variants): ord 0, 4, 4, 8
    _insert([
        ("bg_1", "grp_bg3", 0, "Shadowheart", "translated", "Μηδέν."),
        ("bg_2a", "grp_bg3", 4, "Shadowheart", "translated", "Τέσσερα Α."),
        ("bg_2b", "grp_bg3", 4, "Shadowheart", "new", None),
        ("bg_3", "grp_bg3", 8, "Astarion", "translated", "Οκτώ."),
    ])
    bg_batch = [conn.execute("SELECT * FROM units WHERE uid='bg_2b'").fetchone()]
    bg_around = tasks._around(project, bg_batch)
    assert bg_around == {
        "1": {
            "before": [
                ["Shadowheart", "bg_1", "Μηδέν."],
                ["Shadowheart", "bg_2a", "Τέσσερα Α."],
            ],
            "after": [["Astarion", "bg_3", "Οκτώ."]],
        }
    }

    # 3. RPG Maker-style command indices with duplicate ord (choices/speaker pairs): ord 0, 5, 5, 9
    _insert([
        ("rm_1", "grp_rpgm", 0, "Hero", "translated", "Επιλογή 0."),
        ("rm_2a", "grp_rpgm", 5, "Hero", "translated", "Επιλογή 5α."),
        ("rm_2b", "grp_rpgm", 5, "Hero", "new", None),
        ("rm_3", "grp_rpgm", 9, "NPC", "translated", "Απάντηση 9."),
    ])
    rm_batch = [conn.execute("SELECT * FROM units WHERE uid='rm_2b'").fetchone()]
    rm_around = tasks._around(project, rm_batch)
    assert rm_around == {
        "1": {
            "before": [
                ["Hero", "rm_1", "Επιλογή 0."],
                ["Hero", "rm_2a", "Επιλογή 5α."],
            ],
            "after": [["NPC", "rm_3", "Απάντηση 9."]],
        }
    }

    # 4. Unreal DataTable sparse global row indices + multiple batch units stopping at adjacent batch indices
    _insert([
        ("ue_1", "grp_ue", 1, "Guard", "translated", "Ρ1."),
        ("ue_2", "grp_ue", 7, "Guard", "new", None),
        ("ue_3", "grp_ue", 15, "Merchant", "translated", "Ρ15."),
        ("ue_4", "grp_ue", 22, "Guard", "new", None),
        ("ue_5", "grp_ue", 31, "Merchant", "translated", "Ρ31."),
    ])
    ue_batch = [
        conn.execute("SELECT * FROM units WHERE uid='ue_2'").fetchone(),
        conn.execute("SELECT * FROM units WHERE uid='ue_4'").fetchone(),
    ]
    ue_around = tasks._around(project, ue_batch)
    # ue_3 (ord 15) appears once as `after` of ue_2 and is NOT duplicated as `before` of ue_4
    assert ue_around == {
        "1": {
            "before": [["Guard", "ue_1", "Ρ1."]],
            "after": [["Merchant", "ue_3", "Ρ15."]],
        },
        "2": {
            "before": [],
            "after": [["Merchant", "ue_5", "Ρ31."]],
        },
    }


def test_around_per_neighbor_truncation_is_shared_and_backwards_compatible(project):
    """_truncate_around caps long neighbor source/target strings consistently across _around, around_lines, and _around_line_chars."""
    assert DEFAULT_SETTINGS["around_chars"] == 8000
    assert project.settings["around_chars"] == 8000

    long_src = "Long narrative paragraph " + ("alpha " * 60)
    long_tgt = "Μακρά αφηγηματική παράγραφος " + ("βήτα " * 60)
    assert len(long_src) > tasks.AROUND_LINE_MAX
    assert len(long_tgt) > tasks.AROUND_LINE_MAX

    conn = project.conn
    stamp = db.now()
    with db.Tx(conn):
        conn.execute("UPDATE units SET status='skip'")
        conn.executemany(
            "INSERT INTO units(uid, version, source, source_hash, kind, grp, ord, speaker, status, origin, target, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("tr_1", 1, long_src, project_mod.text_hash(long_src), "book",
                 "book_trunc", 1, "Narrator", "translated", "agent:test", long_tgt, stamp),
                ("tr_2", 1, "Short target paragraph.", project_mod.text_hash("Short target paragraph."), "book",
                 "book_trunc", 2, "Narrator", "new", None, None, stamp),
            ],
        )

    u2 = conn.execute("SELECT * FROM units WHERE uid='tr_2'").fetchone()
    around = tasks._around(project, [u2])
    assert "1" in around
    sp, stored_src, stored_tgt = around["1"]["before"][0]
    assert sp == "Narrator"
    assert len(stored_src) <= tasks.AROUND_LINE_MAX and stored_src.endswith("…")
    assert len(stored_tgt) <= tasks.AROUND_LINE_MAX and stored_tgt.endswith("…")

    # Legacy untruncated context.json entries are still truncated by around_lines() and match _around_line_chars()
    rendered_from_raw = tasks.around_lines([("Narrator", long_src, long_tgt)])
    rendered_from_stored = tasks.around_lines([[sp, stored_src, stored_tgt]])
    assert rendered_from_raw == rendered_from_stored
    assert tasks._around_line_chars("Narrator", long_src, long_tgt) == len(rendered_from_raw[0]) + 1


def test_around_two_pass_budget_prioritizes_immediate_neighbors_and_preserves_seen_ids(project):
    """Tight around_chars keeps ord±1 across units before ord±2, preserves ord order, and only excludes kept IDs."""
    conn = project.conn
    stamp = db.now()
    # Two separate conversations, each with ord 0, 1, 2 (new), 3, 4
    # Make ord 0/4 share vocabulary with unit 1 so we can verify dropped neighbors stay eligible for similar_examples
    shared = "obsidian citadel lantern prophecy "
    rows = []
    for c in range(2):
        grp = f"dlg_tier_{c}"
        for o in range(5):
            if o == 2:
                src = f"{shared}unit {c} center line"
                rows.append((f"t{c}_{o}", 1, src, project_mod.text_hash(src), "dialogue", grp, o, "Hero", "new", None, None, stamp))
            else:
                src = f"{shared}conv{c} ord{o} " + ("x" * 60)
                tgt = f"Συνομιλία{c} γρ{o} " + ("ω" * 60)
                rows.append((f"t{c}_{o}", 1, src, project_mod.text_hash(src), "dialogue", grp, o, "Guide", "translated", "agent:test", tgt, stamp))
    with db.Tx(conn):
        conn.execute("UPDATE units SET status='skip'")
        conn.executemany(
            "INSERT INTO units(uid, version, source, source_hash, kind, grp, ord, speaker, status, origin, target, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )

    u_rows = conn.execute("SELECT * FROM units WHERE uid IN ('t0_2', 't1_2') ORDER BY uid").fetchall()
    # Measure single neighbor cost; set budget to fit 4 immediate neighbors (2 per unit) + 1 second-degree neighbor
    sample_nb = conn.execute("SELECT speaker, source, target FROM units WHERE uid='t0_1'").fetchone()
    one_cost = tasks._around_line_chars(sample_nb["speaker"], sample_nb["source"], sample_nb["target"])
    tight_budget = one_cost * 5 + 20

    seen_ids: set[int] = set()
    around = tasks._around(project, u_rows, seen_ids=seen_ids, max_chars=tight_budget)

    # Both units keep their immediate neighbors (ord 1 and ord 3) before unit 1 gets a second-degree neighbor
    assert any("ord1" in src for _, src, _ in around["1"]["before"])
    assert any("ord3" in src for _, src, _ in around["1"]["after"])
    assert any("ord1" in src for _, src, _ in around["2"]["before"])
    assert any("ord3" in src for _, src, _ in around["2"]["after"])

    # Unit 1 gets ord0 in Pass 2 and keeps chronological order [ord0, ord1]
    assert [src.split()[5] for _, src, _ in around["1"]["before"]] == ["ord0", "ord1"]
    # Unit 2's second-degree neighbors (ord0, ord4) were dropped due to budget
    assert len(around["2"]["before"]) == 1
    assert len(around["2"]["after"]) == 1

    # Only the 5 kept neighbor IDs are in seen_ids; dropped neighbors remain eligible for similar_examples()
    assert len(seen_ids) == 5
    dropped_ids = {
        r["id"]
        for r in conn.execute("SELECT id FROM units WHERE uid IN ('t0_4', 't1_0', 't1_4')").fetchall()
    }
    assert dropped_ids.isdisjoint(seen_ids)
    examples = tasks.similar_examples(project, u_rows, limit=10, exclude_ids=seen_ids)
    example_ids = {e["id"] for e in examples}
    assert example_ids & dropped_ids
    assert seen_ids.isdisjoint(example_ids)


def test_around_chars_zero_disables_neighbor_injection(project):
    """Setting around_chars=0 (or max_chars=0) disables neighbor injection cleanly."""
    conn = project.conn
    stamp = db.now()
    with db.Tx(conn):
        conn.execute("UPDATE units SET status='skip'")
        conn.executemany(
            "INSERT INTO units(uid, version, source, source_hash, kind, grp, ord, speaker, status, origin, target, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("z_1", 1, "Before line.", project_mod.text_hash("Before line."), "dialogue",
                 "dlg_zero", 1, "Guide", "translated", "agent:test", "Πριν.", stamp),
                ("z_2", 1, "Center line.", project_mod.text_hash("Center line."), "dialogue",
                 "dlg_zero", 2, "Guide", "new", None, None, stamp),
                ("z_3", 1, "After line.", project_mod.text_hash("After line."), "dialogue",
                 "dlg_zero", 3, "Guide", "translated", "agent:test", "Μετά.", stamp),
            ],
        )

    u2 = conn.execute("SELECT * FROM units WHERE uid='z_2'").fetchone()
    assert tasks._around(project, [u2], max_chars=0) == {}

    project.update_settings({"around_chars": 0})
    info = tasks.claim(project, kind="translate", agent="test", commands=False)
    assert info is not None and info["unit_count"] == 1
    ctx = json.loads((project.path("work", info["id"]) / tasks.CONTEXT).read_text(encoding="utf-8"))
    assert ctx["around"] == {}


def test_suggest_unit_truncates_long_book_neighbors(project, monkeypatch):
    """Single-unit suggest_unit sends truncated surrounding book paragraphs to the model."""
    from localie.server import app as server_app, runner as runner_mod

    conn = project.conn
    stamp = db.now()
    long_before = "Ancient chronicle opening paragraph " + ("word " * 140)
    long_before_tgt = "Αρχαίο χρονικό πρώτη παράγραφος " + ("λέξη " * 140)
    long_after = "Ancient chronicle closing paragraph " + ("tome " * 140)
    long_after_tgt = "Αρχαίο χρονικό τελευταία παράγραφος " + ("τόμος " * 140)
    center = "The sealed vault beneath the library holds the final key."
    with db.Tx(conn):
        conn.execute("UPDATE units SET status='skip'")
        conn.executemany(
            "INSERT INTO units(uid, version, source, source_hash, kind, grp, ord, status, origin, target, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("sb_1", 1, long_before, project_mod.text_hash(long_before), "book",
                 "book_suggest", 1, "translated", "agent:test", long_before_tgt, stamp),
                ("sb_2", 1, center, project_mod.text_hash(center), "book",
                 "book_suggest", 2, "new", None, None, stamp),
                ("sb_3", 1, long_after, project_mod.text_hash(long_after), "book",
                 "book_suggest", 3, "translated", "agent:test", long_after_tgt, stamp),
            ],
        )
    uid = conn.execute("SELECT id FROM units WHERE uid='sb_2'").fetchone()["id"]
    project.update_settings({"api_fallbacks": "api:gemini:gemini-2.5-flash", "cli_only": False})

    captured: list[prompts.PromptParts] = []

    def fake_api_call(model, prompt, stop=None, timeout=600.0):
        captured.append(prompt)
        return server_app.api_engine.ApiReply(text="1| Ο σφραγισμένος θόλος κρατά το τελευταίο κλειδί.")

    monkeypatch.setattr(server_app, "PROJECTS_DIR", project.folder.parent)
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])
    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: None)
    monkeypatch.setattr(server_app.api_engine, "available", lambda m: m == "api:gemini:gemini-2.5-flash")
    monkeypatch.setattr(server_app.api_engine, "call", fake_api_call)

    try:
        res = server_app.suggest_unit(project.slug, uid)
        assert res["suggestion"] == "Ο σφραγισμένος θόλος κρατά το τελευταίο κλειδί."
        assert len(captured) == 1
        batch = captured[0].batch
        around_rendered = [line for line in batch.splitlines() if line.startswith("#   (already translated)")]
        assert len(around_rendered) == 2
        for line in around_rendered:
            assert "…" in line
            assert len(line) <= tasks.AROUND_LINE_MAX * 2 + 40
        assert long_before not in batch
        assert long_after not in batch
    finally:
        runner_mod.drop(project.slug)


def test_glossary_prompt_parts_deduplicates_caps_and_reduces_bloat(project):
    """glossary_prompt_parts excludes batch terms, caps known terms, strips tooltip/[proposed], and preserves static prefix."""
    assert prompts.GLOSSARY_KNOWN_LIMIT == 50

    conn = project.conn
    with db.Tx(conn):
        conn.execute("DELETE FROM glossary")
        known_inserts = []
        # 5 approved + 70 proposed known terms (75 total > GLOSSARY_KNOWN_LIMIT=50), all with bootstrap tooltip notes
        for i in range(1, 6):
            known_inserts.append((
                f"ApprovedTerm{i:02d}", f"Εγκεκριμένος{i:02d}", "mechanic", "masculine", "approved", 0,
                f"game keyword (tooltip Approved_{i:02d}); also written: Approveds{i:02d}", "", 500 - i, "[]",
            ))
        for i in range(1, 71):
            note = (
                f"game keyword (tooltip Prop_{i:02d}) | keep short"
                if i == 1
                else f"game keyword (tooltip Prop_{i:02d}); also written: Props{i:02d}"
            )
            known_inserts.append((
                f"ProposedTerm{i:02d}", f"Προτεινόμενος{i:02d}", "mechanic", "masculine", "proposed", 0,
                note, "", 400 - i, "[]",
            ))
        # Candidate rows: one overlaps an existing known term (case-insensitive) and has a tooltip-only note
        known_inserts.append((
            "FreshCandidate", None, "mechanic", "", "candidate", 0,
            "game keyword (tooltip Fresh_Cand); also written: Fresh Candidates", "", 99, '["Use FreshCandidate now."]',
        ))
        conn.executemany(
            "INSERT INTO glossary(term, translation, type, gender, status, keep_original, note, sense, freq, examples) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            known_inserts,
        )

    # Batch contains one overlapping term (different case) and one fresh candidate
    rows = [
        {
            "term": "proposedterm02",
            "translation": "Προτεινόμενος02",
            "freq": 398,
            "note": "game keyword (tooltip Prop_02); also written: Props02",
            "sense": "",
            "examples": '["Example for ProposedTerm02."]',
        },
        {
            "term": "FreshCandidate",
            "translation": None,
            "freq": 99,
            "note": "game keyword (tooltip Fresh_Cand); also written: Fresh Candidates",
            "sense": "",
            "examples": '["Use FreshCandidate now."]',
        },
    ]
    parts = prompts.glossary_prompt_parts(project, rows, [1, 2])

    # Static prefix remains byte-identical to _static(project, "glossary")
    assert parts.static == prompts._static(project, "glossary")
    assert parts.static.encode("utf-8") == prompts._static(project, "glossary").encode("utf-8")

    # Known section is capped at GLOSSARY_KNOWN_LIMIT and excludes batch terms case-insensitively
    known_section = parts.shared or parts.batch.split("## Candidate terms")[0]
    known_lines = [line for line in known_section.splitlines() if line.startswith("- ")]
    assert len(known_lines) == prompts.GLOSSARY_KNOWN_LIMIT
    assert all(not line.lower().startswith("- proposedterm02 ") for line in known_lines)
    assert any(line.startswith("- ApprovedTerm01 ") for line in known_lines)

    # No [proposed] tags or bootstrap tooltip notes anywhere in dynamic batch; genuine note preserved
    assert "[proposed]" not in parts.batch
    assert "game keyword (tooltip" not in parts.batch
    assert "— keep short" in known_section

    # Candidate hint does not have a trailing ' · ' when clean_note() is empty
    assert "#   seen in 99 strings\n" in parts.batch
    assert "#   seen in 99 strings · " not in parts.batch

    # Measure rendered character reduction vs legacy unstripped/uncapped (150 terms + [proposed] + raw tooltip notes)
    legacy_known = conn.execute(
        "SELECT term, translation, type, gender, status, keep_original, note, sense FROM glossary "
        "WHERE status IN ('approved','proposed') ORDER BY status='approved' DESC, freq DESC LIMIT 150"
    ).fetchall()
    legacy_lines = [
        f"- {k['term']} → {k['translation']}  ({k['type']}, {k['gender']})"
        + ("  [proposed]" if k["status"] == "proposed" else "")
        + (f" — {k['note']}" if k["note"] else "")
        for k in legacy_known
    ]
    legacy_section = "## Terms already decided (keep the same style)\n" + "\n".join(legacy_lines)
    assert len(known_section.strip()) < len(legacy_section) * 0.5


def test_direct_translate_and_review_prompts_omit_proposed_and_tooltip_notes(project):
    """Direct translate, review, and fix prompts omit [proposed] and bootstrap tooltip notes while keeping real notes."""
    matches = [
        {
            "id": 1,
            "term": "Attack Roll",
            "translation": "Ρίψη Επίθεσης",
            "type": "mechanic",
            "gender": "feminine",
            "status": "proposed",
            "keep_original": 0,
            "note": "game keyword (tooltip AttackRoll); also written: Attack Rolls",
            "sense": "",
        },
        {
            "id": 2,
            "term": "Shar",
            "translation": "Σαρ",
            "type": "deity",
            "gender": "feminine",
            "status": "proposed",
            "keep_original": 0,
            "note": "game keyword (tooltip Deity_Shar) | indeclinable",
            "sense": "",
        },
    ]
    ctx = {"kinds": ["dialogue"], "speakers": ["Shadowheart"], "groups": ["g1"], "glossary": matches}
    sources = {1: "Make an Attack Roll for Shar."}

    t_parts = prompts.translate_prompt_parts(project, ctx, [1], sources)
    r_parts = prompts.review_prompt_parts(project, ctx, [1], sources, {1: "Κάνε Ρίψη Επίθεσης για τη Σαρ."}, {})
    f_parts = prompts.fix_prompt_parts(project, "translate", ctx, {"remaining": [1], "errors": {}}, sources, {})

    for parts in (t_parts, r_parts, f_parts):
        assert "[proposed]" not in parts.batch
        assert "game keyword (tooltip" not in parts.batch
        assert "- Attack Roll → Ρίψη Επίθεσης  (mechanic, feminine)" in parts.batch
        assert "- Shar → Σαρ  (deity, feminine) — indeclinable" in parts.batch


def test_fix_prompt_merges_claim_and_live_neighbors_in_chronological_order(project):
    """_fix_around places claim-time neighbors outside closer live siblings and keeps chronological order."""
    # Case 1: 1 claim-time neighbor + 1 live sibling on each side -> [claim_before, live_before, target, live_after, claim_after]
    ctx1 = {
        "kinds": ["dialogue", "dialogue", "dialogue"],
        "speakers": ["Shadowheart", "Astarion", "Shadowheart"],
        "groups": ["dlg_merge", "dlg_merge", "dlg_merge"],
        "around": {
            "2": {
                "before": [["Gale", "Claim before 1.", "Πριν 1."]],
                "after": [["Lae'zel", "Claim after 1.", "Μετά 1."]],
            }
        },
    }
    sources1 = {1: "Live line 1.", 2: "Target line 2.", 3: "Live line 3."}
    current1 = {1: "Ζωντανή 1.", 2: "Σπασμένη 2", 3: "Ζωντανή 3."}
    report1 = {"remaining": [], "errors": {2: [{"msg": "missing tag"}]}}
    orig_ctx1 = json.dumps(ctx1["around"], sort_keys=True)

    parts1 = prompts.fix_prompt_parts(project, "translate", ctx1, report1, sources1, current1)
    assert json.dumps(ctx1["around"], sort_keys=True) == orig_ctx1
    lines1 = parts1.batch.splitlines()
    idx_cb1 = next(i for i, ln in enumerate(lines1) if "Claim before 1. → Πριν 1." in ln)
    idx_lb1 = next(i for i, ln in enumerate(lines1) if "Live line 1. → Ζωντανή 1." in ln)
    idx_tgt = lines1.index("2| Target line 2.")
    idx_la1 = next(i for i, ln in enumerate(lines1) if "Live line 3. → Ζωντανή 3." in ln)
    idx_ca1 = next(i for i, ln in enumerate(lines1) if "Claim after 1. → Μετά 1." in ln)
    assert idx_cb1 < idx_lb1 < idx_tgt < idx_la1 < idx_ca1

    # Case 2: 2 claim-time neighbors + 1 live sibling on each side -> drops outer claim-time lines, keeps closer live siblings
    ctx2 = {
        "kinds": ["dialogue", "dialogue", "dialogue"],
        "speakers": ["Shadowheart", "Astarion", "Shadowheart"],
        "groups": ["dlg_merge", "dlg_merge", "dlg_merge"],
        "around": {
            "2": {
                "before": [
                    ["Gale", "Claim before 1.", "Πριν 1."],
                    ["Gale", "Claim before 2.", "Πριν 2."],
                ],
                "after": [
                    ["Lae'zel", "Claim after 1.", "Μετά 1."],
                    ["Lae'zel", "Claim after 2.", "Μετά 2."],
                ],
            }
        },
    }
    orig_ctx2 = json.dumps(ctx2["around"], sort_keys=True)
    parts2 = prompts.fix_prompt_parts(project, "translate", ctx2, report1, sources1, current1)
    assert json.dumps(ctx2["around"], sort_keys=True) == orig_ctx2
    lines2 = parts2.batch.splitlines()
    assert "Claim before 1." not in parts2.batch
    assert "Claim after 2." not in parts2.batch
    idx_cb2 = next(i for i, ln in enumerate(lines2) if "Claim before 2. → Πριν 2." in ln)
    idx_lb2 = next(i for i, ln in enumerate(lines2) if "Live line 1. → Ζωντανή 1." in ln)
    idx_tgt2 = lines2.index("2| Target line 2.")
    idx_la2 = next(i for i, ln in enumerate(lines2) if "Live line 3. → Ζωντανή 3." in ln)
    idx_ca2 = next(i for i, ln in enumerate(lines2) if "Claim after 1. → Μετά 1." in ln)
    assert idx_cb2 < idx_lb2 < idx_tgt2 < idx_la2 < idx_ca2

    # Case 3: 2 claim-time neighbors + 2 live siblings on each side -> keeps both immediate live siblings
    ctx3 = {
        "kinds": ["dialogue"] * 5,
        "speakers": ["Shadowheart", "Gale", "Astarion", "Gale", "Shadowheart"],
        "groups": ["dlg_merge"] * 5,
        "around": {
            "3": {
                "before": [
                    ["Wyll", "Claim before 1.", "Πριν 1."],
                    ["Wyll", "Claim before 2.", "Πριν 2."],
                ],
                "after": [
                    ["Lae'zel", "Claim after 1.", "Μετά 1."],
                    ["Lae'zel", "Claim after 2.", "Μετά 2."],
                ],
            }
        },
    }
    sources3 = {i: f"Live line {i}." for i in range(1, 6)}
    current3 = {i: f"Ζωντανή {i}." for i in range(1, 6)}
    current3[3] = "Σπασμένη 3"
    report3 = {"remaining": [], "errors": {3: [{"msg": "missing tag"}]}}
    parts3 = prompts.fix_prompt_parts(project, "translate", ctx3, report3, sources3, current3)
    lines3 = parts3.batch.splitlines()
    assert "Claim before 1." not in parts3.batch
    assert "Claim before 2." not in parts3.batch
    assert "Claim after 1." not in parts3.batch
    assert "Claim after 2." not in parts3.batch
    idx_1 = next(i for i, ln in enumerate(lines3) if "Live line 1. → Ζωντανή 1." in ln)
    idx_2 = next(i for i, ln in enumerate(lines3) if "Live line 2. → Ζωντανή 2." in ln)
    idx_3 = lines3.index("3| Live line 3.")
    idx_4 = next(i for i, ln in enumerate(lines3) if "Live line 4. → Ζωντανή 4." in ln)
    idx_5 = next(i for i, ln in enumerate(lines3) if "Live line 5. → Ζωντανή 5." in ln)
    assert idx_1 < idx_2 < idx_3 < idx_4 < idx_5



