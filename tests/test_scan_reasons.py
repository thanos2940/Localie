"""The scan says why it found nothing, never picks the engine's own tables, and knows old Unity games."""
from __future__ import annotations

import struct

from localie.archives import unity
from localie.scan import engines, scanner
from localie.scan.scanner import Resource


def test_an_empty_folder_is_called_empty(tmp_path):
    rep = scanner.scan(tmp_path)
    assert rep.resources == [] and "empty" in rep.notes[0]


def test_unity_4_is_recognised_without_its_player_dll():
    paths = ["never_alone.exe", "never_alone_data/maindata", "never_alone_data/resources.assets"]
    assert engines.guess(paths)[0].id == "unity"


def locres(member: str, strings: int = 30000, language: str = "en") -> Resource:
    return Resource(path="Game/Content/Paks/Game-Windows.pak", member=member, container="ue_pak", format="locres",
                    language=language, strings=strings, prose=0.9, support="archive")


def test_the_engines_own_tables_are_never_the_games_text():
    engine = locres("Engine/Content/Localization/Engine/en/Engine.locres")
    plugin = locres("Engine/Plugins/Online/OnlineSubsystem/Content/Localization/OnlineSubsystem/en/OnlineSubsystem.locres", 12)
    resources = [engine, plugin]
    scanner._choose(scanner.Report(root="x"), resources, "en", "el")
    assert not engine.selected and not plugin.selected and "engine's own" in engine.why
    assert engine.engine_text and plugin.engine_text
    files = [("Game/Content/Paks/Game-Windows.pak", 10), ("Game/Content/Paks/Game-Windows.utoc", 10)]
    why = scanner._why_nothing(files, resources, {"unreal5"}, chosen=False)
    assert "inside the game's assets" in why


def test_a_project_never_takes_the_engines_tables_even_when_the_page_sends_them(tmp_path, monkeypatch):
    import json
    import time

    from localie.core.project import Project
    from localie.server import app as server
    from localie.server import jobs

    from .test_gamefolder import unreal_like
    from .test_server_guard import GOOD, TOKEN, call

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(server, "PROJECTS_DIR", tmp_path / "projects")
    root = unreal_like(tmp_path / "game")
    rep = scanner.scan(root, "en", "el")
    game = next(r for r in rep.resources if r.selected)
    fake_engine = {**game.__dict__, "id": "r99", "engine_text": True}
    body = {"name": "Guarded", "target_code": "el", "target_lang": "Greek", "game_dir": str(root),
            "resources": [game.__dict__ | {"id": game.id}, fake_engine], "title": rep.title, "engine": rep.engine}
    status, out = call("POST", "/api/projects/from-scan", {**GOOD, **TOKEN, "Content-Type": "application/json"},
                       json.dumps(body, default=str).encode())
    assert status == 200, out
    job = json.loads(out)["job"]
    for _ in range(500):
        if jobs.get(job)["status"] != "running":
            break
        time.sleep(0.02)
    assert jobs.get(job)["status"] == "done", jobs.get(job)
    p = Project(tmp_path / "projects" / "guarded")
    try:
        assert [r["id"] for r in p.adapter.manifest["resources"]] == [game.id]
    finally:
        p.close()


def test_the_games_own_table_is_still_chosen_next_to_the_engines():
    engine = locres("Engine/Content/Localization/Engine/en/Engine.locres")
    game = locres("Game/Content/Localization/Game/en/Game.locres", 4000)
    resources = [engine, game]
    scanner._choose(scanner.Report(root="x"), resources, "en", "el")
    assert game.selected and not engine.selected
    assert scanner._why_nothing([], resources, {"unreal4"}, chosen=True) == ""


def test_encrypted_archives_are_named_even_when_some_text_was_found():
    locked = Resource(path="Game/Content/Paks/pakchunk0-Windows.pak", container="ue_pak", support="detected",
                      why="pakchunk0-Windows.pak: the pak index is encrypted (AES).")
    assert "1 of the game's .pak archives is encrypted" in scanner._why_nothing([], [locked], {"unreal5"}, chosen=False)
    partly = scanner._why_nothing([], [locked], {"unreal5"}, chosen=True)
    assert partly.startswith("Most of the game's text is probably not in this list")


def test_a_font_file_is_cut_out_of_its_object_without_walking_it():
    from localie.core import fontfix
    ttf = fontfix.font_bytes("open-sans-regular")
    pad = (-len(ttf)) & 3
    raw = struct.pack("<i", 5) + b"Arial" + b"\0" * 3 + b"\x07" * 40 + struct.pack("<I", len(ttf)) + ttf + b"\0" * pad + b"\0" * 12
    assert unity._font_blob(raw) == ("Arial", ttf)
    assert unity._font_blob(struct.pack("<i", 5) + b"Arial" + b"\0" * 60) == ("Arial", b"")     # a system font
