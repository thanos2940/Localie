"""Validation rules for Greek translations of BG3 strings."""
from localie.adapters import bg3
from localie.core import glossary, langs, markup, tasks

EL = langs.get("el")


def codes(src, tgt, kind="dialogue", **kw):
    return {(i["level"], i["code"]) for i in markup.validate(src, tgt, bg3, EL, kind, **kw)}


def test_markup_must_match():
    src = 'Attackers have <LSTag Tooltip="Disadvantage">Disadvantage</LSTag>.'
    assert ("error", "markup") in codes(src, "Οι επιτιθέμενοι έχουν Μειονέκτημα.")
    assert not codes(src, 'Οι επιτιθέμενοι έχουν <LSTag Tooltip="Disadvantage">Μειονέκτημα</LSTag>.')
    assert ("error", "markup") in codes("Deal [1] damage.", "Προκαλεί ζημιά.")


def test_tag_order_and_empty_tag():
    src = "<i>Leave.</i>"
    assert ("error", "markup") in codes(src, "</i>Φύγε.<i>")
    assert ("error", "markup") in codes('A <LSTag Tooltip="X">b</LSTag>', 'Α <LSTag Tooltip="X"> </LSTag>')


def test_untranslated_and_copied_words():
    assert ("error", "untranslated") in codes("Talk to her.", "Talk to her.")
    assert ("error", "untranslated") in codes("Talk to the guard.", "Μίλα στον guard.")       # English word left in
    assert ("warning", "latin") in codes("Talk to Astarion.", "Μίλα στον Astarion.")         # a name: review it
    assert not codes("Talk to Astarion.", "Μίλα στον Astarion.", allow_latin={"Astarion"})
    assert ("warning", "latin") in codes("Talk to him.", "Μίλα του, okay.")
    # words the original puts in italics (other languages, incantations) may stay as they are
    assert not codes("Does she belong to the <i>Nordiland worgata</i> family?",
                     "Ανήκει στην οικογένεια <i>Nordiland worgata</i>;")


def test_unchanged_lines_that_are_not_english_are_kept():
    for s in ["Ctrl", "Numpad Enter", "<i>Vis medicatrix...</i>", "<i>Te occludo oculos!</i>"]:
        assert not any(lvl == "error" for lvl, _ in codes(s, s)), s
    for s in ["Go away", "Smells like death in here."]:
        assert ("error", "untranslated") in codes(s, s), s
    updates = {1: {"text": "Ctrl"}, 2: {"text": "Go away"}}
    assert tasks.mark_kept(updates, {1: "Ctrl", 2: "Go away"}, bg3) == 1
    assert updates == {1: {"text": "="}, 2: {"text": "Go away"}}


def test_greek_punctuation_and_newlines():
    assert ("warning", "punctuation") in codes("Who are you?", "Ποιος είσαι?")
    assert not codes("Who are you?", "Ποιος είσαι;")
    assert ("error", "newlines") in codes("One\nTwo", "Ένα Δύο")


def test_mixed_alphabets_in_a_word_are_errors():
    assert ("error", "script") in codes("Lae'zel went to find a Crèche.", "Η Λάεζελ πήγε να βρει μια κρεèche.")
    assert ("error", "script") in codes("Greenskins!", "Πρασινομoύρηδες!")          # a Latin 'o' inside
    assert not any(c == "script" for _, c in codes("Your Larian Account", "Ο Λογαριασμός σας στη Larian"))


def test_game_variables_are_protected():
    src = "Call me [GEN_PlayerName_c11eee1e-7815-6143-7233-f2427799fa53]. We best make haste."
    assert ("error", "markup") in codes(src, "Λέγε με. Πρέπει να βιαστούμε.")
    assert not codes(src, "Λέγε με [GEN_PlayerName_c11eee1e-7815-6143-7233-f2427799fa53]. Πρέπει να βιαστούμε.")


def test_classify_real_bg3_strings():
    dev = ["Effort v4", "Dying Burning<br>v4", "Hurt Critical<br>var 4", "Vita, Mortis, Careo<br>(VeryFastSpeed)<br>v2",
           "PanelSelect Open Inventory", "Weight_Small", "VO_SFX: The goblin bends over", "Mouse X2",
           "| MoveTo Combat <br>NarrativeArch_Start v5 |", "%%% Empty", "[DRUID][RANGER]"]
    real = {
        '<LSTag Tooltip="MovementSpeed">Movement Speed</LSTag>: [1]/[2]': "rules",
        "Failed to save game - ErrorCode(s):<br>[1]": "rules",
        "<br>From [1]: [2][3]": "rules",
        "Call me [GEN_PlayerName_c11e]. We best make haste.": "dialogue",
        "<i>OhpraisetheThree.</i> So, I will speak freely.": "dialogue",
        'When a melee attack misses you, the attacker is sent <LSTag Type="Status" Tooltip="MAG_ATTACK_DEBUFF">Reeling</LSTag>.': "rules",
        "Everburn Blade": "name",
        "*You feel the tadpole squirm behind your eyes.*": "narration",
    }
    for s in dev:
        assert bg3.classify(s) == "dev", s
    for s, kind in real.items():
        assert bg3.classify(s) == kind, s


def test_work_file_round_trip():
    text = "a\\b\nc\td"
    assert tasks.unescape(tasks.escape(text)) == text
    entries, problems = tasks.parse_work("# note\n1| Γεια\\nσου\n1.f| Γεια σου, φίλη\nstray line\n2| =\n")
    assert entries[1] == {"text": "Γεια\nσου", "f": "Γεια σου, φίλη"}
    assert entries[2]["text"] == "="
    assert problems and "N|" in problems[0]


def test_glossary_check_handles_declension():
    rows = [{"id": 1, "term": "Gauntlet of Shar", "translation": "Δοκιμασία της Σαρ", "case_sensitive": 1}]
    m = glossary.Matcher(rows)
    hits = m.find("Ask about the Gauntlet of Shar.")
    assert hits
    assert not glossary.check_terms("Ρώτα για τη Δοκιμασία της Σαρ.", hits, EL)
    assert not glossary.check_terms("Μέσα στη Δοκιμασίας της Σαρ.", hits, EL)  # genitive
    assert glossary.check_terms("Ρώτα για το Γάντι της Σαρ.", hits, EL)
    assert not m.find("ask about the gauntlet of shar")  # proper name: case-sensitive


def test_max_length_pct_override_and_fallback():
    src = "Hello brave traveler"  # 20 chars
    tgt = "Γεια σου γενναίε ταξιδιώτη του κόσμου"  # 37 chars (185%)
    # Fallback omits max_length_pct: 2.8 * 20 + 15 = 71 -> no warning
    assert ("warning", "length") not in codes(src, tgt)
    # With max_length_pct=150 (limit 30): warns
    issues = markup.validate(src, tgt, bg3, EL, "dialogue", max_length_pct=150)
    length_issues = [i for i in issues if i["code"] == "length"]
    assert len(length_issues) == 1
    assert "autofix" not in length_issues[0]
    # With max_length_pct=200 (limit 40): no warning
    assert ("warning", "length") not in codes(src, tgt, max_length_pct=200)
    # Zero plain-character source avoids division by zero
    assert markup.max_chars("<br>", bg3, 150) == (0, 0)
    assert not codes("<br>", "<br>", max_length_pct=150)


def test_autofix_punctuation_whitespace_and_asterisks():
    # Punctuation autofix
    issues = markup.validate("Who are you?", "Ποιος είσαι?", bg3, EL)
    punc = next(i for i in issues if i["code"] == "punctuation")
    assert punc["autofix"]["target"] == "Ποιος είσαι;"

    # Whitespace autofix (repeated & trailing)
    issues = markup.validate("Go now.", "Φύγε  τώρα. ", bg3, EL)
    ws = next(i for i in issues if i["code"] == "whitespace")
    assert ws["autofix"]["target"] == "Φύγε τώρα."
    # Intentional trailing space in source is preserved
    assert ("warning", "whitespace") not in codes("Go now. ", "Φύγε τώρα. ")

    # Asterisks autofix
    issues = markup.validate("*You feel a chill.*", "Νιώθεις ένα ρίγος.", bg3, EL)
    ast = next(i for i in issues if i["code"] == "asterisks")
    assert ast["autofix"]["target"] == "*Νιώθεις ένα ρίγος.*"

    # Sequential application of overlapping fixes clears all warnings
    src = "*Who are you?*"
    cur = "Ποιος  είσαι? "
    for _ in range(5):
        cur_issues = markup.validate(src, cur, bg3, EL)
        fixable = [i for i in cur_issues if "autofix" in i]
        if not fixable:
            break
        cur = fixable[0]["autofix"]["target"]
    assert cur == "*Ποιος είσαι;*"
    assert not markup.validate(src, cur, bg3, EL)


def test_autofix_preserves_protected_tokens():
    src = 'Ask about <LSTag Tooltip="What?  Here">the relic</LSTag> [1]?'
    tgt = 'Ρώτα για <LSTag Tooltip="What?  Here">το  κειμήλιο</LSTag> [1]? '
    issues = markup.validate(src, tgt, bg3, EL)
    punc = next(i for i in issues if i["code"] == "punctuation")
    assert '<LSTag Tooltip="What?  Here">' in punc["autofix"]["target"]
    assert punc["autofix"]["target"].endswith("[1]; ")
    ws = next(i for i in issues if i["code"] == "whitespace")
    assert '<LSTag Tooltip="What?  Here">' in ws["autofix"]["target"]
    assert ">το κειμήλιο<" in ws["autofix"]["target"]
    assert not ws["autofix"]["target"].endswith(" ")

