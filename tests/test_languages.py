"""Tests for data-driven multi-script language profiles, QA, alignment, glossary, and GUI catalog."""
from __future__ import annotations

from localie.adapters import bg3
from localie.core import align, glossary, langs, markup, qa
from localie.formats import language as fmt_lang
from localie.server import app as server_app

P = bg3.PROTECTED


def issue_codes(src: str, tgt: str, lang_code: str, kind: str = "dialogue", **kw) -> set[tuple[str, str]]:
    lang = langs.get(lang_code)
    return {(i["level"], i["code"]) for i in markup.validate(src, tgt, bg3, lang, kind, **kw)}


def test_profile_resolution_and_aliases():
    for code in ("ar", "zh-hans", "zh-hant", "zh", "bg", "sr", "he", "th", "el", "ru", "uk", "ja", "ko"):
        prof = langs.get(code)
        assert prof.script is not None, f"{code} should have a script pattern"
        assert prof.stopwords, f"{code} should have stopwords"

    assert langs.get("zh").code == "zh-hans"
    assert langs.get("zh-hant").code == "zh-hant"
    assert langs.get("zh-tw").code == "zh-hant"
    assert langs.get("pt-br").code == "pt"
    assert langs.get("es-419").code == "es"
    # BCP-47 base-code fallback
    assert langs.get("fr-ca").code == "fr"
    assert langs.get("ar-sa").code == "ar"
    assert langs.get("de_AT").code == "de"

    for code in ("en", "fr", "de", "es", "it", "pt", "pl", "cs", "nl", "tr", "sv", "da", "no", "fi", "hu", "ro", "vi", "id"):
        prof = langs.get(code)
        assert prof.script is None, f"{code} should be Latin-script (script=None)"
        assert len(prof.stopwords) >= 20, f"{code} should have stopword table"

    # Unknown fallback and backward-compatible positional Language construction
    unknown = langs.get("xx-custom", "CustomLang")
    assert unknown.code == "xx-custom" and unknown.name == "CustomLang" and unknown.script is None
    assert unknown.question_marks == ("?",) and unknown.cased is True and unknown.expansion == 1.0
    manual = langs.Language("zz", "Zed", None)
    assert manual.stopwords == frozenset() and manual.expansion == 1.0


def test_formats_language_shares_profiles_and_detects_scripts():
    for code in ("fr", "de", "es", "it", "pt", "pl", "cs", "nl", "tr"):
        assert fmt_lang._STOPWORDS[code] == set(langs.get(code).stopwords)

    assert fmt_lang.detect(["افتح الباب وخذ المفتاح من الطاولة."]) == "ar"
    assert fmt_lang.detect(["打开门，从桌子上拿走金钥匙。"]) == "zh-hans"
    assert fmt_lang.detect(["ドアを開けてテーブルから金の鍵を取ってください。"]) == "ja"
    assert fmt_lang.detect(["Ouvrez la porte et prenez la clé sur la table."]) == "fr"
    assert fmt_lang.detect(["Öffne die Tür und nimm den Schlüssel vom Tisch."]) == "de"
    assert fmt_lang.detect(["Abre la puerta y toma la llave de la mesa."]) == "es"


def test_markup_flags_untranslated_and_half_translated_multiscript():
    src = "Open the door and take the key."

    # Arabic: fully untranslated and half-translated
    assert ("error", "untranslated") in issue_codes(src, src, "ar")
    assert ("error", "untranslated") in issue_codes(src, "افتح the door and take the key.", "ar")
    assert not any(c == "untranslated" for _, c in issue_codes(src, "افتح الباب وخذ المفتاح.", "ar"))

    # Simplified & Traditional Chinese: fully untranslated and half-translated
    assert ("error", "untranslated") in issue_codes(src, src, "zh-hans")
    assert ("error", "untranslated") in issue_codes(src, "打开 the door and take the key.", "zh-hans")
    assert not any(c == "untranslated" for _, c in issue_codes(src, "打开门，拿走钥匙。", "zh-hans"))
    assert ("error", "untranslated") in issue_codes(src, "打開 the door and take the key.", "zh-hant")

    # Bulgarian & Serbian
    assert ("error", "untranslated") in issue_codes(src, src, "bg")
    assert ("error", "untranslated") in issue_codes(src, src, "sr")

    # French, German, Spanish: fully untranslated and half-translated
    assert ("error", "untranslated") in issue_codes(src, src, "fr")
    assert ("error", "untranslated") in issue_codes(src, "Ouvrez the door and take the key.", "fr")
    assert not any(c == "untranslated" for _, c in issue_codes(src, "Ouvrez la porte et prenez la clé.", "fr"))
    assert ("error", "untranslated") in issue_codes(src, "Öffne the door and take the key.", "de")
    assert ("error", "untranslated") in issue_codes(src, "Abre the door and take the key.", "es")


def test_markup_latin_guardrails_short_names_and_keep_original():
    # Two words or fewer are not flagged as untranslated for Latin-script targets
    assert not any(c == "untranslated" for _, c in issue_codes("Start game", "Start game", "fr"))
    assert not any(c == "untranslated" for _, c in issue_codes("OK", "OK", "de"))

    # Proper names only are not flagged
    assert not any(c == "untranslated" for _, c in issue_codes("Baldur's Gate: Astarion, Gale", "Baldur's Gate: Astarion, Gale", "fr"))

    # Glossary keep-original terms are skipped
    src = "Go to the Tavern of the Moon now."
    tgt = "Allez à la Tavern of the Moon maintenant."
    assert not any(c == "untranslated" for _, c in issue_codes(src, tgt, "fr", allow_latin={"Tavern of the Moon"}))


def test_markup_latin_validation_context_allowlist_and_parity():
    vocab = {"out", "of", "bounds", "continue", "save", "game", "load", "quit", "attack", "menu", "pause"}
    allow = {"out of bounds", "Tavern of the Moon"}

    # 2-letter token "of" stays in ctx.allowed_latin and prevents false untranslated errors
    for code in ("fr", "de", "es"):
        lang = langs.get(code)
        ctx = markup.context(bg3, lang, allow_latin=allow, vocab=vocab)
        assert "of" in ctx.allowed_latin
        assert ctx.src_only and ctx.tgt_only
        issues = markup.validate("out of bounds", "out of bounds", bg3, lang, "ui", ctx=ctx)
        assert not any(i["code"] == "untranslated" for i in issues), (code, issues)

    latin_profiles = [p for p in langs.all_profiles().values() if p.script is None and p.code != "en"]
    assert len(latin_profiles) == 17

    cases = [
        ("out of bounds", "out of bounds", "ui"),
        ("Go to the Tavern of the Moon now.", "Allez à la Tavern of the Moon maintenant.", "dialogue"),
        ("Continue", "Continue", "ui"),
        ("Save Game", "Save Game", "ui"),
        ("Go back", "Go back", "ui"),
        ("Not now", "Not now", "dialogue"),
        ("Take all", "Take all", "ui"),
        ("OK", "OK", "ui"),
        ("Baldur's Gate: Astarion, Gale", "Baldur's Gate: Astarion, Gale", "dialogue"),
        ("Continue", "Continue", "name"),
        ("<i>Continue</i>", "<i>Continue</i>", "dialogue"),
    ]
    for lang in latin_profiles:
        ctx = markup.context(bg3, lang, allow_latin=allow, vocab=vocab)
        # Keep-original term with 2-letter word passes cleanly on all 17 Latin-script profiles
        oob_issues = markup.validate("out of bounds", "out of bounds", bg3, lang, "ui", ctx=ctx)
        assert not any(i["code"] == "untranslated" for i in oob_issues), (lang.code, oob_issues)
        # ValidationContext (allow_latin=None) matches direct allow_latin identically
        for src, tgt, kind in cases:
            direct = markup.validate(src, tgt, bg3, lang, kind, allow_latin=allow, vocab=vocab)
            with_ctx = markup.validate(src, tgt, bg3, lang, kind, ctx=ctx)
            assert with_ctx == direct, (lang.code, src, tgt, kind)


def test_markup_latin_tiered_short_string_checks():
    vocab = {"continue", "save", "game", "load", "quit", "attack", "menu", "pause", "ok"}

    for code in ("fr", "de", "es"):
        lang = langs.get(code)
        ctx = markup.context(bg3, lang, vocab=vocab)

        # 1-word and 2-word English UI labels -> WARNING kept (non-blocking)
        for label in ("Continue", "Save Game", "Load Game", "Quit", "Attack"):
            direct = {(i["level"], i["code"]) for i in markup.validate(label, label, bg3, lang, "ui", vocab=vocab)}
            with_ctx = {(i["level"], i["code"]) for i in markup.validate(label, label, bg3, lang, "ui", ctx=ctx)}
            assert direct == with_ctx
            assert ("warning", "kept") in direct, (code, label, direct)
            assert not any(lvl == "error" for lvl, _ in direct), (code, label, direct)

        # 2-word phrases with English-only stopwords -> ERROR untranslated
        for phrase in ("Go back", "Not now", "Take all"):
            direct = {(i["level"], i["code"]) for i in markup.validate(phrase, phrase, bg3, lang, "ui", vocab=vocab)}
            with_ctx = {(i["level"], i["code"]) for i in markup.validate(phrase, phrase, bg3, lang, "ui", ctx=ctx)}
            assert direct == with_ctx
            assert ("error", "untranslated") in direct, (code, phrase, direct)

        # Cognates never raise blocking errors
        for cognate in ("OK", "Menu", "Pause"):
            issues = markup.validate(cognate, cognate, bg3, lang, "ui", ctx=ctx)
            assert not markup.has_errors(issues), (code, cognate, issues)

        # Acronyms, proper nouns, kind=="name", italic, and allowlisted short strings produce no untranslated/kept
        for src, kind in (
            ("OK", "ui"),
            ("HUD", "ui"),
            ("Astarion", "dialogue"),
            ("Baldur's Gate: Astarion, Gale", "dialogue"),
            ("Continue", "name"),
            ("Go back", "name"),
            ("<i>Continue</i>", "dialogue"),
        ):
            issues = markup.validate(src, src, bg3, lang, kind, ctx=ctx)
            assert not any(i["code"] in ("untranslated", "kept") for i in issues), (code, src, kind, issues)

        ctx_allow = markup.context(bg3, lang, allow_latin={"Continue"}, vocab=vocab)
        assert not any(
            i["code"] in ("untranslated", "kept")
            for i in markup.validate("Continue", "Continue", bg3, lang, "ui", ctx=ctx_allow)
        )

        # Translated short strings pass cleanly
        assert not any(
            i["code"] in ("untranslated", "kept")
            for i in markup.validate("Continue", "Continuer", bg3, lang, "ui", ctx=ctx)
        )


def test_markup_length_scales_with_expansion_for_cjk():
    src = "Open the heavy wooden door and take the golden key from the table."
    ja_tgt = "重い木のドアを開けて、机から金の鍵を取って。"
    zh_tgt = "打开沉重的木门，从桌子上拿走金钥匙。"
    assert not any(c == "length" for _, c in issue_codes(src, ja_tgt, "ja"))
    assert not any(c == "length" for _, c in issue_codes(src, zh_tgt, "zh-hans"))
    # Severely truncated Japanese translation still triggers length warning
    assert ("warning", "length") in issue_codes(src, "鍵。", "ja")


def test_align_signature_arabic_and_cjk_punctuation_and_uncased():
    ar = langs.get("ar")
    s_ar = align.signature("من أنت؟ سألتك سؤالاً. أجب!", P, lang=ar)
    assert s_ar.q == 1 and s_ar.sents >= 1 and s_ar.ex == 1 and s_ar.end == "!" and s_ar.caps == 0

    s_ar_q = align.signature("هل أنت هنا؟", P, lang=ar)
    assert s_ar_q.end == "?" and s_ar_q.q == 1

    ja = langs.get("ja")
    s_ja = align.signature("誰ですか？答えなさい。", P, lang=ja)
    assert s_ja.q == 1 and s_ja.sents >= 1 and s_ja.end == "." and s_ja.caps == 0

    s_ja_ex = align.signature("止まれ！今すぐ動くな！", P, lang=ja)
    assert s_ja_ex.ex == 2 and s_ja_ex.sents >= 1 and s_ja_ex.end == "!"

    # Uncased script omits capitalized-name signals even if Latin names appear
    s_ja_name = align.signature("やあ、AstarionとGaleが来た。", P, lang=ja)
    assert s_ja_name.caps == 0

    # Existing signature call without lang remains backward-compatible
    s_el = align.signature("Ποιος είσαι; Απάντα!", P, greek_q=True, stems=True)
    assert s_el.q == 1 and s_el.sents == 1 and s_el.ex == 1


def test_glossary_check_terms_uses_profile_stopwords():
    fr = langs.get("fr")
    rows = [{"id": 1, "term": "Sword of Heroes", "translation": "Épée pour les héros", "case_sensitive": 1}]
    m = glossary.Matcher(rows)
    hits = m.find("Find the Sword of Heroes.")
    assert hits
    # "pour" and "les" are French stopwords (>=3 chars) and skipped; "Épée" and "héros" match
    assert not glossary.check_terms("Trouve l'épée des héros.", hits, fr)
    assert glossary.check_terms("Trouve le bouclier des ombres.", hits, fr)


def test_qa_script_label_is_script_neutral():
    assert "greek" not in qa.CODES["script"].lower()


def test_gui_target_languages_includes_major_profiles():
    codes = {code for code, _ in server_app.TARGET_LANGUAGES}
    assert server_app.TARGET_LANGUAGES[0][0] == "el"
    for expected in ("el", "fr", "de", "es", "it", "pt", "pl", "ar", "zh-hans", "zh-hant", "ja", "ko", "ru", "bg", "sr"):
        assert expected in codes, f"{expected} missing from TARGET_LANGUAGES"
