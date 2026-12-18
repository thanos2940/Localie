"""Parts of a project's text can be switched off; editor-only label lists are switched off by themselves."""
from __future__ import annotations

import json

import pytest

from localie import archives
from localie.core import gamefolder, sections
from localie.core.project import Project
from localie.scan import scanner

from .test_gamefolder import STORY, asset_text
from .test_uetext import write_container

PRESETS = [f"Preset {name}" for name in ("Accra", "Athens", "Berlin", "Cairo", "Dakar", "Lima", "Oslo", "Rome")] + \
          [f"Cloud Layer {i}" for i in range(30)]
MENU = ["New Game", "Load Game", "Options", "Quit", "Brightness", "Controls"] + [f"Slot {i}" for i in range(30)]


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    root = tmp_path / "game"
    paks = root / "MyGame" / "Content" / "Paks"
    archives.write_patch_pak(paks / "MyGame-Windows.pak", {"MyGame/Config/DefaultGame.ini": b"[x]\n"}, version=11)

    def package(texts, start):
        return b"\x07" * 16 + b"".join(asset_text(3, f"{start + i:032X}", t) for i, t in enumerate(texts))

    write_container(paks / "MyGame-Windows.utoc", [(1, package(STORY, 1)), (1, package(PRESETS, 1000)), (1, package(MENU, 2000))])
    # the directory index is not written by the test helper: sections are named package0, package1, package2
    rep = scanner.scan(root, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("Parts", "Greek", "el", str(root), [r.__dict__ | {"id": r.id} for r in chosen],
                                    rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    yield p
    p.close()


def by_total(project):
    return {s["total"]: s for s in sections.listing(project)}


def test_sections_are_listed_with_counts_and_a_sample(project):
    found = by_total(project)
    assert set(found) == {len(STORY), len(PRESETS), len(MENU)}
    story = found[len(STORY)]
    assert story["sentences"] == len(STORY) and story["sample"][0] == STORY[0] and not story["suggest_skip"]
    assert found[len(PRESETS)]["sentences"] == 0 and found[len(PRESETS)]["suggest_skip"]


def test_switching_a_section_off_and_on(project):
    presets = by_total(project)[len(PRESETS)]
    assert sections.set_skipped(project, [presets["id"]], True) == len(PRESETS)
    after = by_total(project)[len(PRESETS)]
    assert after["skipped"] == len(PRESETS) and after["todo"] == 0
    left = project.conn.execute("SELECT count(*) FROM units WHERE status='new'").fetchone()[0]
    assert left == len(STORY) + len(MENU)
    assert sections.set_skipped(project, [presets["id"]], False) == len(PRESETS)
    assert by_total(project)[len(PRESETS)]["todo"] == len(PRESETS)


def test_translated_strings_are_not_touched(project):
    story = by_total(project)[len(STORY)]
    project.conn.execute("UPDATE units SET target='Πού είμαι;', status='translated' WHERE source=?", (STORY[0],))
    assert sections.set_skipped(project, [story["id"]], True) == len(STORY) - 1
    assert project.conn.execute("SELECT status FROM units WHERE source=?", (STORY[0],)).fetchone()[0] == "translated"


def test_label_lists_are_switched_off_when_a_project_is_made(project):
    out = sections.skip_suggested(project)
    assert out["strings"] == len(PRESETS) and len(out["sections"]) == 1
    assert sections.skip_suggested(project) == {"sections": [], "strings": 0}        # nothing left to do
    assert by_total(project)[len(MENU)]["todo"] == len(MENU), "a menu is labels too, but a player reads it"


def test_a_section_named_like_something_shown_is_never_suggested(project, monkeypatch):
    monkeypatch.setattr(sections, "_title", lambda p, s: "UMG_PauseMenu")
    assert not any(s["suggest_skip"] for s in sections.listing(project))


def test_the_api_lists_and_switches(project, monkeypatch):
    from localie.server import app as server

    from .test_server_guard import GOOD, TOKEN, call

    monkeypatch.setattr(server, "PROJECTS_DIR", project.folder.parent)
    status, body = call("GET", f"/api/p/{project.slug}/sections", {**GOOD, **TOKEN})
    listed = json.loads(body)["sections"]
    assert status == 200 and len(listed) == 3
    target = next(s for s in listed if s["total"] == len(PRESETS))
    status, body = call("POST", f"/api/p/{project.slug}/sections", {**GOOD, **TOKEN, "Content-Type": "application/json"},
                        json.dumps({"ids": [target["id"]], "skip": True}).encode())
    assert status == 200 and json.loads(body) == {"changed": len(PRESETS)}


def test_sections_uses_shared_prose_helper_without_local_duplicate():
    from localie.core import langs

    assert not hasattr(sections, "_is_sentence")
    assert sections.is_prose is langs.is_prose


def test_cjk_asset_section_counts_sentences_and_is_not_suggested_for_skip(tmp_path, monkeypatch):
    from localie.formats import uetext

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    cjk_story = [f"第{i}章の物語がここから始まる。" for i in range(1, 36)]
    texts = (
        [{"ns": "", "key": f"{i:032X}", "text": line, "file": "Chapter01"} for i, line in enumerate(cjk_story, 1)]
        + [{"ns": "", "key": f"{1000 + i:032X}", "text": label, "file": "EditorPresets"} for i, label in enumerate(PRESETS, 1)]
    )
    src = tmp_path / "project_source"
    (src / "originals").mkdir(parents=True)
    (src / "originals" / "Game.uetext").write_bytes(uetext.dump(texts, culture="ja"))
    manifest = {
        "title": "CJKParts",
        "resources": [{
            "id": "r01",
            "path": "MyGame/Content/Localization/Game/ja/Game.locres",
            "format": "uetext",
            "original": "originals/Game.uetext",
            "options": {},
        }],
    }
    (src / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    p = Project.create("CJKParts", "generic", "Greek", "el", source_path=str(src / "manifest.json"))
    try:
        p.import_source()
        found = by_total(p)
        assert len(cjk_story) in found and len(PRESETS) in found
        cjk_sec = found[len(cjk_story)]
        assert cjk_sec["sentences"] == len(cjk_story)
        assert not cjk_sec["suggest_skip"]
        presets_sec = found[len(PRESETS)]
        assert presets_sec["sentences"] == 0
        assert presets_sec["suggest_skip"]
    finally:
        p.close()
