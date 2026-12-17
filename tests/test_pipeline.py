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
