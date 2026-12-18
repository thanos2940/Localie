"""Tests for per-string translation risk scoring."""
from __future__ import annotations

import json

import pytest

from localie.adapters import bg3
from localie.core import align, db, glossary, langs, markup, qa, risk, tasks
from localie.core.project import Project
from localie.server import app as server_app
from localie.server import runner as runner_mod
from localie.server.runner import Runner

from .fixtures import DIALOGUE, fake_greek, make_english_pak
from .test_runner import FAKE, wait_done
from .test_server_guard import GOOD, TOKEN, call


@pytest.fixture()
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    db.init(c)
    yield c
    c.close()


def _flag(code: str) -> dict:
    return markup.issue(markup.WARNING, code, code)


def _add_unit(
    conn,
    uid: str,
    source: str = "Hello",
    target: str | None = "Γεια",
    status: str = "translated",
    origin: str | None = "agent:claude",
    attempts: int = 0,
    flags: list[dict] | str | None = None,
    kind: str = "dialogue",
) -> int:
    raw_flags = flags if isinstance(flags, str) else (json.dumps(flags) if flags is not None else None)
    cur = conn.execute(
        "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, attempts, flags) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (uid, source, uid, kind, target, status, origin, attempts, raw_flags),
    )
    return cur.lastrowid


def _risk_of(conn, unit_id: int) -> int:
    return conn.execute("SELECT risk FROM units WHERE id=?", (unit_id,)).fetchone()[0]


def test_score_table():
    assert risk.score(None, "Hello there, traveller.", "Γεια σου, ταξιδιώτη.") == 0
    assert risk.score([_flag("glossary")], "Hello", "Γεια") == 40
    assert risk.score([_flag("glossary"), _flag("glossary")], "Hello", "Γεια") == 40
    assert risk.score([_flag("glossary"), _flag("length")], "Hello", "Γεια") == 58
    assert risk.score([_flag("shifted")], "Hello", "Γεια") == 90
    assert risk.score([_flag("empty")], "Hello", "") == 100
    assert risk.score([{"code": "something-new"}], "Hello", "Γεια") == 30
    assert risk.score(None, "Hello", "Γεια", attempts=2) == 28
    assert risk.score(None, "Hello", "Γεια", attempts=9) == 39
    assert risk.score(None, "Hello", "Γεια", history=2) == 20
    assert risk.score(None, "Hello", "Γεια", history=1) == 0
    assert risk.score(None, "a" * 40, "β" * 10) == 25
    assert risk.score([_flag("length")], "a" * 40, "β" * 10) == 30
    assert risk.score(None, "OK", "β" * 30) == 0
    assert risk.score([_flag("shifted")], "Hello", "Γεια", origin="human") == 0
    assert risk.score([_flag("shifted")], "Hello", "Γεια", status="reviewed") == 0
    assert risk.score([_flag("shifted")], "Hello", "Γεια", status="checked") >= risk.BLOCKING_FLOOR
    assert risk.score([_flag("glossary")], "Hello", "Γεια", status="checked") == 20


def test_rescore_writes_only_what_changed(conn):
    a = _add_unit(conn, "u1", flags=[_flag("shifted")])
    b = _add_unit(conn, "u2")
    c = _add_unit(conn, "u3", target=None, status="new", origin=None)
    d = _add_unit(conn, "u4", origin="human", flags=[_flag("markup")])
    conn.execute("UPDATE units SET risk=50 WHERE id=?", (c,))

    res = risk.rescore(conn)
    assert res == {"scored": 3, "changed": 1, "risky": 1}
    assert _risk_of(conn, a) == 90
    assert _risk_of(conn, b) == 0
    assert _risk_of(conn, c) == 0
    assert _risk_of(conn, d) == 0

    again = risk.rescore(conn)
    assert again["changed"] == 0


def test_rescore_counts_history(conn):
    uid = _add_unit(conn, "u1")
    conn.execute("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                 (uid, "Πρώτη", "agent:claude", "2026-01-01T00:00:00Z"))
    conn.execute("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                 (uid, "Δεύτερη", "agent:claude", "2026-01-01T00:01:00Z"))

    risk.rescore(conn)
    assert _risk_of(conn, uid) == 20


def test_rescore_some_ids(conn):
    first_id = _add_unit(conn, "u1", flags=[_flag("shifted")])
    second_id = _add_unit(conn, "u2", flags=[_flag("shifted")])
    new_id = _add_unit(conn, "u3", target=None, status="new", origin=None)
    conn.execute("UPDATE units SET risk=50 WHERE id=?", (new_id,))

    res = risk.rescore(conn, ids=[first_id])
    assert res == {"scored": 1, "changed": 1, "risky": 1}
    assert _risk_of(conn, first_id) == 90
    assert _risk_of(conn, second_id) == 0
    assert _risk_of(conn, new_id) == 50


def test_rescore_survives_bad_flags(conn):
    uid = _add_unit(conn, "u1", flags="not json")

    res = risk.rescore(conn)
    assert res == {"scored": 1, "changed": 0, "risky": 0}
    assert _risk_of(conn, uid) == 0


def test_threshold(conn):
    assert risk.threshold(conn, 20) == 0

    for i, r in enumerate([90, 80, 70, 60, 50, 40, 30, 0, 0, 0]):
        uid = _add_unit(conn, f"u{i}")
        conn.execute("UPDATE units SET risk=? WHERE id=?", (r, uid))

    assert risk.threshold(conn, 20) == 80
    assert risk.threshold(conn, 50) == 50
    assert risk.threshold(conn, 90) == 1
    assert risk.threshold(conn, 100) == 0
    assert risk.threshold(conn, 0) == 101


def test_summary(conn):
    assert risk.summary(conn) == {"total": 0, "bands": {"high": 0, "medium": 0, "low": 0, "none": 0}}

    for i, r in enumerate([90, 80, 70, 60, 50, 40, 30, 0, 0, 0]):
        uid = _add_unit(conn, f"u{i}")
        conn.execute("UPDATE units SET risk=? WHERE id=?", (r, uid))

    assert risk.summary(conn) == {"total": 10, "bands": {"high": 3, "medium": 3, "low": 1, "none": 3}}


def test_severity_stratification_and_warning_ceiling():
    blocking_newlines = markup.issue(markup.ERROR, "newlines", "line breaks differ")
    non_strict_newlines = markup.issue(markup.WARNING, "newlines", "line breaks differ")
    blocked_flag = markup.issue(markup.WARNING, "blocked", "refused by safety filter")

    assert risk.score([blocking_newlines], "One\nTwo", "Ένα Δύο") >= 70
    assert risk.score([blocked_flag], "Hello", "Γεια") >= 70
    assert risk.score([blocking_newlines], "One\nTwo", "Ένα Δύο", status="checked") >= 70
    assert risk.score([non_strict_newlines], "One\nTwo", "Ένα Δύο") < 70

    # Every blocking code scores >= 70 even when stored with level='warning'
    for code in risk.BLOCKING_CODES:
        assert risk.score([_flag(code)], "Hello", "Γεια") >= 70, code

    # Combined minor warnings + max retries + retranslation cap at <= 65
    minor_flags = [_flag("punctuation"), _flag("emphasis"), _flag("asterisks")]
    minor_score = risk.score(minor_flags, "Hello", "Γεια", attempts=3, history=2)
    assert minor_score <= 65
    assert minor_score < risk.score([blocking_newlines], "One\nTwo", "Ένα Δύο")
    assert minor_score < risk.score([blocked_flag], "Hello", "Γεια")

    # Even piling on every non-blocking warning never crosses the warning ceiling
    many_warnings = [
        _flag("glossary"), _flag("inconsistent"), _flag("latin"), _flag("length"),
        _flag("align_margin"), _flag("batch_slip"), _flag("cross_slot"),
    ]
    assert risk.score(many_warnings, "a" * 40, "β" * 10, attempts=3, history=3) == risk.WARNING_CEILING


def test_cjk_and_default_length_bands():
    src = "The ancient gate opens slowly before the weary travellers."  # 58 chars
    ja_tgt = "古の門が旅人たちの前で開く。" + "あ" * 5  # 19 chars -> ratio ~0.33
    zh_tgt = "古老的大门在疲惫的旅人面前缓缓打开。"[:17]  # 17 chars -> ratio ~0.29-0.30
    ko_tgt = "오래된 문이 지친 여행자들 앞에서 열린다"  # 22 chars -> ratio ~0.38

    assert risk.score(None, src, ja_tgt, lang=langs.get("ja")) == 0
    assert risk.score(None, src, ja_tgt, lang="ja") == 0
    assert risk.score(None, src, zh_tgt, lang=langs.get("zh")) == 0
    assert risk.score(None, src, zh_tgt, lang=langs.get("zh-hans")) == 0
    assert risk.score(None, src, zh_tgt, lang=langs.get("zh-hant")) == 0
    assert risk.score(None, src, ko_tgt, lang=langs.get("ko")) == 0

    # Default (no lang) preserves backward-compatible (0.5, 2.6) band
    assert risk.score(None, src, ja_tgt) == 25
    assert risk.score(None, src, ja_tgt, lang=langs.get("el")) == 25

    # Genuinely truncated CJK still triggers length risk
    assert risk.score(None, src, "門。", lang=langs.get("ja")) == 25

    # markup.validate uses target language length_band without false CJK length warnings
    ja_issues = markup.validate(src, ja_tgt, bg3, langs.get("ja"), "dialogue")
    assert not any(i["code"] == "length" for i in ja_issues), ja_issues
    zh_issues = markup.validate(src, zh_tgt, bg3, langs.get("zh"), "dialogue")
    assert not any(i["code"] == "length" for i in zh_issues), zh_issues
    # Truncated CJK still warns in markup.validate
    trunc_issues = markup.validate(src, "門。", bg3, langs.get("ja"), "dialogue")
    assert any(i["code"] == "length" for i in trunc_issues)


def test_align_margin_warning_and_review_priority(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    sources = [(f"d{i:03d}", t) for i, t in enumerate(DIALOGUE)]
    pak = make_english_pak(tmp_path / "English.pak", sources)
    p = Project.create("Align Margin Test", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        info = tasks.claim(p, agent="test", unit_kind="dialogue", max_units=12, commands=False)
        folder = p.path("work", info["id"])
        manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        nums = sorted(int(n) for n in manifest["sources"])
        assert len(nums) >= 10

        # Build clean translations, then make a single line have a severely weak own alignment score
        # (different punctuation, numbers, and length) without creating a 3-line shifted run.
        target_n = nums[5]
        bad_tgt = "Ναι?! 12345 99999!"
        work_lines = []
        for n in nums:
            src = manifest["sources"][str(n)]
            tgt = bad_tgt if n == target_n else fake_greek(src)
            work_lines.append(f"{n}| {tasks.escape(tgt)}")
        (folder / tasks.WORK).write_text("\n".join(work_lines) + "\n", encoding="utf-8")

        # Verify own[i] < align.WEAK on target_n without triggering a shifted error
        model = align.default_model()
        src_sigs = [align.signature(manifest["sources"][str(n)], bg3.PROTECTED) for n in nums]
        tgt_map = {n: (bad_tgt if n == target_n else fake_greek(manifest["sources"][str(n)])) for n in nums}
        tgt_sigs = [align.signature(tgt_map[n], bg3.PROTECTED, True, True) for n in nums]
        weak_out: dict[int, float] = {}
        shifts = align.find_shifts(src_sigs, tgt_sigs, [None] * len(nums), model, weak_out=weak_out)
        assert shifts == {}
        assert 5 in weak_out and weak_out[5] < align.WEAK

        # tasks.check emits non-blocking align_margin warning (not an error)
        chk = tasks.check(p, info["id"])
        assert target_n not in chk["errors"]
        assert any(w["code"] == "align_margin" for w in chk["warnings"].get(target_n, []))

        # tasks.submit saves align_margin into units.flags and gives it medium risk
        sub = tasks.submit(p, info["id"], agent="test")
        assert sub["ok"]
        target_uid = manifest["items"][str(target_n)]
        row = p.conn.execute("SELECT flags, risk FROM units WHERE id=?", (target_uid,)).fetchone()
        saved_flags = json.loads(row["flags"] or "[]")
        assert any(f["code"] == "align_margin" for f in saved_flags)
        assert 40 <= row["risk"] < 70

        # qa.run also preserves/emits align_margin into units.flags
        summary = qa.run(p)
        assert summary["by_code"].get("align_margin", 0) >= 1

        # In review claim, the align_margin unit ranks ahead of clean lines
        rev = tasks.claim(p, kind="review", agent="test", max_units=1, commands=False)
        claimed_id = p.conn.execute(
            "SELECT ref_id FROM task_items WHERE task_id=? ORDER BY n", (rev["id"],)
        ).fetchone()[0]
        assert claimed_id == target_uid
    finally:
        p.close()


def test_batch_slip_flags_surviving_units_and_records_meta(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    monkeypatch.setenv("FAKE_MODE", "slip")

    pak = make_english_pak(tmp_path / "English.pak", [(f"d{i:03d}", t) for i, t in enumerate(DIALOGUE)])
    p = Project.create("Slip Risk Test", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"]})
        wait_done(r)

        rows = p.conn.execute("SELECT id, flags, risk FROM units WHERE status='translated'").fetchall()
        slipped_rows = [
            row for row in rows
            if any(f.get("code") == "batch_slip" for f in json.loads(row["flags"] or "[]"))
        ]
        assert slipped_rows, "Expected surviving lines from slipped batch to carry batch_slip warning"
        assert all(40 <= row["risk"] < 70 for row in slipped_rows)

        # Model slip count is persisted in the existing meta table
        slips_meta = db.get_meta(p.conn, "model_slips")
        assert isinstance(slips_meta, dict) and slips_meta.get("fake-1", 0) >= 1
    finally:
        p.close()


def test_cross_slot_propagated_copies_flagged(conn):
    src_id = _add_unit(conn, "u_src", source="Hold", target="Κράτα", kind="dialogue")
    conn.execute("UPDATE units SET source_hash='h_hold', grp='conv_1' WHERE id=?", (src_id,))

    same_slot = _add_unit(conn, "u_same", source="Hold", target="Κράτα", origin="propagated", kind="dialogue")
    conn.execute("UPDATE units SET source_hash='h_hold', grp='conv_1' WHERE id=?", (same_slot,))

    diff_kind = _add_unit(conn, "u_kind", source="Hold", target="Κράτα", origin="propagated", kind="name")
    conn.execute("UPDATE units SET source_hash='h_hold', grp='conv_1' WHERE id=?", (diff_kind,))

    diff_grp = _add_unit(conn, "u_grp", source="Hold", target="Κράτα", origin="propagated", kind="dialogue")
    conn.execute("UPDATE units SET source_hash='h_hold', grp='conv_2' WHERE id=?", (diff_grp,))

    risk.rescore_with_copies(conn, [src_id])

    assert _risk_of(conn, src_id) == 0
    assert _risk_of(conn, same_slot) == 0
    for uid in (diff_kind, diff_grp):
        raw = conn.execute("SELECT flags, risk FROM units WHERE id=?", (uid,)).fetchone()
        flags = json.loads(raw["flags"] or "[]")
        assert any(f["code"] == "cross_slot" for f in flags)
        assert raw["risk"] == 35


def test_glossary_update_flags_stale_translations_and_rescores(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(server_app, "PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / "English.pak", [
        ("g001", "The Emerald Grove is no longer safe."),
        ("g002", "The road ahead is quiet and empty."),
    ])
    p = Project.create("Glossary Risk Test", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        with db.Tx(p.conn):
            cur = p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status) VALUES "
                "('Emerald Grove', 'Σμαραγδένιο Άλσος', 'location', 'approved')"
            )
            gid = cur.lastrowid
            p.conn.execute(
                "UPDATE units SET target='Το Σμαραγδένιο Άλσος δεν είναι πια ασφαλές.', "
                "status='translated', origin='agent:test', risk=0 WHERE uid='g001'"
            )
            p.conn.execute(
                "UPDATE units SET target='Ο δρόμος μπροστά είναι ήσυχος και άδειος.', "
                "status='translated', origin='agent:test', risk=0 WHERE uid='g002'"
            )

        # Updating the approved glossary term flags g001 and rescores it into medium risk
        status, body = call(
            "PUT",
            f"/api/p/{p.slug}/glossary/{gid}",
            {**GOOD, **TOKEN, "content-type": "application/json"},
            json.dumps({"translation": "Κοιλάδα των Σμαραγδιών"}).encode("utf-8"),
        )
        assert status == 200, body
        payload = json.loads(body)
        if payload.get("propagation_job"):
            import time
            from localie.server import jobs
            end = time.time() + 10.0
            while time.time() < end:
                j = jobs.get(payload["propagation_job"])
                if j and j["status"] != "running":
                    break
                time.sleep(0.01)

        r1 = p.conn.execute("SELECT flags, risk FROM units WHERE uid='g001'").fetchone()
        r2 = p.conn.execute("SELECT flags, risk FROM units WHERE uid='g002'").fetchone()
        assert any(f["code"] == "glossary" for f in json.loads(r1["flags"] or "[]"))
        assert r1["risk"] == 40
        assert r2["flags"] is None and r2["risk"] == 0
    finally:
        p.close()


def test_review_floor_and_claim_prioritize_blocking_errors_under_20_percent_cap(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    sources = [(f"u{i:02d}", f"The quiet road number {i} leads to the old harbour town.") for i in range(10)]
    pak = make_english_pak(tmp_path / "English.pak", sources)
    p = Project.create("Floor Precedence", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        with db.Tx(p.conn):
            for uid, _ in sources:
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid=?",
                    (f"Ο ήσυχος δρόμος {uid} οδηγεί στην παλιά πόλη του λιμανιού.", uid),
                )
            # 2 blocking errors (20% of 10): blocked (70) and shifted (90) to also verify exact risk DESC ordering
            p.conn.execute(
                "UPDATE units SET flags=? WHERE uid='u01'",
                (json.dumps([markup.issue(markup.ERROR, "newlines", "line breaks differ")]),),
            )
            p.conn.execute(
                "UPDATE units SET flags=? WHERE uid='u02'",
                (json.dumps([markup.issue(markup.ERROR, "shifted", "slipped line")]),),
            )
            # 3 noisy warning + retry units that previously outranked blocking errors
            noisy_flags = json.dumps([_flag("punctuation"), _flag("emphasis"), _flag("asterisks")])
            for uid in ("u03", "u04", "u05"):
                p.conn.execute("UPDATE units SET flags=?, attempts=3 WHERE uid=?", (noisy_flags, uid))
                uid_id = p.conn.execute("SELECT id FROM units WHERE uid=?", (uid,)).fetchone()[0]
                p.conn.execute("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                               (uid_id, "v1", "agent:test", "2026-01-01T00:00:00Z"))
                p.conn.execute("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                               (uid_id, "v2", "agent:test", "2026-01-01T00:01:00Z"))
            risk.rescore(p.conn, lang=p.lang)

        floor = risk.review_floor(p.conn, 20)
        assert floor >= 70
        info = tasks.claim(p, kind="review", agent="test", commands=False, min_risk=floor)
        claimed = [
            r[0] for r in p.conn.execute(
                "SELECT u.uid FROM task_items t JOIN units u ON u.id=t.ref_id WHERE t.task_id=? ORDER BY t.n",
                (info["id"],),
            )
        ]
        # Both blocking-error units (u01 and u02) are claimed under the 20% cap, excluding all noisy warning units
        assert set(claimed) == {"u01", "u02"}
        assert tasks.claim(p, kind="review", agent="test", commands=False, min_risk=floor) is None
    finally:
        p.close()

