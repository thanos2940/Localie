"""Script-aware QA rules for Japanese, Chinese, Greek, Cyrillic, and Latin targets."""
from __future__ import annotations

import json

from localie.adapters import bg3
from localie.core import glossary, langs, markup, qa
from localie.core.project import Project

from .fixtures import make_english_pak

EL = langs.get("el")
RU = langs.get("ru")
JA = langs.get("ja")
ZH = langs.get("zh")
FR = langs.get("fr", "French")


def _codes(src: str, tgt: str, lang: langs.Language, kind: str = "dialogue", **kw) -> set[tuple[str, str]]:
    return {(i["level"], i["code"]) for i in markup.validate(src, tgt, bg3, lang, kind, **kw)}


def test_fold_preserves_japanese_voicing_marks_and_keeps_greek_latin_unchanged():
    assert langs.fold("が") != langs.fold("か")
    assert langs.fold("ぱ") != langs.fold("は")
    assert langs.fold("ゲーム") != langs.fold("ケーム")
    # decomposed Japanese voicing marks normalize to the same NFC form as precomposed
    assert langs.fold("か\u3099") == langs.fold("が")
    assert langs.fold("は\u309a") == langs.fold("ぱ")
    assert langs.fold("ケ\u3099ーム") == langs.fold("ゲーム")
    # Greek and Latin folding remain unchanged
    assert langs.fold("Άλφα ς") == "αλφα σ"
    assert langs.fold("Crèche") == "creche"
    assert langs.fold("Faerûn") == "faerun"


def test_language_profiles_expose_script_metadata():
    assert EL.spaced is True and EL.min_term_len == 3 and langs.fold("της") in EL.stopwords
    assert RU.spaced is True and RU.min_term_len == 3 and not RU.stopwords
    assert FR.spaced is True and FR.min_term_len == 3 and FR.min_ratio == 0.35
    assert JA.spaced is False and JA.min_term_len == 1 and JA.min_ratio < 0.35
    assert ZH.spaced is False and ZH.min_term_len == 1 and ZH.min_ratio < 0.35


def test_mixed_script_words_respects_spaced_property():
    # Unspaced Japanese with Latin acronyms produces no script error
    assert not langs.mixed_script_words("HPを回復してPCで保存する", JA)
    assert ("error", "script") not in _codes("Restore HP and save on PC.", "HPを回復してPCで保存する", JA)
    # Unspaced Chinese with Latin acronyms produces no script error
    assert not langs.mixed_script_words("恢复HP并在PC上保存", ZH)
    assert ("error", "script") not in _codes("Restore HP and save on PC.", "恢复HP并在PC上保存", ZH)
    # Spaced Greek and Cyrillic still flag mixed-script words as blocking errors
    assert ("error", "script") in _codes("Lae'zel went to find a Crèche.", "Η Λάεζελ πήγε να βρει μια κρεèche.", EL)
    assert ("error", "script") in _codes("Greenskins!", "Πρασινομoύρηδες!", EL)
    assert ("error", "script") in _codes("Hello world", "Привeт мир", RU)  # Latin 'e' inside Cyrillic word


def test_length_ratios_are_script_aware():
    # Chinese at ~0.31 ratio against English (10 / 32 = 0.3125): no false length warning
    src_32 = "Press any button to continue now"
    assert len("请按任意键立即继续吧") / len(src_32) == 10 / 32  # 0.3125
    assert ("warning", "length") not in _codes(src_32, "请按任意键立即继续吧", ZH)

    # Concise Japanese at ~0.27 ratio (8 / 30): no false length warning
    src_30 = "You have received a new quest."
    assert ("warning", "length") not in _codes(src_30, "新クエスト受注。", JA)

    # Extreme CJK truncation is still flagged
    src_40 = "You must gather your party before moving"
    assert ("warning", "length") in _codes(src_40, "出发。", ZH)
    assert ("warning", "length") in _codes(src_40, "出発。", JA)

    # Extreme CJK bloat is still flagged (> max_ratio * len(src) + 15)
    src_20 = "Open the heavy door."
    assert ("warning", "length") in _codes(
        src_20, "请打开那扇非常沉重的木门，然后小心翼翼地走进昏暗的房间里仔细查看里面到底发生了什么可怕的事情。", ZH
    )
    assert ("warning", "length") in _codes(
        src_20, "その非常に重たい木製の扉をゆっくりと押し開けてから、薄暗い部屋の奥へと慎重に足を踏み入れて状況を確認してください。", JA
    )
    # Name bloat uses name_max_ratio (1.4 * 14 + 15 = 34.6 < 35 <= 1.5 * 14 + 15 = 36.0)
    zh_name_bloat = "永燃之刃是一把燃烧着永恒火焰的传奇双手巨剑武器装备道具物品名称描述文本"
    assert len(zh_name_bloat) == 35
    assert ("warning", "length") in _codes("Everburn Blade", zh_name_bloat, ZH, kind="name")
    assert ("warning", "length") not in _codes("Everburn Blade", zh_name_bloat, ZH, kind="dialogue")

    # Greek retains the 0.35 minimum ratio threshold
    assert ("warning", "length") in _codes(src_32, "Πάτα ένα.", EL)  # 9 / 32 = 0.28 < 0.35


def test_glossary_check_terms_catches_short_cjk_terms():
    ja_rows = [
        {"id": 1, "term": "Sword", "translation": "剣", "case_sensitive": 0},
        {"id": 2, "term": "Baldur's Gate", "translation": "バルダーズ・ゲート", "case_sensitive": 1},
        {"id": 3, "term": "Game", "translation": "ゲーム", "case_sensitive": 0},
    ]
    ja_matcher = glossary.Matcher(ja_rows)

    sword_hits = ja_matcher.find("Draw your Sword.")
    assert glossary.check_terms("刀を抜いて。", sword_hits, JA)
    assert not glossary.check_terms("剣を抜いて。", sword_hits, JA)

    gate_hits = ja_matcher.find("Travel to Baldur's Gate.")
    assert not glossary.check_terms("バルダーズ・ゲートへ旅立つ。", gate_hits, JA)
    assert glossary.check_terms("別の街へ旅立つ。", gate_hits, JA)

    # Voicing mismatch in Japanese is caught because fold() preserves dakuten
    game_hits = ja_matcher.find("Start the Game.")
    assert glossary.check_terms("ケームを開始する。", game_hits, JA)
    assert not glossary.check_terms("ゲームを開始する。", game_hits, JA)

    zh_rows = [{"id": 1, "term": "Fireball", "translation": "火球", "case_sensitive": 0}]
    zh_hits = glossary.Matcher(zh_rows).find("Cast Fireball now.")
    assert glossary.check_terms("立即施放火焰术。", zh_hits, ZH)
    assert not glossary.check_terms("立即施放火球术。", zh_hits, ZH)


def test_qa_codes_script_is_script_agnostic():
    assert "Greek" not in qa.CODES["script"]
    assert "script" in qa.CODES["script"].lower()


def test_qa_run_distinguishes_japanese_voicing_variants(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    p = Project.create("JAQA", "bg3", "Japanese", "ja", source_path=str(make_english_pak(tmp_path / "English.pak")))
    try:
        p.import_source()
        rows = p.conn.execute("SELECT id, source_hash FROM units WHERE kind != 'dev' LIMIT 2").fetchall()
        assert len(rows) == 2
        shared_hash = rows[0]["source_hash"]
        p.conn.execute(
            "UPDATE units SET source='Start Game', source_hash=?, target='ゲーム', status='translated' WHERE id=?",
            (shared_hash, rows[0]["id"]),
        )
        p.conn.execute(
            "UPDATE units SET source='Start Game', source_hash=?, target='ケーム', status='translated' WHERE id=?",
            (shared_hash, rows[1]["id"]),
        )
        p.conn.commit()

        summary = qa.run(p)
        assert summary["by_code"].get("inconsistent") == 2
        flags = json.loads(p.conn.execute("SELECT flags FROM units WHERE id=?", (rows[0]["id"],)).fetchone()[0])
        assert any(f["code"] == "inconsistent" for f in flags)

        # NFC vs NFD of the same voiced word is consistent
        p.conn.execute("UPDATE units SET target=? WHERE id=?", ("ケ\u3099ーム", rows[1]["id"]))
        p.conn.commit()
        summary2 = qa.run(p)
        assert "inconsistent" not in summary2["by_code"]
    finally:
        p.close()
