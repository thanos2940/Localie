"""Tests for Greek font library, AI/heuristic style matching, and patch-pak font export."""
from __future__ import annotations

import json
import struct
from pathlib import Path

from localie import archives
from localie.core import db, fontfix, gamefiles, gamefolder
from localie.core.project import Project
from localie.scan import fonts as fontscan
from localie.scan import scanner
from localie.server import runner

from .test_gamefolder import locres_v1


def _has_fvar(data: bytes) -> bool:
    if len(data) < 12 or data[:4] == b"ttcf":
        return False
    num = struct.unpack_from(">H", data, 4)[0]
    return any(data[12 + 16 * i:16 + 16 * i] == b"fvar" for i in range(num) if 12 + 16 * (i + 1) <= len(data))


def test_font_library_has_greek_fonts():
    lib = fontfix.library("greek")
    assert len(lib) >= 24
    ids = {f["id"] for f in lib}
    new_static_ids = {
        "noto-sans-bold", "roboto-bold", "open-sans-regular", "open-sans-bold",
        "roboto-condensed-regular", "roboto-condensed-bold", "roboto-mono-bold",
        "jura-bold", "eb-garamond-bold", "comfortaa-bold",
    }
    for expected in ("alegreya-sc-bold", "eb-garamond-regular", "noto-sans-regular", *new_static_ids):
        assert expected in ids
    for item in lib:
        data = fontfix.font_bytes(item["id"])
        assert len(data) > 20_000
        assert fontscan.coverage(data, "greek") == 1.0
        if item["id"] in new_static_ids:
            assert not _has_fvar(data), f"{item['file']} should be a static font (no fvar)"


def test_match_heuristic_picks_matching_styles():
    lib = fontfix.library("greek")
    missing = [
        {"key": "p::Cinzel-Bold.ufont", "path": "p", "member": "Game/Fonts/Cinzel-Bold.ufont",
         "container": "ue_pak", "install": "patch-pak", "name": "Cinzel Bold", "coverage": 0.07},
        {"key": "p::FontFace_VCR_OSD.ufont", "path": "p", "member": "Game/Fonts/FontFace_VCR_OSD.ufont",
         "container": "ue_pak", "install": "patch-pak", "name": "VCR OSD Mono", "coverage": 0.0},
        {"key": "p::Charlotte_Southern.ufont", "path": "p", "member": "Game/Fonts/Charlotte_Southern.ufont",
         "container": "ue_pak", "install": "patch-pak", "name": "Charlotte Southern", "coverage": 0.0},
        {"key": "r::font:671", "path": "REVEIL_Data/resources.assets", "member": "Font/PerfectDOSVGA437 (671)",
         "container": "unity", "install": "unity-font", "action": "replace_font", "path_id": 671,
         "name": "Perfect DOS VGA 437", "coverage": 0.0},
        {"key": "s::tmp-multi:472", "path": "REVEIL_Data/sharedassets0.assets", "member": "TMP_FontAsset/BergenSans-Regular SDF (472)",
         "container": "unity", "install": "unity-font", "action": "tmp_multi_atlas", "path_id": 472,
         "name": "BergenSans-Regular SDF", "coverage": 0.0},
        {"key": "r::tmp-fallback:3428:3424:672", "path": "REVEIL_Data/resources.assets", "member": "TMP_Settings -> LiberationSans",
         "container": "unity", "install": "unity-font", "action": "tmp_global_fallback",
         "settings_path_id": 3428, "fallback_path_id": 3424, "font_path_id": 672,
         "name": "TMP Global Fallback (OpenSans-Regular SDF, OpenSans-Bold SDF)",
         "static_fonts": ["OpenSans-Regular SDF", "OpenSans-Bold SDF"], "coverage": 0.0, "engine_fallback": True},
        {"key": "r::font:11306", "path": "MADiSON_Data/resources.assets", "member": "Font/Anton (11306)",
         "container": "unity", "install": "unity-font", "action": "replace_font", "path_id": 11306,
         "name": "Anton", "coverage": 0.05},
        {"key": "r::font:900", "path": "Game_Data/resources.assets", "member": "Font/SciFiHUD (900)",
         "container": "unity", "install": "unity-font", "action": "replace_font", "path_id": 900,
         "name": "SciFi Tech HUD", "coverage": 0.0},
    ]
    matched = fontfix.match_heuristic(missing, lib)
    assert matched["p::Cinzel-Bold.ufont"]["font_id"] == "alegreya-sc-bold"
    assert matched["p::FontFace_VCR_OSD.ufont"]["font_id"] == "press-start-2p"
    assert matched["p::Charlotte_Southern.ufont"]["font_id"] == "playpen-sans"
    assert matched["r::font:671"]["font_id"] == "press-start-2p"
    assert matched["s::tmp-multi:472"]["font_id"] == fontfix.KEEP_MULTI_ATLAS_ID
    assert matched["r::tmp-fallback:3428:3424:672"]["font_id"] == "open-sans-regular"
    assert matched["r::font:11306"]["font_id"] == "roboto-condensed-regular"
    assert matched["r::font:900"]["font_id"] == "jura-bold"


def test_match_with_ai_and_patch_pak_export(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    paks = game_dir / "MyGame" / "Content" / "Paks"
    (game_dir / "Engine").mkdir(parents=True)
    archives.write_patch_pak(paks / "pakchunk0-Windows.pak", {
        "MyGame/Content/Localization/Game/en/Game.locres": locres_v1([
            ("Menu", "Continue", "Continue"),
            ("Menu", "NewGame", "New Game"),
        ]),
    }, version=8)

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("FontTest", "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        missing = [{
            "key": "MyGame/Content/Paks/pakchunk0-Windows.pak::MyGame/Content/Fonts/Cinzel-Bold.ufont",
            "path": "MyGame/Content/Paks/pakchunk0-Windows.pak",
            "member": "MyGame/Content/Fonts/Cinzel-Bold.ufont",
            "container": "ue_pak",
            "install": "patch-pak",
            "name": "Cinzel Bold",
            "coverage": 0.07,
        }]

        # Mock AI agent call
        monkeypatch.setattr(runner, "engine_command", lambda e: ["fake-cli"] if e == "antigravity" else None)
        ai_json = json.dumps({
            missing[0]["key"]: {"font_id": "caudex-bold", "reason": "Gothic bold serif matches dark horror style"}
        })
        monkeypatch.setattr(runner, "call_model", lambda *a, **kw: runner.Reply(text=f"```json\n{ai_json}\n```"))

        out = fontfix.match_with_ai(p, missing_fonts=missing)
        assert out["used_ai"] is True
        assert out["matched"][missing[0]["key"]]["font_id"] == "caudex-bold"

        # Export writes both the translated locres AND the replacement .ufont into Localie_el_P.pak
        exp = gamefiles.export_to_game(p)
        assert not exp["problems"]
        assert exp["fonts_applied"] == 1
        patch_pak = paks / "~mods" / "Localie_el_P.pak"
        assert patch_pak.is_file()
        with archives.open_archive(patch_pak, "ue_pak") as ar:
            assert ar.read("MyGame/Content/Fonts/Cinzel-Bold.ufont") == fontfix.font_bytes("caudex-bold")

        # Restore removes the patch pak (reverting both text and fonts)
        restored = gamefiles.restore_original(p)
        assert restored["restored"]
        assert not patch_pak.is_file()
    finally:
        p.close()


def test_runner_prepare_runs_auto_fonts_once(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    loc_dir = game_dir / "localization"
    loc_dir.mkdir(parents=True)
    (loc_dir / "en.json").write_text(json.dumps({
        "menu_play": "Play the game",
        "menu_opts": "Open game options",
        "menu_quit": "Exit to desktop",
    }), encoding="utf-8")

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("AutoFontTest", "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        (p.folder / "context_guide.md").write_text("# Context\n\nA dark mystery game.\n" * 12, encoding="utf-8")
        (p.folder / "style_rules.md").write_text("- **Tone**: Natural Greek.\n" * 12, encoding="utf-8")

        missing = [
            {
                "key": "Game_Data/resources.assets::font:671",
                "path": "Game_Data/resources.assets",
                "member": "Font/PerfectDOSVGA437 (671)",
                "container": "unity",
                "install": "unity-font",
                "action": "replace_font",
                "path_id": 671,
                "name": "Perfect DOS VGA 437",
                "coverage": 0.0,
            },
            {
                "key": "Game_Data/sharedassets0.assets::tmp-multi:472",
                "path": "Game_Data/sharedassets0.assets",
                "member": "TMP_FontAsset/BergenSans-Regular SDF (472)",
                "container": "unity",
                "install": "unity-font",
                "action": "tmp_multi_atlas",
                "path_id": 472,
                "name": "BergenSans-Regular SDF",
                "coverage": 0.0,
            },
        ]
        scan_calls = 0

        def fake_scan(proj, progress=lambda m: None):
            nonlocal scan_calls
            scan_calls += 1
            return missing

        ai_calls = 0

        def fake_call_model(engine, exe, model, prompt, cwd, stop, on_proc=lambda _: None):
            nonlocal ai_calls
            ai_calls += 1
            assert "tmp-multi" not in prompt
            return runner.Reply(text=json.dumps({
                missing[0]["key"]: {"font_id": "press-start-2p", "reason": "DOS terminal pixel match"}
            }))

        monkeypatch.setattr(fontfix, "scan_project_fonts", fake_scan)
        monkeypatch.setattr(runner, "engine_command", lambda e: ["fake-cli"] if e == "antigravity" else None)
        monkeypatch.setattr(runner, "call_model", fake_call_model)

        r = runner.Runner(p.folder, exe_override={"antigravity": ["fake-cli"]})
        r.lanes[0] = {"state": "starting"}
        r._prepare(p)

        assert scan_calls == 1
        assert ai_calls == 1
        assert r.ready.is_set()
        saved = fontfix.saved_replacements(p)
        assert saved[missing[0]["key"]]["font_id"] == "press-start-2p"
        assert saved[missing[1]["key"]]["font_id"] == fontfix.KEEP_MULTI_ATLAS_ID
        prep = db.get_meta(p.conn, fontfix.PREPARED_META_KEY)
        assert prep and prep["used_ai"] is True and prep["count"] == 2

        # Second _prepare call skips font check completely
        r.ready.clear()
        r._prepare(p)
        assert scan_calls == 1
        assert ai_calls == 1
        assert r.ready.is_set()

        # Respects auto_fonts=False even when fonts_prepared is cleared
        db.set_meta(p.conn, fontfix.PREPARED_META_KEY, None)
        db.set_meta(p.conn, fontfix.META_KEY, {})
        r.config["auto_fonts"] = False
        r.ready.clear()
        r._prepare(p)
        assert scan_calls == 1
        assert ai_calls == 1
        assert r.ready.is_set()

        # Never overwrites pre-existing manual replacements
        r.config["auto_fonts"] = True
        fontfix.save_replacements(p, {
            missing[0]["key"]: {
                "font_id": "noto-sans-regular",
                "reason": "Chosen manually",
                "path": missing[0]["path"],
                "member": missing[0]["member"],
                "container": "unity",
                "install": "unity-font",
                "action": "replace_font",
                "path_id": 671,
                "name": missing[0]["name"],
            }
        })
        r.ready.clear()
        r._prepare(p)
        assert scan_calls == 1
        assert ai_calls == 1
        assert fontfix.saved_replacements(p)[missing[0]["key"]]["font_id"] == "noto-sans-regular"
    finally:
        p.close()


def test_unity_export_and_restore_with_font_patches(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Game_Data"
    data_dir.mkdir(parents=True)
    res_path = data_dir / "resources.assets"
    shared_path = data_dir / "sharedassets0.assets"
    res_path.write_bytes(b"ORIG_RESOURCES")
    shared_path.write_bytes(b"ORIG_SHARED0")

    doc_bytes = json.dumps({
        "unity": 1, "type": "i2", "class": "LanguageSourceAsset",
        "languages": [{"name": "English", "code": "en"}],
        "rows": [{"o": 1, "p": "Menu/Start", "l": "en", "v": "Start"}],
    }).encode("ascii")
    rebuilt_calls: list[tuple[str, dict, list | None]] = []

    class FakeUnityArchive:
        def __init__(self, path: Path):
            self.path = path
            self.raw = path.read_bytes()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, member: str) -> bytes:
            from localie.archives import unity
            if self.raw.startswith(b"REBUILT_RES:"):
                return unity.dumps({
                    "unity": 1, "type": "i2", "class": "LanguageSourceAsset",
                    "languages": [{"name": "English", "code": "en"}],
                    "rows": [{"o": 1, "p": "Menu/Start", "l": "en", "v": "Έναρξη"}],
                })
            return doc_bytes

        def rebuild(self, out_path, replace, font_patches=None):
            rebuilt_calls.append((self.path.name, dict(replace), font_patches))
            tag = b"REBUILT_RES:" if "resources" in self.path.name else b"REBUILT_SHARED:"
            Path(out_path).write_bytes(tag + json.dumps(font_patches or [], default=lambda x: len(x)).encode("utf-8"))
            return {"replaced": len(replace)}

    monkeypatch.setattr(archives, "open_archive", lambda path, kind=None, **kw: FakeUnityArchive(Path(path)))

    resources = [{
        "id": "r01",
        "path": "Game_Data/resources.assets",
        "member": "I2/I2.1.unitytext",
        "container": "unity",
        "format": "unitytext",
        "options": {"language": "en", "languages": ["en"]},
        "language": "en",
        "install": "archive",
        "strings": 1,
        "archive": {"size": len(b"ORIG_RESOURCES"), "sha1": gamefolder._sha1_file(res_path)},
    }]
    res = gamefolder.create_project("UnityFontExport", "Greek", "el", str(game_dir),
                                    resources, "UnityTest", {"id": "unity", "name": "Unity"})
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Έναρξη', status='translated' WHERE uid='r01:1:Menu/Start'")
        fontfix.save_replacements(p, {
            "Game_Data/resources.assets::tmp-fallback:3428:3424:672": {
                "font_id": "open-sans-regular",
                "reason": "UI match",
                "path": "Game_Data/resources.assets",
                "member": "TMP_Settings -> LiberationSans",
                "container": "unity",
                "install": "unity-font",
                "action": "tmp_global_fallback",
                "settings_path_id": 3428,
                "fallback_path_id": 3424,
                "font_path_id": 672,
                "name": "TMP Global Fallback",
            },
            "Game_Data/sharedassets0.assets::tmp-multi:472": {
                "font_id": fontfix.KEEP_MULTI_ATLAS_ID,
                "reason": "Multi-atlas",
                "path": "Game_Data/sharedassets0.assets",
                "member": "TMP_FontAsset/BergenSans (472)",
                "container": "unity",
                "install": "unity-font",
                "action": "tmp_multi_atlas",
                "path_id": 472,
                "name": "BergenSans-Regular SDF",
            },
        })

        exp = gamefiles.export_to_game(p)
        assert not exp["problems"]
        assert exp["fonts_applied"] == 2
        assert res_path.read_bytes().startswith(b"REBUILT_RES:")
        assert shared_path.read_bytes().startswith(b"REBUILT_SHARED:")
        assert res_path.with_name(res_path.name + gamefolder.BACKUP).read_bytes() == b"ORIG_RESOURCES"
        assert shared_path.with_name(shared_path.name + gamefolder.BACKUP).read_bytes() == b"ORIG_SHARED0"
        assert len(rebuilt_calls) == 2

        restored = gamefiles.restore_original(p)
        assert res_path.read_bytes() == b"ORIG_RESOURCES"
        assert shared_path.read_bytes() == b"ORIG_SHARED0"
        assert "Game_Data/resources.assets" in restored["restored"]
        assert "Game_Data/sharedassets0.assets" in restored["restored"]
    finally:
        p.close()


def test_scan_unity_fonts_resolves_cross_file_source_font(tmp_path: Path, monkeypatch):
    from localie.archives import unity

    game_dir = tmp_path / "game"
    data_dir = game_dir / "Game_Data"
    data_dir.mkdir(parents=True)
    res_file = data_dir / "resources.assets"
    shared_file = data_dir / "sharedassets0.assets"
    bundle_file = data_dir / "fonts.bundle"
    for f in (res_file, shared_file, bundle_file):
        f.write_bytes(b"\x00" * 300)

    greek_ttf = fontfix.font_bytes("noto-sans-regular")

    inventories = {
        "resources.assets": {
            "fonts": [{"path_id": 10, "file_idx": 0, "file_name": "resources.assets",
                       "name": "NotoSans", "ttf_name": "Noto Sans", "data": greek_ttf, "size": len(greek_ttf)}],
            "tmp_fonts": [],
            "tmp_settings": None,
            "multi_file": False,
        },
        "sharedassets0.assets": {
            "fonts": [],
            "tmp_fonts": [{
                "path_id": 55, "file_idx": 0, "name": "CrossRefDynamic SDF",
                "chars": {65, 66, 67}, "pop_mode": 1, "multi_atlas": False,
                "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 4,
                "src_font": {"m_FileID": 1, "m_PathID": 10},
                "src_font_file": "resources.assets",
                "fallbacks": [],
            }],
            "tmp_settings": None,
            "multi_file": False,
        },
        "fonts.bundle": {
            "fonts": [{"path_id": 99, "file_idx": 1, "file_name": "cab-fonts",
                       "name": "FallbackFont", "ttf_name": "FallbackFont", "data": greek_ttf, "size": len(greek_ttf)}],
            "tmp_fonts": [
                {
                    "path_id": 200, "file_idx": 0, "name": "StaticHUD SDF",
                    "chars": {65, 66}, "pop_mode": 0, "multi_atlas": False,
                    "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 0,
                    "src_font": {}, "src_font_file": "", "fallbacks": [],
                },
                {
                    "path_id": 201, "file_idx": 0, "name": "FallbackDyn SDF",
                    "chars": set(), "pop_mode": 1, "multi_atlas": False,
                    "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 50,
                    "src_font": {"m_FileID": 1, "m_PathID": 99},
                    "src_font_file": "cab-fonts",
                    "fallbacks": [],
                },
            ],
            "tmp_settings": {"path_id": 300, "file_idx": 0, "default_font": {}, "fallbacks": []},
            "multi_file": True,
        },
    }

    class FakeUnity:
        collect_on_close = True

        def __init__(self, path: Path):
            self.path = Path(path)

        def font_inventory(self):
            return inventories[self.path.name]

        def close(self):
            pass

    monkeypatch.setattr(unity, "have_unitypy", lambda: True)
    monkeypatch.setattr(unity, "UnityAssets", FakeUnity)

    found: list[dict] = []
    seen: set[str] = set()
    fontfix._scan_unity_fonts(game_dir, {}, "greek", found, seen, lambda m: None)

    # Cross-file m_FileID=1 in sharedassets0.assets resolved Font 10 in resources.assets -> tmp_multi_atlas detected
    multi_entries = [f for f in found if f.get("action") == "tmp_multi_atlas"]
    assert len(multi_entries) == 1
    assert multi_entries[0]["path"] == "Game_Data/sharedassets0.assets"
    assert multi_entries[0]["path_id"] == 55

    # Cross-subfile m_FileID=1 in fonts.bundle resolved Font 99 in file_idx=1 -> tmp_global_fallback detected
    fb_entries = [f for f in found if f.get("action") == "tmp_global_fallback"]
    assert len(fb_entries) == 1
    assert fb_entries[0]["path"] == "Game_Data/fonts.bundle"
    assert fb_entries[0]["font_path_id"] == 99
    assert fb_entries[0]["font_file_idx"] == 1
    assert fb_entries[0]["fallback_file_idx"] == 0
    assert fb_entries[0]["settings_file_idx"] == 0

