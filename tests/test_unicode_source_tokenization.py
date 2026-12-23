"""Tests for shared Unicode script-aware source tokenization, CJK fallback, and keep_original matching."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from localie.core import db, glossary, langs, tasks, tm
from localie.core.project import Project
from localie.server import runner as runner_mod

EL = langs.get("el")


@pytest.fixture()
def isolated_projects(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", tmp_path)
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path)
    yield tmp_path
    db.close_all_pools()


def _make_bg3_xml(path: Path, entries: list[tuple[str, str]]) -> Path:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<contentList>"]
    for uid, text in entries:
        lines.append(f'  <content contentuid="{uid}" version="1">{text}</content>')
    lines.append("</contentList>")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _create_project(
    tmp_path: Path,
    name: str,
    entries: list[tuple[str, str]],
    *,
    source_lang: str = "English",
    target_lang: str = "Greek",
    target_code: str = "el",
) -> Project:
    xml_path = _make_bg3_xml(tmp_path / f"{name.lower().replace(' ', '_')}.xml", entries)
    p = Project.create(name, "bg3", target_lang, target_code, source_path=str(xml_path))
    if source_lang != "English":
        cfg_path = p.folder / "project.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["source_lang"] = source_lang
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        p.config["source_lang"] = source_lang
    p.import_source()
    return p


# ---- 1. Shared Unicode source-tokenization helpers in langs.py -------------------------

def test_source_tokens_preserves_scripts_combining_marks_digits_and_apostrophes():
    assert langs.source_tokens("Żółć i żółw") == ["Żółć", "i", "żółw"]
    assert langs.source_tokens("Đường đến thành phố") == ["Đường", "đến", "thành", "phố"]
    # NFD decomposed combining marks stay attached to their base letters
    nfd_viet = "Đu\u031bo\u031b\u0300ng"
    assert langs.source_tokens(nfd_viet) == [nfd_viet]
    # Arabic with harakat (combining vowel marks) stays whole
    arabic_harakat = "مَرْحَبًا بِالسَّيْفِ"
    assert langs.source_tokens(arabic_harakat) == ["مَرْحَبًا", "بِالسَّيْفِ"]
    # Cyrillic, digits, internal apostrophes
    assert langs.source_tokens("Древний меч D20 Baldur's Gate d’Artagnan") == [
        "Древний", "меч", "D20", "Baldur's", "Gate", "d’Artagnan",
    ]


def test_unsegmented_script_detection_and_bigrams():
    for sample in ("勇者は剣を振るった", "ガンダルフ", "伝説の剣", "สวัสดีครับ", "សួស្តី", "ສະບາຍດີ"):
        assert langs.has_unsegmented_script(sample), sample
        grams = langs.unsegmented_bigrams(sample)
        assert grams and all(len(g) == 2 for g in grams), (sample, grams)

    for sample in ("Hello world", "Древний меч", "السيف القديم", "Żółć smoka", "Đường đi"):
        assert not langs.has_unsegmented_script(sample), sample
        assert langs.unsegmented_bigrams(sample) == []


def test_fuzzy_tokens_across_all_scripts_and_english_stopwords():
    assert tasks._content_words("勇者は剣を振るった。") == {
        "勇者", "者は", "は剣", "剣を", "を振", "振る", "るっ", "った",
    }
    assert tasks._content_words("Древний меч героя сияет в темноте.") == {
        "древний", "меч", "героя", "сияет", "темноте",
    }
    assert tasks._content_words("السيف القديم يلمع في الظلام.") == {
        "السيف", "القديم", "يلمع", "الظلام",
    }
    assert tasks._content_words("Żółć smoka jest bardzo cenna.") == {
        "żółć", "smoka", "jest", "bardzo", "cenna",
    }
    assert tasks._content_words("Đường đến thành phố rất dài.") == {
        "đường", "đến", "thành", "phố", "rất", "dài",
    }
    assert tasks._content_words("The ancient sword shines in the darkness.") == {
        "ancient", "sword", "shines", "darkness",
    }
    # tm._plain_words produces non-empty token sets across all scripts
    for text in (
        "勇者は剣を振るった。",
        "Древний меч героя сияет в темноте.",
        "السيف القديم يلمع في الظلام.",
        "Żółć smoka jest bardzo cenna.",
        "Đường đến thành phố rất dài.",
        "The ancient sword shines in the darkness.",
    ):
        assert tm._plain_words(text), text
        assert tasks._plain_words(text), text


# ---- 2. Extended-Latin negative tests & CJK substring matching in Matcher --------------

def test_extended_latin_no_false_positives_and_exact_hits():
    pl_matcher = glossary.Matcher([
        {"id": 1, "term": "Żółć", "translation": "Χολή", "case_sensitive": 0},
    ])
    assert pl_matcher.find("Mały żółw idzie powoli") == []
    assert [h["term"] for h in pl_matcher.find("Żółć smoka jest cenna.")] == ["Żółć"]

    vi_matcher = glossary.Matcher([
        {"id": 2, "term": "Đường", "translation": "Δρόμος", "case_sensitive": 0},
    ])
    assert vi_matcher.find("Từng bước một") == []
    assert [h["term"] for h in vi_matcher.find("Đường đến thành phố rất dài.")] == ["Đường"]


def test_cjk_glossary_matcher_substring_and_word_boundary_isolation():
    rows = [
        {"id": 1, "term": "勇者", "translation": "Ήρωας", "case_sensitive": 0},
        {"id": 2, "term": "Sword", "translation": "Σπαθί", "case_sensitive": 0},
        {"id": 3, "term": "HP回復", "translation": "Ανάκτηση HP", "case_sensitive": 1},
    ]
    m = glossary.Matcher(rows)
    # CJK matches inside continuous unspaced dialogue
    hits_ja = m.find("伝説の勇者は剣を振るった。")
    assert [h["term"] for h in hits_ja] == ["勇者"]
    assert not hits_ja[0]["in_tag"]

    # <LSTag> tag priority works for unsegmented terms too
    hits_tag = m.find('伝説の<LSTag Tooltip="HERO">勇者</LSTag>が現れた。')
    assert len(hits_tag) == 1 and hits_tag[0]["term"] == "勇者" and hits_tag[0]["in_tag"]

    # Space-delimited word boundaries are unaffected ("Sword" does not match "Swordsman")
    assert m.find("The Swordsman drew his blade.") == []
    assert [h["term"] for h in m.find("The Sword shines brightly.")] == ["Sword"]

    # Case sensitivity preserved on mixed-script unsegmented terms
    assert m.find("hp回復ポーション") == []
    assert [h["term"] for h in m.find("HP回復ポーション")] == ["HP回復"]


# ---- 3. keep_original=1 ordinary terms in Matcher.find ---------------------------------

def test_keep_original_ordinary_term_matches_all_positions():
    rows = [
        {"id": 1, "term": "Save", "translation": "", "keep_original": 1, "case_sensitive": 0},
        {"id": 2, "term": "Load", "translation": "Φόρτωση", "keep_original": 0, "case_sensitive": 0},
    ]
    ordinary = {"save", "load", "the", "game", "press", "to", "continue"}
    m = glossary.Matcher(rows, ordinary)

    for text in ("Save the game", "Press to save the game", "Press Save to continue"):
        hits = m.find(text)
        assert [h["term"] for h in hits] == ["Save"], text
        assert hits[0]["ambiguous"] is False, text

    # Non-keep_original ordinary word still respects _as_term filter
    assert m.find("Load the game") == []
    assert m.find("Press to load the game") == []
    assert [h["term"] for h in m.find("Press Load to continue")] == ["Load"]

    # case_sensitive=1 is still enforced even with keep_original=1
    m_cs = glossary.Matcher(
        [{"id": 1, "term": "Save", "translation": "", "keep_original": 1, "case_sensitive": 1}],
        ordinary,
    )
    assert [h["term"] for h in m_cs.find("Save the game")] == ["Save"]
    assert m_cs.find("Press to save the game") == []
    assert [h["term"] for h in m_cs.find("Press Save to continue")] == ["Save"]


# ---- 4. End-to-end multilingual fuzzy TM + glossary usage & propagation ----------------

MULTILINGUAL_CASES = [
    (
        "Japanese",
        "勇者",
        "Ήρωας",
        "伝説の勇者は古い剣を振るった。",
        "Ο θρυλικός πολεμιστής κράτησε το παλιό σπαθί.",
        "伝説の勇者は古い剣を構えた。",
    ),
    (
        "Russian",
        "Древний меч",
        "Αρχαίο Σπαθί",
        "Древний меч героя сияет в глубокой темноте.",
        "Η λεπίδα του ήρωα λάμπει στο βαθύ σκοτάδι.",
        "Древний меч героя сияет в холодной ночи.",
    ),
    (
        "Arabic",
        "السيف القديم",
        "Αρχαίο Σπαθί",
        "السيف القديم يلمع في الظلام الحالك.",
        "Η λεπίδα λάμπει στο πυκνό σκοτάδι.",
        "السيف القديم يلمع في الليل البارد.",
    ),
    (
        "Polish",
        "Żółć",
        "Χολή",
        "Żółć starego smoka jest niezwykle cenna w walce.",
        "Το φίλτρο του παλιού δράκου είναι πολύτιμο στη μάχη.",
        "Żółć starego smoka jest niezwykle cenna tutaj.",
    ),
    (
        "Vietnamese",
        "Đường",
        "Δρόμος",
        "Đường đến thành phố cổ rất dài và nguy hiểm.",
        "Η διαδρομή προς την αρχαία πόλη είναι πολύ επικίνδυνη.",
        "Đường đến thành phố cổ rất dài và lạnh lẽo.",
    ),
    (
        "English",
        "Emerald Grove",
        "Σμαραγδένιο Άλσος",
        "The ancient Emerald Grove stands silent beneath the moon.",
        "Το αρχαίο δάσος στέκεται σιωπηλό κάτω από το φεγγάρι.",
        "The ancient Emerald Grove stands silent beneath the stars.",
    ),
]


@pytest.mark.parametrize(
    "source_lang,term,translation,translated_src,stale_tgt,query_src",
    MULTILINGUAL_CASES,
    ids=[c[0] for c in MULTILINGUAL_CASES],
)
def test_multilingual_fuzzy_tm_and_glossary_usage_and_propagate(
    tmp_path,
    isolated_projects,
    source_lang,
    term,
    translation,
    translated_src,
    stale_tgt,
    query_src,
):
    p1 = _create_project(
        tmp_path,
        f"Proj1 {source_lang}",
        [("u01", translated_src), ("u02", query_src)],
        source_lang=source_lang,
    )
    p2 = _create_project(
        tmp_path,
        f"Proj2 {source_lang}",
        [("q01", query_src)],
        source_lang=source_lang,
    )
    try:
        conn = p1.conn
        with db.Tx(conn):
            conn.execute("UPDATE units SET kind='dialogue'")
            conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='human' WHERE uid='u01'",
                (stale_tgt,),
            )
            conn.execute(
                "INSERT INTO glossary(term, translation, type, status, case_sensitive) "
                "VALUES (?, ?, 'other', 'approved', 0)",
                (term, translation),
            )
        with db.Tx(p2.conn):
            p2.conn.execute("UPDATE units SET kind='dialogue'")

        # 1) Local fuzzy TM retrieval (tasks.similar_examples)
        q_row = conn.execute(
            "SELECT id, uid, source, source_hash, kind FROM units WHERE uid='u02'"
        ).fetchone()
        local_ex = tasks.similar_examples(p1, [q_row], limit=4)
        assert any(ex["source"] == translated_src for ex in local_ex), (source_lang, local_ex)

        # 2) Cross-project fuzzy TM retrieval (tm.query_similar)
        assert tm.sync_project(p1) == 1
        q2_row = p2.conn.execute(
            "SELECT id, uid, source, source_hash, kind FROM units WHERE uid='q01'"
        ).fetchone()
        cross_ex = tm.query_similar(p2, [q2_row], limit=4, max_chars=4000)
        assert any(ex["source"] == translated_src for ex in cross_ex), (source_lang, cross_ex)

        # 3) Runner example filter keeps the retrieved example
        kept = runner_mod.Runner._filter_examples(local_ex, [1], {1: query_src})
        assert any(ex["source"] == translated_src for ex in kept), (source_lang, kept)

        # 4) glossary.term_usage finds both units and flags u01 as False (missing translation)
        g_row = dict(conn.execute("SELECT * FROM glossary WHERE term=?", (term,)).fetchone())
        usage = list(glossary.term_usage(conn, g_row, EL))
        assert len(usage) >= 2, (source_lang, usage)
        by_uid = {r["uid"]: used for r, used in usage}
        assert by_uid["u01"] is False
        assert by_uid["u02"] is None

        # 5) glossary.propagate flags stale u01 and records stale count
        prop = glossary.propagate(conn, EL, terms=[term])
        assert prop["checked"] >= 1, (source_lang, prop)
        assert prop["flagged"] >= 1, (source_lang, prop)
        assert prop["stale"].get(str(g_row["id"]), 0) >= 1, (source_lang, prop)
    finally:
        p1.close()
        p2.close()


def test_ingest_new_terms_skips_non_latin_ordinary_words(tmp_path, isolated_projects):
    p = _create_project(tmp_path, "Polish Ingest", [("u01", "Żółć smoka.")], source_lang="Polish")
    try:
        res = glossary.ingest_new_terms(
            p.conn,
            [
                {"term": "żółw", "translation": "χελώνα", "type": "other"},
                {"term": "Żółć", "translation": "Χολή", "type": "item"},
            ],
            "agent:test",
            ordinary={"żółw"},
        )
        assert res == {"added": 1, "changed": 0, "conflicts": 0, "skipped": 1}
        terms = {r["term"] for r in p.conn.execute("SELECT term FROM glossary")}
        assert "Żółć" in terms and "żółw" not in terms
    finally:
        p.close()
