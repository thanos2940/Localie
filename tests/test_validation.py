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
