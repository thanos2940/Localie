"""Translations that land on the wrong line: detection, repair of slipped replies, QA, sending back."""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from localie.adapters import bg3
from localie.core import align, db, langs, qa, tasks
from localie.core.project import Project
from localie.server import runner as runner_mod
from localie.server.runner import Runner

from .fixtures import DIALOGUE, fake_greek, make_english_pak
from .test_runner import FAKE, wait_done

P = bg3.PROTECTED


def sigs(texts, target=False):
    return [align.signature(t, P, greek_q=target, stems=target) if t is not None else None for t in texts]


def test_signature_reads_greek_questions_sentences_and_names():
    s = align.signature("Ποιος είσαι; Σε ρώτησα κάτι, Γκέιλ... Απάντα!", P, greek_q=True, stems=True)
    assert s.end == "!" and s.q == 1 and s.ex == 1 and s.sents == 1 and s.caps == 1 and s.stems
    e = align.signature("[DID CRECHE] |Wait... what?|", P)
    assert e.end == "?" and e.sents == 0  # notes and pipes are ignored, an ellipsis is not a sentence end
    assert align.signature('Deal [1] damage to <LSTag Tooltip="X">foes</LSTag>.', P).tags == 3


def test_a_shifted_run_is_found_and_good_batches_are_left_alone():
    model = align.default_model()
    src = sigs(DIALOGUE)
    good = sigs([fake_greek(s) for s in DIALOGUE], target=True)
    assert align.find_shifts(src, good, [None] * len(src), model) == {}
    shifted = good[:10] + good[13:] + [None] * 3  # the answers ran three lines ahead from line 11
    found = align.find_shifts(src, shifted, [None] * len(src), model)
    assert set(range(10, 29)) - set(found) <= {10, 11}  # nearly every misplaced answer
    assert not set(found) & set(range(0, 9)) and all(d == 3 for d, _ in found.values())


def test_a_duplicated_answer_is_found():
    model = align.default_model()
    targets = [fake_greek(s) for s in DIALOGUE]
    targets[6] = targets[7]  # line 7 got line 8's translation, line 8 got it too
    found = align.find_duplicates(DIALOGUE, sigs(DIALOGUE), sigs(targets, True), [None] * len(DIALOGUE), model)
    assert found == {6: 7}


def test_realign_puts_answers_back_on_their_lines():
    order = list(range(1, len(DIALOGUE) + 1))
    src = dict(zip(order, sigs(DIALOGUE)))
    greek = [fake_greek(s) for s in DIALOGUE]
    answers = {n: g for n, g in zip(order, sigs(greek[:8] + greek[11:], True))}  # 3 lines skipped after line 8
    res = align.realign(order, answers, src, {}, 3, align.default_model())
    assert res["evidence"] >= align.REALIGN_EVIDENCE
    assert all(res["slipped"].get(n) == n + 3 for n in range(10, len(DIALOGUE) - 2))
    assert not any(n in res["slipped"] for n in range(1, 8))
    # a reply that merely stopped early is not touched
    short = {n: g for n, g in zip(order, sigs(greek[:-3], True))}
    assert align.realign(order, short, src, {}, 3, align.default_model())["slipped"] == {}


@pytest.fixture()
def talk(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    pak = make_english_pak(tmp_path / "English.pak", [(f"d{i:03d}", t) for i, t in enumerate(DIALOGUE)])
    p = Project.create("Talk", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    yield p
    p.close()


def test_runner_repairs_a_reply_that_lost_its_place(talk, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "slip")
    r = Runner(talk.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"]})
    wait_done(r)
    rows = talk.conn.execute("SELECT source, target, status FROM units").fetchall()
    assert all(x["status"] == "translated" for x in rows)
    wrong = [x["source"] for x in rows if x["target"] != fake_greek(x["source"])]
    assert not wrong, wrong  # every translation sits on its own line
    assert any("lost its place" in e["text"] for e in r.log_lines)


def test_check_rejects_answers_on_the_wrong_lines(talk):
    info = tasks.claim(talk, agent="test", unit_kind="dialogue")
    work = Path(info["path"]) / tasks.WORK
    manifest = json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    nums = sorted(int(n) for n in manifest["sources"])
    greek = {n: fake_greek(manifest["sources"][str(n)]) for n in nums}
    slipped = dict(greek)
    for a, b in zip(nums[12:], nums[16:]):  # from line 13 on, each answer belongs four lines further down
        slipped[a] = greek[b]
    lines = [f"{n}| {tasks.escape(slipped[n])}" for n in nums[:-4]]
    work.write_text("\n".join(lines) + "\n", encoding="utf-8")
    r = tasks.check(talk, info["id"])
    bad = {n for n, issues in r["errors"].items() if any(i["code"] == "shifted" for i in issues)}
    assert len(nums) >= 20 and set(nums[13:-5]) <= bad and not bad & set(nums[:11])


def test_qa_flags_old_shifted_lines_and_sends_them_back(talk):
    info = tasks.claim(talk, agent="test", unit_kind="dialogue")
    manifest = json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    nums = sorted(int(n) for n in manifest["sources"])
    work = Path(info["path"]) / tasks.WORK
    work.write_text("\n".join(f"{n}| {tasks.escape(fake_greek(manifest['sources'][str(n)]))}" for n in nums) + "\n",
                    encoding="utf-8")
    assert tasks.submit(talk, info["id"])["ok"]
    # an older batch saved before this check existed: answers from line 9 on ran three lines ahead
    ids = [manifest["items"][str(n)] for n in nums]
    targets = {i: t for i, t in talk.conn.execute("SELECT id, target FROM units")}
    for a, b in zip(ids[8:], ids[11:]):
        talk.conn.execute("UPDATE units SET target=? WHERE id=?", (targets[b], a))
    assert len(ids) >= 20
    summary = qa.run(talk)
    assert summary["by_code"].get("shifted", 0) >= len(ids) - 14
    flagged = {i for (i,) in talk.conn.execute("SELECT id FROM units WHERE flags LIKE '%\"shifted\"%'")}
    assert not flagged & set(ids[:7])
    res = qa.send_back(talk, ["shifted"])
    assert res["count"] == len(flagged)
    back = {i for (i,) in talk.conn.execute("SELECT id FROM units WHERE status='new' AND target IS NULL")}
    assert back & set(ids) == flagged
    assert talk.conn.execute("SELECT count(*) FROM history").fetchone()[0] >= len(ids) + len(flagged)


def _dummy_project(tmp_path: Path, name: str, source_lang: str | None, target_code: str):
    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    conn = db.connect(folder / "localie.db")
    db.init(conn)
    cfg = {}
    if source_lang is not None:
        cfg["source_lang"] = source_lang
    return SimpleNamespace(
        folder=folder,
        conn=conn,
        config=cfg,
        lang=langs.get(target_code),
        adapter=SimpleNamespace(PROTECTED=P),
    )


def test_spaceless_shingles_detect_single_clause_japanese_and_thai_duplicates():
    en, ja, th = langs.get("en"), langs.get("ja"), langs.get("th")

    # Single-clause Japanese duplicate where line 0 wrongly copied line 1's translation
    ja_sources = [
        "Open the door? Wait!",
        "The golden key is hidden inside the ancient stone chest.",
        "Speak with the blacksmith near the market.",
    ]
    ja_targets = [
        "古い石の宝箱の中に金の鍵が隠されている。",
        "古い石の宝箱の中に金の鍵が隠されている。",
        "市場の近くで鍛冶屋と話せ。",
    ]
    ja_src_sigs = [align.signature(s, P, lang=en) for s in ja_sources]
    ja_tgt_sigs = [align.signature(t, P, stems=True, lang=ja) for t in ja_targets]
    assert len(ja_tgt_sigs[0].stems) >= 2
    ja_model = align.default_model(en, ja)
    assert align.find_duplicates(ja_sources, ja_src_sigs, ja_tgt_sigs, [None] * 3, ja_model) == {0: 1}

    # Single-clause Thai duplicate where line 0 wrongly copied line 1's translation
    th_sources = [
        "Who are you? Answer!",
        "The golden key is hidden inside the ancient stone chest.",
        "Speak with the blacksmith near the market.",
    ]
    th_targets = [
        "กุญแจทองคำซ่อนอยู่ในหีบหินโบราณ",
        "กุญแจทองคำซ่อนอยู่ในหีบหินโบราณ",
        "ไปคุยกับช่างตีเหล็กใกล้ตลาด",
    ]
    th_src_sigs = [align.signature(s, P, lang=en) for s in th_sources]
    th_tgt_sigs = [align.signature(t, P, stems=True, lang=th) for t in th_targets]
    assert len(th_tgt_sigs[0].stems) >= 2
    th_model = align.default_model(en, th)
    assert align.find_duplicates(th_sources, th_src_sigs, th_tgt_sigs, [None] * 3, th_model) == {0: 1}

    # Similar spaceless sources should still be treated as similar by _norm_words()
    ws = align._norm_words("扉を開けてください。")
    wo = align._norm_words("扉を開けてくださいよ。")
    assert len(ws & wo) / len(ws | wo) >= 0.5
    wd = align._norm_words("窓を閉めて鍵をかけろ。")
    assert len(ws & wd) / len(ws | wd) < 0.5

    # Mixed Latin + Japanese extracts both Latin stems and Japanese bigrams
    mixed = align.signature("AstarionとGaleが来た。", P, stems=True, lang=ja)
    assert "astari" in mixed.stems and "gale" in mixed.stems and "来た" in mixed.stems


def test_ref_bin_japanese_single_particle_change():
    ja = langs.get("ja")
    t = align.signature("重い木の扉を開けて金の鍵を取れ。", P, stems=True, lang=ja)
    r = align.signature("重い木の扉を開けて金の鍵も取れ。", P, stems=True, lang=ja)
    assert align._ref_bin(t, r) in {"r3", "r4", "r5"}


def test_unicode_digits_normalized_for_alignment():
    en, ar = langs.get("en"), langs.get("ar")
    s = align.signature("Deal 150 damage to Gale.", P, lang=en)
    t = align.signature("ألحق ١٥٠ ضرراً بغيل.", P, stems=True, lang=ar)
    assert s.digits == ("150",)
    assert t.digits == ("150",)
    feats = dict(align.features(t, s, None))
    assert feats["dig"] == "same"
    model = align.default_model(en, ar)
    assert model.score(t, s, None, model.center) > align.WEAK

    # Fullwidth digits with decimal point also normalize to ASCII
    s_dec = align.signature("Costs 150.5 gold.", P, lang=en)
    t_dec = align.signature("費用は１５０.５ゴールド。", P, stems=True, lang=langs.get("ja"))
    assert s_dec.digits == t_dec.digits == ("150.5",)

    # Truly different numerals still produce dig="diff"
    t_diff = align.signature("ألحق ٢٠٠ ضرراً بغيل.", P, stems=True, lang=ar)
    assert dict(align.features(t_diff, s, None))["dig"] == "diff"


def test_default_model_adapts_center_and_caps_for_language_pairs(tmp_path):
    en, de, ja, zh = langs.get("en"), langs.get("de"), langs.get("ja"), langs.get("zh-hans")

    # Bare default_model() preserves original align_default.json values
    base = align.default_model()
    assert base.center == pytest.approx(0.1072, abs=1e-4)
    assert base.table["caps"][10] < -1.0

    # EN -> ZH: expansion-derived negative center, zeroed caps weights
    en_zh = align.default_model(en, zh)
    assert en_zh.center == pytest.approx(math.log(zh.expansion / en.expansion), abs=1e-6)
    assert en_zh.center != pytest.approx(0.1072, abs=1e-2)
    assert all(v == 0.0 for v in en_zh.table["caps"].values())

    # JA -> EN: uncased source also zeroes caps weights
    ja_en = align.default_model(ja, en)
    assert ja_en.center == pytest.approx(math.log(en.expansion / ja.expansion), abs=1e-6)
    assert all(v == 0.0 for v in ja_en.table["caps"].values())

    # EN -> DE: both cased -> keeps non-zero caps weights and uses expansion ratio
    en_de = align.default_model(en, de)
    assert en_de.center == pytest.approx(math.log(de.expansion / en.expansion), abs=1e-6)
    assert en_de.table["caps"][10] == base.table["caps"][10]

    # Short EN -> ZH batch (< 5 lines) uses pair-adapted center and scores above WEAK
    proj = _dummy_project(tmp_path, "en_zh", "English", "zh-hans")
    try:
        m = align.model_for(proj)
        assert m.center == pytest.approx(math.log(zh.expansion / en.expansion), abs=1e-6)
        short_lines = [
            ("Open the heavy wooden door and take the golden key from the table.", "打开沉重的木门，从桌子上拿走金钥匙。", None),
            ("Where did Gale hide the ancient scroll?", "盖尔把古老的卷轴藏在哪里了？", None),
            ("Stop right there! Do not move!", "站住！别动！", None),
        ]
        for src_text, tgt_text, _ in short_lines:
            s_sig = align.signature(src_text, P, lang=en)
            t_sig = align.signature(tgt_text, P, stems=True, lang=zh)
            assert m.score(t_sig, s_sig, None, m.center) > align.WEAK
        assert align.check_lines(proj, short_lines) == {}
    finally:
        db.close_pool(proj.folder / "localie.db")


def test_source_lang_resolution_and_multiscript_check_and_repair(tmp_path):
    # Resolution covers names, codes, aliases, and safe fallback to English
    assert align._source_lang(SimpleNamespace(config={"source_lang": "Japanese"})).code == "ja"
    assert align._source_lang(SimpleNamespace(config={"source_lang": "Arabic"})).code == "ar"
    assert align._source_lang(SimpleNamespace(config={"source_lang": "Thai"})).code == "th"
    assert align._source_lang(SimpleNamespace(config={"source_lang": "zh-hant"})).code == "zh-hant"
    assert align._source_lang(SimpleNamespace(config={})).code == "en"
    assert align._source_lang(SimpleNamespace(config={"source_lang": "Klingon"})).code == "en"

    # JA -> EN: questions and multi-sentence lines score > WEAK and pass check_lines + repair_reply
    ja_proj = _dummy_project(tmp_path, "ja_en", "Japanese", "en")
    try:
        ja_lines = [
            ("誰ですか？答えなさい。", "Who are you? Answer me.", None),
            ("止まれ！今すぐ動くな！", "Stop! Do not move right now!", None),
            ("やあ、AstarionとGaleが来た。", "Hey, Astarion and Gale arrived.", None),
            ("古い扉を開けて鍵を取れ。", "Open the old door and take the key.", None),
        ]
        ja_m = align.model_for(ja_proj)
        ja_lang, en_lang = langs.get("ja"), langs.get("en")
        for s_txt, t_txt, _ in ja_lines:
            s_sig = align.signature(s_txt, P, lang=ja_lang)
            t_sig = align.signature(t_txt, P, stems=True, lang=en_lang)
            assert ja_m.score(t_sig, s_sig, None, ja_m.center) > align.WEAK
        assert align.check_lines(ja_proj, ja_lines) == {}
        order = [1, 2, 3, 4]
        sources = {i + 1: ja_lines[i][0] for i in range(4)}
        updates = {i + 1: {"text": ja_lines[i][1]} for i in range(3)}  # stopped 1 line early, not slipped
        fixed, slip = align.repair_reply(ja_proj, order, updates, 0, sources, {})
        assert slip is None and fixed == updates
    finally:
        db.close_pool(ja_proj.folder / "localie.db")

    # AR -> EN: Arabic question marks and multi-sentence lines score > WEAK and pass check_lines + repair_reply
    ar_proj = _dummy_project(tmp_path, "ar_en", "Arabic", "en")
    try:
        ar_lines = [
            ("من أنت؟ سألتك سؤالاً. أجب!", "Who are you? I asked you a question. Answer!", None),
            ("هل أنت هنا؟ أين غيل؟", "Are you here? Where is Gale?", None),
            ("ألحق ١٥٠ ضرراً بالعدو.", "Deal 150 damage to the enemy.", None),
            ("افتح الباب القديم وخذ المفتاح.", "Open the old door and take the key.", None),
        ]
        ar_m = align.model_for(ar_proj)
        ar_lang, en_lang = langs.get("ar"), langs.get("en")
        for s_txt, t_txt, _ in ar_lines:
            s_sig = align.signature(s_txt, P, lang=ar_lang)
            t_sig = align.signature(t_txt, P, stems=True, lang=en_lang)
            assert ar_m.score(t_sig, s_sig, None, ar_m.center) > align.WEAK
        assert align.check_lines(ar_proj, ar_lines) == {}
        order = [1, 2, 3, 4]
        sources = {i + 1: ar_lines[i][0] for i in range(4)}
        updates = {i + 1: {"text": ar_lines[i][1]} for i in range(3)}
        fixed, slip = align.repair_reply(ar_proj, order, updates, 0, sources, {})
        assert slip is None and fixed == updates
    finally:
        db.close_pool(ar_proj.folder / "localie.db")

    # Saved per-project align_model in SQLite still takes precedence when trained_on >= MIN_TRAIN
    saved_proj = _dummy_project(tmp_path, "saved_ja", "English", "ja")
    try:
        custom = align.Model({"len": {0: 2.5}, "caps": {10: -0.5}}, trained_on=align.MIN_TRAIN, center=-0.42)
        db.set_meta(saved_proj.conn, "align_model", custom.to_json())
        loaded = align.model_for(saved_proj)
        assert loaded.trained_on == align.MIN_TRAIN
        assert loaded.center == pytest.approx(-0.42)
        assert loaded.table["caps"][10] == pytest.approx(-0.5)
    finally:
        db.close_pool(saved_proj.folder / "localie.db")

