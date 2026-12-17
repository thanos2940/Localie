"""Translations that land on the wrong line: detection, repair of slipped replies, QA, sending back."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from localie.adapters import bg3
from localie.core import align, qa, tasks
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
