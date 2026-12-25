"""Tests for threading source_lang profiles through QA, validation, batch submission, vocab, and import."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from localie.adapters import bg3
from localie.core import align, db, gamefolder, glossary, langs, markup, project as proj_mod, qa, tasks


def _codes(src: str, tgt: str, src_code: str, tgt_code: str, kind: str = "dialogue", **kw) -> set[tuple[str, str]]:
    src_lang = langs.get(src_code)
    tgt_lang = langs.get(tgt_code)
    direct = markup.validate(src, tgt, bg3, tgt_lang, kind, source_lang=src_lang, **kw)
    ctx = markup.context(
        bg3,
        tgt_lang,
        allow_latin=kw.get("allow_latin"),
        vocab=kw.get("vocab"),
        source_lang=src_lang,
    )
    with_ctx = markup.validate(src, tgt, bg3, tgt_lang, kind, ctx=ctx)
    assert with_ctx == direct, (src_code, tgt_code, direct, with_ctx)
    return {(i["level"], i["code"]) for i in direct}


def _make_project(
    tmp_path: Path,
    monkeypatch,
    *,
    name: str,
    source_lang: str,
    target_lang: str,
    target_code: str,
    strings: dict[str, str],
) -> proj_mod.Project:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / f"game-{proj_mod.slugify(name)}"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text(json.dumps(strings, ensure_ascii=False), encoding="utf-8")

    res = gamefolder.create_project(
        name=name,
        target_lang=target_lang,
        target_code=target_code,
        game_dir=str(game_dir),
        resources=[{
            "path": "strings.json",
            "format": "json",
            "language": source_lang,
            "install": "replace",
            "strings": len(strings),
        }],
        title=name,
        engine={"id": "unknown", "name": "Unknown"},
        source_lang=source_lang,
    )
    return proj_mod.Project(projects_dir / res["slug"])


def test_resolve_source_lang_and_project_property(tmp_path: Path, monkeypatch):
    assert proj_mod.resolve_source_lang(None).code == "en"
    assert proj_mod.resolve_source_lang("").code == "en"
    assert proj_mod.resolve_source_lang("ja").code == "ja"
    assert proj_mod.resolve_source_lang("Japanese").code == "ja"
    assert proj_mod.resolve_source_lang("zh-Hans").code == "zh-hans"
    assert proj_mod.resolve_source_lang("Chinese (Simplified)").code == "zh-hans"
    assert proj_mod.resolve_source_lang("German").code == "de"
    assert proj_mod.resolve_source_lang("Russian").code == "ru"
    assert proj_mod.resolve_source_lang("unknown-lang-xyz").code == "en"

    p = _make_project(
        tmp_path,
        monkeypatch,
        name="JA Source",
        source_lang="Japanese",
        target_lang="English",
        target_code="en",
        strings={"k1": "ドアを開けてください。"},
    )
    try:
        assert p.source_lang.code == "ja"
        assert align._source_lang(p).code == "ja"
        p.update_config({"source_lang": "de"})
        assert p.source_lang.code == "de"
        assert align._source_lang(SimpleNamespace(config={"source_lang": "Russian"})).code == "ru"
    finally:
        p.close()


@pytest.mark.parametrize(
    ("src_code", "tgt_code", "src", "untranslated_tgt", "good_tgt"),
    [
        ("ja", "en", "ドアを開けてテーブルから金の鍵を取ってください。", "ドアを開けてテーブルから金の鍵を取ってください。", "Open the door and take the golden key from the table."),
        ("ja", "en", "ドアを開けてテーブルから金の鍵を取ってください。", "Open the ドア and take the key.", "Open the door and take the golden key from the table."),
        ("ja", "fr", "ドアを開けてテーブルから金の鍵を取ってください。", "ドアを開けてテーブルから金の鍵を取ってください。", "Ouvrez la porte et prenez la clé en or sur la table."),
        ("ja", "ru", "ドアを開けてテーブルから金の鍵を取ってください。", "ドアを開けてテーブルから金の鍵を取ってください。", "Открой дверь и возьми золотой ключ со стола."),
        ("ja", "ru", "ドアを開けてテーブルから金の鍵を取ってください。", "Открой ドア и возьми ключ.", "Открой дверь и возьми золотой ключ со стола."),
        ("ru", "en", "Открой дверь и возьми золотой ключ со стола.", "Открой дверь и возьми золотой ключ со стола.", "Open the door and take the golden key from the table."),
        ("ar", "en", "افتح الباب وخذ المفتاح الذهبي من الطاولة.", "افتح الباب وخذ المفتاح الذهبي من الطاولة.", "Open the door and take the golden key from the table."),
        ("de", "en", "Öffne die Tür und nimm den Schlüssel vom Tisch.", "Öffne die Tür und nimm den Schlüssel vom Tisch.", "Open the door and take the key from the table."),
        ("de", "en", "Öffne die Tür und nimm den Schlüssel vom Tisch.", "Öffne die Tür und nimm den Schlüssel vom Tisch", "Open the door and take the key from the table."),
        ("de", "fr", "Öffne die Tür und nimm den Schlüssel vom Tisch.", "Öffne die Tür und nimm den Schlüssel vom Tisch", "Ouvrez la porte et prenez la clé sur la table."),
        ("de", "fr", "Öffne die Tür und nimm den Schlüssel vom Tisch.", "Ouvrez la porte und nimm den Schlüssel.", "Ouvrez la porte et prenez la clé sur la table."),
        ("ru", "uk", "Открой дверь и возьми ключ со стола.", "Открой дверь и возьми ключ со стола.", "Відкрий двері і візьми ключ зі столу."),
        ("ru", "uk", "Открой дверь и возьми ключ со стола.", "Открой дверь и возьми ключ со стола", "Відкрий двері і візьми ключ зі столу."),
        ("ja", "zh-hans", "ドアを開けてテーブルから金の鍵を取ってください。", "ドアを開けてテーブルから金の鍵を取ってください。", "打开门，从桌子上拿走金钥匙。"),
    ],
)
def test_validate_catches_untranslated_across_all_script_pairs(src_code, tgt_code, src, untranslated_tgt, good_tgt):
    bad = _codes(src, untranslated_tgt, src_code, tgt_code)
    assert ("error", "untranslated") in bad, (src_code, tgt_code, bad)

    good = _codes(src, good_tgt, src_code, tgt_code)
    assert not any(code == "untranslated" for _, code in good), (src_code, tgt_code, good)


def test_validate_keeps_non_prose_items_across_source_languages():
    for src_code, tgt_code in (("en", "el"), ("ja", "en"), ("ru", "en"), ("de", "fr")):
        for item in ("Ctrl", "Numpad Enter", "<i>Vis medicatrix...</i>"):
            res = _codes(item, item, src_code, tgt_code)
            assert not any(lvl == "error" for lvl, _ in res), (src_code, tgt_code, item, res)


def test_validate_relative_length_expansion_for_cjk_to_english():
    # ~4.2x JA -> EN (10 chars -> 42 chars)
    ja_src = "重い木のドアを開けて"
    en_from_ja = "Open the heavy wooden door right now, ok!!"
    assert len(en_from_ja) / len(ja_src) == pytest.approx(4.2, abs=0.1)
    ja_issues = _codes(ja_src, en_from_ja, "ja", "en")
    assert not any(code == "length" for _, code in ja_issues), ja_issues

    # ~4.5x ZH-Hans -> EN (10 chars -> 45 chars)
    zh_src = "打开沉重的木门拿钥匙"
    en_from_zh = "Open the heavy wooden door and grab the keys!"
    assert len(en_from_zh) / len(zh_src) == pytest.approx(4.5, abs=0.1)
    zh_issues = _codes(zh_src, en_from_zh, "zh-hans", "en")
    assert not any(code == "length" for _, code in zh_issues), zh_issues

    # Excessively bloated JA -> EN still warns
    bloated = "Open the heavy wooden door " * 6
    assert ("warning", "length") in _codes(ja_src, bloated, "ja", "en")


def test_mark_kept_respects_source_lang():
    # Japanese source: prose stays untouched, key/code becomes '='
    ja_sources = {1: "ドアを開けてテーブルから金の鍵を取ってください。", 2: "Ctrl", 3: "Numpad Enter"}
    ja_updates = {k: {"text": v} for k, v in ja_sources.items()}
    assert tasks.mark_kept(ja_updates, ja_sources, bg3, source_lang=langs.get("ja")) == 2
    assert ja_updates[1]["text"] == ja_sources[1]
    assert ja_updates[2]["text"] == "="
    assert ja_updates[3]["text"] == "="

    # Russian source
    ru_sources = {1: "Открой дверь и возьми ключ со стола.", 2: "Ctrl"}
    ru_updates = {k: {"text": v} for k, v in ru_sources.items()}
    assert tasks.mark_kept(ru_updates, ru_sources, bg3, source_lang=langs.get("ru")) == 1
    assert ru_updates[1]["text"] == ru_sources[1]
    assert ru_updates[2]["text"] == "="

    # German source
    de_sources = {1: "Öffne die Tür und nimm den Schlüssel vom Tisch.", 2: "Ctrl", 3: "F5"}
    de_updates = {k: {"text": v} for k, v in de_sources.items()}
    assert tasks.mark_kept(de_updates, de_sources, bg3, source_lang=langs.get("de")) == 2
    assert de_updates[1]["text"] == de_sources[1]
    assert de_updates[2]["text"] == "="
    assert de_updates[3]["text"] == "="


def test_tasks_check_and_qa_thread_source_lang_for_ja_to_en(tmp_path: Path, monkeypatch):
    p = _make_project(
        tmp_path,
        monkeypatch,
        name="JA to EN QA",
        source_lang="ja",
        target_lang="English",
        target_code="en",
        strings={
            "s1": "ドアを開けてテーブルから金の鍵を取ってください。",
            "s2": "重い木のドアを開けて",
            "s3": "今すぐここから逃げろ！",
        },
    )
    try:
        info = tasks.claim(p, agent="test")
        work = Path(info["path"]) / tasks.WORK
        manifest = json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
        by_src = {v: int(k) for k, v in manifest["sources"].items()}
        n1 = by_src["ドアを開けてテーブルから金の鍵を取ってください。"]
        n2 = by_src["重い木のドアを開けて"]
        n3 = by_src["今すぐここから逃げろ！"]

        # n1 explicitly kept as '=' -> unsegmented Japanese should trigger 'kept' warning
        # n2 normal 4.2x English translation -> zero errors, zero length warnings
        # n3 partial Japanese left in English -> 'untranslated' error
        lines = [
            f"{n1}| =",
            f"{n2}| Open the heavy wooden door right now, ok!!",
            f"{n3}| Run away from ここから right now!",
        ]
        work.write_text("\n".join(lines) + "\n", encoding="utf-8")
        report = tasks.check(p, info["id"])

        assert any(i["code"] == "kept" for i in report["warnings"].get(n1, ())), report
        assert n2 not in report["errors"]
        assert not any(i["code"] == "length" for i in report["warnings"].get(n2, ())), report
        assert any(i["code"] == "untranslated" for i in report["errors"].get(n3, ())), report

        # Fix n3 and submit, then verify qa.run also threads source_lang cleanly
        lines[2] = f"{n3}| Run away from here right now!"
        work.write_text("\n".join(lines) + "\n", encoding="utf-8")
        assert tasks.submit(p, info["id"])["ok"]
        qa_res = qa.run(p)
        assert qa_res["by_code"].get("length", 0) == 0
    finally:
        p.close()


def test_compute_vocab_unicode_and_cache_version_migration(tmp_path: Path, monkeypatch):
    strings = {
        f"k{i}": "öffne schlüssel tür ключ дверь épée Gamma x"
        for i in range(6)
    }
    p = _make_project(
        tmp_path,
        monkeypatch,
        name="Unicode Vocab",
        source_lang="de",
        target_lang="English",
        target_code="en",
        strings=strings,
    )
    try:
        assert proj_mod._VOCAB_META_KEY == "source_vocab_v2"
        # Simulate a legacy v1 SQLite meta cache containing truncated ASCII-only words
        proj_mod.clear_caches(p.folder, include_vocab=True)
        with db.Tx(p.conn):
            p.conn.execute("DELETE FROM meta WHERE key=?", (proj_mod._VOCAB_META_KEY,))
            db.set_meta(p.conn, "source_vocab", {"imported_at": p.config.get("imported_at"), "words": ["legacy"]})

        vocab = p.vocab()
        assert {"öffne", "schlüssel", "tür", "ключ", "дверь", "épée"} <= vocab
        assert "legacy" not in vocab
        assert "Gamma" not in vocab
        assert "x" not in vocab

        # Glossary matching still works cleanly with Unicode ordinary vocab
        m = glossary.Matcher([{"id": 1, "term": "Schlüssel", "translation": "key", "case_sensitive": 0}], vocab)
        assert m.find("Nimm den Schlüssel mit.")
    finally:
        p.close()


def test_check_source_language_same_script_and_cross_script(tmp_path: Path, monkeypatch):
    def entries(texts):
        return [SimpleNamespace(uid=f"u{i}", text=t, version=1) for i, t in enumerate(texts)]

    ru_texts = [
        "Открой дверь и возьми ключ со стола.",
        "Он сказал, что это очень важно для нас.",
        "Мы должны найти выход из этого подземелья.",
        "Никогда не возвращайся туда без оружия.",
        "Это была его последняя надежда на спасение.",
    ]
    uk_texts = [
        "Відкрий двері і візьми ключ зі столу.",
        "Він сказав, що це дуже важливо для нас.",
        "Ми повинні знайти вихід із цього підземелля.",
        "Ніколи не повертайся туди без зброї.",
        "Це була його остання надія на порятунок.",
    ]
    ja_texts = [
        "ドアを開けてテーブルから金の鍵を取ってください。",
        "ここからすぐに逃げなければならない。",
        "彼はそれがとても大切だと言った。",
        "このダンジョンから脱出する方法を見つけよう。",
        "武器を持たずにそこへ戻ってはいけない。",
    ]
    zh_texts = [
        "打开门，从桌子上拿走金钥匙。",
        "我们必须立刻从这里逃出去。",
        "他说这对我们来说非常重要。",
        "我们需要找到离开这座地牢的出口。",
        "千万不要没有武器就回到那里。",
    ]
    el_texts = [
        "Άνοιξε την πόρτα και πάρε το κλειδί από το τραπέζι.",
        "Είπε ότι αυτό είναι πολύ σημαντικό για εμάς.",
        "Πρέπει να βρούμε την έξοδο από αυτό το μπουντρούμι.",
    ]

    # 1. ru -> uk: Russian source accepted, Ukrainian translation rejected
    p_ru_uk = _make_project(
        tmp_path, monkeypatch, name="RU to UK",
        source_lang="ru", target_lang="Ukrainian", target_code="uk",
        strings={f"k{i}": t for i, t in enumerate(ru_texts)},
    )
    try:
        p_ru_uk.check_source_language(entries(ru_texts))
        with pytest.raises(ValueError, match="Ukrainian"):
            p_ru_uk.check_source_language(entries(uk_texts))
    finally:
        p_ru_uk.close()

    # 2. ja -> zh-Hans: Japanese source accepted, Simplified Chinese translation rejected
    p_ja_zh = _make_project(
        tmp_path, monkeypatch, name="JA to ZH",
        source_lang="ja", target_lang="Chinese (Simplified)", target_code="zh-hans",
        strings={f"k{i}": t for i, t in enumerate(ja_texts)},
    )
    try:
        p_ja_zh.check_source_language(entries(ja_texts))
        with pytest.raises(ValueError, match="Chinese"):
            p_ja_zh.check_source_language(entries(zh_texts))
    finally:
        p_ja_zh.close()

    # 3. en -> el: Greek translation uploaded as English source still rejected
    p_en_el = _make_project(
        tmp_path, monkeypatch, name="EN to EL",
        source_lang="en", target_lang="Greek", target_code="el",
        strings={"k0": "Open the door and take the key."},
    )
    try:
        with pytest.raises(ValueError, match="Greek"):
            p_en_el.check_source_language(entries(el_texts))
    finally:
        p_en_el.close()
