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
        monkeypatch.setattr(runner, "antigravity_models", lambda **kw: [{"id": "fake-agy-model"}])
        ai_json = json.dumps({
            missing[0]["key"]: {"font_id": "caudex-bold", "reason": "Gothic bold serif matches dark horror style"}
        })
        monkeypatch.setattr(
            runner,
            "call_model",
            lambda *a, **kw: runner.Reply(text=f"```json\n{ai_json}\n```", tokens_in=120, tokens_out=40, seconds=0.05),
        )

        out = fontfix.match_with_ai(p, missing_fonts=missing)
        assert out["used_ai"] is True
        assert out["model"] == "fake-agy-model"
        assert out["matched"][missing[0]["key"]]["font_id"] == "caudex-bold"
        usage_rows = p.conn.execute("SELECT engine, model, calls, tokens_in, tokens_out FROM usage").fetchall()
        assert len(usage_rows) == 1
        assert dict(usage_rows[0]) == {
            "engine": "antigravity",
            "model": "fake-agy-model",
            "calls": 1,
            "tokens_in": 120,
            "tokens_out": 40,
        }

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
        runner.drop(res["slug"])
        p.close()
        db.close_all_pools()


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

        def fake_scan(proj, progress=lambda m: None, diagnostics=None):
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


def _build_sfnt(cmap_table: bytes) -> bytes:
    """Build a minimal single-table SFNT binary containing only a 'cmap' table."""
    header = struct.pack(">IHHHH", 0x00010000, 1, 16, 0, 0)
    offset = 12 + 16
    record = struct.pack(">4sIII", b"cmap", 0, offset, len(cmap_table))
    return header + record + cmap_table


def _cmap_fmt12(groups: list[tuple[int, int, int]]) -> bytes:
    """Build a cmap format-12 subtable from (startCharCode, endCharCode, startGlyphID) tuples."""
    length = 16 + 12 * len(groups)
    body = b"".join(struct.pack(">III", s, e, g) for s, e, g in groups)
    return struct.pack(">HHIII", 12, 0, length, 0, len(groups)) + body


def _cmap_fmt4(ranges: list[tuple[int, int, int]]) -> bytes:
    """Build a cmap format-4 subtable from (start, end, idDelta) tuples (idRangeOffset=0)."""
    segs_list = list(ranges) + [(0xFFFF, 0xFFFF, 1)]
    seg_count = len(segs_list)
    seg2 = seg_count * 2
    ends = b"".join(struct.pack(">H", e) for _, e, _ in segs_list)
    starts = b"".join(struct.pack(">H", s) for s, _, _ in segs_list)
    deltas = b"".join(struct.pack(">h", d) for _, _, d in segs_list)
    ro = b"\x00\x00" * seg_count
    length = 16 + 4 * seg2
    header = struct.pack(">HHHHHHH", 4, length, 0, seg2, 2, 0, 0)
    return header + ends + struct.pack(">H", 0) + starts + deltas + ro


def _cmap_table(records: list[tuple[int, int, bytes | int]]) -> bytes:
    """Build a cmap table from (platformID, encodingID, subtable_bytes_or_raw_offset) entries."""
    n = len(records)
    header = struct.pack(">HH", 0, n)
    cur_off = 4 + 8 * n
    rec_bytes = []
    blobs = []
    for pid, eid, payload in records:
        if isinstance(payload, int):
            rec_bytes.append(struct.pack(">HHI", pid, eid, payload))
        else:
            rec_bytes.append(struct.pack(">HHI", pid, eid, cur_off))
            blobs.append(payload)
            cur_off += len(payload)
    return header + b"".join(rec_bytes) + b"".join(blobs)


def test_cmap_format12_rejects_notdef():
    greek_cps = fontscan.SAMPLES["greek"]
    notdef_groups = [(cp, cp, 0) for cp in greek_cps]
    font_notdef = _build_sfnt(_cmap_table([(3, 10, _cmap_fmt12(notdef_groups))]))
    assert fontscan.coverage(font_notdef, "greek") == 0.0

    valid_groups = [(cp, cp, 10 + i) for i, cp in enumerate(greek_cps)]
    font_valid = _build_sfnt(_cmap_table([(3, 10, _cmap_fmt12(valid_groups))]))
    assert fontscan.coverage(font_valid, "greek") == 1.0

    # Range starting at glyph 0: first codepoint maps to .notdef (0), subsequent ones map to >= 1
    mixed_font = _build_sfnt(_cmap_table([(3, 10, _cmap_fmt12([(0x0391, 0x0392, 0)]))]))
    tables = fontscan._tables(mixed_font, 0)
    look = fontscan._cmap_lookup(mixed_font, tables[b"cmap"][0])
    assert look is not None
    assert look(0x0391) is False
    assert look(0x0392) is True


def test_cmap_skips_corrupt_mac_subtable_and_uses_unicode():
    greek_groups = [(cp, cp, 1 + i) for i, cp in enumerate(fontscan.SAMPLES["greek"])]
    cmap = _cmap_table([
        (1, 0, 0x00FFFFFF),  # Out-of-bounds Mac Roman subtable
        (3, 10, _cmap_fmt12(greek_groups)),
    ])
    font_data = _build_sfnt(cmap)
    assert fontscan.coverage(font_data, "greek") == 1.0


def test_cmap_rejects_windows_symbol_subtable():
    # Windows Symbol (3, 0) subtable should never be treated as Unicode coverage
    symbol_sub = _cmap_fmt4([(0x0390, 0x03CE, 1)])
    font_data = _build_sfnt(_cmap_table([(3, 0, symbol_sub)]))
    assert fontscan.coverage(font_data, "greek") is None


def test_script_mappings_and_non_latin_coverage():
    # Every script-sensitive language in scanner._SCRIPT_LANGS must map to a dedicated non-latin-ext script
    for lang in scanner._SCRIPT_LANGS:
        script = fontscan.script_for(lang)
        assert script != "latin-ext", f"{lang} should not fall back to latin-ext"
        assert script in fontscan.SAMPLES

    assert fontscan.script_for("ar") == "arabic"
    assert fontscan.script_for("he") == "hebrew"
    assert fontscan.script_for("th") == "thai"
    assert fontscan.script_for("ja") == "japanese"
    assert fontscan.script_for("zh") == "chinese"
    assert fontscan.script_for("zh-hans") == "chinese"
    assert fontscan.script_for("zh-hant") == "chinese"
    assert fontscan.script_for("ko") == "korean"

    noto = fontfix.font_bytes("noto-sans-regular")
    for script in ("arabic", "hebrew", "thai", "japanese", "chinese", "korean"):
        assert fontscan.coverage(noto, script) == 0.0

    # Synthetic single-script fonts get 1.0 for their own script and do not falsely pass unrelated CJK scripts
    for script in ("arabic", "hebrew", "thai", "japanese", "chinese", "korean"):
        groups = [(cp, cp, 1 + i) for i, cp in enumerate(sorted(fontscan.SAMPLES[script]))]
        data = _build_sfnt(_cmap_table([(3, 10, _cmap_fmt12(groups))]))
        assert fontscan.coverage(data, script) == 1.0
        if script == "korean":
            assert fontscan.coverage(data, "japanese") == 0.0
            assert fontscan.coverage(data, "chinese") == 0.0
        elif script == "chinese":
            assert fontscan.coverage(data, "korean") == 0.0
            assert fontscan.coverage(data, "japanese") < fontfix.COVERAGE_OK


def test_vietnamese_script_mapping_and_coverage(tmp_path: Path):
    assert fontscan.script_for("vi") == "vietnamese"
    assert fontscan.script_for("VI") == "vietnamese"
    assert fontscan.script_for("vi-VN") == "vietnamese"

    vi_sample = fontscan.SAMPLES["vietnamese"]
    assert all(cp <= 0xFFFF for cp in vi_sample)

    # PressStart2P-Regular lacks Vietnamese diacritics and must not pass coverage or scanner checks
    press_start = fontfix.font_bytes("press-start-2p")
    cov = fontscan.coverage(press_start, "vietnamese")
    assert cov is not None and cov < fontfix.COVERAGE_OK

    font_report = scanner._fonts(tmp_path, [], [("PressStart2P-Regular.ttf", press_start)], "vi")
    assert font_report["script"] == "vietnamese"
    assert font_report["verdict"] == "missing"

    # Bundled library filtering for Vietnamese excludes incomplete fonts and keeps full-coverage fonts
    vi_lib_ids = {item["id"] for item in fontfix.library("vietnamese")}
    assert "press-start-2p" not in vi_lib_ids
    assert "caudex-regular" not in vi_lib_ids
    assert "caudex-bold" not in vi_lib_ids
    assert "noto-sans-regular" in vi_lib_ids

    # Full Vietnamese coverage scores 1.0 for both bundled and synthetic Format 4 / Format 12 fonts
    assert fontscan.coverage(fontfix.font_bytes("noto-sans-regular"), "vietnamese") == 1.0
    sorted_vi = sorted(vi_sample)
    fmt4_font = _build_sfnt(_cmap_table([(3, 1, _cmap_fmt4([(cp, cp, 1 + i) for i, cp in enumerate(sorted_vi)]))]))
    fmt12_font = _build_sfnt(_cmap_table([(3, 10, _cmap_fmt12([(cp, cp, 1 + i) for i, cp in enumerate(sorted_vi)]))]))
    assert fontscan.coverage(fmt4_font, "vietnamese") == 1.0
    assert fontscan.coverage(fmt12_font, "vietnamese") == 1.0


def test_library_rejects_unreadable_catalog_font_and_handles_missing_keys(tmp_path: Path, monkeypatch):
    fdir = tmp_path / "fonts"
    fdir.mkdir()
    (fdir / "corrupt.ttf").write_bytes(b"not a real font")
    valid_greek = _build_sfnt(_cmap_table([
        (3, 10, _cmap_fmt12([(cp, cp, 1 + i) for i, cp in enumerate(sorted(fontscan.SAMPLES["greek"]))]))
    ]))
    (fdir / "valid.ttf").write_bytes(valid_greek)
    (fdir / "catalog.json").write_text(json.dumps([
        {"id": "corrupt-font", "file": "corrupt.ttf", "name": "Corrupt"},
        {"id": "valid-font", "file": "valid.ttf", "name": "Valid"},
    ]), encoding="utf-8")
    monkeypatch.setattr(fontfix, "fonts_dir", lambda: fdir)

    greek_lib = fontfix.library("greek")
    assert [f["id"] for f in greek_lib] == ["valid-font"]
    assert fontfix.library("arabic") == []


def test_save_replacements_validates_target_script(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    (game_dir / "localization").mkdir(parents=True)
    (game_dir / "localization" / "en.json").write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")

    rep = scanner.scan(game_dir, "en", "ru")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("RuFonts", "Russian", "ru", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        # gfs-didot lacks Cyrillic glyphs and must be rejected; noto-sans-regular and KEEP_MULTI_ATLAS_ID must save
        saved = fontfix.save_replacements(p, {
            "fonts/title.ttf": {
                "font_id": "gfs-didot",
                "path": "fonts/title.ttf",
                "install": "replace",
                "name": "Title",
            },
            "fonts/ui.ttf": {
                "font_id": "noto-sans-regular",
                "path": "fonts/ui.ttf",
                "install": "replace",
                "name": "UI",
            },
            "Game_Data/sharedassets0.assets::tmp-multi:472": {
                "font_id": fontfix.KEEP_MULTI_ATLAS_ID,
                "path": "Game_Data/sharedassets0.assets",
                "member": "TMP_FontAsset/UI (472)",
                "container": "unity",
                "install": "unity-font",
                "action": "tmp_multi_atlas",
                "path_id": 472,
                "name": "UI SDF",
            },
        })
        assert "fonts/title.ttf" not in saved
        assert saved["fonts/ui.ttf"]["font_id"] == "noto-sans-regular"
        assert saved["Game_Data/sharedassets0.assets::tmp-multi:472"]["font_id"] == fontfix.KEEP_MULTI_ATLAS_ID
    finally:
        p.close()


def test_scan_project_fonts_diagnostics_and_api(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    (game_dir / "localization").mkdir(parents=True)
    (game_dir / "localization" / "en.json").write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")

    # Add 82 Latin-only loose fonts (missing Greek) plus 1 corrupt font to trigger unreadable + 80-font truncation
    fonts_sub = game_dir / "fonts"
    fonts_sub.mkdir()
    latin_only = _build_sfnt(_cmap_table([(3, 10, _cmap_fmt12([(0x0041, 0x005A, 1)]))]))
    (fonts_sub / "000_corrupt.ttf").write_bytes(b"corrupt-font-bytes")
    for i in range(82):
        (fonts_sub / f"font_{i:03d}.ttf").write_bytes(latin_only)

    # Also add a Unity _Data folder and force UnityPy unavailable to verify missing_unitypy diagnostic
    (game_dir / "MyGame_Data").mkdir()
    from localie.archives import unity as unity_mod
    monkeypatch.setattr(unity_mod, "have_unitypy", lambda: False)

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("DiagTest", "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        diags: list[dict] = []
        found = fontfix.scan_project_fonts(p, diagnostics=diags)
        assert len(found) == 80
        codes = {d["code"] for d in diags}
        assert "unreadable_font" in codes
        assert "truncated" in codes
        assert "missing_unitypy" in codes
        trunc = [d for d in diags if d["code"] == "truncated"]
        assert any(d.get("scope") == "loose" and d.get("limit") == 80 for d in trunc)

        # Verify /api/p/{slug}/fonts surfaces diagnostics
        from localie.server import app as server_app
        monkeypatch.setattr(server_app, "PROJECTS_DIR", tmp_path / "projects")
        api_res = server_app.project_fonts(res["slug"])
        assert "diagnostics" in api_res
        assert {d["code"] for d in api_res["diagnostics"]} >= {"unreadable_font", "truncated", "missing_unitypy"}

        # Verify archive_read_error diagnostic when a referenced .pak archive cannot be opened
        bad_pak = game_dir / "broken.pak"
        bad_pak.write_bytes(b"not-a-valid-pak")
        p.adapter.manifest["resources"].append({"container": "ue_pak", "path": "broken.pak"})
        pak_diags: list[dict] = []
        fontfix.scan_project_fonts(p, diagnostics=pak_diags)
        assert any(d["code"] == "archive_read_error" and d.get("path") == "broken.pak" for d in pak_diags)
    finally:
        p.close()

    # Verify Unity 100-candidate truncation diagnostic
    unity_dir = tmp_path / "unity_many"
    data_dir = unity_dir / "Big_Data"
    data_dir.mkdir(parents=True)
    for i in range(105):
        (data_dir / f"bundle_{i:03d}.bundle").write_bytes(b"X" * 250)
    u_diags: list[dict] = []
    cands = fontfix._unity_font_candidates(unity_dir, {}, diagnostics=u_diags)
    assert len(cands) == 100
    assert any(d["code"] == "truncated" and d.get("scope") == "unity" and d.get("total") == 105 for d in u_diags)


def test_scanner_fonts_records_unreadable_and_export_reports_missing_loose_font(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    (game_dir / "localization").mkdir(parents=True)
    (game_dir / "localization" / "en.json").write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")
    (game_dir / "broken.ttf").write_bytes(b"not-a-valid-sfnt")

    rep = scanner.scan(game_dir, "en", "el")
    assert rep.fonts["verdict"] == "unknown"
    assert rep.fonts["unreadable"] == 1

    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("MissingLoose", "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        fontfix.save_replacements(p, {
            "fonts/deleted.ttf": {
                "font_id": "noto-sans-regular",
                "path": "fonts/deleted.ttf",
                "install": "replace",
                "name": "Deleted Font",
            }
        })
        exp = gamefiles.export_to_game(p)
        assert exp["fonts_applied"] == 0
        assert any("fonts/deleted.ttf" in prob for prob in exp["problems"])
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


def test_save_replacements_rejects_traversal_and_invalid_modes(tmp_path: Path, monkeypatch):
    import pytest

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    (game_dir / "localization").mkdir(parents=True)
    (game_dir / "localization" / "en.json").write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")
    outside_font = tmp_path / "outside.ttf"
    outside_font.write_bytes(b"OUTSIDE_SECRET_FONT")

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("FontContainment", "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        # Test lexical validation even when game_dir is NOT configured
        saved_game_dir = p.settings.get("game_dir")
        p.settings["game_dir"] = ""
        p.adapter.manifest["game_dir"] = ""

        # Invalid install mode
        with pytest.raises(ValueError, match="install"):
            fontfix.save_replacements(p, {
                "bad": {"font_id": "noto-sans-regular", "path": "fonts/ui.ttf", "install": "loose"}
            })

        # Bad paths for replace and unity-font
        for bad_path in (
            "",
            ".",
            "../outside.ttf",
            "fonts/../../outside.ttf",
            "..\\outside.ttf",
            "/etc/passwd",
            "\\etc\\passwd",
            "C:/Windows/win.ini",
            "C:\\Windows\\win.ini",
            "c:relative.ttf",
            "fonts/bad\x00.ttf",
        ):
            for install in ("replace", "unity-font"):
                with pytest.raises(ValueError):
                    fontfix.save_replacements(p, {
                        "k": {"font_id": "noto-sans-regular", "path": bad_path, "install": install}
                    })

        # Bad patch-pak member paths
        for bad_member in (
            "",
            ".",
            "../evil.ufont",
            "Game/../../evil.ufont",
            "/etc/passwd",
            "C:/evil.ufont",
            "Game/Fonts/a\x00.ufont",
        ):
            with pytest.raises(ValueError):
                fontfix.save_replacements(p, {
                    "k": {"font_id": "noto-sans-regular", "path": "", "member": bad_member, "install": "patch-pak"}
                })

        # Bad non-empty patch-pak path
        with pytest.raises(ValueError):
            fontfix.save_replacements(p, {
                "k": {"font_id": "noto-sans-regular", "path": "../evil.pak",
                      "member": "Game/Fonts/UI.ufont", "install": "patch-pak"}
            })

        # Valid patch-pak with empty path succeeds even without game_dir
        ok = fontfix.save_replacements(p, {
            "k": {"font_id": "noto-sans-regular", "path": "",
                  "member": "Game\\Fonts\\UI.ufont", "install": "patch-pak"}
        })
        assert ok["k"]["member"] == "Game/Fonts/UI.ufont"

        # Restore game_dir and test canonical symlink containment
        p.settings["game_dir"] = saved_game_dir
        p.adapter.manifest["game_dir"] = saved_game_dir

        fonts_dir = game_dir / "fonts"
        fonts_dir.mkdir(parents=True, exist_ok=True)
        good_font = fonts_dir / "good.ttf"
        good_font.write_bytes(b"GOOD_FONT")
        sym_font = fonts_dir / "sym_escape.ttf"
        sym_bak = fonts_dir / "good.ttf.localie-original"
        try:
            sym_font.symlink_to(outside_font)
            sym_bak.symlink_to(outside_font)
        except OSError as exc:
            pytest.skip(f"symlinks not supported: {exc}")

        # Symlinked live font pointing outside game_dir is rejected (with or without sha1)
        with pytest.raises(ValueError, match="escapes"):
            fontfix.save_replacements(p, {
                "sym": {"font_id": "noto-sans-regular", "path": "fonts/sym_escape.ttf", "install": "replace"}
            })
        with pytest.raises(ValueError, match="escapes"):
            fontfix.save_replacements(p, {
                "sym": {"font_id": "noto-sans-regular", "path": "fonts/sym_escape.ttf",
                        "install": "replace", "sha1": "0" * 40}
            })

        # Symlinked .localie-original backup pointing outside game_dir is rejected
        with pytest.raises(ValueError, match="escapes"):
            fontfix.save_replacements(p, {
                "bak": {"font_id": "noto-sans-regular", "path": "fonts/good.ttf", "install": "replace"}
            })
    finally:
        p.close()
        db.close_all_pools()


def test_put_fonts_api_rejects_traversal_with_400(tmp_path: Path, monkeypatch):
    from starlette.testclient import TestClient

    from localie.server import app as server_app

    projects_dir = tmp_path / "projects"
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server_app, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    (game_dir / "localization").mkdir(parents=True)
    (game_dir / "localization" / "en.json").write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")
    (game_dir / "fonts").mkdir(parents=True)
    (game_dir / "fonts" / "ui.ttf").write_bytes(b"UI_FONT")

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("FontApiTest", "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    slug = res["slug"]
    try:
        client = TestClient(
            server_app.app,
            base_url="http://127.0.0.1:8765",
            headers={"X-Localie-Token": server_app.API_TOKEN},
        )
        for bad_payload in (
            {"k": {"font_id": "noto-sans-regular", "path": "../outside.ttf", "install": "replace"}},
            {"k": {"font_id": "noto-sans-regular", "path": "/etc/passwd", "install": "replace"}},
            {"k": {"font_id": "noto-sans-regular", "path": "C:/Windows/win.ini", "install": "replace"}},
            {"k": {"font_id": "noto-sans-regular", "path": "fonts/a\x00.ttf", "install": "replace"}},
            {"k": {"font_id": "noto-sans-regular", "path": "fonts/ui.ttf", "install": "bogus"}},
            {"k": {"font_id": "noto-sans-regular", "path": "", "member": "../../evil.ufont", "install": "patch-pak"}},
        ):
            r = client.put(f"/api/p/{slug}/fonts", json={"replacements": bad_payload})
            assert r.status_code == 400, (bad_payload, r.status_code, r.text)
            assert "detail" in r.json(), r.text

        # Valid payload succeeds with 200
        ok = client.put(f"/api/p/{slug}/fonts", json={
            "replacements": {
                "fonts/ui.ttf": {
                    "font_id": "noto-sans-regular",
                    "path": "fonts/ui.ttf",
                    "install": "replace",
                    "name": "UI",
                }
            }
        })
        assert ok.status_code == 200, ok.text
        assert ok.json()["ok"] is True
        assert ok.json()["replacements"]["fonts/ui.ttf"]["path"] == "fonts/ui.ttf"
    finally:
        db.close_all_pools()
def test_scan_unity_fonts_filters_unreachable_cross_file_fallbacks_and_prefers_same_file(tmp_path: Path, monkeypatch):
    from localie.archives import unity

    game_dir = tmp_path / "game"
    data_dir = game_dir / "Game_Data"
    data_dir.mkdir(parents=True)
    for name in ("unreach.bundle", "cross_ok.bundle", "prefer_same.bundle"):
        (data_dir / name).write_bytes(b"\x00" * 300)

    greek_ttf = fontfix.font_bytes("noto-sans-regular")

    def _static_tmp(pid: int) -> dict:
        return {
            "path_id": pid, "file_idx": 0, "file_name": "cab-settings", "name": "StaticHUD SDF",
            "chars": {65, 66}, "pop_mode": 0, "multi_atlas": False,
            "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 0,
            "src_font": {}, "src_font_file": "", "fallbacks": [],
        }

    inventories = {
        # Case 1: Only dynamic TMP is in file_idx=1, NOT in TMP_Settings.externals -> no fallback emitted
        "unreach.bundle": {
            "fonts": [{"path_id": 10, "file_idx": 1, "file_name": "cab-dyn",
                       "name": "DynFont", "ttf_name": "DynFont", "data": greek_ttf, "size": len(greek_ttf)}],
            "tmp_fonts": [
                _static_tmp(100),
                {
                    "path_id": 101, "file_idx": 1, "file_name": "cab-dyn", "name": "FallbackDyn SDF",
                    "chars": set(), "pop_mode": 1, "multi_atlas": False,
                    "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 50,
                    "src_font": {"m_FileID": 0, "m_PathID": 10}, "src_font_file": "", "fallbacks": [],
                },
            ],
            "tmp_settings": {
                "path_id": 300, "file_idx": 0, "file_name": "cab-settings",
                "externals": [], "default_font": {}, "fallbacks": [],
            },
            "multi_file": True,
            "file_names": {0: "cab-settings", 1: "cab-dyn"},
        },
        # Case 2: Dynamic TMP in file_idx=1 IS referenced by TMP_Settings.externals -> emitted
        "cross_ok.bundle": {
            "fonts": [{"path_id": 10, "file_idx": 1, "file_name": "cab-dyn",
                       "name": "DynFont", "ttf_name": "DynFont", "data": greek_ttf, "size": len(greek_ttf)}],
            "tmp_fonts": [
                _static_tmp(100),
                {
                    "path_id": 102, "file_idx": 1, "file_name": "cab-dyn", "name": "FallbackDyn SDF",
                    "chars": set(), "pop_mode": 1, "multi_atlas": False,
                    "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 50,
                    "src_font": {"m_FileID": 0, "m_PathID": 10}, "src_font_file": "", "fallbacks": [],
                },
            ],
            "tmp_settings": {
                "path_id": 301, "file_idx": 0, "file_name": "cab-settings",
                "externals": ["cab-dyn"], "default_font": {}, "fallbacks": [],
            },
            "multi_file": True,
            "file_names": {0: "cab-settings", 1: "cab-dyn"},
        },
        # Case 3: Both same-file and cross-file reachable dynamic TMPs exist -> same-file wins even without "fallback" in name
        "prefer_same.bundle": {
            "fonts": [
                {"path_id": 10, "file_idx": 0, "file_name": "cab-settings",
                 "name": "SameFont", "ttf_name": "SameFont", "data": greek_ttf, "size": len(greek_ttf)},
                {"path_id": 11, "file_idx": 1, "file_name": "cab-dyn",
                 "name": "CrossFont", "ttf_name": "CrossFont", "data": greek_ttf, "size": len(greek_ttf)},
            ],
            "tmp_fonts": [
                _static_tmp(100),
                {
                    "path_id": 103, "file_idx": 1, "file_name": "cab-dyn", "name": "GlobalFallback SDF",
                    "chars": set(), "pop_mode": 1, "multi_atlas": False,
                    "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 50,
                    "src_font": {"m_FileID": 0, "m_PathID": 11}, "src_font_file": "", "fallbacks": [],
                },
                {
                    "path_id": 104, "file_idx": 0, "file_name": "cab-settings", "name": "BodyUI SDF",
                    "chars": {65, 66}, "pop_mode": 1, "multi_atlas": False,
                    "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 50,
                    "src_font": {"m_FileID": 0, "m_PathID": 10}, "src_font_file": "", "fallbacks": [],
                },
            ],
            "tmp_settings": {
                "path_id": 302, "file_idx": 0, "file_name": "cab-settings",
                "externals": ["cab-dyn"], "default_font": {}, "fallbacks": [],
            },
            "multi_file": True,
            "file_names": {0: "cab-settings", 1: "cab-dyn"},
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

    # 1. Unreachable cross-file bundle emits no tmp_global_fallback
    monkeypatch.setattr(fontfix, "_unity_font_candidates", lambda *a, **kw: ["Game_Data/unreach.bundle"])
    found: list[dict] = []
    fontfix._scan_unity_fonts(game_dir, {}, "greek", found, set(), lambda m: None)
    assert [f for f in found if f.get("action") == "tmp_global_fallback"] == []

    # 2. Reachable cross-file bundle emits tmp_global_fallback pointing to file_idx=1
    monkeypatch.setattr(fontfix, "_unity_font_candidates", lambda *a, **kw: ["Game_Data/cross_ok.bundle"])
    found = []
    fontfix._scan_unity_fonts(game_dir, {}, "greek", found, set(), lambda m: None)
    fb = [f for f in found if f.get("action") == "tmp_global_fallback"]
    assert len(fb) == 1
    assert fb[0]["fallback_path_id"] == 102
    assert fb[0]["fallback_file_idx"] == 1
    assert fb[0]["settings_file_idx"] == 0

    # 3. Same-file candidate is sorted ahead of cross-file candidate
    monkeypatch.setattr(fontfix, "_unity_font_candidates", lambda *a, **kw: ["Game_Data/prefer_same.bundle"])
    found = []
    fontfix._scan_unity_fonts(game_dir, {}, "greek", found, set(), lambda m: None)
    fb = [f for f in found if f.get("action") == "tmp_global_fallback"]
    assert len(fb) == 1
    assert fb[0]["fallback_path_id"] == 104
    assert fb[0]["fallback_file_idx"] == 0


def _minimal_latin_ttf() -> bytes:
    """Build a minimal valid TrueType font whose cmap covers only ASCII A-z (0% Greek coverage)."""
    subtable = struct.pack(
        ">HHHHHHHHHHHHHH",
        4,       # format
        28,      # length
        0,       # language
        4,       # segCountX2 (2 segments)
        4,       # searchRange
        1,       # entrySelector
        0,       # rangeShift
        0x007A, 0xFFFF,  # endCodes
        0,               # reservedPad
        0x0041, 0xFFFF,  # startCodes
        1, 1,            # idDeltas (signed 16-bit, positive here)
    ) + struct.pack(">HH", 0, 0)  # idRangeOffsets -> total 32 bytes
    subtable = subtable[:2] + struct.pack(">H", len(subtable)) + subtable[4:]
    cmap = struct.pack(">HH", 0, 1) + struct.pack(">HHI", 3, 1, 12) + subtable
    cmap = cmap + (b"\x00" * max(0, 2048 - len(cmap)))
    tables = [
        (b"cmap", cmap),
        (b"head", b"\x00" * 54),
        (b"hhea", b"\x00" * 36),
        (b"maxp", b"\x00" * 6),
    ]
    sfnt = struct.pack(">IHHHH", 0x00010000, len(tables), 64, 2, 0)
    offset = 12 + 16 * len(tables)
    records = b""
    body = b""
    for tag, data in tables:
        records += struct.pack(">4sIII", tag, 0, offset, len(data))
        pad = (-len(data)) & 3
        body += data + (b"\x00" * pad)
        offset += len(data) + pad
    return sfnt + records + body


def test_scan_unity_fonts_deduplicates_replace_font_when_emitting_tmp_global_fallback(tmp_path: Path, monkeypatch):
    from localie.archives import unity

    latin_ttf = _minimal_latin_ttf()
    assert fontscan.coverage(latin_ttf, "greek") == 0.0

    game_dir = tmp_path / "game"
    data_dir = game_dir / "Game_Data"
    data_dir.mkdir(parents=True)
    for name in ("resources.assets", "multi.bundle"):
        (data_dir / name).write_bytes(b"\x00" * 300)

    inventories = {
        "resources.assets": {
            "fonts": [
                {"path_id": 10, "file_idx": 0, "file_name": "resources.assets",
                 "name": "LiberationSerif", "ttf_name": "LiberationSerif", "data": latin_ttf, "size": len(latin_ttf)},
                {"path_id": 11, "file_idx": 0, "file_name": "resources.assets",
                 "name": "OtherSerif", "ttf_name": "OtherSerif", "data": latin_ttf, "size": len(latin_ttf)},
            ],
            "tmp_fonts": [
                {
                    "path_id": 200, "file_idx": 0, "file_name": "resources.assets",
                    "name": "LiberationSerif SDF", "chars": set(), "pop_mode": 1, "multi_atlas": False,
                    "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 50,
                    "src_font": {"m_FileID": 0, "m_PathID": 10}, "src_font_file": "", "fallbacks": [],
                },
                {
                    "path_id": 201, "file_idx": 0, "file_name": "resources.assets",
                    "name": "StaticHUD SDF", "chars": {65, 66}, "pop_mode": 0, "multi_atlas": False,
                    "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 0,
                    "src_font": {}, "src_font_file": "", "fallbacks": [],
                },
            ],
            "tmp_settings": {
                "path_id": 300, "file_idx": 0, "file_name": "resources.assets",
                "externals": [], "default_font": {}, "fallbacks": [],
            },
            "multi_file": False,
            "file_names": {0: "resources.assets"},
        },
        "multi.bundle": {
            "fonts": [
                {"path_id": 10, "file_idx": 1, "file_name": "cab-fonts",
                 "name": "LiberationSerif", "ttf_name": "LiberationSerif", "data": latin_ttf, "size": len(latin_ttf)},
                {"path_id": 12, "file_idx": 1, "file_name": "cab-fonts",
                 "name": "OtherFont", "ttf_name": "OtherFont", "data": latin_ttf, "size": len(latin_ttf)},
            ],
            "tmp_fonts": [
                {
                    "path_id": 200, "file_idx": 1, "file_name": "cab-fonts",
                    "name": "LiberationSerif SDF", "chars": set(), "pop_mode": 1, "multi_atlas": False,
                    "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 4,
                    "src_font": {"m_FileID": 0, "m_PathID": 10}, "src_font_file": "", "fallbacks": [],
                },
                {
                    "path_id": 201, "file_idx": 0, "file_name": "cab-settings",
                    "name": "StaticHUD SDF", "chars": {65, 66}, "pop_mode": 0, "multi_atlas": False,
                    "atlas_w": 512, "atlas_h": 512, "point_size": 36, "free_big_rects": 0,
                    "src_font": {}, "src_font_file": "", "fallbacks": [],
                },
            ],
            "tmp_settings": {
                "path_id": 300, "file_idx": 0, "file_name": "cab-settings",
                "externals": ["cab-fonts"], "default_font": {}, "fallbacks": [],
            },
            "multi_file": True,
            "file_names": {0: "cab-settings", 1: "cab-fonts"},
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

    # Single-file archive: emits tmp_global_fallback and removes replace_font for (0, 10)
    monkeypatch.setattr(fontfix, "_unity_font_candidates", lambda *a, **kw: ["Game_Data/resources.assets"])
    found: list[dict] = []
    seen: set[str] = set()
    fontfix._scan_unity_fonts(game_dir, {}, "greek", found, seen, lambda m: None)

    fb = [f for f in found if f.get("action") == "tmp_global_fallback"]
    rep = [f for f in found if f.get("action") == "replace_font"]
    assert len(fb) == 1
    assert fb[0]["font_path_id"] == 10
    assert [r["path_id"] for r in rep] == [11]
    assert "Game_Data/resources.assets::font:10" not in seen

    # Multi-file archive: emits tmp_global_fallback and removes replace_font for (1, 10)
    monkeypatch.setattr(fontfix, "_unity_font_candidates", lambda *a, **kw: ["Game_Data/multi.bundle"])
    found_multi: list[dict] = []
    seen_multi: set[str] = set()
    fontfix._scan_unity_fonts(game_dir, {}, "greek", found_multi, seen_multi, lambda m: None)

    fb_m = [f for f in found_multi if f.get("action") == "tmp_global_fallback"]
    rep_m = [f for f in found_multi if f.get("action") == "replace_font"]
    assert len(fb_m) == 1
    assert fb_m[0]["font_path_id"] == 10
    assert fb_m[0]["font_file_idx"] == 1
    assert [(r.get("file_idx", 0), r["path_id"]) for r in rep_m] == [(1, 12)]
    assert "Game_Data/multi.bundle::font:1:10" not in seen_multi


def test_save_replacements_rejects_conflicting_unity_font_targets(tmp_path: Path, monkeypatch):
    import pytest
    from starlette.testclient import TestClient
    from localie.server import app as srv

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(srv, "PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    (game_dir / "localization").mkdir(parents=True)
    (game_dir / "localization" / "en.json").write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("FontConflict", "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        # Conflicting font_id for same (path, file_idx=0, path_id=10) -> ValueError
        conflicting = {
            "Game_Data/resources.assets::font:10": {
                "font_id": "eb-garamond-regular",
                "path": "Game_Data/resources.assets",
                "install": "unity-font",
                "container": "unity",
                "action": "replace_font",
                "path_id": 10,
                "name": "LiberationSerif",
            },
            "Game_Data/resources.assets::tmp-fallback:300:200:10": {
                "font_id": "noto-sans-regular",
                "path": "Game_Data/resources.assets",
                "install": "unity-font",
                "container": "unity",
                "action": "tmp_global_fallback",
                "settings_path_id": 300,
                "fallback_path_id": 200,
                "font_path_id": 10,
                "name": "TMP Global Fallback",
            },
        }
        with pytest.raises(ValueError) as exc_info:
            fontfix.save_replacements(p, conflicting)
        msg = str(exc_info.value)
        assert "Game_Data/resources.assets" in msg
        assert "file_idx=0" in msg
        assert "path_id=10" in msg
        assert fontfix.saved_replacements(p) == {}

        # Non-zero file_idx conflict also reports exact file_idx and path_id
        conflicting_multi = {
            "Game_Data/multi.bundle::font:2:42": {
                "font_id": "eb-garamond-regular",
                "path": "Game_Data/multi.bundle",
                "install": "unity-font",
                "container": "unity",
                "action": "replace_font",
                "file_idx": 2,
                "path_id": 42,
                "name": "LiberationSerif",
            },
            "Game_Data/multi.bundle::tmp-fallback:300:200:42": {
                "font_id": "noto-sans-regular",
                "path": "Game_Data/multi.bundle",
                "install": "unity-font",
                "container": "unity",
                "action": "tmp_global_fallback",
                "settings_file_idx": 0,
                "settings_path_id": 300,
                "fallback_file_idx": 2,
                "fallback_path_id": 200,
                "font_file_idx": 2,
                "font_path_id": 42,
                "name": "TMP Global Fallback",
            },
        }
        with pytest.raises(ValueError) as exc_multi:
            fontfix.save_replacements(p, conflicting_multi)
        msg_multi = str(exc_multi.value)
        assert "Game_Data/multi.bundle" in msg_multi
        assert "file_idx=2" in msg_multi
        assert "path_id=42" in msg_multi

        # PUT /api/p/{slug}/fonts maps ValueError to HTTP 400
        client = TestClient(
            srv.app,
            base_url="http://127.0.0.1:8765",
            headers={"X-Localie-Token": srv.API_TOKEN},
        )
        resp = client.put(
            f"/api/p/{res['slug']}/fonts",
            json={"replacements": conflicting},
        )
        assert resp.status_code == 400
        assert "Game_Data/resources.assets" in resp.text
        assert "path_id=10" in resp.text

        # Matching font_id for both entries on same target is accepted
        matching = {
            **conflicting,
            "Game_Data/resources.assets::font:10": {
                **conflicting["Game_Data/resources.assets::font:10"],
                "font_id": "noto-sans-regular",
            },
        }
        saved = fontfix.save_replacements(p, matching)
        assert len(saved) == 2
    finally:
        db.close_all_pools()


def test_unity_font_patches_detects_conflicts_and_deduplicates_matching_payloads():
    # 1. Conflicting payloads on (0, 10) record an actionable problem and skip the conflicting target
    # while keeping unrelated patches in the same archive.
    font_map_conflict = {
        "r::font:10": {
            "install": "unity-font",
            "path": "Game_Data/resources.assets",
            "action": "replace_font",
            "path_id": 10,
            "font_id": "eb-garamond-regular",
        },
        "r::tmp-fallback:300:200:10": {
            "install": "unity-font",
            "path": "Game_Data/resources.assets",
            "action": "tmp_global_fallback",
            "settings_path_id": 300,
            "fallback_path_id": 200,
            "font_path_id": 10,
            "font_id": "noto-sans-regular",
        },
        "r::font:11": {
            "install": "unity-font",
            "path": "Game_Data/resources.assets",
            "action": "replace_font",
            "path_id": 11,
            "font_id": "eb-garamond-regular",
        },
    }
    problems: list[str] = []
    by_file = gamefolder._unity_font_patches(font_map_conflict, problems)
    assert len(problems) == 1
    assert "Game_Data/resources.assets" in problems[0]
    assert "Font 10" in problems[0]
    assert "file_idx=0" in problems[0]
    assert len(by_file["Game_Data/resources.assets"]) == 1
    assert by_file["Game_Data/resources.assets"][0]["action"] == "replace_font"
    assert by_file["Game_Data/resources.assets"][0]["path_id"] == 11

    # 2. Matching payloads on (0, 10) deduplicate to a single tmp_global_fallback write in either order.
    replace_entry = {
        "install": "unity-font",
        "path": "Game_Data/resources.assets",
        "action": "replace_font",
        "path_id": 10,
        "font_id": "noto-sans-regular",
    }
    fallback_entry = {
        "install": "unity-font",
        "path": "Game_Data/resources.assets",
        "action": "tmp_global_fallback",
        "settings_path_id": 300,
        "fallback_path_id": 200,
        "font_path_id": 10,
        "font_id": "noto-sans-regular",
    }
    for ordered in (
        {"a": replace_entry, "b": fallback_entry},
        {"a": fallback_entry, "b": replace_entry},
    ):
        probs: list[str] = []
        deduped = gamefolder._unity_font_patches(ordered, probs)
        assert probs == []
        patches = deduped["Game_Data/resources.assets"]
        assert len(patches) == 1
        assert patches[0]["action"] == "tmp_global_fallback"
        assert patches[0]["font_path_id"] == 10


def test_unity_styled_dynamic_fallback_end_to_end_scan_match_rebuild_verify(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from localie.archives import unity
    from .test_unity import _make_fake_unity_archive

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")

    latin_ttf = _minimal_latin_ttf()
    assert fontscan.coverage(latin_ttf, "greek") == 0.0

    sf = SimpleNamespace(
        name="resources.assets",
        header=SimpleNamespace(endian="<"),
        externals=[],
    )
    pad = (-len(latin_ttf)) & 3
    font_raw = (
        struct.pack("<i", len(b"LiberationSerif"))
        + b"LiberationSerif"
        + b"\x00" * ((-len(b"LiberationSerif")) & 3)
        + struct.pack("<I", len(latin_ttf))
        + latin_ttf
        + (b"\x00" * pad)
        + b"\x01\x00\x00\x00"
    )

    class FakeFontObj:
        def __init__(self, af, pid: int, raw: bytes):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="Font")
            self._raw = raw

        def get_raw_data(self):
            return self._raw

        def set_raw_data(self, data: bytes):
            self._raw = data

    class FakeMonoObj:
        def __init__(self, af, pid: int, tree: dict):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="MonoBehaviour")
            self.serialized_type = SimpleNamespace(node=object())
            self.tree = tree

        def read_typetree(self, nodes=None):
            return self.tree

        def save_typetree(self, tree, nodes=None):
            self.tree = tree

    font_obj = FakeFontObj(sf, 10, font_raw)
    dyn_tmp_obj = FakeMonoObj(sf, 200, {
        "m_Name": "LiberationSerif SDF",
        "m_SourceFontFile": {"m_FileID": 0, "m_PathID": 10},
        "m_AtlasPopulationMode": 1,
        "m_IsMultiAtlasTexturesEnabled": False,
        "m_CharacterTable": [],
        "m_GlyphTable": [],
        "m_UsedGlyphRects": [],
        "m_AtlasWidth": 512,
        "m_AtlasHeight": 512,
    })
    static_tmp_obj = FakeMonoObj(sf, 201, {
        "m_Name": "StaticHUD SDF",
        "m_SourceFontFile": {"m_FileID": 0, "m_PathID": 0},
        "m_AtlasPopulationMode": 0,
        "m_IsMultiAtlasTexturesEnabled": False,
        "m_CharacterTable": [{"m_Unicode": 65}, {"m_Unicode": 66}],
        "m_GlyphTable": [],
        "m_UsedGlyphRects": [],
        "m_AtlasWidth": 512,
        "m_AtlasHeight": 512,
        "m_FallbackFontAssetTable": [],
    })
    settings_obj = FakeMonoObj(sf, 300, {"m_defaultFontAsset": {}, "m_fallbackFontAssets": []})

    ar = _make_fake_unity_archive([font_obj, dyn_tmp_obj, static_tmp_obj, settings_obj])
    ar.path = tmp_path / "game" / "Game_Data" / "resources.assets"
    ar._obj_script[(id(sf), 200)] = ("Unity.TextMeshPro.dll", "TMPro.TMP_FontAsset", "TMP_FontAsset")
    ar._obj_script[(id(sf), 201)] = ("Unity.TextMeshPro.dll", "TMPro.TMP_FontAsset", "TMP_FontAsset")
    ar._obj_script[(id(sf), 300)] = ("Unity.TextMeshPro.dll", "TMPro.TMP_Settings", "TMP_Settings")
    text_store = {"TextAsset/ui.json": b'{"hello": "Hello"}'}

    def fake_rebuild(dest: Path, replacements: dict[str, bytes], font_patches: list[dict] | None = None):
        if font_patches:
            ar.patch_fonts(font_patches)
        text_store.update(replacements)
        dest.write_bytes(b"REBUILT")

    ar.rebuild = fake_rebuild  # type: ignore[method-assign]
    ar.close = lambda: None  # type: ignore[method-assign]

    game_dir = tmp_path / "game"
    (game_dir / "Game_Data").mkdir(parents=True)
    (game_dir / "Game_Data" / "resources.assets").write_bytes(b"\x00" * 300)
    (game_dir / "localization").mkdir(parents=True)
    (game_dir / "localization" / "en.json").write_text(json.dumps({"k1": "Hello"}), encoding="utf-8")

    monkeypatch.setattr(unity, "have_unitypy", lambda: True)
    monkeypatch.setattr(unity, "UnityAssets", lambda path: ar)
    monkeypatch.setattr(fontfix, "_unity_font_candidates", lambda *a, **kw: ["Game_Data/resources.assets"])

    # 1. Scan emits single tmp_global_fallback and no replace_font for Font 10
    found: list[dict] = []
    seen: set[str] = set()
    fontfix._scan_unity_fonts(game_dir, {}, "greek", found, seen, lambda m: None)
    assert [f["action"] for f in found] == ["tmp_global_fallback"]
    assert found[0]["font_path_id"] == 10

    # 2. Heuristic match + save_replacements
    lib = fontfix.library("greek")
    matched = fontfix.match_heuristic(found, lib)
    assert len(matched) == 1
    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("StyledFallbackE2E", "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        saved = fontfix.save_replacements(p, matched)
        assert len(saved) == 1

        # 3. Build patches, rebuild archive with both translated text and font patches, and verify
        problems: list[str] = []
        patches_by_file = gamefolder._unity_font_patches(saved, problems)
        assert problems == []
        fpatches = patches_by_file["Game_Data/resources.assets"]
        assert len(fpatches) == 1

        rebuilt_path = tmp_path / "resources.assets.rebuilt"
        ar.rebuild(rebuilt_path, {"TextAsset/ui.json": '{"hello": "Γεια"}'.encode("utf-8")}, font_patches=fpatches)
        assert rebuilt_path.is_file()
        assert text_store["TextAsset/ui.json"] == '{"hello": "Γεια"}'.encode("utf-8")

        # 4. Both _verify_unity_fonts (verify_font_patches) and verify_font_inventory succeed cleanly
        gamefolder._verify_unity_fonts(ar, fpatches, rel="Game_Data/resources.assets")
        assert ar.verify_font_patches(fpatches) == []
        assert unity.verify_font_inventory(ar.font_inventory(), fpatches) == []
    finally:
        db.close_all_pools()


def test_scan_status_classification():
    assert fontfix.scan_status([], []) == "complete"
    assert fontfix.scan_status([{"key": "a.ttf"}], []) == "complete"
    assert fontfix.scan_status([], [{"code": "truncated", "message": "capped"}]) == "partial"
    assert fontfix.scan_status([{"key": "a.ttf"}], [{"code": "archive_read_error"}]) == "partial"
    assert fontfix.scan_status([], [{"code": "archive_read_error"}]) == "failed"
    assert fontfix.scan_status([], [{"code": "missing_unitypy"}]) == "failed"
    assert fontfix.scan_status([], [{"code": "truncated"}, {"code": "unreadable_font"}]) == "failed"


def test_runner_prepare_fonts_checks_quota_records_pause_and_fails_over(tmp_path: Path, monkeypatch):
    import time

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    loc_dir = game_dir / "localization"
    loc_dir.mkdir(parents=True)
    (loc_dir / "en.json").write_text(json.dumps({
        "menu_play": "Play the game",
        "menu_opts": "Open game options",
    }), encoding="utf-8")

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("FontFailoverTest", "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        (p.folder / "context_guide.md").write_text("# Context\n\nA dark mystery game.\n" * 12, encoding="utf-8")
        (p.folder / "style_rules.md").write_text("- **Tone**: Natural Greek.\n" * 12, encoding="utf-8")
        p.update_settings({"antigravity_fallbacks": "fallback-font-model", "api_fallbacks": ""})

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
            }
        ]
        calls: list[str] = []
        quota_checks: list[str] = []

        def fake_call_model(engine, exe, model, prompt, cwd, stop, on_proc=lambda _: None):
            calls.append(model)
            if model == "primary-font-model":
                return runner.Reply(failure="rate", message="HTTP 429", wait=20.0)
            return runner.Reply(text=json.dumps({
                missing[0]["key"]: {"font_id": "press-start-2p", "reason": "DOS pixel match"}
            }))

        monkeypatch.setattr(fontfix, "scan_project_fonts", lambda proj, progress=lambda m: None, diagnostics=None: missing)
        monkeypatch.setattr(runner, "engine_command", lambda e: ["fake-cli"] if e == "antigravity" else None)
        monkeypatch.setattr(runner, "antigravity_models", lambda force=False, exe=None: [])
        monkeypatch.setattr(runner, "call_model", fake_call_model)

        r = runner.Runner(p.folder, exe_override={"antigravity": ["fake-cli"]})
        r.config.update(engine="antigravity", model="primary-font-model", fallback_models=["fallback-font-model"])
        r.lanes[0] = {"state": "starting"}

        orig_check_quota = r._check_quota

        def spy_check_quota(phase, settings=None, live_models=None):
            quota_checks.append(phase)
            return orig_check_quota(phase, settings=settings, live_models=live_models)

        monkeypatch.setattr(r, "quota_status", lambda force=False: None)
        monkeypatch.setattr(r, "_check_quota", spy_check_quota)

        before = time.time()
        r._prepare(p)

        assert quota_checks == ["translate"]
        assert calls == ["primary-font-model", "fallback-font-model"]
        assert before + 20.0 <= r.pauses.get("primary-font-model", 0) <= before + 30.0
        saved = fontfix.saved_replacements(p)
        assert saved[missing[0]["key"]]["font_id"] == "press-start-2p"
        prep = db.get_meta(p.conn, fontfix.PREPARED_META_KEY)
        assert prep and prep["used_ai"] is True and prep["model"] == "fallback-font-model"
    finally:
        p.close()




def test_match_with_ai_diagnostics_guard_failed_partial_and_recovered(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    (game_dir / "localization").mkdir(parents=True)
    (game_dir / "localization" / "en.json").write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")

    # Broken pak + corrupt loose font -> scan returns [] with archive_read_error and unreadable_font
    bad_pak = game_dir / "broken.pak"
    bad_pak.write_bytes(b"not-a-valid-pak")
    fonts_sub = game_dir / "fonts"
    fonts_sub.mkdir()
    corrupt_ttf = fonts_sub / "corrupt.ttf"
    corrupt_ttf.write_bytes(b"not-a-valid-sfnt")

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("MatchDiagGuard", "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        p.adapter.manifest["resources"].append({"container": "ue_pak", "path": "broken.pak"})
        monkeypatch.setattr(runner, "engine_command", lambda e: None)

        # 1) Failed scan: diagnostics surfaced, PREPARED_META_KEY NOT written
        out_failed = fontfix.match_with_ai(p)
        assert out_failed["scan_status"] == "failed"
        assert out_failed["count"] == 0
        assert out_failed["matched"] == {}
        assert {d["code"] for d in out_failed["diagnostics"]} >= {"archive_read_error", "unreadable_font"}
        assert db.get_meta(p.conn, fontfix.PREPARED_META_KEY) is None

        # 2) Partial scan: valid Latin-only font discovered alongside corrupt font/pak
        latin_only = _build_sfnt(_cmap_table([(3, 10, _cmap_fmt12([(0x0041, 0x005A, 1)]))]))
        (fonts_sub / "ui.ttf").write_bytes(latin_only)
        out_partial = fontfix.match_with_ai(p)
        assert out_partial["scan_status"] == "partial"
        assert out_partial["count"] == 1
        assert "fonts/ui.ttf" in out_partial["matched"]
        assert "fonts/ui.ttf" in fontfix.saved_replacements(p)
        assert {d["code"] for d in out_partial["diagnostics"]} >= {"archive_read_error", "unreadable_font"}
        assert db.get_meta(p.conn, fontfix.PREPARED_META_KEY) is None

        # 3) Recovered clean scan: remove broken archive + corrupt font -> writes PREPARED_META_KEY
        p.adapter.manifest["resources"] = [
            r for r in p.adapter.manifest["resources"] if r.get("path") != "broken.pak"
        ]
        corrupt_ttf.unlink()
        out_clean = fontfix.match_with_ai(p)
        assert out_clean["scan_status"] == "complete"
        assert out_clean["diagnostics"] == []
        assert out_clean["count"] == 1
        prep = db.get_meta(p.conn, fontfix.PREPARED_META_KEY)
        assert prep is not None and prep["count"] == 1
    finally:
        p.close()
        db.close_all_pools()


def test_runner_prepare_fonts_skips_cache_on_failed_and_partial_scans(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    (game_dir / "localization").mkdir(parents=True)
    (game_dir / "localization" / "en.json").write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("RunnerDiagGuard", "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        (p.folder / "context_guide.md").write_text("# Context\n\nA dark mystery game.\n" * 12, encoding="utf-8")
        (p.folder / "style_rules.md").write_text("- **Tone**: Natural Greek.\n" * 12, encoding="utf-8")

        scan_calls = 0
        mode = {"state": "failed"}
        missing_font = [{
            "key": "fonts/ui.ttf",
            "path": "fonts/ui.ttf",
            "member": "",
            "container": "",
            "install": "replace",
            "name": "UI Sans",
            "coverage": 0.0,
        }]

        def fake_scan(proj, progress=lambda m: None, diagnostics=None):
            nonlocal scan_calls
            scan_calls += 1
            if mode["state"] == "failed":
                if diagnostics is not None:
                    diagnostics.append({
                        "code": "archive_read_error",
                        "message": "Could not open broken.pak: corrupt header",
                        "path": "broken.pak",
                    })
                return []
            if mode["state"] == "partial":
                if diagnostics is not None:
                    diagnostics.append({
                        "code": "archive_read_error",
                        "message": "Could not open broken.pak: corrupt header",
                        "path": "broken.pak",
                    })
                return missing_font
            return []

        monkeypatch.setattr(fontfix, "scan_project_fonts", fake_scan)
        monkeypatch.setattr(runner, "engine_command", lambda e: None)

        r = runner.Runner(p.folder)
        r.lanes[0] = {"state": "starting"}
        logs: list[tuple[str, str]] = []
        r.log = lambda msg, level="info": logs.append((msg, level))  # type: ignore[method-assign]

        # 1) Failed scan: logs warning, skips PREPARED_META_KEY
        r._prepare_fonts(p)
        assert scan_calls == 1
        assert db.get_meta(p.conn, fontfix.PREPARED_META_KEY) is None
        assert any(level == "warn" and "corrupt header" in msg for msg, level in logs)
        assert not any("all detected game fonts support" in msg for msg, _ in logs)

        # 2) Partial scan with missing font: saves replacements, logs warning, still skips PREPARED_META_KEY
        logs.clear()
        mode["state"] = "partial"
        r._prepare_fonts(p)
        assert scan_calls == 2
        assert "fonts/ui.ttf" in fontfix.saved_replacements(p)
        assert db.get_meta(p.conn, fontfix.PREPARED_META_KEY) is None
        assert any(level == "warn" and "partial" in msg and "corrupt header" in msg for msg, level in logs)

        # 3) Clear saved replacements and recover to clean scan -> retries and caches PREPARED_META_KEY
        db.set_meta(p.conn, fontfix.META_KEY, {})
        logs.clear()
        mode["state"] = "clean"
        r._prepare_fonts(p)
        assert scan_calls == 3
        prep = db.get_meta(p.conn, fontfix.PREPARED_META_KEY)
        assert prep is not None and prep["count"] == 0
        assert any("all detected game fonts support" in msg for msg, _ in logs)
    finally:
        p.close()
        db.close_all_pools()


def test_fontfix_rejects_escaping_manifest_paths_and_symlinked_backups(tmp_path: Path, monkeypatch):
    import pytest
    from localie.archives import unity

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    (game_dir / "localization").mkdir(parents=True)
    (game_dir / "localization" / "en.json").write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")

    # Outside files that must NEVER be opened or read
    outside_pak = tmp_path / "outside.pak"
    outside_pak.write_bytes(b"NOT A REAL PAK")
    outside_font = tmp_path / "outside.ttf"
    outside_font.write_bytes(fontfix.font_bytes("noto-sans-regular"))
    outside_unity = tmp_path / "outside.assets"
    outside_unity.write_bytes(b"\x00" * 300)

    # Loose font inside game_dir whose .localie-original backup is a symlink to outside_font
    fonts_sub = game_dir / "Fonts"
    fonts_sub.mkdir()
    loose_font = fonts_sub / "ui.ttf"
    loose_font.write_bytes(b"placeholder")
    loose_bak = fonts_sub / "ui.ttf.localie-original"
    try:
        loose_bak.symlink_to(outside_font)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project(
        "FontGuardTest", "Greek", "el", str(game_dir),
        [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine,
    )
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        # Inject escaping Unreal manifest path
        p.adapter.manifest["resources"].append({
            "id": "r_evil_pak",
            "path": "../outside.pak",
            "container": "ue_pak",
        })

        opened_archives: list[Path] = []
        orig_open_archive = archives.open_archive

        def spy_open_archive(path, *a, **kw):
            opened_archives.append(Path(path))
            return orig_open_archive(path, *a, **kw)

        monkeypatch.setattr(archives, "open_archive", spy_open_archive)

        diags: list[dict] = []
        found = fontfix.scan_project_fonts(p, diagnostics=diags)
        assert not opened_archives
        assert not any(f["path"] == "Fonts/ui.ttf" for f in found)
        diag_paths = {(d["code"], d.get("path")) for d in diags}
        assert ("unsafe_path", "../outside.pak") in diag_paths
        assert ("unsafe_path", "Fonts/ui.ttf") in diag_paths
    finally:
        p.close()
        db.close_all_pools()

    # Unity font scanning: escaping manifest path and symlinked .localie-original backup
    unity_data = game_dir / "Game_Data"
    unity_data.mkdir()
    live_asset = unity_data / "resources.assets"
    live_asset.write_bytes(b"\x00" * 300)
    (unity_data / "resources.assets.localie-original").symlink_to(outside_unity)
    sym_asset = unity_data / "linked.assets"
    sym_asset.symlink_to(outside_unity)

    opened_unity: list[Path] = []
    monkeypatch.setattr(unity, "have_unitypy", lambda: True)
    monkeypatch.setattr(
        unity,
        "UnityAssets",
        lambda path: (_ for _ in ()).throw(AssertionError(f"UnityAssets should not open {path}"))
        if opened_unity.append(Path(path)) is None else None,
    )
    monkeypatch.setattr(
        fontfix,
        "_unity_font_candidates",
        lambda *a, **kw: ["../outside.assets", "Game_Data/resources.assets", "Game_Data/linked.assets"],
    )

    u_diags: list[dict] = []
    u_found: list[dict] = []
    fontfix._scan_unity_fonts(game_dir, {}, "greek", u_found, set(), lambda m: None, diagnostics=u_diags)
    assert opened_unity == []
    assert u_found == []
    u_diag_paths = {(d["code"], d.get("path")) for d in u_diags}
    assert ("unsafe_path", "../outside.assets") in u_diag_paths
    assert ("unsafe_path", "Game_Data/resources.assets") in u_diag_paths
    assert ("unsafe_path", "Game_Data/linked.assets") in u_diag_paths


def _make_font_match_project(tmp_path: Path, monkeypatch, name: str = "FontGuardTest") -> tuple[Project, str, list[dict]]:
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    (game_dir / "localization").mkdir(parents=True)
    (game_dir / "localization" / "en.json").write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")
    (game_dir / "fonts").mkdir(parents=True)
    latin_only = _build_sfnt(_cmap_table([(3, 10, _cmap_fmt12([(0x0041, 0x005A, 1)]))]))
    (game_dir / "fonts" / "Cinzel-Bold.ttf").write_bytes(latin_only)

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project(name, "Greek", "el", str(game_dir),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    slug = res["slug"]
    p = Project(tmp_path / "projects" / slug)
    missing = [{
        "key": "fonts/Cinzel-Bold.ttf",
        "path": "fonts/Cinzel-Bold.ttf",
        "member": "",
        "container": "",
        "install": "replace",
        "name": "Cinzel Bold",
        "coverage": 0.0,
    }]
    return p, slug, missing


def test_match_with_ai_enforces_cli_only_and_paused_api_model(tmp_path: Path, monkeypatch):
    import time

    p, slug, missing = _make_font_match_project(tmp_path, monkeypatch, "FontCliOnly")
    try:
        paused_api = "api:gemini:gemini-2.5-flash"
        p.update_settings({"cli_only": True, "api_fallbacks": paused_api})
        monkeypatch.setattr(runner, "engine_command", lambda e: ["fake-claude"] if e == "claude" else None)
        monkeypatch.setattr(runner.api_engine, "available", lambda m: True)

        rn = runner.get(p.folder)
        rn.config.update(engine="antigravity", model=paused_api, fallback_models=[])
        rn.pauses[paused_api] = time.time() + 600

        cli_calls: list[tuple[str, str]] = []
        api_calls: list[str] = []
        monkeypatch.setattr(
            runner,
            "call_model",
            lambda engine, exe, model, *a, **kw: (cli_calls.append((engine, model)), runner.Reply(text="{}"))[1],
        )
        monkeypatch.setattr(
            runner.api_engine,
            "call",
            lambda model, *a, **kw: (api_calls.append(model), runner.api_engine.ApiReply(text="{}"))[1],
        )

        msgs: list[str] = []
        out = fontfix.match_with_ai(p, missing_fonts=missing, progress=msgs.append)
        assert cli_calls == []
        assert api_calls == []
        assert out["used_ai"] is False
        assert out["model"] == ""
        assert out["count"] == 1
        assert out["matched"][missing[0]["key"]]["font_id"] == "alegreya-sc-bold"
        assert any("falling back to style matching" in m.lower() for m in msgs)
        assert p.conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0] == 0

        # Even if claude is the configured engine with a paused API model and cli_only=True, never pass API model to CLI
        rn.config.update(engine="claude", model=paused_api, fallback_models=[])
        out2 = fontfix.match_with_ai(p, missing_fonts=missing)
        assert all(not runner.api_engine.is_api(m) for _, m in cli_calls)
        assert api_calls == []
        assert out2["used_ai"] is False
    finally:
        runner.drop(slug)
        p.close()
        db.close_all_pools()


def test_match_with_ai_respects_pause_and_budget_and_logs_usage(tmp_path: Path, monkeypatch):
    import time

    p, slug, missing = _make_font_match_project(tmp_path, monkeypatch, "FontPauseBudget")
    try:
        api_model = "api:gemini:gemini-2.5-flash"
        p.update_settings({
            "cli_only": False,
            "antigravity_fallbacks": "",
            "api_fallbacks": api_model,
            "budget_cost_project": 1.0,
        })
        monkeypatch.setattr(runner, "engine_command", lambda e: ["fake-agy"] if e == "antigravity" else None)
        monkeypatch.setattr(runner, "antigravity_models", lambda **kw: [{"id": "cli-primary"}])
        monkeypatch.setattr(runner.api_engine, "available", lambda m: True)

        rn = runner.get(p.folder)
        rn.config.update(engine="antigravity", model="cli-primary", fallback_models=[])
        rn.pauses["cli-primary"] = time.time() + 600

        cli_calls: list[str] = []
        monkeypatch.setattr(
            runner,
            "call_model",
            lambda engine, exe, model, *a, **kw: (cli_calls.append(model), runner.Reply(text="{}"))[1],
        )

        ai_json = json.dumps({
            missing[0]["key"]: {"font_id": "caudex-bold", "reason": "Gothic serif match"}
        })
        api_calls: list[str] = []

        def fake_api_call(model, prompt, stop=None, **kw):
            api_calls.append(model)
            return runner.api_engine.ApiReply(
                text=ai_json,
                tokens_in=80,
                tokens_out=25,
                cost_usd=0.002,
                seconds=0.04,
            )

        monkeypatch.setattr(runner.api_engine, "call", fake_api_call)

        out = fontfix.match_with_ai(p, missing_fonts=missing)
        assert cli_calls == []
        assert api_calls == [api_model]
        assert out["used_ai"] is True
        assert out["model"] == api_model
        assert out["matched"][missing[0]["key"]]["font_id"] == "caudex-bold"
        rows = p.conn.execute("SELECT engine, model, calls, tokens_in, tokens_out FROM usage").fetchall()
        assert len(rows) == 1
        assert dict(rows[0]) == {
            "engine": "api",
            "model": api_model,
            "calls": 1,
            "tokens_in": 80,
            "tokens_out": 25,
        }

        # Exhaust project cost budget -> API model is blocked and heuristic fallback runs
        p.update_settings({"budget_cost_project": 0.001})
        out_budget = fontfix.match_with_ai(p, missing_fonts=missing)
        assert api_calls == [api_model]  # no second API call
        assert out_budget["used_ai"] is False
        assert out_budget["model"] == ""
        assert out_budget["matched"][missing[0]["key"]]["font_id"] == "alegreya-sc-bold"
    finally:
        runner.drop(slug)
        p.close()
        db.close_all_pools()


def test_match_with_ai_timeout_stops_slow_cli_and_isolates_batch_lane(tmp_path: Path, monkeypatch):
    import time

    p, slug, missing = _make_font_match_project(tmp_path, monkeypatch, "FontTimeout")
    rn = None
    try:
        p.update_settings({"cli_only": True})
        monkeypatch.setattr(runner, "engine_command", lambda e: ["fake-agy"] if e == "antigravity" else None)
        monkeypatch.setattr(runner, "antigravity_models", lambda **kw: [{"id": "slow-cli"}])

        rn = runner.get(p.folder)
        rn.config.update(engine="antigravity", model="slow-cli", fallback_models=[])
        sentinel_proc = object()
        rn.procs[0] = sentinel_proc
        rn.recovering["slow-cli"] = 0

        def slow_call(engine, exe, model, prompt, cwd, stop, **kw):
            stop.wait(timeout=2.0)
            return runner.Reply(failure="stopped", message="stopped")

        monkeypatch.setattr(runner, "call_model", slow_call)

        msgs: list[str] = []
        t0 = time.monotonic()
        out = fontfix.match_with_ai(p, missing_fonts=missing, progress=msgs.append, timeout=0.1)
        elapsed = time.monotonic() - t0

        assert elapsed < 1.5
        assert out["used_ai"] is False
        assert out["model"] == ""
        assert out["matched"][missing[0]["key"]]["font_id"] == "alegreya-sc-bold"
        assert any("ai request timed out" in m.lower() for m in msgs)
        # Batch-lane isolation: stop_event, procs, and recovering are untouched
        assert not rn.stop_event.is_set()
        assert rn.procs.get(0) is sentinel_proc
        assert rn.recovering.get("slow-cli") == 0
    finally:
        if rn is not None:
            rn.procs.pop(0, None)
        runner.drop(slug)
        p.close()
        db.close_all_pools()


def test_post_fonts_match_api_closes_db_during_call_single_and_logs_usage(tmp_path: Path, monkeypatch):
    import contextlib
    import time
    from starlette.testclient import TestClient
    from localie.server import app as server_app

    p, slug, _missing = _make_font_match_project(tmp_path, monkeypatch, "FontApiMatch")
    p.close()
    monkeypatch.setattr(server_app, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner, "engine_command", lambda e: ["fake-agy"] if e == "antigravity" else None)
    monkeypatch.setattr(runner, "antigravity_models", lambda **kw: [{"id": "fake-agy-model"}])

    open_depth = 0
    observed_depth_during_call: list[int] = []
    orig_opened = server_app.opened

    @contextlib.contextmanager
    def tracked_opened(project_slug: str):
        nonlocal open_depth
        open_depth += 1
        try:
            with orig_opened(project_slug) as proj:
                yield proj
        finally:
            open_depth -= 1

    monkeypatch.setattr(server_app, "opened", tracked_opened)

    ai_json = json.dumps({
        "fonts/Cinzel-Bold.ttf": {"font_id": "caudex-bold", "reason": "Serif match via API endpoint"}
    })

    def fake_call_model(engine, exe, model, prompt, cwd, stop, **kw):
        observed_depth_during_call.append(open_depth)
        return runner.Reply(text=f"```json\n{ai_json}\n```", tokens_in=95, tokens_out=30, seconds=0.03)

    monkeypatch.setattr(runner, "call_model", fake_call_model)

    try:
        client = TestClient(
            server_app.app,
            base_url="http://127.0.0.1:8765",
            headers={"X-Localie-Token": server_app.API_TOKEN},
        )
        r = client.post(f"/api/p/{slug}/fonts/match")
        assert r.status_code == 200, r.text
        job_id = r.json()["job"]

        job_body = None
        for _ in range(100):
            jr = client.get(f"/api/jobs/{job_id}")
            assert jr.status_code == 200, jr.text
            job_body = jr.json()
            if job_body.get("status") in ("done", "error"):
                break
            time.sleep(0.02)
        assert job_body and job_body.get("status") == "done", job_body
        assert not job_body.get("error"), job_body

        res = job_body["result"]
        assert set(res.keys()) == {"matched", "used_ai", "model", "count", "diagnostics", "scan_status"}
        assert res["used_ai"] is True
        assert res["model"] == "fake-agy-model"
        assert res["count"] == 1
        assert res["matched"]["fonts/Cinzel-Bold.ttf"]["font_id"] == "caudex-bold"
        assert observed_depth_during_call == [0]

        with orig_opened(slug) as p2:
            rows = p2.conn.execute("SELECT engine, model, calls, tokens_in, tokens_out FROM usage").fetchall()
            assert len(rows) == 1
            assert dict(rows[0]) == {
                "engine": "antigravity",
                "model": "fake-agy-model",
                "calls": 1,
                "tokens_in": 95,
                "tokens_out": 30,
            }
    finally:
        runner.drop(slug)
        db.close_all_pools()
