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


def test_unity_layouts_captures_worker_json_and_stderr_errors(tmp_path, monkeypatch):
    import io
    import json
    from localie.archives import unity_layouts

    class FakeProc:
        def __init__(self, stdout_bytes: bytes, stderr_bytes: bytes = b""):
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(stdout_bytes)
            self.stderr = io.BytesIO(stderr_bytes)

        def poll(self):
            return 1

        def wait(self, timeout=None):
            return 1

        def terminate(self):
            pass

    monkeypatch.setattr(
        unity_layouts.subprocess,
        "Popen",
        lambda *a, **kw: FakeProc(json.dumps({"ready": False, "error": "No module named TypeTreeGeneratorAPI"}).encode() + b"\n"),
    )
    lay = unity_layouts.Layouts(tmp_path, "2022.3.1f1")
    assert lay.nodes("Assembly-CSharp", "DialogText") is None
    assert lay.dead is True
    assert "No module named TypeTreeGeneratorAPI" in lay.error

    monkeypatch.setattr(
        unity_layouts.subprocess,
        "Popen",
        lambda *a, **kw: FakeProc(b"", b"Traceback: ImportError: native dll missing\n"),
    )
    lay2 = unity_layouts.Layouts(tmp_path, "2022.3.1f1")
    assert lay2.nodes("Assembly-CSharp", "DialogText") is None
    assert lay2.dead is True
    assert "native dll missing" in lay2.error


def test_unity_scan_surfaces_typetree_error_and_skip_counters_in_notes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from localie import archives

    data_dir = tmp_path / "Game_Data"
    data_dir.mkdir()
    (tmp_path / "UnityPlayer.dll").write_bytes(b"MZ")
    assets_file = data_dir / "resources.assets"
    assets_file.write_bytes(b"UnityFS" + b"\x00" * 300)

    class BrokenTextAsset:
        type = SimpleNamespace(name="TextAsset")
        path_id = 1
        assets_file = SimpleNamespace(unity_version="2022.3.1f1")

        def read(self):
            raise RuntimeError("corrupt text asset")

    class BrokenMono:
        type = SimpleNamespace(name="MonoBehaviour")
        path_id = 2
        serialized_type = None
        assets_file = SimpleNamespace(unity_version="2022.3.1f1", name="resources.assets", externals=[])

        def read(self, check_read=False):
            return SimpleNamespace(m_Script=SimpleNamespace(
                m_FileID=0,
                m_PathID=99,
                read=lambda: SimpleNamespace(m_AssemblyName="Assembly-CSharp.dll", m_Namespace="", m_ClassName="LanguageSourceAsset"),
            ))

    class FakeGen:
        error = "failed to load GameAssembly.dll"

        def nodes(self, assembly, cls):
            return None

    ar = unity.UnityAssets.__new__(unity.UnityAssets)
    ar.path = assets_file
    ar.root = tmp_path
    ar.file = SimpleNamespace(objects={1: BrokenTextAsset(), 2: BrokenMono()})
    ar.env = SimpleNamespace(objects=[])
    ar.problems = []
    ar._script_errors = 0
    ar._reported_script_errors = 0
    ar._index = None
    ar._file_idx = {}
    ar._scripts = {}
    ar._obj_script = {}
    ar._nodes = {}
    ar.collect_on_close = False

    monkeypatch.setattr(unity, "have_unitypy", lambda: True)
    monkeypatch.setattr(unity, "_generator", lambda root, ver: FakeGen())
    monkeypatch.setattr(archives, "open_archive", lambda path, kind, **kw: ar if kind == "unity" else None)

    rep = scanner.scan(tmp_path, "en", "el")
    notes_text = "\n".join(rep.notes)
    assert "TypeTreeGenerator: failed to load GameAssembly.dll" in notes_text
    assert "skipped 1 unreadable TextAsset object" in notes_text


def test_malformed_localization_file_is_kept_as_detected_with_parse_error(tmp_path):
    loc_dir = tmp_path / "localization"
    loc_dir.mkdir()
    broken_json = loc_dir / "strings_en.json"
    broken_json.write_text('{"greeting": "Hello",', encoding="utf-8")
    broken_xml = loc_dir / "dialogue_en.xml"
    broken_xml.write_text("<strings><row id='1'>unclosed", encoding="utf-8")

    rep = scanner.scan(tmp_path, "en", "el")
    by_path = {r.path: r for r in rep.resources}
    assert "localization/strings_en.json" in by_path
    assert by_path["localization/strings_en.json"].support == "detected"
    assert by_path["localization/strings_en.json"].why != "no string table found in this file"
    assert "localization/dialogue_en.xml" in by_path
    assert by_path["localization/dialogue_en.xml"].support == "detected"
    assert by_path["localization/dialogue_en.xml"].why != "no string table found in this file"


def test_ue5_iostore_and_asset_text_errors_surface_in_report_notes(tmp_path, monkeypatch):
    from localie import archives

    utoc = tmp_path / "Game" / "Content" / "Paks" / "Game-Windows.utoc"
    utoc.parent.mkdir(parents=True)
    utoc.write_bytes(b"fake")

    rep = scanner.Report(root=str(tmp_path))
    monkeypatch.setattr(
        archives,
        "open_archive",
        lambda path, kind, **kw: (_ for _ in ()).throw(archives.ArchiveError("retoc.exe not found in tools/")),
    )
    found = scanner._iostore_datatables(rep, tmp_path, utoc, [], "en", "el", scanner._Budget(30), lambda m: None)
    assert found is False
    assert any("retoc.exe not found" in n for n in rep.notes)

    class FailingPak:
        def asset_text(self, source_lang, progress, over):
            raise archives.ArchiveError("bad AES key for pak")

    scanner._asset_text(rep, FailingPak(), "Game/Content/Paks/Game-Windows.pak", [], "en", scanner._Budget(30), lambda m: None)
    assert any("bad AES key for pak" in n for n in rep.notes)

