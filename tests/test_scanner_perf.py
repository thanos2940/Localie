"""Tests for bounded thread-pool scanning, single-open archive sessions, streamed fonts/AES, and engine partitioning."""
from __future__ import annotations

import builtins
import json
import re
import struct
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from localie import archives, paths
from localie.adapters import generic
from localie.archives import iostore, ueaes, unity
from localie.archives.base import Archive, ArchiveError, Member
from localie.core import gamefolder
from localie.core.project import Project
from localie.scan import engines, scanner
from localie.scan.scanner import _Budget

from .test_gamefolder import STORY, asset_text, kcd_like, locres_v1
from .test_ueaes import KEY_BYTES, KEY_HEX_0X, _make_run
from .test_uetext import write_container


# ---- Requirement 1: Single-open archive helper ---------------------------------------------------
def test_sniff_and_open_opens_each_archive_once(tmp_path: Path, monkeypatch):
    root = kcd_like(tmp_path / "kcd")
    english_pak = (root / "Localization" / "English_xml.pak").resolve()

    real_open = builtins.open
    open_counts: dict[Path, int] = {}

    def counting_open(file, *args, **kwargs):
        try:
            p = Path(file).resolve()
            if p == english_pak:
                open_counts[p] = open_counts.get(p, 0) + 1
        except (TypeError, OSError):
            pass
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    rep = scanner.scan(root, "en", "el")
    assert any(r.selected and r.path.endswith("English_xml.pak") for r in rep.resources)
    assert open_counts.get(english_pak, 0) == 1


def test_sniff_and_open_skip_and_errors(tmp_path: Path):
    plain = tmp_path / "notes.pak"
    plain.write_bytes(b"not an archive at all")
    assert archives.sniff_and_open(plain) == (None, None)

    lspk = tmp_path / "Gustav.pak"
    lspk.write_bytes(b"LSPK" + b"\0" * 64)
    assert archives.sniff_and_open(lspk, skip=("lspk", "unity")) == ("lspk", None)

    bad_zip = tmp_path / "broken.pak"
    bad_zip.write_bytes(b"PK\x03\x04" + b"\0" * 32)
    with pytest.raises(ArchiveError) as exc_info:
        archives.sniff_and_open(bad_zip)
    assert getattr(exc_info.value, "kind", None) == "zip"


# ---- Requirement 2: Reuse parsed IoStore instance ------------------------------------------------
def test_ue5_scan_parses_utoc_at_most_once(tmp_path: Path, monkeypatch):
    root = tmp_path / "ue5_game"
    paks = root / "MyGame" / "Content" / "Paks"
    archives.write_patch_pak(
        paks / "MyGame-Windows.pak",
        {"MyGame/Config/DefaultGame.ini": b"[/Script/Engine]\n"},
        version=11,
    )
    story = b"\x07" * 30 + b"".join(asset_text(3, f"{i:032X}", t) for i, t in enumerate(STORY, 1))
    write_container(paks / "MyGame-Windows.utoc", [(1, story)])

    real_init = iostore.IoStore.__init__
    utoc_opens = 0

    def counting_init(self, *args, **kwargs):
        nonlocal utoc_opens
        utoc_opens += 1
        return real_init(self, *args, **kwargs)

    monkeypatch.setattr(iostore.IoStore, "__init__", counting_init)
    rep = scanner.scan(root, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    assert len(chosen) == 1
    assert chosen[0].format == "uetext"
    assert chosen[0].strings == len(STORY)
    assert utoc_opens == 1


# ---- Requirement 3: Single-pass Unity asset evaluation -------------------------------------------
class _FakeUnityArchive(Archive):
    kind = "unity"
    label = "Fake Unity"
    install = "archive"

    def __init__(self, path: Path, docs: dict[str, bytes], kinds: dict[str, str]):
        super().__init__(path)
        self._docs = docs
        self._kinds = kinds
        self.problems: list[str] = []
        self.collect_on_close = True

    def members(self) -> list[Member]:
        return [Member(name, len(data), len(data)) for name, data in self._docs.items()]

    def member_kind(self, name: str) -> str:
        return self._kinds[name]

    def read(self, name: str) -> bytes:
        return self._docs[name]

    def fonts(self) -> list[dict]:
        return []


@pytest.mark.parametrize("with_primary", [False, True])
def test_unity_pass_never_reopens_asset_files(tmp_path: Path, monkeypatch, with_primary: bool):
    root = tmp_path / "unity_game"
    data_dir = root / "Game_Data"
    data_dir.mkdir(parents=True)
    (root / "UnityPlayer.dll").write_bytes(b"MZ")
    (data_dir / "globalgamemanagers").write_bytes(b"\0" * 300)
    asset_path = data_dir / "resources.assets"
    asset_path.write_bytes(b"\0" * 512)

    secondary_doc = unity.dumps({
        "unity": 1,
        "type": "mono",
        "class": "DialogueScript",
        "rows": [
            {"o": 1, "p": "m_Text", "v": "Hello there, brave traveller!"},
            {"o": 2, "p": "m_Text", "v": "The road ahead is dark and perilous."},
            {"o": 3, "p": "m_Text", "v": "Take this lantern before you leave."},
        ],
    })
    docs = {"Mono/DialogueScript.unitytext": secondary_doc}
    kinds = {"Mono/DialogueScript.unitytext": "other"}

    if with_primary:
        primary_doc = unity.dumps({
            "unity": 1,
            "type": "stringtable",
            "class": "StringTable",
            "lang": "en",
            "rows": [{"o": 100, "p": f"k{i}", "v": f"Welcome to chapter {i} of the journey!"} for i in range(25)],
        })
        docs["StringTable/Main.100.unitytext"] = primary_doc
        kinds["StringTable/Main.100.unitytext"] = "primary"

    open_counts: dict[str, int] = {}

    def fake_open(path, kind=None, **kw):
        assert kind == "unity"
        key = Path(path).name
        open_counts[key] = open_counts.get(key, 0) + 1
        return _FakeUnityArchive(Path(path), docs, kinds)

    monkeypatch.setattr(unity, "have_unitypy", lambda: True)
    monkeypatch.setattr(archives, "open_archive", fake_open)

    rep = scanner.scan(root, "en", "el")
    assert open_counts.get("resources.assets", 0) == 1
    unity_members = [r.member for r in rep.resources if r.container == "unity"]
    if with_primary:
        assert "StringTable/Main.100.unitytext" in unity_members
        assert "Mono/DialogueScript.unitytext" not in unity_members
    else:
        assert "Mono/DialogueScript.unitytext" in unity_members


# ---- Requirement 4: Deterministic bounded thread-pool scanning -----------------------------------
def test_parallel_scan_is_deterministic(tmp_path: Path, monkeypatch):
    root = tmp_path / "multi_game"
    loc = root / "Localization"
    loc.mkdir(parents=True)
    # Loose localization files
    for idx in range(12):
        (loc / f"strings_{idx:02d}_en.json").write_text(
            json.dumps({f"k{j}": f"Dialogue line {idx}-{j} with enough prose." for j in range(6)}),
            encoding="utf-8",
        )
    # Multiple ZIP archives
    for idx in range(6):
        with zipfile.ZipFile(loc / f"pack_{idx:02d}_en.pak", "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(
                f"text_ui_{idx}.xml",
                "<Table>"
                + "".join(
                    f"<Row><Cell>id_{j}</Cell><Cell>Archive {idx} line {j} here.</Cell></Row>"
                    for j in range(5)
                )
                + "</Table>",
            )

    monkeypatch.setattr(scanner, "MAX_WORKERS", 1)
    rep_single = scanner.scan(root, "en", "el")

    monkeypatch.setattr(scanner, "MAX_WORKERS", 4)
    rep_parallel = scanner.scan(root, "en", "el")

    def sig(rep):
        return [
            (r.id, r.path, r.member, r.container, r.format, r.language, r.strings, r.selected, r.support)
            for r in rep.resources
        ]

    assert sig(rep_parallel) == sig(rep_single)
    assert rep_parallel.sets == rep_single.sets
    assert rep_parallel.suggested == rep_single.suggested
    assert len(rep_parallel.resources) == 18


# ---- Requirement 5: Precompiled regexes & partitioned engines.guess() ----------------------------
@pytest.mark.parametrize(
    ("paths_list", "expected_id"),
    [
        (["data/gustav.pak", "data/localization/english.pak"], "bg3"),
        (["unityplayer.dll", "game_data/resources.assets"], "unity"),
        (["game_data/maindata", "game_data/resources.assets"], "unity"),
        (["mygame/content/paks/chunk0.utoc", "mygame/content/paks/chunk0.pak"], "unreal5"),
        (["mygame/content/paks/chunk0.pak", "engine/config/base.ini"], "unreal4"),
        (["game/localization/int/game.int"], "unreal3"),
        (["game/cookedpcconsole/startup.upk"], "unreal3"),
        (["localization/english_xml.pak", "system.cfg"], "cryengine"),
        (["bin64/game.exe", "engine/engine.pak"], "cryengine"),
        (["localisation/english/events_l_english.yml", "common/defines.txt"], "paradox"),
        (["data/skyrim.esm", "data/strings/skyrim_english.strings"], "bethesda"),
        (["data/local_en.pack"], "totalwar"),
        (["game/script.rpy", "renpy/__init__.py"], "renpy"),
        (["www/data/system.json"], "rpgmaker_mv"),
        (["data/system.json", "js/rmmz_core.js"], "rpgmaker_mz"),
        (["data/map001.rvdata2"], "rpgmaker_old"),
        (["game.pck"], "godot"),
        (["data.win"], "gamemaker"),
        (["game/resource/game_english.txt", "game/gameinfo.txt"], "source"),
        (["modules/native/module.ini", "languages/en/ui.csv"], "mountblade"),
        (["data.wolf"], "wolfrpg"),
        (["data.xp3"], "kirikiri"),
        (["data/scenario/first.ks"], "tyrano"),
        (["resources/app.asar"], "html5"),
        (["bundle/0123456789abcdef"], "stingray"),
    ],
)
def test_engines_guess_all_engines_without_re_compile(monkeypatch, paths_list, expected_id):
    def fail_compile(*args, **kwargs):
        raise AssertionError("re.compile must not be called inside engines.guess()")

    monkeypatch.setattr(re, "compile", fail_compile)
    guesses = engines.guess(paths_list)
    assert guesses and guesses[0].id == expected_id, guesses


# ---- Requirement 6: Streamed font inspection -----------------------------------------------------
def test_streamed_font_inspection_matches_verdict(tmp_path: Path):
    font_src = paths.ROOT / "tools" / "fonts" / "NotoSans-Regular.ttf"
    assert font_src.is_file()
    font_bytes = font_src.read_bytes()

    root = tmp_path / "font_game"
    (root / "Fonts").mkdir(parents=True)
    (root / "Fonts" / "GameFont.ttf").write_bytes(font_bytes)
    with zipfile.ZipFile(root / "assets_en.pak", "w") as z:
        z.writestr("ui/ArchiveFont.ttf", font_bytes)
        z.writestr("Engine/Content/EngineFont.ttf", font_bytes)
        z.writestr("strings_en.json", json.dumps({"a": "Hello world from the game!"}))

    rep = scanner.scan(root, "en", "el")
    assert rep.fonts["script"] == "greek"
    assert rep.fonts["verdict"] == "ok"
    font_paths = {f["path"] for f in rep.fonts["fonts"]}
    assert "Fonts/GameFont.ttf" in font_paths
    assert "assets_en.pak › ui/ArchiveFont.ttf" in font_paths
    # Engine font is filtered out when game fonts are present
    assert not any("EngineFont.ttf" in p for p in font_paths)


# ---- Requirement 7: ueaes streaming, budget deadline, timeout cap, and lock ----------------------
def test_ueaes_candidate_keys_file_across_chunk_boundary(tmp_path: Path):
    run = _make_run(KEY_BYTES, kind="c7_45", start_disp=0x10, step=4)
    exe_path = tmp_path / "chunked.exe"
    # Place run straddling chunk_size=128 boundary
    exe_path.write_bytes(b"\x90" * 110 + run + b"\x90" * 120)
    found = list(ueaes.candidate_keys_file(exe_path, chunk_size=128))
    assert found == [KEY_BYTES]


def test_ueaes_find_key_streams_without_read_bytes_and_honors_budget(tmp_path: Path, monkeypatch):
    game_dir = tmp_path / "AesGame"
    bin_dir = game_dir / "Binaries" / "Win64"
    bin_dir.mkdir(parents=True)
    exe_path = bin_dir / "AesGame-Win64-Shipping.exe"
    run = _make_run(KEY_BYTES, kind="c7_45", start_disp=0x10, step=4)
    exe_path.write_bytes(b"\x90" * 64 + run + b"\x90" * 64)

    raw = struct.pack("<i", 10) + b"../../../\0" + b"\0" * 2
    enc_block = ueaes.encrypt(raw, KEY_BYTES)

    monkeypatch.setattr(ueaes, "_CANDIDATES", {})
    monkeypatch.setattr(ueaes, "_DUMPSTER_TRIED", set())
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(AssertionError("read_bytes called")))

    # Expired budget returns None immediately without caching incomplete state
    expired = _Budget(-1)
    assert ueaes.find_key(game_dir, enc_block, budget=expired) is None
    assert not ueaes._CANDIDATES

    # Concurrent threads with valid budget discover the key safely without calling Path.read_bytes
    active = _Budget(30)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: ueaes.find_key(game_dir, enc_block, budget=active), range(4)))
    assert results == [KEY_BYTES] * 4


def test_ueaes_find_key_caps_aesdumpster_timeout_to_budget(tmp_path: Path, monkeypatch):
    game_dir = tmp_path / "DumpsterBudgetGame"
    bin_dir = game_dir / "Binaries" / "Win64"
    bin_dir.mkdir(parents=True)
    (bin_dir / "DumpsterBudgetGame-Win64-Shipping.exe").write_bytes(b"\x90" * 128)

    tool = tmp_path / "AESDumpster-Win64.exe"
    tool.write_bytes(b"MZ")
    monkeypatch.setenv("LOCALIE_AESDUMPSTER", str(tool))
    monkeypatch.setattr(ueaes, "_CANDIDATES", {})
    monkeypatch.setattr(ueaes, "_DUMPSTER_TRIED", set())

    raw = struct.pack("<i", 10) + b"../../../\0" + b"\0" * 2
    enc_block = ueaes.encrypt(raw, KEY_BYTES)

    seen_timeouts: list[float] = []

    def fake_run(cmd, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout=f"Key: {KEY_HEX_0X}\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    budget = _Budget(7.5)
    assert ueaes.find_key(game_dir, enc_block, budget=budget) == KEY_BYTES
    assert len(seen_timeouts) == 1
    assert 0 < seen_timeouts[0] <= 7.5


# ---- Requirement 8: Archive grouping in create_manifest() and gamefolder.refresh() ---------------
def test_create_manifest_and_refresh_open_multi_member_archive_once(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    root = kcd_like(tmp_path / "kcd_game")
    rep = scanner.scan(root, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    assert len(chosen) == 2  # text_ui_menus.xml and text_ui_dialog.xml inside English_xml.pak

    real_open_archive = archives.open_archive
    open_calls: list[Path] = []

    def tracking_open_archive(path, kind=None, **kw):
        open_calls.append(Path(path).resolve())
        return real_open_archive(path, kind, **kw)

    monkeypatch.setattr(archives, "open_archive", tracking_open_archive)

    res = gamefolder.create_project(
        "KCD Test",
        "Greek",
        "el",
        str(root),
        [r.__dict__ | {"id": r.id} for r in chosen],
        rep.title,
        rep.engine,
    )
    pak_path = (root / "Localization" / "English_xml.pak").resolve()
    assert open_calls.count(pak_path) == 1

    p = Project(tmp_path / "projects" / res["slug"])
    try:
        manifest = p.adapter.manifest
        assert [r["member"] for r in manifest["resources"]] == [r.member for r in chosen]
        old_sha1s = {r["member"]: r["sha1"] for r in manifest["resources"]}

        # Patch one member inside the archive
        with zipfile.ZipFile(pak_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(
                "text_ui_menus.xml",
                b"<Table>\n<Row><Cell>ui_new_game</Cell><Cell>Start Fresh</Cell><Cell>Start Fresh</Cell></Row>\n"
                b"<Row><Cell>ui_load</Cell><Cell>Load the last save</Cell><Cell>Load the last save</Cell></Row>\n</Table>",
            )
            z.writestr(
                "text_ui_dialog.xml",
                b"<Table>\n<Row><Cell>dlg_greet</Cell><Cell>Henry! Where have you been all night?</Cell>"
                b"<Cell>Henry! Where have you been all night?</Cell></Row>\n</Table>",
            )

        open_calls.clear()
        ref = gamefolder.refresh(p)
        assert open_calls.count(pak_path) == 1
        assert ref["changed"] == ["text_ui_menus.xml"]
        new_sha1s = {r["member"]: r["sha1"] for r in p.adapter.manifest["resources"]}
        assert new_sha1s["text_ui_menus.xml"] != old_sha1s["text_ui_menus.xml"]
        assert new_sha1s["text_ui_dialog.xml"] == old_sha1s["text_ui_dialog.xml"]
    finally:
        p.close()


def test_create_manifest_ue_pak_multi_member_opens_once(tmp_path: Path, monkeypatch):
    root = tmp_path / "ue_multi"
    paks = root / "MyGame" / "Content" / "Paks"
    pak_path = paks / "pakchunk0-Windows.pak"
    archives.write_patch_pak(
        pak_path,
        {
            "MyGame/Content/Localization/Game/en/Game.locres": locres_v1([("Menu", "Start", "Start the journey")]),
            "MyGame/Content/Localization/DLC/en/DLC.locres": locres_v1([("DLC", "Play", "Play the expansion")]),
        },
        version=8,
    )
    (root / "Engine").mkdir()
    rep = scanner.scan(root, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    assert len(chosen) == 2

    real_open_archive = archives.open_archive
    open_calls: list[Path] = []

    def tracking_open_archive(path, kind=None, **kw):
        open_calls.append(Path(path).resolve())
        return real_open_archive(path, kind, **kw)

    monkeypatch.setattr(archives, "open_archive", tracking_open_archive)
    man_path = generic.create_manifest(
        tmp_path / "proj",
        root,
        [r.__dict__ | {"id": r.id} for r in chosen],
        rep.title,
        rep.engine,
    )
    assert open_calls.count(pak_path.resolve()) == 1
    man = json.loads(man_path.read_text(encoding="utf-8"))
    assert len(man["resources"]) == 2
    assert all(r["archive"]["pak_version"] == 8 for r in man["resources"])
