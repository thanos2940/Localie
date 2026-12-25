"""Glossary terms are used with judgment: a word is the game term only in its sense."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from localie.core import glossary, langs, prompts, tasks
from localie.core.project import Project

from .fixtures import make_english_pak

EL = langs.get("el")
ORDINARY = {"load", "hold", "lady", "light", "carry", "heavy"}
ROWS = [
    {"id": 1, "term": "Load", "translation": "Φόρτωση", "type": "mechanic", "case_sensitive": 0,
     "sense": "the menu command (loading a saved game)"},
    {"id": 2, "term": "Hold", "translation": "Ακινητοποίηση", "type": "mechanic", "case_sensitive": 0},
    {"id": 3, "term": "Risen Road", "translation": "Υψωμένος Δρόμος", "type": "location", "case_sensitive": 1},
    {"id": 4, "term": "Lady", "translation": "Λαίδη", "type": "title", "case_sensitive": 0,
     "note": "a goddess: Κυρά | agent:x suggested: Κυρία"},
]


def find(text):
    return {h["term"]: h for h in glossary.Matcher(ROWS, ORDINARY).find(text)}


def test_everyday_uses_are_not_matched_and_terms_know_they_are_ambiguous():
    assert find("You carry a heavy load.") == {}                       # the everyday word: not the term
    assert find("Hold on, Karlach!") == {}                              # sentence start: an ordinary word
    hits = find("Press Load to continue.")
    assert hits["Load"]["ambiguous"] and not hits["Load"]["in_tag"]
    tagged = find('The target is <LSTag Type="Status" Tooltip="HOLD_PERSON">Held</LSTag> in place by Hold.')
    assert tagged["Hold"]["ambiguous"]
    assert find('Cast <LSTag Tooltip="X">Hold</LSTag> now.')["Hold"]["in_tag"]
    assert not find("We met on the Risen Road.")["Risen Road"]["ambiguous"]


def test_ambiguous_terms_are_only_checked_inside_tags():
    # outside a tag the translator decides: "Lady Shar" is rightly «Κυρά Σαρ», not «Λαίδη»
    assert not glossary.check_terms("Αφιερωμένο στην Κυρά Σαρ.", list(find("Dedicated to Lady Shar.").values()), EL)
    hits = list(find('Cast <LSTag Tooltip="X">Hold</LSTag> now.').values())
    assert glossary.check_terms("Ρίξε Ξόρκι τώρα.", hits, EL)                  # inside the tag it is the term
    assert not glossary.check_terms("Ρίξε Ακινητοποίηση τώρα.", hits, EL)


def test_declined_greek_terms_are_recognised():
    hits = list(find("They attacked us on the Risen Road.").values())
    assert not glossary.check_terms("Μας επιτέθηκαν στον Υψωμένο Δρόμο.", hits, EL)   # accusative of -ος words
    assert glossary.check_terms("Μας επιτέθηκαν στον Παλιό Δρόμο.", hits, EL)


def test_brief_says_in_which_sense_and_hides_other_agents_suggestions():
    lines = glossary.brief_lines(list(find("Press Load. Ask Lady Jannath.").values()))
    load = next(x for x in lines if x.startswith("- Load"))
    lady = next(x for x in lines if x.startswith("- Lady"))
    assert "only as the menu command (loading a saved game)" in load
    assert "only as a title or form of address" in lady and "Κυρά" in lady and "suggested" not in lady


def test_accented_words_and_game_variables_are_not_split_into_terms():
    rows = [{"id": 1, "term": "Ches", "translation": "Τσες", "case_sensitive": 0},
            {"id": 2, "term": "Jergal", "translation": "Τζέργκαλ", "case_sensitive": 1}]
    m = glossary.Matcher(rows)
    assert not m.find("one of your crèches")
    assert not m.find("I want to resurrect [CAMP_Jergal_PlayerToResurrect_2_b1161c91-1bde-6a1c].")
    assert m.find("Jergal speaks")


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    p = Project.create("Sense", "bg3", "Greek", "el", source_path=str(make_english_pak(tmp_path / "English.pak")))
    p.import_source()
    yield p
    p.close()


def test_agents_cannot_add_everyday_words_or_revive_rejected_terms(project):
    vocab = {"hold", "petal"}
    project.conn.execute("INSERT INTO glossary(term, translation, status) VALUES ('Grit', 'Τσαγανό', 'rejected')")
    res = glossary.ingest_new_terms(project.conn, [
        {"term": "petal", "translation": "ζουζουνάκι", "type": "other"},             # one scene's nickname
        {"term": "Hold", "translation": "Ακινητοποίηση", "type": "mechanic", "sense": "the spell's effect"},
        {"term": "Grit", "translation": "Πείσμα"},                                    # rejected stays rejected
        {"term": "Gauntlet of Shar", "translation": "Δοκιμασία της Σαρ", "type": "location"},
    ], "agent:test", vocab)
    assert res == {"added": 2, "changed": 0, "conflicts": 0, "skipped": 2}
    g = {r["term"]: dict(r) for r in project.conn.execute("SELECT * FROM glossary")}
    assert "petal" not in g and g["Grit"]["status"] == "rejected" and g["Hold"]["sense"] == "the spell's effect"


def test_glossary_task_records_the_sense_and_prompts_explain_it(project):
    glossary.bootstrap(project.conn, min_freq=2)
    info = tasks.claim(project, kind="glossary", agent="test")
    work = Path(info["path"]) / tasks.GLOSSARY_WORK
    text = work.read_text(encoding="utf-8")
    assert "used as" in text
    nums = {term: int(n) for n, term in re.findall(r"^(\d+)\| (.+)$", text, re.M)}
    out = []
    for line in text.splitlines():
        m = re.match(r"^(\d+)\| (.+)$", line)
        if m and m.group(2) == "Disadvantage":
            line = f"{m.group(1)}| Μειονέκτημα | mechanic | neuter | κανόνας D&D | the dice rule (roll twice, keep the lower)"
        elif m:
            line = f"{m.group(1)}| -"
        out.append(line)
    work.write_text("\n".join(out) + "\n", encoding="utf-8")
    assert "Disadvantage" in nums and tasks.submit(project, info["id"])["ok"]
    row = project.conn.execute("SELECT * FROM glossary WHERE term='Disadvantage'").fetchone()
    assert row["note"] == "κανόνας D&D" and row["sense"] == "the dice rule (roll twice, keep the lower)"
    # translation prompts explain how to use the glossary
    project.conn.execute("UPDATE glossary SET status='rejected' WHERE status='candidate'")
    info = tasks.claim(project, agent="test", unit_kind="rules")
    ctx = tasks.batch_context(project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone())
    import json
    sources = {int(k): v for k, v in json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))["sources"].items()}
    prompt = prompts.translate_prompt(project, ctx, sorted(sources), sources)
    assert "## How to translate" in prompt and "translate it by its" in prompt
    assert "only as the dice rule (roll twice, keep the lower)" in prompt


def test_bootstrap_refreshes_candidates_and_preserves_worked_terms(project):
    project.conn.executemany(
        "INSERT INTO glossary(term, translation, status, freq, examples, origin) VALUES (?,?,?,?,?,?)",
        [
            ("Shadowheart", "Σάντοουχαρτ", "approved", 1, "[]", "human"),
            ("Absolute", "Απόλυτο", "proposed", 1, "[]", "agent:test"),
            ("Disadvantage", None, "candidate", 0, "[]", "human"),
        ],
    )
    res = glossary.bootstrap(project.conn, min_freq=2)
    assert res["added"] >= 1 and res["updated"] >= 3
    g = {r["term"]: dict(r) for r in project.conn.execute("SELECT * FROM glossary")}
    # Candidate is refreshed by id; approved and proposed are left untouched.
    assert g["Disadvantage"]["freq"] >= 1 and g["Disadvantage"]["examples"] != "[]"
    assert g["Shadowheart"]["status"] == "approved" and g["Shadowheart"]["freq"] == 1
    assert g["Absolute"]["status"] == "proposed" and g["Absolute"]["freq"] == 1
    assert "Gauntlet of Shar" in g and g["Gauntlet of Shar"]["status"] == "candidate"


def test_ingest_new_terms_duplicates_and_chunking(project):
    project.conn.executemany(
        "INSERT INTO glossary(term, translation, type, status, note) VALUES (?,?,?,?,?)",
        [
            ("CandidateTerm", None, "item", "candidate", ""),
            ("ApprovedTerm", "Εγκεκριμένος", "item", "approved", "locked"),
            ("ExistingTerm520", "Παλιός", "item", "proposed", ""),
        ],
    )
    items = [
        # Duplicate new term with same translation (case-insensitive)
        {"term": "Moonrise", "translation": "Ανατολή Φεγγαριού", "type": "location"},
        {"term": "moonrise", "translation": "ανατολή φεγγαριού", "type": "location"},
        # Duplicate new term with update=True
        {"term": "Silverblade", "translation": "Ασημένια Λεπίδα", "type": "item"},
        {"term": "silverblade", "translation": "Ασημόλεπίδα", "type": "item", "update": True},
        # Duplicate new term with conflict (update=False)
        {"term": "Shadowfell", "translation": "Σκιόκοσμος", "type": "location"},
        {"term": "shadowfell", "translation": "Τόπος Σκιών", "type": "location"},
        # Existing candidate promoted, then conflicted in the same call
        {"term": "CandidateTerm", "translation": "Υποψήφιος", "type": "item"},
        {"term": "candidateterm", "translation": "Άλλος", "type": "item"},
        # Existing approved term cannot be updated; repeated conflict suggestion is deduplicated in note
        {"term": "ApprovedTerm", "translation": "Νέος", "update": True},
        {"term": "ApprovedTerm", "translation": "Νέος", "update": True},
    ]
    # Add >500 terms to exercise 500-item IN (...) chunking, including a hit in the second chunk.
    for i in range(525):
        items.append({"term": f"ExistingTerm{i}", "translation": f"Όρος{i}", "type": "item"})

    res = glossary.ingest_new_terms(project.conn, items, "agent:batch")
    assert res == {"added": 527, "changed": 2, "conflicts": 5, "skipped": 0}

    g = {r["term"]: dict(r) for r in project.conn.execute("SELECT * FROM glossary")}
    assert g["Moonrise"]["translation"] == "Ανατολή Φεγγαριού"
    assert g["Silverblade"]["translation"] == "Ασημόλεπίδα"
    assert "(was: Ασημένια Λεπίδα)" in g["Silverblade"]["note"]
    assert g["Shadowfell"]["translation"] == "Σκιόκοσμος"
    assert "agent:batch suggested: Τόπος Σκιών" in g["Shadowfell"]["note"]
    assert g["CandidateTerm"]["status"] == "proposed" and g["CandidateTerm"]["translation"] == "Υποψήφιος"
    assert "agent:batch suggested: Άλλος" in g["CandidateTerm"]["note"]
    assert g["ApprovedTerm"]["translation"] == "Εγκεκριμένος"
    assert g["ApprovedTerm"]["note"].count("agent:batch suggested: Νέος") == 1
    assert g["ExistingTerm520"]["translation"] == "Παλιός"
    assert "agent:batch suggested: Όρος520" in g["ExistingTerm520"]["note"]
    assert g["ExistingTerm524"]["translation"] == "Όρος524"


def test_clean_note_strips_bootstrap_tooltip_and_preserves_genuine_notes():
    assert glossary.clean_note(None) == ""
    assert glossary.clean_note("") == ""
    assert glossary.clean_note("game keyword (tooltip AttackRoll)") == ""
    assert glossary.clean_note("game keyword (tooltip AttackRoll); also written: Attack Rolls") == ""
    assert glossary.clean_note("indeclinable") == "indeclinable"
    assert glossary.clean_note(
        "game keyword (tooltip AttackRoll) | indeclinable | agent:x suggested: Ρίψη"
    ) == "indeclinable"
    assert glossary.clean_note(
        "title, used before names | game keyword (tooltip Status_Blessed) | keep short"
    ) == "title, used before names | keep short"


def test_brief_lines_gates_proposed_tag_and_strips_tooltip_notes():
    matches = [
        {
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
            "term": "Lady",
            "translation": "Λαίδη",
            "type": "title",
            "gender": "feminine",
            "status": "proposed",
            "keep_original": 0,
            "note": "game keyword (tooltip Title_Lady) | a goddess: Κυρά | agent:a suggested: Κυρία",
            "sense": "a noblewoman's title",
        },
        {
            "term": "XP",
            "translation": "XP",
            "type": "mechanic",
            "gender": "",
            "status": "approved",
            "keep_original": 1,
            "note": "keep Latin",
            "sense": "",
        },
    ]

    default_lines = glossary.brief_lines(matches)
    assert all("[proposed]" not in line for line in default_lines)
    assert all("game keyword (tooltip" not in line for line in default_lines)
    assert all("suggested:" not in line for line in default_lines)
    attack = next(line for line in default_lines if line.startswith("- Attack Roll"))
    lady = next(line for line in default_lines if line.startswith("- Lady"))
    xp = next(line for line in default_lines if line.startswith("- XP"))
    assert attack == "- Attack Roll → Ρίψη Επίθεσης  (mechanic, feminine)"
    assert "a goddess: Κυρά" in lady and "only as a noblewoman's title" in lady
    assert xp == "- XP → XP  (mechanic) — keep Latin"

    status_lines = glossary.brief_lines(matches, include_status=True)
    attack_s = next(line for line in status_lines if line.startswith("- Attack Roll"))
    lady_s = next(line for line in status_lines if line.startswith("- Lady"))
    xp_s = next(line for line in status_lines if line.startswith("- XP"))
    assert "  [proposed]" in attack_s
    assert "  [proposed]" in lady_s
    assert "[proposed]" not in xp_s
    assert all("game keyword (tooltip" not in line for line in status_lines)


def test_glossary_submit_clears_bootstrap_note_but_preserves_genuine_note_and_clean_hints(project):
    project.conn.executemany(
        "INSERT INTO glossary(term, translation, type, status, note, freq, examples, origin) VALUES (?,?,?,?,?,?,?,?)",
        [
            ("Advantage", None, "mechanic", "candidate",
             "game keyword (tooltip Advantage); also written: Advantages", 12, '["Roll with Advantage."]', "bootstrap"),
            ("Blessing", "Ευλογία", "spell", "candidate",
             "genuine translator note", 10, '["Receive a Blessing."]', "human"),
            ("Absolute", "Απόλυτο", "organization", "proposed",
             "game keyword (tooltip Absolute)", 8, "[]", "bootstrap"),
        ],
    )
    info = tasks.claim(project, kind="glossary", agent="test")
    assert info is not None
    work = Path(info["path"]) / tasks.GLOSSARY_WORK
    text = work.read_text(encoding="utf-8")
    # Tooltip-only note must not leak or leave a trailing ' · ' separator in candidate hints
    assert "game keyword (tooltip" not in text
    assert "#   seen in 12 strings\n" in text
    assert "#   seen in 12 strings · " not in text
    assert "genuine translator note" in text

    out = []
    for line in text.splitlines():
        m = re.match(r"^(\d+)\| (.+)$", line)
        if m and m.group(2) == "Advantage":
            # Empty note submitted -> clears bootstrap tooltip note
            line = f"{m.group(1)}| Πλεονέκτημα | mechanic | neuter | | "
        elif m and m.group(2) == "Blessing":
            # Empty note submitted -> preserves genuine translator note
            line = f"{m.group(1)}| Ευλογία | spell | feminine | | "
        elif m:
            line = f"{m.group(1)}| -"
        out.append(line)
    work.write_text("\n".join(out) + "\n", encoding="utf-8")
    assert tasks.submit(project, info["id"])["ok"]

    rows = {r["term"]: dict(r) for r in project.conn.execute("SELECT * FROM glossary WHERE term IN ('Advantage', 'Blessing')")}
    assert rows["Advantage"]["status"] == "proposed"
    assert rows["Advantage"]["note"] == ""
    assert rows["Blessing"]["status"] == "proposed"
    assert rows["Blessing"]["note"] == "genuine translator note"

    # Legacy translate BRIEF.md still shows [proposed] (since BRIEF.md explicitly defines it)
    tr_info = tasks.claim(project, kind="translate", agent="test", unit_kind="dialogue", max_units=5)
    assert tr_info is not None
    brief_text = (Path(tr_info["path"]) / tasks.BRIEF).read_text(encoding="utf-8")
    assert "- Absolute →" in brief_text
    assert "[proposed]" in brief_text
    assert "game keyword (tooltip" not in brief_text


def test_at_sentence_start_matches_regex_across_edge_cases():
    legacy_re = re.compile(r"(^|[.!?…:;\"*(\[—–-])\s*$")
    samples = [
        "Karlach speaks.",
        "   \t\n\u00a0Karlach speaks.",
        "Hello. Karlach speaks.",
        "Hello!   Karlach speaks.",
        "Hello?\n\tKarlach speaks.",
        "Wait… Karlach!",
        "Note: Karlach; Shadowheart.",
        '"Karlach" (*Karlach*) [Karlach]',
        "Wait—Karlach, wait–Shadowheart, wait-Astarion.",
        "We met Karlach yesterday.",
        "Line one\nKarlach",
        "Line one.\nKarlach",
        "Comma, Karlach",
        "Apostrophe 'Karlach'",
        "Slash / Karlach",
        "Dash —   Karlach",
        "",
    ]
    for text in samples:
        for pos in range(len(text) + 1):
            assert glossary._at_sentence_start(text, pos) == bool(legacy_re.search(text[:pos])), (
                f"mismatch at pos={pos} in {text!r}"
            )


def test_matcher_find_tokens_matches_find():
    rows = [
        *ROWS,
        {"id": 5, "term": "Baldur's Gate", "translation": "Πύλη του Μπάλντουρ", "type": "location", "case_sensitive": 1},
        {"id": 6, "term": "魔法", "translation": "Μαγεία", "type": "mechanic", "case_sensitive": 0},
    ]
    m_ord = glossary.Matcher(rows, ORDINARY)
    m_plain = glossary.Matcher(rows)
    samples = [
        "Press Load to travel to Baldur’s Gate.",
        "You carry a heavy load on the Risen Road.",
        'Cast <LSTag Tooltip="X">Hold</LSTag> on Lady Shar.',
        "彼女は魔法を使った。",
        "",
    ]
    for text in samples:
        plain = glossary._plain(text)
        toks = glossary._TOKEN.findall(plain)
        norm_toks = [t.lower().replace("’", "'") for t in toks]
        assert m_plain.find_tokens(text, plain, toks, norm_toks) == m_plain.find(text)
        # With ordinary set and starts=None, find_tokens falls back cleanly to token offsets
        assert m_ord.find_tokens(text, plain, toks, norm_toks) == m_ord.find(text)


def test_bootstrap_skips_pass_2_when_no_candidate_names_and_uses_find_tokens(tmp_path, monkeypatch):
    from localie.core import db as core_db

    conn = core_db.connect(tmp_path / "empty_names.db")
    core_db.init(conn)
    try:
        rows = [
            (f"u{i}", f"h{i}", 'the goblin uses <LSTag Tooltip="Dash">dash</LSTag> here.', "dialogue", "new")
            for i in range(6)
        ]
        with core_db.Tx(conn):
            conn.executemany(
                "INSERT INTO units(uid, source_hash, source, kind, status) VALUES (?,?,?,?,?)",
                rows,
            )

        monkeypatch.setattr(glossary, "_BOOTSTRAP_BATCH_SIZE", 2)
        messages: list[str] = []
        find_calls = 0
        orig_find = glossary.Matcher.find

        def spy_find(self, text):
            nonlocal find_calls
            find_calls += 1
            return orig_find(self, text)

        monkeypatch.setattr(glossary.Matcher, "find", spy_find)

        res = glossary.bootstrap(conn, progress=messages.append, min_freq=3, seeds={"goblin": "creature"})
        assert find_calls == 0, "bootstrap should use Matcher.find_tokens without calling Matcher.find"
        assert not any("Counting usage" in msg for msg in messages), f"Pass 2 should be skipped: {messages}"
        assert res["keywords"] == 1
        terms = {r["term"]: r["freq"] for r in conn.execute("SELECT term, freq FROM glossary")}
        assert terms["dash"] == 6
        assert terms["goblin"] == 6
    finally:
        conn.close()


def test_bootstrap_streaming_batches_and_cancellation_leaves_glossary_unchanged(tmp_path, monkeypatch):
    from localie.core import db as core_db
    from localie.server import jobs

    conn = core_db.connect(tmp_path / "cancel.db")
    core_db.init(conn)
    try:
        units_data = [
            # Name rows + dialogue rows with sentence-initial ordinary words, proper nouns, interjections, tags, seeds
            ("n1", "hn1", "Emerald Grove", "name", "new"),
            ("n2", "hn2", "Emerald Grove", "name", "new"),
            ("d1", "hd1", "Walk into the Emerald Grove with Karlach.", "dialogue", "new"),
            ("d2", "hd2", "Karlach guards the Emerald Grove from a goblin.", "dialogue", "new"),
            ("d3", "hd3", "Heh, walk away from the Emerald Grove, Karlach!", "dialogue", "new"),
            ("d4", "hd4", "Heh, the goblin fears Karlach near the Emerald Grove.", "dialogue", "new"),
            ("d5", "hd5", "Heh, walk quietly past the goblin.", "dialogue", "new"),
            ("d6", "hd6", "Heh, walk faster toward Emerald Grove.", "dialogue", "new"),
            ("d7", "hd7", "Obsolete Emerald Grove mention.", "dialogue", "obsolete"),
            ("d8", "hd8", "Dev Emerald Grove mention.", "dev", "new"),
        ]
        with core_db.Tx(conn):
            conn.executemany(
                "INSERT INTO units(uid, source_hash, source, kind, status) VALUES (?,?,?,?,?)",
                units_data,
            )
            conn.execute(
                "INSERT INTO glossary(term, translation, status, freq, examples, origin) "
                "VALUES ('ExistingTerm', 'Υπάρχων', 'candidate', 5, '[]', 'bootstrap')"
            )

        monkeypatch.setattr(glossary, "_BOOTSTRAP_BATCH_SIZE", 2)

        def snapshot():
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT term, translation, status, freq, origin FROM glossary ORDER BY id"
                )
            ]

        before = snapshot()

        # Cancel between Pass 1 streamed batches
        pass1_calls = 0

        def cancel_in_pass1(msg: str) -> None:
            nonlocal pass1_calls
            pass1_calls += 1
            if pass1_calls == 3:  # initial + 2nd batch
                raise jobs.Cancelled()

        with pytest.raises(jobs.Cancelled):
            glossary.bootstrap(conn, progress=cancel_in_pass1, min_freq=3, seeds={"goblin": "creature"})
        assert snapshot() == before

        # Cancel between Pass 2 streamed batches
        pass2_batches = 0

        def cancel_in_pass2(msg: str) -> None:
            nonlocal pass2_batches
            if msg.startswith("Counting usage") and "strings" in msg:
                pass2_batches += 1
                if pass2_batches == 2:
                    raise jobs.Cancelled()

        with pytest.raises(jobs.Cancelled):
            glossary.bootstrap(conn, progress=cancel_in_pass2, min_freq=3, seeds={"goblin": "creature"})
        assert pass2_batches == 2
        assert snapshot() == before

        # Full run succeeds and discovers expected terms across small streamed batches
        progress_msgs: list[str] = []
        res = glossary.bootstrap(conn, progress=progress_msgs.append, min_freq=3, seeds={"goblin": "creature"})
        assert res["replaced_old"] == 1
        found = {r["term"]: dict(r) for r in conn.execute("SELECT term, freq, type FROM glossary")}
        assert "Emerald Grove" in found and found["Emerald Grove"]["freq"] == 5
        assert "Karlach" in found and found["Karlach"]["freq"] == 4
        assert "goblin" in found and found["goblin"]["freq"] == 3 and found["goblin"]["type"] == "creature"
        # Sentence-initial ordinary word ("Walk") and interjection ("Heh") are filtered out
        assert "Walk" not in found
        assert "Heh" not in found
        # Progress reported per batch in both Pass 1 and Pass 2
        assert sum(1 for m in progress_msgs if m.startswith("Scanning strings")) == 4
        assert sum(1 for m in progress_msgs if m.startswith("Counting usage") and "strings" in m) == 3
    finally:
        conn.close()


