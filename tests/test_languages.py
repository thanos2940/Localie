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


def test_combining_marks_class_covers_unicode_mn_and_mc():
    import re
    import unicodedata

    mark_re = re.compile(f"[{langs._COMBINING_MARKS}]")
    for cp in range(0x110000):
        ch = chr(cp)
        cat = unicodedata.category(ch)
        if cat in ("Mn", "Mc"):
            assert mark_re.fullmatch(ch), f"Missing {cat} mark U+{cp:04X}"
        elif cat != "Cn":
            assert not mark_re.fullmatch(ch), f"Unexpected {cat} char U+{cp:04X}"


def test_words_preserves_combining_marks_and_existing_scripts():
    # Thai (Mn vowels/tone marks), vocalized Arabic (harakat), vocalized Hebrew (niqqud), NFD Latin
    assert langs.words("ผู้กล้า") == ["ผู้กล้า"]
    assert langs.words("สวัสดี") == ["สวัสดี"]
    assert langs.words("مَرْحَبًا") == ["مَرْحَبًا"]
    assert langs.words("الشَّجَاعَة") == ["الشَّجَاعَة"]
    assert langs.words("שָׁלוֹם") == ["שָׁלוֹם"]
    assert langs.words("cafe\u0301") == ["cafe\u0301"]
    # Spacing combining marks (Mc), e.g. Devanagari vowel signs
    assert langs.words("हिन्दी का") == ["हिन्दी", "का"]
    # Contractions, apostrophes, hyphenated identifiers, Greek, Cyrillic, NFC Latin unchanged
    assert langs.words("don't l’épée Lae'zel") == ["don't", "l’épée", "Lae'zel"]
    assert langs.words("Shadow-Cursed foo_bar") == ["Shadow", "Cursed", "foo", "bar"]
    assert langs.words("Δοκιμασία Привет Crèche") == ["Δοκιμασία", "Привет", "Crèche"]


def test_glossary_check_terms_with_combining_marks():
    th = langs.get("th")
    ar = langs.get("ar")
    he = langs.get("he")

    # Missing Thai, vocalized Arabic, and vocalized Hebrew terms must emit warnings (no silent skips)
    assert glossary.check_terms("ข้อความอื่น", [{"term": "Hero", "translation": "ผู้กล้า"}], th)
    assert not glossary.check_terms("พบผู้กล้าแล้ว", [{"term": "Hero", "translation": "ผู้กล้า"}], th)
    assert glossary.check_terms("ข้อความอื่น", [{"term": "Hello", "translation": "สวัสดี"}], th)
    assert not glossary.check_terms("สวัสดีทุกคน", [{"term": "Hello", "translation": "สวัสดี"}], th)
    assert glossary.check_terms("نص مختلف تماما", [{"term": "Hello", "translation": "مَرْحَبًا"}], ar)
    assert not glossary.check_terms("مَرْحَبًا بك", [{"term": "Hello", "translation": "مَرْحَبًا"}], ar)
    assert glossary.check_terms("טקסט אחר לגמרי", [{"term": "Peace", "translation": "שָׁלוֹם"}], he)
    assert not glossary.check_terms("שָׁלוֹם לכולם", [{"term": "Peace", "translation": "שָׁלוֹם"}], he)

    # Unrelated Arabic prefix collision must not occur
    assert glossary.check_terms("الشمس", [{"term": "Courage", "translation": "الشَّجَاعَة"}], ar)
    # Unvocalized glossary term matches vocalized inflected target
    assert not glossary.check_terms("أَظْهَرَ شَجَاعَتَهُمْ", [{"term": "Courage", "translation": "شجاعة"}], ar)

    # NFD Latin glossary term matches NFC target and flags missing target
    fr = langs.get("fr")
    assert not glossary.check_terms("Le café est prêt.", [{"term": "Coffee", "translation": "cafe\u0301"}], fr)
    assert glossary.check_terms("Le thé est prêt.", [{"term": "Coffee", "translation": "cafe\u0301"}], fr)


def test_is_prose_with_vocalized_and_decomposed_words():
    # Vocalized Arabic & Hebrew single-word utterances match their unvocalized forms
    assert langs.is_prose("مَرْحَبًا!") is True
    assert langs.is_prose("مرحبا!") is True
    assert langs.is_prose("שָׁלוֹם!") is True
    assert langs.is_prose("שלום!") is True
    # Decomposed Latin spoken word accepted; uppercase constant and 1-base-letter rejected
    assert langs.is_prose("Cafe\u0301!") is True
    assert langs.is_prose("E\u0301coute!") is True
    assert langs.is_prose("CAFE\u0301!") is False
    assert langs.is_prose("cA\u0301fe!") is False
    assert langs.is_prose("a\u0301!") is False
    # Existing Greek, Cyrillic, and Latin cases
    assert langs.is_prose("Περίμενε!") is True
    assert langs.is_prose("Подожди!") is True
    assert langs.is_prose("ERROR!") is False


def test_mixed_script_words_preserves_combining_marks():
    ar = langs.get("ar")
    th = langs.get("th")
    he = langs.get("he")
    el = langs.get("el")
    ru = langs.get("ru")

    assert langs.mixed_script_words("الشَّجَاعَةtest", ar) == ["الشَّجَاعَةtest"]
    assert langs.mixed_script_words("testالشَّجَاعَة", ar) == ["testالشَّجَاعَة"]
    assert langs.mixed_script_words("مَرْحَبَtest", ar) == ["مَرْحَبَtest"]
    assert langs.mixed_script_words("الشَّجَاعَة test", ar) == []

    assert langs.mixed_script_words("ผู้กล้าtest", th) == ["ผู้กล้าtest"]
    assert langs.mixed_script_words("testผู้กล้า", th) == ["testผู้กล้า"]
    assert langs.mixed_script_words("ผู้กล้า test", th) == []

    assert langs.mixed_script_words("שָׁלוֹםtest", he) == ["שָׁלוֹםtest"]
    assert langs.mixed_script_words("testשָׁלוֹם", he) == ["testשָׁלוֹם"]

    # Boundary-adjacent, trailing, and leading combining marks on Greek/Cyrillic + NFD Latin
    assert langs.mixed_script_words("cafe\u0301κρε", el) == ["cafe\u0301κρε"]
    assert langs.mixed_script_words("κρεcafe\u0301", el) == ["κρεcafe\u0301"]
    assert langs.mixed_script_words(" \u0301κρεtest", el) == ["\u0301κρεtest"]
    assert langs.mixed_script_words("κρεèche", el) == ["κρεèche"]
    assert langs.mixed_script_words("Привeт", ru) == ["Привeт"]

    # Cached re.Pattern identity preserved and markup.validate reports full token
    assert langs.mixed_script_pattern(el) is langs.mixed_script_pattern(el)
    issues = markup.validate("Courage", "الشَّجَاعَةtest", bg3, ar)
    script_issues = [i["msg"] for i in issues if i["code"] == "script"]
    assert script_issues and "الشَّجَاعَةtest" in script_issues[0]
    th_issues = markup.validate("Hero", "ผู้กล้าtest", bg3, th)
    th_script = [i["msg"] for i in th_issues if i["code"] == "script"]
    assert th_script and "ผู้กล้าtest" in th_script[0]


def test_profile_suffixes_folded_and_punctuation_checks_valid():
    import json
    import re
    from pathlib import Path

    data_dir = Path(__file__).resolve().parents[1] / "localie" / "lang" / "data"
    profiles = langs.all_profiles()
    assert len(profiles) == 30

    for path in sorted(data_dir.glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        prof = profiles[raw["code"].lower()]
        for raw_suf in raw.get("suffixes", ()):
            assert langs.fold(raw_suf) in prof.suffixes, (prof.code, raw_suf)
        for suf in prof.suffixes:
            assert suf == langs.fold(suf), f"{prof.code}: suffix {suf!r} is not folded"
        for pat, msg in prof.punctuation_checks:
            assert isinstance(pat, re.Pattern), (prof.code, pat)
            assert isinstance(msg, str) and msg.strip(), (prof.code, msg)

    assert langs.GREEK_SUFFIXES == langs.get("el").suffixes
    assert "punctuation" not in qa.RETRANSLATE

    # Script-anchored punctuation checks must never match ASCII-only UI strings or numeric commas
    ascii_samples = ("OK?", "What?", "1,000", "Continue", "Save, Load")
    for code in ("ar", "ja", "zh-hans", "zh-hant", "es", "fr"):
        prof = langs.get(code)
        assert prof.punctuation_checks, f"{code} should define punctuation_checks"
        for sample in ascii_samples:
            for pat, _ in prof.punctuation_checks:
                assert not pat.search(sample), (code, sample, pat.pattern)


def test_stem_and_glossary_handle_folded_and_manual_suffixes():
    # Folded suffixes strip cleanly across Portuguese, Korean, Czech, Hungarian, and Polish
    assert langs.stem("curação", langs.get("pt")) == "cur"
    assert langs.stem("curações", langs.get("pt")) == "cur"
    assert langs.stem("마법사에게", langs.get("ko")) == langs.fold("마법사")
    assert langs.stem("hrdinách", langs.get("cs")) == "hrdin"
    assert langs.stem("városnál", langs.get("hu")) == "varos"
    assert langs.stem("magów", langs.get("pl")) == "mag"

    cases = [
        ("pt", "Healing", "Curação", "Ele precisa de curações agora.", "Ele precisa de poções agora."),
        ("ko", "Wizard", "마법사는", "마법사에게 말을 걸어라.", "전사에게 말을 걸어라."),
        ("cs", "Great", "Velkého", "Viděli jsme velkými očima.", "Viděli jsme malými očima."),
        ("hu", "City", "Városból", "A városnál találkozunk.", "A falunál találkozunk."),
        ("pl", "Magic", "Magią", "Znamy wielu magów.", "Znamy wielu rycerzy."),
    ]
    for code, term, tr, good, bad in cases:
        lang = langs.get(code)
        rows = [{"term": term, "translation": tr}]
        assert not glossary.check_terms(good, rows, lang), (code, tr, good)
        assert glossary.check_terms(bad, rows, lang), (code, tr, bad)

    # Manually constructed Language with NFC suffixes still stems and matches glossary terms
    manual = langs.Language("zz", "Zed", None, suffixes=("ação", "ações", "에게", "는"))
    assert langs.stem("curação", manual) == "cur"
    assert langs.stem("curações", manual) == "cur"
    assert langs.stem("마법사에게", manual) == langs.fold("마법사")
    assert not glossary.check_terms("curações", [{"term": "Healing", "translation": "Curação"}], manual)
    assert glossary.check_terms("poções", [{"term": "Healing", "translation": "Curação"}], manual)


def test_korean_mixed_script_latin_suffix_exemption_and_guardrails():
    ko = langs.get("ko")
    el = langs.get("el")
    assert ko.allow_latin_suffixes is True
    assert el.allow_latin_suffixes is False

    ctx_ko = markup.context(bg3, ko)
    ctx_ko_allow = markup.context(bg3, ko, allow_latin={"iOS"})
    ctx_el = markup.context(bg3, el)

    # Valid Korean Latin-plus-particle tokens pass both direct and ValidationContext paths
    for src, tgt in (
        ("HP is low.", "HP가 부족합니다."),
        ("Restored MP.", "MP를 회복했다."),
        ("Talk to the NPC.", "NPC에게 말을 걸어라."),
        ("Talk to Gale.", "Gale에게 말을 걸어라."),
    ):
        assert langs.mixed_script_words(tgt, ko) == []
        direct = markup.validate(src, tgt, bg3, ko)
        with_ctx = markup.validate(src, tgt, bg3, ko, ctx=ctx_ko)
        assert not any(i["code"] == "script" for i in direct), (tgt, direct)
        assert not any(i["code"] == "script" for i in with_ctx), (tgt, with_ctx)

    # allow_latin term + Korean particle passes both direct and ValidationContext paths
    assert langs.mixed_script_words("iOS에서 실행된다.", ko, allow_latin={"iOS"}) == []
    assert langs.mixed_script_words("iOS에서 실행된다.", ko) == ["iOS에서"]
    direct_ios = markup.validate("Runs on iOS.", "iOS에서 실행된다.", bg3, ko, allow_latin={"iOS"})
    ctx_ios = markup.validate("Runs on iOS.", "iOS에서 실행된다.", bg3, ko, ctx=ctx_ko_allow)
    assert not any(i["code"] == "script" for i in direct_ios)
    assert not any(i["code"] == "script" for i in ctx_ios)

    # True mixed-script defects remain blocking errors in Korean and Greek
    for bad_tgt in ("길드HP가 부족합니다.", "HP회복이 필요하다.", "test가 부족합니다.", "HP가A 부족합니다."):
        assert langs.mixed_script_words(bad_tgt, ko), bad_tgt
        direct = {(i["level"], i["code"]) for i in markup.validate("HP is low.", bad_tgt, bg3, ko)}
        with_ctx = {(i["level"], i["code"]) for i in markup.validate("HP is low.", bad_tgt, bg3, ko, ctx=ctx_ko)}
        assert ("error", "script") in direct, (bad_tgt, direct)
        assert ("error", "script") in with_ctx, (bad_tgt, with_ctx)

    el_direct = {(i["level"], i["code"]) for i in markup.validate("Creche", "κρεèche", bg3, el)}
    el_ctx = {(i["level"], i["code"]) for i in markup.validate("Creche", "κρεèche", bg3, el, ctx=ctx_el)}
    assert ("error", "script") in el_direct
    assert ("error", "script") in el_ctx


def test_punctuation_checks_multiscript_latin_and_kept_as_is():
    # Wrong-script ASCII punctuation triggers warning (never error)
    warn_cases = [
        ("ar", "Who are you?", "هل أنت هنا?"),
        ("ar", "Open the door, take the key.", "افتح الباب, وخذ المفتاح."),
        ("ja", "Who are you?", "誰ですか?"),
        ("ja", "Open the door, take the key.", "ドアを開けて, 鍵を取って。"),
        ("zh-hans", "Who are you?", "你是谁?"),
        ("zh-hans", "Open the door, take the key.", "打开门, 拿走钥匙。"),
        ("zh-hant", "Who are you?", "你是誰?"),
        ("zh-hant", "Open the door, take the key.", "打開門, 拿走鑰匙。"),
        ("es", "Who are you?", "Quién eres?"),
        ("fr", "Where are you going?", "Où allez-vous?"),
        ("fr", "Stop!", "Arrêtez!"),
    ]
    for code, src, tgt in warn_cases:
        codes = issue_codes(src, tgt, code)
        assert ("warning", "punctuation") in codes, (code, tgt, codes)
        assert ("error", "punctuation") not in codes

    # Proper target-script punctuation and numeric commas do not trigger punctuation warnings
    clean_cases = [
        ("ar", "Who are you?", "هل أنت هنا؟"),
        ("ar", "Open the door, take the key.", "افتح الباب، وخذ المفتاح."),
        ("ar", "1,000 gold.", "1,000 قطعة ذهبية."),
        ("ja", "Who are you?", "誰ですか？"),
        ("ja", "Open the door, take the key.", "ドアを開けて、鍵を取って。"),
        ("ja", "1,000 gold.", "1,000ゴールド。"),
        ("zh-hans", "Who are you?", "你是谁？"),
        ("zh-hans", "Open the door, take the key.", "打开门，拿走钥匙。"),
        ("zh-hans", "1,000 gold.", "1,000金币。"),
        ("zh-hant", "Who are you?", "你是誰？"),
        ("zh-hant", "1,000 gold.", "1,000金幣。"),
        ("es", "Who are you?", "¿Quién eres?"),
        ("fr", "Where are you going?", "Où allez-vous ?"),
        ("fr", "Stop!", "Arrêtez !"),
    ]
    for code, src, tgt in clean_cases:
        codes = issue_codes(src, tgt, code)
        assert not any(c == "punctuation" for _, c in codes), (code, tgt, codes)

    # kept_as_is strings skip punctuation_checks even in Greek / Arabic / CJK
    for code in ("el", "ar", "ja", "zh-hans", "zh-hant", "es", "fr"):
        for kept in ("OK?", "1,000", "CTRL+?"):
            codes = issue_codes(kept, kept, code, kind="ui")
            assert not any(c == "punctuation" for _, c in codes), (code, kept, codes)


def test_rtl_script_ranges_are_letter_only_and_allow_latin_next_to_punctuation():
    import unicodedata

    ar = langs.get("ar")
    he = langs.get("he")

    # Both ar.json and he.json script patterns must match zero non-letter Unicode codepoints
    for lang in (ar, he):
        assert lang.script is not None
        non_letters = [
            f"U+{cp:04X}"
            for cp in range(0x110000)
            if lang.script.fullmatch(chr(cp)) and not unicodedata.category(chr(cp)).startswith("L")
        ]
        assert non_letters == [], (lang.code, non_letters[:10])

    # Punctuation, digits, diacritics, and BiDi marks alone must not satisfy has_target_script
    assert langs.has_target_script("Open the door؟", ar) is False
    assert langs.has_target_script("Open ١٥٠", ar) is False
    assert langs.has_target_script("،؛؟\u061c", ar) is False
    assert langs.has_target_script("Open the door־", he) is False
    assert langs.has_target_script("׳״־", he) is False
    assert langs.has_target_script("افتح الباب", ar) is True
    assert langs.has_target_script("פתח את הדלת", he) is True

    # Untranslated English strings with only Arabic punctuation or digits trigger ERROR: untranslated
    assert ("error", "untranslated") in issue_codes("Open the door?", "Open the door؟", "ar")
    assert ("error", "untranslated") in issue_codes("Open 150", "Open ١٥٠", "ar")

    # Allowlisted Latin tokens adjacent to Arabic punctuation must not trigger ERROR: script
    allow = {"Xbox", "Steam", "Shift", "Ctrl"}
    ctx = markup.context(bg3, ar, allow_latin=allow)
    valid_cases = [
        ("Do you use Xbox?", "هل تستخدم Xbox؟"),
        ("Open Steam, then play.", "افتح Steam، ثم العب."),
        ("Use Shift; then press Ctrl.", "استخدم Shift؛ ثم اضغط Ctrl."),
    ]
    for src, tgt in valid_cases:
        assert langs.mixed_script_words(tgt, ar) == [], tgt
        direct = markup.validate(src, tgt, bg3, ar, allow_latin=allow)
        with_ctx = markup.validate(src, tgt, bg3, ar, ctx=ctx)
        assert direct == with_ctx
        assert not any(i["code"] == "script" for i in direct), (tgt, direct)

    # Real mixed-script words (Latin letter touching Arabic/Hebrew letter) still fail with ERROR: script
    assert ("error", "script") in issue_codes("Open Xbox", "افتح Xboxالباب", "ar", allow_latin=allow)
    assert ("error", "script") in issue_codes("Open Xbox", "פתח Xboxדלת", "he", allow_latin=allow)


def test_semitic_proclitics_construct_normalization_and_glossary_matching():
    ar = langs.get("ar")
    he = langs.get("he")
    el = langs.get("el")

    # Non-RTL profiles and manual Language construction default to empty proclitic/normalization fields
    assert el.prefixes == () and el.definite_articles == () and el.char_map == {} and el.construct_endings == ()
    manual = langs.Language("zz", "Zed", None)
    assert manual.prefixes == () and manual.definite_articles == () and manual.char_map == {} and manual.construct_endings == ()

    # All six verified Arabic & Hebrew inflected cases pass with zero glossary warnings
    ar_cases = [
        ("Gate", "بوابة", "اقتربنا من وبوابتها المغلقة."),
        ("Gate", "البوابة", "اقتربنا من وبوابتها المغلقة."),
        ("Fortress", "قلعة", "دافعوا عن وقلعتهم الحصينة."),
        ("Fortress", "القلعة", "دافعوا عن وقلعتهم الحصينة."),
        ("Spell", "تعويذة", "أصابهم بتعويذته القوية."),
        ("Spell", "التعويذة", "أصابهم بتعويذته القوية."),
        ("The Absolute", "المطلق", "إنهم يخضعون للمطلق وحده."),
        ("Absolute", "مطلق", "إنهم يخضعون للمطلق وحده."),
    ]
    for term, tr, tgt in ar_cases:
        assert glossary.check_terms(tgt, [{"term": term, "translation": tr}], ar) == [], (term, tr, tgt)

    he_cases = [
        ("Queen", "מלכה", "המלך ומלכתו הגיעו."),
        ("Queen", "המלכה", "המלך ומלכתו הגיעו."),
        ("King", "המלך", "השליח דיבר למלך."),
        ("King", "מלך", "השליח דיבר למלך."),
    ]
    for term, tr, tgt in he_cases:
        assert glossary.check_terms(tgt, [{"term": term, "translation": tr}], he) == [], (term, tr, tgt)

    # Conservative 3-character minimum stem guardrail: short 3-letter words are not stripped below 3 chars
    assert "لم" not in langs.stem_variants("ولم", ar)
    assert "גן" not in langs.stem_variants("בגן", he)

    # Genuinely missing glossary terms still emit WARNING: glossary
    assert glossary.check_terms("افتح الباب الآن.", [{"term": "Gate", "translation": "بوابة"}], ar)
    assert glossary.check_terms("إنهم ينظرون للشمس.", [{"term": "The Absolute", "translation": "المطلق"}], ar)
    assert glossary.check_terms("השליח הגיע לעיר.", [{"term": "King", "translation": "המלך"}], he)
    assert glossary.check_terms("האביר נלחם לבד.", [{"term": "Queen", "translation": "מלכה"}], he)


def test_bidi_control_balance_validation_and_qa_metadata():
    from localie.core import risk

    ar = langs.get("ar")
    he = langs.get("he")
    allow = {"Xbox"}
    ctx_ar = markup.context(bg3, ar, allow_latin=allow)

    # Unpaired BiDi override, isolate, stray closer, cross-nested, and cross-line controls fail with ERROR: bidi
    bad_cases = [
        ("Open the door.", "افتح \u202eالباب.", ar),
        ("Open the door.", "افتح الباب\u202c.", ar),
        ("Open Xbox.", "افتح \u2066Xbox.", ar),
        ("Open Xbox.", "افتح Xbox\u2069.", ar),
        ("Open Xbox.", "افتح \u2066\u202eXbox\u2069\u202c.", ar),
        ("Line 1\nLine 2", "سطر \u202eأول\nسطر ثاني\u202c", ar),
        ("Open the door.", "פתח \u202eאת הדלת.", he),
    ]
    for src, tgt, lang in bad_cases:
        ctx = markup.context(bg3, lang, allow_latin=allow)
        direct = markup.validate(src, tgt, bg3, lang, allow_latin=allow)
        with_ctx = markup.validate(src, tgt, bg3, lang, ctx=ctx)
        assert direct == with_ctx
        assert any(i["level"] == markup.ERROR and i["code"] == "bidi" for i in direct), (tgt, direct)

    # Properly paired isolates and overrides pass with zero bidi issues
    good_cases = [
        ("Use Xbox.", "استخدم \u2066Xbox\u2069.", ar),
        ("Open the door.", "\u202bافتح الباب.\u202c", ar),
        ("Use Xbox.", "\u2067استخدم \u2066Xbox\u2069 الآن.\u2069", ar),
        ("Use Xbox.", "השתמש ב\u2066Xbox\u2069.", he),
    ]
    for src, tgt, lang in good_cases:
        ctx = ctx_ar if lang is ar else markup.context(bg3, lang, allow_latin=allow)
        direct = markup.validate(src, tgt, bg3, lang, allow_latin=allow)
        with_ctx = markup.validate(src, tgt, bg3, lang, ctx=ctx)
        assert direct == with_ctx
        assert not any(i["code"] == "bidi" for i in direct), (tgt, direct)

    # QA metadata and risk weights register "bidi"
    assert "bidi" in qa.CODES and qa.CODES["bidi"].strip()
    assert "bidi" in qa.ERROR_CODES
    assert "bidi" in qa.RETRANSLATE
    assert "bidi" in risk.WEIGHTS



