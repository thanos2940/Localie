"""End-to-end: import -> glossary -> translate -> review -> QA -> build, on a synthetic pak."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from localie.adapters import bg3
from localie.adapters.bg3 import lslib
from localie.core import build, glossary, qa, tasks
from localie.core.project import Project

from .fixtures import fake_greek, make_english_pak

GREEK_PAK = Path(r"P:\Projects\Localie\English Translated old.pak")


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / "English.pak")
    p = Project.create("BG3 Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    yield p
    p.close()


def _fill(work: Path, mapping: dict[int, str]) -> None:
    out = []
    for line in work.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^(\d+)\| ", line)
        if m and int(m.group(1)) in mapping:
            line = f"{m.group(1)}| {mapping[int(m.group(1))]}"
        out.append(line)
    work.write_text("\n".join(out) + "\n", encoding="utf-8")


def test_import_classifies_and_skips(project):
    rows = {r["uid"]: r for r in project.conn.execute("SELECT * FROM units")}
    assert len(rows) == 20
    assert rows["h0009"]["status"] == "skip" and rows["h0009"]["kind"] == "dev"
    assert rows["h0016"]["status"] == "skip"
    assert rows["h0002"]["kind"] == "narration"
    assert rows["h0004"]["kind"] == "rules"
    assert rows["h0003"]["kind"] == "name"
    assert rows["h0013"]["kind"] == "book"


def test_rejects_target_language_source(tmp_path, monkeypatch):
    if not GREEK_PAK.is_file():
        pytest.skip("Greek reference pak not present")
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    p = Project.create("Wrong", "bg3", "Greek", "el", source_path=str(GREEK_PAK))
    with pytest.raises(ValueError, match="looks like a translation"):
        p.import_source()
    p.close()


def test_glossary_bootstrap_and_task(project):
    res = glossary.bootstrap(project.conn, min_freq=2, adapter=project.adapter)
    terms = {r["term"]: dict(r) for r in project.conn.execute("SELECT * FROM glossary")}
    assert "Shadowheart" in terms and terms["Shadowheart"]["freq"] >= 3
    assert "Disadvantage" in terms and "tooltip" in (terms["Disadvantage"]["note"] or "")
    assert "Gauntlet of Shar" in terms
    info = tasks.claim(project, kind="glossary", agent="test")
    work = Path(info["path"]) / tasks.GLOSSARY_WORK
    text = work.read_text(encoding="utf-8")
    nums = {term: int(n) for n, term in re.findall(r"^(\d+)\| (.+)$", text, re.M)}
    answers = {
        "Shadowheart": "Σάντοουχαρτ | character | feminine",
        "Disadvantage": "Μειονέκτημα | mechanic | neuter | κανόνας D&D",
        "Gauntlet of Shar": "Γάντι της Σαρ | location | neuter",
        "Absolute": "Απόλυτο | organization | neuter",
    }
    _fill(work, {n: answers.get(t, "-") for t, n in nums.items()})
    r = tasks.submit(project, info["id"])
    assert r["ok"], r
    g = {r["term"]: dict(r) for r in project.conn.execute("SELECT * FROM glossary")}
    assert g["Shadowheart"]["translation"] == "Σάντοουχαρτ" and g["Shadowheart"]["status"] == "proposed"
    assert g["Shadowheart"]["case_sensitive"] == 1
    m = glossary.matcher(project.conn)
    found = {h["term"] for h in m.find("Ask Shadowheart's friends about the Gauntlets of Shar.")}
    assert {"Shadowheart", "Gauntlet of Shar"} <= found


def test_translate_check_submit_propagate_review_build(project):
    glossary.ingest_new_terms(project.conn, [
        {"term": "Shadowheart", "translation": "Σάντοουχαρτ", "type": "character", "gender": "feminine"},
        {"term": "Disadvantage", "translation": "Μειονέκτημα", "type": "mechanic", "gender": "neuter"},
    ], "test")
    done = 0
    for _ in range(10):
        info = tasks.claim(project, agent="test")
        if info is None:
            break
        folder = Path(info["path"])
        brief = (folder / tasks.BRIEF).read_text(encoding="utf-8")
        assert "Game context" in brief and "Style rules" in brief
        manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        rows = {int(n): project.conn.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
                for n, uid in manifest["items"].items()}
        greek = {}
        for n, u in rows.items():
            src = u["source"]
            if u["uid"] == "h0004":
                greek[n] = ('Οι επιτιθέμενοι έχουν <LSTag Tooltip="Disadvantage">Μειονέκτημα</LSTag> στις '
                            '<LSTag Tooltip="AttackRoll">Ζαριές Επίθεσης</LSTag> εναντίον αυτού του πλάσματος.')
            elif u["uid"] == "h0005":
                greek[n] = "Προκαλεί [1] ζημιά φωτιάς σε όλα τα πλάσματα σε ακτίνα [2]."
            elif u["uid"] == "h0015":
                greek[n] = "Γραμμή ένα\\nΓραμμή δύο"
            elif u["uid"] == "h0020":
                greek[n] = 'Είσαι <LSTag Type="Status" Tooltip="BLINDED">Τυφλωμένος</LSTag> μέχρι το τέλος του γύρου σου.'
            elif u["uid"] == "h0006":
                greek[n] = "<i>Φύγε.</i>"
            elif u["uid"] == "h0017":
                greek[n] = "Σάντοουχαρτ"
            else:
                greek[n] = fake_greek(src.replace("Shadowheart", "Σάντοουχαρτ"))
                if "<br>" in src:
                    greek[n] = "Αγαπημένε μου,<br><br>Μην με ακολουθήσεις.<br><br>Δική σου."
        work = folder / tasks.WORK
        # first: break a tag on purpose and check that it is caught
        bad = dict(greek)
        for n, u in rows.items():
            if u["uid"] == "h0004":
                bad[n] = "Οι επιτιθέμενοι έχουν Μειονέκτημα."
        _fill(work, bad)
        r = tasks.check(project, info["id"])
        if any(u["uid"] == "h0004" for u in rows.values()):
            assert any(i["code"] == "markup" for issues in r["errors"].values() for i in issues)
            assert not tasks.submit(project, info["id"])["ok"]
        _fill(work, greek)
        r = tasks.submit(project, info["id"])
        assert r["ok"], (r["errors"], r["problems"], r["remaining"])
        done += r["saved"]
    st = {r["uid"]: dict(r) for r in project.conn.execute("SELECT * FROM units")}
    assert all(st[u]["status"] == "translated" for u in ("h0006", "h0007", "h0008"))
    assert st["h0007"]["origin"] == "propagated" and st["h0007"]["target"] == "<i>Φύγε.</i>"
    assert st["h0015"]["target"] == "Γραμμή ένα\nΓραμμή δύο"
    assert st["h0009"]["status"] == "skip"

    # review pass: change one line, keep the rest
    first_kinds = []
    while (info := tasks.claim(project, kind="review", agent="test")) is not None:
        work = Path(info["path"]) / tasks.WORK
        text = work.read_text(encoding="utf-8")
        assert "#   EN:" in text
        first_kinds.append(info["id"])
        text = text.replace("Γραμμή ένα\\nΓραμμή δύο", "Πρώτη γραμμή\\nΔεύτερη γραμμή")
        work.write_text(text, encoding="utf-8")
        r = tasks.submit(project, info["id"])
        assert r["ok"], r
    assert len(first_kinds) >= 2
    row = project.conn.execute("SELECT * FROM units WHERE uid='h0015'").fetchone()
    assert row["status"] == "checked" and row["origin"] == "review:test"
    assert row["target"] == "Πρώτη γραμμή\nΔεύτερη γραμμή"
    untouched = project.conn.execute("SELECT status, origin FROM units WHERE uid='h0003'").fetchone()
    assert untouched["status"] == "checked" and untouched["origin"] == "agent:test"

    summary = qa.run(project)
    assert summary["checked"] >= 15

    rep = build.build(project, fallback="source")
    assert rep["verified"], rep
    out = {e.uid: e.text for e in bg3.extract(rep["path"])}
    assert out["h0006"] == "<i>Φύγε.</i>"
    assert out["h0009"] == "| MoveTo Combat <br>NarrativeArch_Start v5 |"
    if lslib.available():
        assert rep.get("lslib_files") == 3


def test_keep_marker_is_accepted_and_english_keeps_are_flagged(project):
    info = tasks.claim(project, agent="test", unit_kind="description", commands=False)
    work = Path(info["path"]) / tasks.WORK
    nums = [int(n) for n in re.findall(r"^(\d+)\| ", work.read_text(encoding="utf-8"), re.M)]
    _fill(work, {n: "=" for n in nums})              # the model says: keep these as they are
    r = tasks.check(project, info["id"])
    assert r["done"] == len(nums) and not r["errors"]
    assert any(i["code"] == "kept" for issues in r["warnings"].values() for i in issues)  # English sentences: look again


def test_release_returns_units(project):
    info = tasks.claim(project, agent="test")
    n = project.conn.execute("SELECT count(*) FROM units WHERE task_id=?", (info["id"],)).fetchone()[0]
    assert n == info["unit_count"]
    tasks.release(project, info["id"])
    assert project.conn.execute("SELECT count(*) FROM units WHERE status='claimed'").fetchone()[0] == 0


def test_batch_submit_glossary_reject_keep_propose(project):
    glossary.bootstrap(project.conn, min_freq=2, adapter=project.adapter)
    info = tasks.claim(project, kind="glossary", agent="test")
    work = Path(info["path"]) / tasks.GLOSSARY_WORK
    nums = {term: int(n) for n, term in re.findall(r"^(\d+)\| (.+)$", work.read_text(encoding="utf-8"), re.M)}
    assert {"Shadowheart", "Disadvantage", "Gauntlet of Shar"} <= set(nums)
    answers = {
        "Shadowheart": "=",
        "Disadvantage": "Μειονέκτημα | mechanic | neuter | κανόνας D&D | dice rule",
        "Gauntlet of Shar": "-",
    }
    _fill(work, {n: answers.get(t, "-") for t, n in nums.items()})
    res = tasks.submit(project, info["id"])
    assert res["ok"] and res["saved"] == len(nums) and res["released"] == 0
    g = {r["term"]: dict(r) for r in project.conn.execute("SELECT * FROM glossary")}
    assert g["Shadowheart"]["translation"] == "Shadowheart" and g["Shadowheart"]["keep_original"] == 1
    assert g["Shadowheart"]["status"] == "proposed"
    assert g["Disadvantage"]["translation"] == "Μειονέκτημα" and g["Disadvantage"]["sense"] == "dice rule"
    assert g["Gauntlet of Shar"]["status"] == "rejected"


def test_batch_submit_partial_and_duplicate_source_hash(project):
    # Insert 3 units sharing one source_hash: 2 will be placed in the same batch, 1 stays unclaimed as a twin.
    project.conn.executemany(
        "INSERT INTO units(uid, source, source_hash, kind, status) VALUES (?,?,?,?,?)",
        [
            ("dup1", "Strike true.", "dup_hash_1", "dialogue", "new"),
            ("dup2", "Strike true.", "dup_hash_1", "dialogue", "new"),
            ("dup3", "Strike true.", "dup_hash_1", "dialogue", "new"),
            ("bad1", "Hit [1] target.", "bad_hash_1", "dialogue", "new"),
        ],
    )
    ids = {r["uid"]: r["id"] for r in project.conn.execute("SELECT id, uid FROM units WHERE uid IN ('dup1','dup2','dup3','bad1')")}
    task_id = "manual-dup-translate"
    folder = project.path("work", task_id)
    folder.mkdir(parents=True, exist_ok=True)
    project.conn.execute(
        "INSERT INTO tasks(id, kind, status, agent, unit_count, path, created_at) VALUES (?,?,?,?,?,?,?)",
        (task_id, "translate", "open", "test", 3, str(folder), "2026-01-01T00:00:00+00:00"),
    )
    project.conn.executemany(
        "UPDATE units SET status='claimed', task_id=? WHERE id=?",
        [(task_id, ids["dup1"]), (task_id, ids["dup2"]), (task_id, ids["bad1"])],
    )
    (folder / tasks.MANIFEST).write_text(json.dumps({
        "task_id": task_id,
        "kind": "translate",
        "items": {"1": ids["dup1"], "2": ids["dup2"], "3": ids["bad1"]},
        "sources": {"1": "Strike true.", "2": "Strike true.", "3": "Hit [1] target."},
    }), encoding="utf-8")
    (folder / tasks.WORK).write_text(
        "1| Χτύπα σωστά.\n2| Χτύπα δυνατά.\n3| Χτύπα στόχο.\n", encoding="utf-8"
    )

    res = tasks.submit(project, task_id, partial=True)
    assert res["ok"] and res["saved"] == 2 and res["released"] == 1
    rows = {r["uid"]: dict(r) for r in project.conn.execute("SELECT * FROM units WHERE uid IN ('dup1','dup2','dup3','bad1')")}
    assert rows["dup1"]["target"] == "Χτύπα σωστά." and rows["dup1"]["status"] == "translated"
    assert rows["dup2"]["target"] == "Χτύπα δυνατά." and rows["dup2"]["status"] == "translated"
    # In a translate batch, sequential execution propagates the FIRST saved unit to 'new' twins.
    assert rows["dup3"]["target"] == "Χτύπα σωστά." and rows["dup3"]["origin"] == "propagated"
    assert rows["bad1"]["status"] == "new" and rows["bad1"]["attempts"] == 1 and rows["bad1"]["flags"]

    # Now review both dup1 and dup2 in one review batch: sequential execution propagates the LAST changed unit.
    rev_id = "manual-dup-review"
    rev_folder = project.path("work", rev_id)
    rev_folder.mkdir(parents=True, exist_ok=True)
    project.conn.execute(
        "INSERT INTO tasks(id, kind, status, agent, unit_count, path, created_at) VALUES (?,?,?,?,?,?,?)",
        (rev_id, "review", "open", "test", 2, str(rev_folder), "2026-01-01T00:00:00+00:00"),
    )
    project.conn.executemany(
        "UPDATE units SET task_id=? WHERE id=?",
        [(rev_id, ids["dup1"]), (rev_id, ids["dup2"])],
    )
    (rev_folder / tasks.MANIFEST).write_text(json.dumps({
        "task_id": rev_id,
        "kind": "review",
        "items": {"1": ids["dup1"], "2": ids["dup2"]},
        "sources": {"1": "Strike true.", "2": "Strike true."},
        "before": {"1": "Χτύπα σωστά.", "2": "Χτύπα δυνατά."},
    }), encoding="utf-8")
    (rev_folder / tasks.WORK).write_text("1| Πρώτη εκδοχή.\n2| Δεύτερη εκδοχή.\n", encoding="utf-8")

    rev_res = tasks.submit(project, rev_id)
    assert rev_res["ok"] and rev_res["saved"] == 2
    rows = {r["uid"]: dict(r) for r in project.conn.execute("SELECT * FROM units WHERE uid IN ('dup1','dup2','dup3')")}
    assert rows["dup1"]["status"] == "checked" and rows["dup1"]["target"] == "Πρώτη εκδοχή."
    assert rows["dup2"]["status"] == "checked" and rows["dup2"]["target"] == "Δεύτερη εκδοχή."
    assert rows["dup3"]["target"] == "Δεύτερη εκδοχή." and rows["dup3"]["origin"] == "propagated"
