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


def test_scan_records_archive_error_on_standard_pak_without_loc_keywords(tmp_path):
    from localie.archives.uepak import MAGIC

    paks = tmp_path / "MyGame" / "Content" / "Paks"
    paks.mkdir(parents=True)
    # Valid UE pak footer magic (v8) with out-of-bounds index offset so sniff() recognizes it as ue_pak
    # and UnrealPak.__init__() raises ArchiveCorruptError.
    footer = b"\0" * 16 + b"\0" + struct.pack("<IIqq", MAGIC, 8, 999999, 128) + b"\0" * 20 + b"\0" * 160
    (paks / "MyGame-Windows.pak").write_bytes(b"\0" * 64 + footer)

    rep = scanner.scan(tmp_path, "en", "el")
    detected = [r for r in rep.resources if r.path.endswith("MyGame-Windows.pak")]
    assert len(detected) == 1
    assert detected[0].support == "detected"
    assert "out of bounds" in detected[0].why or "truncated" in detected[0].why
    assert any(detected[0].why in n for n in rep.notes)
    assert not any("No text that Localie can read was found" in n for n in rep.notes)


def test_scan_records_archive_error_on_failing_unity_resources_assets(tmp_path, monkeypatch):
    from localie import archives
    from localie.archives.base import ArchiveCorruptError

    data_dir = tmp_path / "MyGame_Data"
    data_dir.mkdir(parents=True)
    (tmp_path / "MyGame.exe").write_bytes(b"MZ" + b"\0" * 64)
    (tmp_path / "UnityPlayer.dll").write_bytes(b"MZ" + b"\0" * 64)
    (data_dir / "resources.assets").write_bytes(b"not a valid unity assets file" * 20)

    monkeypatch.setattr(unity, "have_unitypy", lambda: True)
    monkeypatch.setattr(
        archives,
        "open_archive",
        lambda path, kind=None, **kw: (_ for _ in ()).throw(ArchiveCorruptError("resources.assets: truncated Unity header")),
    )

    rep = scanner.scan(tmp_path, "en", "el")
    detected = [r for r in rep.resources if r.path.endswith("resources.assets")]
    assert len(detected) == 1
    assert detected[0].support == "detected"
    assert "truncated Unity header" in detected[0].why
    assert any("truncated Unity header" in n for n in rep.notes)
    assert not any("No text that Localie can read was found" in n for n in rep.notes)


def test_ueassettext_and_unrealpak_asset_text_propagate_archive_errors(tmp_path, monkeypatch):
    import pytest
    from localie.archives import iostore, ueassettext
    from localie.archives.base import (
        ArchiveCorruptError,
        ArchiveMissingCodecError,
        ArchiveMissingCompanionError,
    )
    from localie.archives.uepak import UnrealPak, write_patch_pak

    # 1. pak_bodies / extract immediately re-raises ArchiveMissingCodecError
    def fail_codec(name: str) -> bytes:
        raise ArchiveMissingCodecError("missing oodle decoder")

    with pytest.raises(ArchiveMissingCodecError, match="missing oodle decoder"):
        ueassettext.extract(fail_codec, ["MyGame/Content/Dialogue.uasset"])

    # 2. pak_bodies / extract immediately re-raises ArchiveMissingCompanionError
    def fail_companion(name: str) -> bytes:
        raise ArchiveMissingCompanionError("missing companion file")

    with pytest.raises(ArchiveMissingCompanionError, match="missing companion file"):
        ueassettext.extract(fail_companion, ["MyGame/Content/Dialogue.uasset"])

    # 3. pak_bodies raises ArchiveError when every attempted asset fails to read
    def fail_corrupt(name: str) -> bytes:
        raise ArchiveCorruptError(f"{name}: corrupt block")

    with pytest.raises(ArchiveCorruptError, match="corrupt block"):
        ueassettext.extract(fail_corrupt, ["MyGame/Content/A.uasset", "MyGame/Content/B.uasset"])

    # 4. Partial read failure does NOT raise when another asset succeeds
    def partial_read(name: str) -> bytes:
        if name.endswith("A.uasset"):
            raise ArchiveCorruptError("A corrupt")
        return b"no text property here"

    assert ueassettext.extract(partial_read, ["MyGame/Content/A.uasset", "MyGame/Content/B.uasset"]) is None

    # 5. UnrealPak.asset_text propagates ArchiveError from IoStore container_bodies
    pak_path = tmp_path / "Game-Windows.pak"
    write_patch_pak(pak_path, {"MyGame/Content/Dialogue.uasset": b"dummy"})
    utoc_path = pak_path.with_suffix(".utoc")
    utoc_path.write_bytes(b"corrupt utoc")

    class FakeIoStore:
        def __init__(self, path, game_dir=None):
            self.path = path
            self.names = {0: "Dialogue.uasset"}

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def packages(self):
            return [0]

        def read(self, chunk):
            raise ArchiveMissingCompanionError("Game-Windows.utoc: missing companion file Game-Windows.ucas")

    monkeypatch.setattr(iostore, "IoStore", FakeIoStore)
    pak = UnrealPak(pak_path)
    with pytest.raises(ArchiveMissingCompanionError, match="missing companion file"):
        pak.asset_text()


def test_evaluate_captures_unexpected_format_exceptions(monkeypatch):
    from types import SimpleNamespace
    from localie import formats

    class BrokenFormat:
        id = "brokenfmt"

        def detect(self, data, name, source_lang):
            raise RuntimeError("unexpected parser crash")

        def read(self, data, opts):
            return []

    monkeypatch.setattr(formats, "candidates", lambda name, head: [(0.9, BrokenFormat())])
    res = Resource(path="strings.txt")
    scanner._evaluate(res, b"hello world", "strings.txt", "en", None)
    assert res.support == "detected"
    assert "brokenfmt" in res.why and "unexpected parser crash" in res.why


def test_iostore_datatables_and_asset_text_record_diagnostics(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from localie import archives
    from localie.archives.base import ArchiveError, ArchiveMissingCodecError

    utoc = tmp_path / "Game" / "Content" / "Paks" / "Game-Windows.utoc"
    utoc.parent.mkdir(parents=True)
    utoc.write_bytes(b"bad utoc")

    report = scanner.Report(root=str(tmp_path))
    resources: list[Resource] = []
    budget = scanner._Budget(30)

    monkeypatch.setattr(
        archives,
        "open_archive",
        lambda *a, **kw: (_ for _ in ()).throw(ArchiveError("Game-Windows.utoc: the container is encrypted")),
    )
    found = scanner._iostore_datatables(report, tmp_path, utoc, resources, "en", "el", budget, lambda m: None)
    assert found is False
    assert len(resources) == 1
    assert resources[0].container == "ue_iostore"
    assert resources[0].support == "detected"
    assert "encrypted" in resources[0].why

    # _asset_text records ArchiveError without duplicating the exact same error on the same utoc
    fake_pak = SimpleNamespace(
        path=utoc.with_suffix(".pak"),
        asset_text=lambda *a, **kw: (_ for _ in ()).throw(ArchiveError("Game-Windows.utoc: the container is encrypted")),
    )
    scanner._asset_text(report, fake_pak, "Game/Content/Paks/Game-Windows.pak", resources, "en", budget, lambda m: None)
    assert len(resources) == 1

    # _asset_text records missing codec error on a pak without a .utoc
    pak_only = tmp_path / "Solo-Windows.pak"
    pak_only.write_bytes(b"pak")
    fake_pak2 = SimpleNamespace(
        path=pak_only,
        asset_text=lambda *a, **kw: (_ for _ in ()).throw(
            ArchiveMissingCodecError("this archive uses LZ4 compression: install it with '.venv\\Scripts\\python.exe -m pip install lz4'")
        ),
    )
    scanner._asset_text(report, fake_pak2, "Solo-Windows.pak", resources, "en", budget, lambda m: None)
    assert any(r.path == "Solo-Windows.pak" and "pip install lz4" in r.why for r in resources)


def test_why_nothing_and_notes_report_missing_crypto_lz4_and_encrypted_utoc(tmp_path, monkeypatch):
    from localie import archives
    from localie.archives.base import LZ4_INSTALL_HINT, ArchiveMissingCodecError

    # 1. Missing cryptography is NOT misreported as wrong AES key
    no_crypto = Resource(
        path="Game/Content/Paks/Game-Windows.pak",
        container="ue_pak",
        support="detected",
        why="encrypted pak: install the AES library once with '.venv\\Scripts\\python.exe -m pip install cryptography'",
    )
    why_crypto = scanner._why_nothing([], [no_crypto], {"unreal5"}, chosen=False)
    assert "pip install cryptography" in why_crypto
    assert "aes.key" not in why_crypto

    # 2. Encrypted .utoc container is reported
    locked_utoc = Resource(
        path="Game/Content/Paks/Game-Windows.utoc",
        container="ue_iostore",
        support="detected",
        why="Game-Windows.utoc: the container is encrypted",
    )
    why_utoc = scanner._why_nothing([], [locked_utoc], {"unreal5"}, chosen=False)
    assert ".utoc containers" in why_utoc and "encrypted" in why_utoc

    # 3. Missing LZ4 codec surfaces install hint in report.notes
    paks = tmp_path / "Game" / "Content" / "Paks"
    paks.mkdir(parents=True)
    pak_file = paks / "Game-Windows.pak"
    pak_file.write_bytes(b"dummy")
    monkeypatch.setattr(archives, "sniff", lambda p: "ue_pak" if p.suffix == ".pak" else None)
    monkeypatch.setattr(
        archives,
        "open_archive",
        lambda *a, **kw: (_ for _ in ()).throw(ArchiveMissingCodecError(LZ4_INSTALL_HINT)),
    )
    rep = scanner.scan(tmp_path, "en", "el")
    assert any("pip install lz4" in n for n in rep.notes)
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


def test_scan_file_skips_read_bytes_when_exceeding_max_file(tmp_path, monkeypatch):
    from pathlib import Path

    big = tmp_path / "huge_strings.json"
    big.write_text('{"hello": "world"}', encoding="utf-8")

    monkeypatch.setattr(scanner, "MAX_FILE", 8)
    orig_read_bytes = Path.read_bytes

    def fail_read_bytes(self):
        if self == big:
            raise AssertionError("scan_file must not call read_bytes() on files larger than MAX_FILE")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)

    rep = scanner.scan_file(big, "en", "el")
    assert len(rep.resources) == 1
    res = rep.resources[0]
    assert res.path == "huge_strings.json"
    assert res.support == "detected"
    assert not res.selected
    assert "too large" in res.why
    assert any("too large" in n for n in rep.notes)
    assert rep.suggested["resources"] == []


