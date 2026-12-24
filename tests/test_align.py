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
    en, fr, ja, zh = langs.get("en"), langs.get("fr"), langs.get("ja"), langs.get("zh-hans")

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

    # EN -> FR: both cased with standard noun casing -> keeps non-zero caps weights and uses expansion ratio
    en_fr = align.default_model(en, fr)
    assert en_fr.center == pytest.approx(math.log(fr.expansion / en.expansion), abs=1e-6)
    assert en_fr.table["caps"][10] == base.table["caps"][10]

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


def test_typology_flags_and_default_model_adaptation():
    en, el, fr, de, th = langs.get("en"), langs.get("el"), langs.get("fr"), langs.get("de"), langs.get("th")
    base = align.default_model()

    # Profile flag values and backward-compatible defaults
    assert th.uses_sentence_periods is False and th.capitalizes_nouns is False
    assert de.capitalizes_nouns is True and de.uses_sentence_periods is True
    assert en.uses_sentence_periods is True and en.capitalizes_nouns is False
    assert fr.uses_sentence_periods is True and fr.capitalizes_nouns is False
    manual = langs.Language("zz", "Zed", None)
    assert manual.uses_sentence_periods is True and manual.capitalizes_nouns is False

    # EN -> EL keeps the exact base model unchanged
    assert align.default_model(en, el) is base

    # EN -> DE and DE -> EN neutralize caps while preserving other signals
    for src_l, tgt_l in ((en, de), (de, en)):
        m = align.default_model(src_l, tgt_l)
        assert all(v == 0.0 for v in m.table["caps"].values())
        assert m.table["sent"] == base.table["sent"]
        assert m.table["end"] == base.table["end"]
        for feat in ("len", "dig", "tag", "q", "ex", "star", "ref"):
            assert m.table[feat] == base.table[feat]

    # Same noun-capitalizing cased typology (DE -> DE) preserves caps weights
    de_de = align.default_model(de, de)
    assert de_de.table["caps"] == base.table["caps"]

    # EN -> TH and TH -> EN neutralize caps, sent, and period-containing end keys only
    for src_l, tgt_l in ((en, th), (th, en)):
        m = align.default_model(src_l, tgt_l)
        assert all(v == 0.0 for v in m.table["caps"].values())
        assert all(v == 0.0 for v in m.table["sent"].values())
        for k, v in m.table["end"].items():
            if "." in str(k):
                assert v == 0.0, (src_l.code, tgt_l.code, k, v)
            else:
                assert v == base.table["end"][k], (src_l.code, tgt_l.code, k, v)
        for active_key in ("??", "!!", "……", "::", "?w", "!w", "ww"):
            assert m.table["end"][active_key] == base.table["end"][active_key]
        for feat in ("len", "dig", "tag", "q", "ex", "star", "ref"):
            assert m.table[feat] == base.table[feat]

    # Cache key distinguishes synthetic profiles that differ only by typology flags
    custom_std = langs.Language("xx-typ", "TestStd", None, cased=True, uses_sentence_periods=True, capitalizes_nouns=False)
    custom_noper = langs.Language("xx-typ", "TestNoPer", None, cased=True, uses_sentence_periods=False, capitalizes_nouns=False)
    custom_nouns = langs.Language("xx-typ", "TestNouns", None, cased=True, uses_sentence_periods=True, capitalizes_nouns=True)
    m_std = align.default_model(en, custom_std)
    m_noper = align.default_model(en, custom_noper)
    m_nouns = align.default_model(en, custom_nouns)
    assert m_std.table["sent"] == base.table["sent"]
    assert all(v == 0.0 for v in m_noper.table["sent"].values())
    assert m_noper.table["end"][".w"] == 0.0
    assert m_std.table["caps"] == base.table["caps"]
    assert all(v == 0.0 for v in m_nouns.table["caps"].values())


def test_thai_aligned_and_shifted_batches_and_truncated_replies(tmp_path):
    en, th = langs.get("en"), langs.get("th")
    model_en_th = align.default_model(en, th)
    model_th_en = align.default_model(th, en)

    # 1. Aligned Thai multi-sentence batch (period-free Thai vs multi-sentence English)
    multi_pairs = [
        ("Open the gate. Step inside quietly.", "เปิดประตูออก ก้าวเข้าไปข้างในอย่างเงียบๆ"),
        ("Check the chest. Take the silver ring.", "ตรวจสอบหีบสมบัติ หยิบแหวนเงินออกมา"),
        ("The guards are awake. Stay near the wall. Move slowly.", "ทหารยามตื่นอยู่ ชิดกำแพงไว้ เคลื่อนที่อย่างช้าๆ"),
        ("We found the map. It leads north.", "เราเจอแผนที่แล้ว มันชี้ไปทางเหนือ"),
        ("Close the shutters. Blow out the candle. Wait for my signal.", "ปิดบานหน้าต่าง เป่าเทียนให้ดับ รอสัญญาณจากข้า"),
        ("The bridge is broken. Find another path.", "สะพานพังแล้ว หาเส้นทางอื่นเถอะ"),
        ("Take this potion. Drink it before battle.", "รับยานี้ไป ดื่มมันก่อนการต่อสู้"),
        ("Listen closely. The footsteps are getting closer. Hide now.", "ตั้งใจฟังให้ดี เสียงฝีเท้ากำลังใกล้เข้ามา ซ่อนตัวเดี๋ยวนี้"),
        ("The key is rusty. Turn it gently.", "กุญแจขึ้นสนิมแล้ว ค่อยๆ บิดมันเบาๆ"),
        ("Leave the camp at dawn. Do not look back.", "ออกจากค่ายตอนรุ่งสาง อย่าหันหลังกลับไปมอง"),
    ]
    m_src = [align.signature(s, P, lang=en) for s, _ in multi_pairs]
    m_tgt = [align.signature(t, P, stems=True, lang=th) for _, t in multi_pairs]
    assert all(s.sents >= 1 and t.sents == 0 and s.end == "." and t.end == "w" for s, t in zip(m_src, m_tgt))
    assert align.find_shifts(m_src, m_tgt, [None] * len(m_src), model_en_th) == {}
    order = list(range(1, len(multi_pairs) + 1))
    assert align.realign(
        order,
        {n: m_tgt[n - 1] for n in order[:5]},
        {n: m_src[n - 1] for n in order},
        {},
        5,
        model_en_th,
    )["slipped"] == {}

    # 2. Aligned Thai single-sentence batch (period-free Thai vs period-terminated English)
    single_pairs = [
        ("The old blacksmith forged a heavy blade for the guard.", "ช่างตีเหล็กชราตีดาบหนักให้ทหารยาม"),
        ("A cold wind swept across the empty courtyard.", "ลมหนาวพัดผ่านลานกว้างที่ว่างเปล่า"),
        ("The merchant counted every coin on the wooden table.", "พ่อค้านับเหรียญทุกเหรียญบนโต๊ะไม้"),
        ("Shadows stretched along the narrow stone corridor.", "เงาทอดยาวไปตามทางเดินหินแคบๆ"),
        ("She placed the lantern beside the cellar door.", "เธอวางตะเกียงไว้ข้างประตูห้องใต้ดิน"),
        ("The messenger arrived from the northern citadel.", "ผู้ส่งสารเดินทางมาถึงจากป้อมปราการทางเหนือ"),
        ("Fresh bread smelled warm inside the village tavern.", "ขนมปังอบใหม่ส่งกลิ่นหอมอุ่นในโรงเตี๊ยมหมู่บ้าน"),
        ("The captain ordered the archers to hold their fire.", "หัวหน้ากองสั่งให้นักธนูรอคำสั่งยิง"),
        ("Dust settled over the forgotten library shelves.", "ฝุ่นเกาะหนาบนชั้นหนังสือในห้องสมุดที่ถูกลืม"),
        ("The river froze completely during the long winter.", "แม่น้ำกลายเป็นน้ำแข็งทั้งหมดตลอดฤดูหนาวอันยาวนาน"),
    ]
    s_src = [align.signature(s, P, lang=en) for s, _ in single_pairs]
    s_tgt = [align.signature(t, P, stems=True, lang=th) for _, t in single_pairs]
    assert align.find_shifts(s_src, s_tgt, [None] * len(s_src), model_en_th) == {}
    assert align.realign(
        order,
        {n: s_tgt[n - 1] for n in order[:5]},
        {n: s_src[n - 1] for n in order},
        {},
        5,
        model_en_th,
    )["slipped"] == {}

    # Project-level check_lines and repair_reply on truncated aligned Thai reply
    proj = _dummy_project(tmp_path, "en_th_aligned", "English", "th")
    try:
        assert align.check_lines(proj, [(s, t, None) for s, t in multi_pairs]) == {}
        sources_map = {n: multi_pairs[n - 1][0] for n in order}
        trunc_updates = {n: {"text": multi_pairs[n - 1][1]} for n in order[:5]}
        fixed, slip = align.repair_reply(proj, order, trunc_updates, 0, sources_map, {})
        assert slip is None and fixed == trunc_updates
    finally:
        db.close_pool(proj.folder / "localie.db")

    # 3. Reverse direction (TH -> EN) stays aligned without false shifts or moves
    rev_src = [align.signature(t, P, lang=th) for _, t in multi_pairs]
    rev_tgt = [align.signature(s, P, stems=True, lang=en) for s, _ in multi_pairs]
    assert align.find_shifts(rev_src, rev_tgt, [None] * len(rev_src), model_th_en) == {}
    assert align.realign(
        order,
        {n: rev_tgt[n - 1] for n in order[:5]},
        {n: rev_src[n - 1] for n in order},
        {},
        5,
        model_th_en,
    )["slipped"] == {}

    # 4. Genuinely shifted Thai run (offset by 3) is still detected and repaired via length, digits, tags, and ?/!
    rich_pairs = [
        ("Who goes there?", "ใครอยู่ตรงนั้น?"),
        ("Deal [1] fire damage to <LSTag Tooltip=\"X\">foes</LSTag>.", "สร้างความเสียหายไฟ [1] หน่วยแก่ <LSTag Tooltip=\"X\">ศัตรู</LSTag>"),
        ("Stop right now!", "หยุดเดี๋ยวนี้!"),
        ("Bring 250 gold coins to the quartermaster.", "นำเหรียญทอง 250 เหรียญไปให้พลาธิการ"),
        ("Wait...", "เดี๋ยวก่อน..."),
        ("Where did you hide the 3 silver keys?", "เจ้าซ่อนกุญแจเงิน 3 ดอกไว้ที่ไหน?"),
        ("Run!", "หนีไป!"),
        ("Collect [1] herbs and 12 glass vials for the alchemist in the lower district.", "เก็บสมุนไพร [1] ต้นและขวดแก้ว 12 ใบให้นักเล่นแร่แปรธาตุในย่านล่าง"),
        ("Are you ready?", "เจ้าพร้อมหรือยัง?"),
        ("Pay 40 gold!", "จ่ายมา 40 เหรียญทอง!"),
        ("Restore [1] health to <LSTag Tooltip=\"Y\">allies</LSTag> within 9 meters.", "ฟื้นฟูพลังชีวิต [1] หน่วยให้ <LSTag Tooltip=\"Y\">พันธมิตร</LSTag> ภายใน 9 เมตร"),
        ("Never!", "ไม่มีทาง!"),
        ("Why did the 7 torches go out?", "ทำไมคบเพลิงทั้ง 7 อันถึงดับลง?"),
        ("Move!", "ขยับไป!"),
        ("Craft [1] iron arrows using 18 feathers at the workbench near the gate.", "สร้างลูกธนูเหล็ก [1] ดอกโดยใช้ขนนก 18 เส้นที่โต๊ะช่างใกล้ประตู"),
        ("Did you hear that?", "เจ้าได้ยินเสียงนั้นไหม?"),
        ("Defend the wall!", "ปกป้องกำแพงไว้!"),
        ("Deliver 500 rations to [1] soldiers at the outpost.", "ส่งเสบียง 500 ชุดให้ทหาร [1] นายที่ด่านหน้า"),
    ]
    r_src = [align.signature(s, P, lang=en) for s, _ in rich_pairs]
    r_tgt = [align.signature(t, P, stems=True, lang=th) for _, t in rich_pairs]
    assert align.find_shifts(r_src, r_tgt, [None] * len(r_src), model_en_th) == {}
    shifted_tgt = r_tgt[:5] + r_tgt[8:] + [None] * 3
    found = align.find_shifts(r_src, shifted_tgt, [None] * len(r_src), model_en_th)
    assert len(found) >= 8
    assert not (set(found) & set(range(0, 4)))
    assert all(d == 3 for d, _ in found.values())

    r_order = list(range(1, len(rich_pairs) + 1))
    realign_res = align.realign(
        r_order,
        {n: t for n, t in zip(r_order, r_tgt[:5] + r_tgt[8:])},
        {n: s for n, s in zip(r_order, r_src)},
        {},
        3,
        model_en_th,
    )
    assert realign_res["evidence"] >= align.REALIGN_EVIDENCE
    assert all(realign_res["slipped"].get(n) == n + 3 for n in range(7, len(rich_pairs) - 2))
    assert not any(n in realign_res["slipped"] for n in range(1, 5))


def test_german_aligned_and_shifted_batches_and_truncated_replies(tmp_path):
    en, de = langs.get("en"), langs.get("de")
    model_en_de = align.default_model(en, de)
    model_de_en = align.default_model(de, en)

    # 1. Aligned German batch with heavy common-noun capitalization (s.caps == 0, t.caps >= 3)
    noun_pairs = [
        ("The hunter carried his sword and shield through the dark forest.", "Der Jäger trug sein Schwert und seinen Schild durch den dunklen Wald."),
        ("A merchant placed bread, cheese, and wine on the wooden table.", "Ein Händler stellte Brot, Käse und Wein auf den hölzernen Tisch."),
        ("The guards watched the bridge and the gate from the high tower.", "Die Wachen beobachteten die Brücke und das Tor vom hohen Turm."),
        ("Our blacksmith mended the armor, helmet, and boots before dawn.", "Unser Schmied flickte die Rüstung, den Helm und die Stiefel vor dem Morgengrauen."),
        ("The traveler hid the map, compass, and lantern inside the cellar.", "Der Reisende versteckte die Karte, den Kompass und die Laterne im Keller."),
        ("Cold rain drummed against the roof, windows, and stone walls.", "Kalter Regen prasselte gegen das Dach, die Fenster und die Mauern."),
        ("The scholar copied names, dates, and spells into a leather book.", "Der Gelehrte schrieb Namen, Daten und Zauber in ein Buch aus Leder."),
        ("A thief stole the ring, necklace, and purse from the sleeping noble.", "Ein Dieb stahl den Ring, die Kette und den Beutel vom schlafenden Adeligen."),
        ("The captain gathered arrows, torches, and rope near the harbor.", "Der Hauptmann sammelte Pfeile, Fackeln und Seile nahe dem Hafen."),
        ("We found dust, bones, and rusted chains behind the iron door.", "Wir fanden Staub, Knochen und verrostete Ketten hinter der eisernen Tür."),
    ]
    n_src = [align.signature(s, P, lang=en) for s, _ in noun_pairs]
    n_tgt = [align.signature(t, P, stems=True, lang=de) for _, t in noun_pairs]
    assert all(s.caps == 0 and t.caps == 3 for s, t in zip(n_src, n_tgt))
    assert align.find_shifts(n_src, n_tgt, [None] * len(n_src), model_en_de) == {}
    order = list(range(1, len(noun_pairs) + 1))
    assert align.realign(
        order,
        {n: n_tgt[n - 1] for n in order[:5]},
        {n: n_src[n - 1] for n in order},
        {},
        5,
        model_en_de,
    )["slipped"] == {}

    # Project-level check_lines and repair_reply on truncated aligned German reply
    proj = _dummy_project(tmp_path, "en_de_aligned", "English", "de")
    try:
        assert align.check_lines(proj, [(s, t, None) for s, t in noun_pairs]) == {}
        sources_map = {n: noun_pairs[n - 1][0] for n in order}
        trunc_updates = {n: {"text": noun_pairs[n - 1][1]} for n in order[:5]}
        fixed, slip = align.repair_reply(proj, order, trunc_updates, 0, sources_map, {})
        assert slip is None and fixed == trunc_updates
    finally:
        db.close_pool(proj.folder / "localie.db")

    # 2. Reverse direction (DE -> EN) stays aligned without false shifts or moves
    rev_src = [align.signature(t, P, lang=de) for _, t in noun_pairs]
    rev_tgt = [align.signature(s, P, stems=True, lang=en) for s, _ in noun_pairs]
    assert align.find_shifts(rev_src, rev_tgt, [None] * len(rev_src), model_de_en) == {}
    assert align.realign(
        order,
        {n: rev_tgt[n - 1] for n in order[:5]},
        {n: rev_src[n - 1] for n in order},
        {},
        5,
        model_de_en,
    )["slipped"] == {}

    # 3. Genuinely shifted German run (offset by 3) is still detected and repaired
    rich_pairs = [
        ("Who opened the heavy iron door?", "Wer hat die schwere Eisentür geöffnet?"),
        ("Deal [1] fire damage to <LSTag Tooltip=\"X\">foes</LSTag>.", "Verursache [1] Feuerschaden an <LSTag Tooltip=\"X\">Feinden</LSTag>."),
        ("Stop right now!", "Halt sofort an!"),
        ("Bring 250 gold coins to the quartermaster.", "Bringe 250 Goldmünzen zum Quartiermeister."),
        ("Wait...", "Warte..."),
        ("Where did you hide the 3 silver keys?", "Wo hast du die 3 silbernen Schlüssel versteckt?"),
        ("Run!", "Lauf!"),
        ("Collect [1] herbs and 12 glass vials for the alchemist in the lower district.", "Sammle [1] Kräuter und 12 Glasfläschchen für den Alchemisten im unteren Bezirk."),
        ("Are you ready?", "Bist du bereit?"),
        ("Pay 40 gold!", "Zahle 40 Gold!"),
        ("Restore [1] health to <LSTag Tooltip=\"Y\">allies</LSTag> within 9 meters.", "Stelle [1] Trefferpunkte bei <LSTag Tooltip=\"Y\">Verbündeten</LSTag> innerhalb von 9 Metern wieder her."),
        ("Never!", "Niemals!"),
        ("Why did the 7 torches go out?", "Warum sind die 7 Fackeln erloschen?"),
        ("Move!", "Beweg dich!"),
        ("Craft [1] iron arrows using 18 feathers at the workbench near the gate.", "Fertige [1] Eisenpfeile mit 18 Federn an der Werkbank nahe dem Tor."),
        ("Did you hear that?", "Hast du das gehört?"),
        ("Defend the wall!", "Verteidige die Mauer!"),
        ("Deliver 500 rations to [1] soldiers at the outpost.", "Liefere 500 Rationen an [1] Soldaten im Außenposten."),
    ]
    r_src = [align.signature(s, P, lang=en) for s, _ in rich_pairs]
    r_tgt = [align.signature(t, P, stems=True, lang=de) for _, t in rich_pairs]
    assert align.find_shifts(r_src, r_tgt, [None] * len(r_src), model_en_de) == {}
    shifted_tgt = r_tgt[:5] + r_tgt[8:] + [None] * 3
    found = align.find_shifts(r_src, shifted_tgt, [None] * len(r_src), model_en_de)
    assert len(found) >= 8
    assert not (set(found) & set(range(0, 4)))
    assert all(d == 3 for d, _ in found.values())

    r_order = list(range(1, len(rich_pairs) + 1))
    realign_res = align.realign(
        r_order,
        {n: t for n, t in zip(r_order, r_tgt[:5] + r_tgt[8:])},
        {n: s for n, s in zip(r_order, r_src)},
        {},
        3,
        model_en_de,
    )
    assert realign_res["evidence"] >= align.REALIGN_EVIDENCE
    assert all(realign_res["slipped"].get(n) == n + 3 for n in range(7, len(rich_pairs) - 2))
    assert not any(n in realign_res["slipped"] for n in range(1, 5))

