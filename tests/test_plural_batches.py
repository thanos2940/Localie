"""Strings with plural forms through the agents' workspace: brief, answer, check, submit, review, build."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from localie.core import build, db, gamefolder, plurals, tasks
from localie.core import project as proj_mod
from localie.core.project import unit_hash

PO = (
    'msgid ""\nmsgstr ""\n"Language: en\\n"\n\n'
    'msgid "Leave the camp"\nmsgstr ""\n\n'
    'msgid "%d iron sword"\nmsgid_plural "%d iron swords"\nmsgstr[0] ""\nmsgstr[1] ""\n'
)
ANDROID = (
    '<?xml version="1.0" encoding="utf-8"?>\n<resources>\n'
    '    <plurals name="swords">\n'
    '        <item quantity="one">%d iron sword</item>\n'
    '        <item quantity="other">%d iron swords</item>\n'
    '    </plurals>\n</resources>\n'
)


def _project(tmp_path: Path, monkeypatch, name: str = "game.po", text: str = PO, fmt: str = "po", opts=None):
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", tmp_path / "projects")
    (tmp_path / "projects").mkdir()
    game = tmp_path / "game"
    game.mkdir()
    (game / name).write_text(text, encoding="utf-8", newline="")
    created = gamefolder.create_project("Plural Quest", "Greek", "el", str(game), [
        {"path": name, "format": fmt, "options": opts or {}, "language": "en", "install": "replace", "strings": 2}],
        "Plural Quest", {"id": "custom"})
    p = proj_mod.Project(tmp_path / "projects" / created["slug"])
    p.update_settings({"auto_pretranslate_tm": False, "share_tm": False})
    return p


@pytest.fixture
def po(tmp_path, monkeypatch):
    p = _project(tmp_path, monkeypatch)
    yield p
    p.close()


def _answer(info: dict, texts: dict[str, str]) -> None:
    work = Path(info["path"]) / tasks.WORK
    out = []
    for line in work.read_text(encoding="utf-8").splitlines():
        num, sep, body = line.partition("| ")
        out.append(f"{num}| {texts[body]}" if sep and num.isdigit() else line)
    work.write_text("\n".join(out) + "\n", encoding="utf-8")


def _sword(p):
    return p.conn.execute("SELECT * FROM units WHERE source='%d iron sword' AND status!='obsolete'").fetchone()


def test_plural_batch_is_translated_in_all_forms_and_reviewed(po):
    info = tasks.claim(po, agent="test")
    text = (Path(info["path"]) / tasks.WORK).read_text(encoding="utf-8")
    assert "| %d iron sword ¦ %d iron swords" in text
    assert "answer with 2 forms separated by ¦" in text
    ctx = json.loads((Path(info["path"]) / tasks.CONTEXT).read_text(encoding="utf-8"))
    assert sum(1 for x in ctx["plurals"] if x) == 1

    # one form only: asked again, not saved half
    _answer(info, {"%d iron sword ¦ %d iron swords": "%d σιδερένιο σπαθί", "Leave the camp": "Φύγε από τον καταυλισμό"})
    report = tasks.check(po, info["id"])
    assert [i["code"] for errs in report["errors"].values() for i in errs] == ["plural"]

    # a form that lost its number is an error that names the form
    work = Path(info["path"]) / tasks.WORK
    work.write_text(work.read_text(encoding="utf-8").replace(
        "| %d σιδερένιο σπαθί", "| %d σιδερένιο σπαθί ¦ σιδερένια σπαθιά"), encoding="utf-8")
    report = tasks.check(po, info["id"])
    assert any(i["msg"].startswith("other: ") for errs in report["errors"].values() for i in errs)

    work.write_text(work.read_text(encoding="utf-8").replace("¦ σιδερένια", "¦ %d σιδερένια"), encoding="utf-8")
    assert tasks.submit(po, info["id"])["ok"]
    row = _sword(po)
    assert row["target"] == "%d σιδερένιο σπαθί"
    assert plurals.parse(row["plural_forms"]) == {"one": "%d σιδερένιο σπαθί", "other": "%d σιδερένια σπαθιά"}

    review = tasks.claim(po, kind="review", agent="test")
    text = (Path(review["path"]) / tasks.WORK).read_text(encoding="utf-8")
    assert "EN: %d iron sword ¦ %d iron swords" in text
    assert "| %d σιδερένιο σπαθί ¦ %d σιδερένια σπαθιά" in text
    work = Path(review["path"]) / tasks.WORK
    work.write_text(text.replace("%d σιδερένια σπαθιά", "%d σιδερένιες σπάθες"), encoding="utf-8")
    assert tasks.submit(po, review["id"])["ok"]
    row = _sword(po)
    assert (row["status"], row["origin"]) == ("checked", "review:test")
    texts, _ = build.collect_texts(po)
    assert texts[row["uid"]] == {"one": "%d σιδερένιο σπαθί", "other": "%d σιδερένιες σπάθες"}


def test_kept_plural_keeps_both_source_forms(po):
    info = tasks.claim(po, agent="test")
    _answer(info, {"%d iron sword ¦ %d iron swords": "=", "Leave the camp": "Φύγε από τον καταυλισμό"})
    assert tasks.submit(po, info["id"])["ok"]
    assert plurals.parse(_sword(po)["plural_forms"]) == {"one": "%d iron sword", "other": "%d iron swords"}


def test_export_never_leaves_a_plural_form_empty_or_stale(po):
    uid = _sword(po)["uid"]
    with db.Tx(po.conn):
        po.conn.execute("UPDATE units SET target='%d σπαθί', status='translated' WHERE uid=?", (uid,))
    assert build.collect_texts(po)[0][uid] == {"one": "%d σπαθί", "other": "%d σπαθί"}
    with db.Tx(po.conn):
        po.conn.execute("UPDATE units SET plural_forms=? WHERE uid=?",
                        (json.dumps({"one": "%d σπαθί", "other": "%d σπαθιά"}), uid))
        po.conn.execute("UPDATE units SET target='%d ξίφος' WHERE uid=?", (uid,))       # e.g. find & replace
    assert build.collect_texts(po)[0][uid] == {"one": "%d ξίφος", "other": "%d σπαθιά"}
    with db.Tx(po.conn):
        po.conn.execute("UPDATE units SET target=NULL WHERE uid=?", (uid,))
    assert _sword(po)["plural_forms"] is None


def test_translations_from_before_plural_units_are_kept(po):
    """The two forms of a gettext plural used to be strings of their own."""
    row = _sword(po)
    with db.Tx(po.conn):
        po.conn.execute("UPDATE units SET source_plural=NULL, source_hash=?, target='%d σπαθί', status='reviewed' "
                        "WHERE id=?", (unit_hash("%d iron sword"), row["id"]))
        po.conn.execute("INSERT INTO units(uid, kind, source, source_hash, target, status) VALUES (?,?,?,?,?,?)",
                        (row["uid"] + "#plural", "ui", "%d iron swords", unit_hash("%d iron swords"), "%d σπαθιά", "reviewed"))
    res = po.import_source()
    assert (res["changed"], res["obsolete"]) == (0, 1)
    row = _sword(po)
    assert (row["status"], row["source_plural"]) == ("reviewed", "%d iron swords")
    assert plurals.parse(row["plural_forms"]) == {"one": "%d σπαθί", "other": "%d σπαθιά"}
    assert po.import_source()["changed"] == 0


def test_android_translations_from_before_plural_units_are_kept(tmp_path, monkeypatch):
    p = _project(tmp_path, monkeypatch, "strings.xml", ANDROID, "xml_table", {"layout": "android"})
    try:
        uid = _sword(p)["uid"]
        with db.Tx(p.conn):
            p.conn.execute("DELETE FROM units")
            for cat, src, tgt in (("one", "%d iron sword", "%d σπαθί"), ("other", "%d iron swords", "%d σπαθιά")):
                p.conn.execute("INSERT INTO units(uid, kind, source, source_hash, target, status) VALUES (?,?,?,?,?,?)",
                               (f"{uid}[{cat}]", "ui", src, unit_hash(src), tgt, "reviewed"))
        p.import_source()
        row = _sword(p)
        assert row["status"] == "translated"
        assert plurals.parse(row["plural_forms"]) == {"one": "%d σπαθί", "other": "%d σπαθιά"}
    finally:
        p.close()


def test_a_changed_plural_alone_counts_as_a_source_change(tmp_path, monkeypatch):
    p = _project(tmp_path, monkeypatch)
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='%d σπαθί', status='translated' WHERE source='%d iron sword'")
        f = tmp_path / "game" / "game.po"
        f.write_text(PO.replace("%d iron swords", "%d swords of iron"), encoding="utf-8", newline="")
        assert gamefolder.refresh(p, dry_run=True)["import"]["diffs"][0]["new_source"].endswith("¦ %d swords of iron")
        assert gamefolder.refresh(p)["import"]["changed"] == 1
        assert _sword(p)["status"] == "new"
    finally:
        p.close()


def test_bulk_replace_changes_every_plural_form(po, monkeypatch):
    from localie.server import app as server

    from .test_units_bulk import _post_bulk

    monkeypatch.setattr(server, "PROJECTS_DIR", proj_mod.PROJECTS_DIR)
    forms = {"one": "%d παλιό σπαθί", "other": "%d παλιά σπαθιά"}
    unit = _sword(po)
    with db.Tx(po.conn):
        po.conn.execute("UPDATE units SET target=?, plural_forms=?, status='translated' WHERE id=?",
                        (forms["one"], json.dumps(forms, ensure_ascii=False), unit["id"]))
    change = {"ids": [unit["id"]], "action": "replace", "find": "σπαθί", "replace": "ξίφος"}

    status, dry = _post_bulk(po.slug, {**change, "dry_run": True})
    assert status == 200 and dry["matched"] == 1
    assert json.loads(_sword(po)["plural_forms"]) == forms

    status, res = _post_bulk(po.slug, {**change, "dry_run": False})
    assert status == 200 and res["updated"] == 1
    status, res = _post_bulk(po.slug, {**change, "find": "σπαθιά", "replace": "ξίφη", "dry_run": False})
    assert status == 200 and res["updated"] == 1          # the text is only in the form for several

    row = _sword(po)
    assert json.loads(row["plural_forms"]) == {"one": "%d παλιό ξίφος", "other": "%d παλιά ξίφη"}
    assert row["target"] in ("%d παλιό ξίφος", "%d παλιά ξίφη")
    last = po.conn.execute("SELECT plural_forms FROM history ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert json.loads(last)["other"] == "%d παλιά ξίφη"
