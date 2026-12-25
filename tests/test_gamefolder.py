"""Projects from a game folder: scan -> create -> translate -> build -> export into the game -> restore,
on small synthetic installs of several engines."""
from __future__ import annotations

import json
import re
import struct
import zipfile
from pathlib import Path

import pytest

from localie import archives, formats
from localie.core import build, db, gamefiles, tasks
from localie.core.project import Project
from localie.formats.locres import MAGIC
from localie.scan import scanner

from .fake_agy import greekify


# ---- synthetic installs -----------------------------------------------------------------------------
def kcd_like(root: Path) -> Path:
    loc = root / "Localization"
    loc.mkdir(parents=True)
    rows = lambda pairs: ("<Table>\n" + "".join(  # noqa: E731
        f"<Row><Cell>{k}</Cell><Cell>{t}</Cell><Cell>{t}</Cell></Row>\n" for k, t in pairs) + "</Table>").encode()
    for lang, pairs in (("English", [("ui_new_game", "New Game"), ("ui_load", "Load the last save"),
                                     ("dlg_greet", "Henry! Where have you been all night?")]),
                        ("German", [("ui_new_game", "Neues Spiel"), ("ui_load", "Laden"), ("dlg_greet", "Heinrich!")])):
        with zipfile.ZipFile(loc / f"{lang}_xml.pak", "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("text_ui_menus.xml", rows(pairs[:2]))
            z.writestr("text_ui_dialog.xml", rows(pairs[2:]))
    (root / "Bin64").mkdir()
    (root / "system.cfg").write_text("sys_spec=4", encoding="utf-8")
    return root


def paradox_like(root: Path) -> Path:
    for lang, text in (("english", "Declare war on [Root.GetName]?"), ("german", "Krieg erklären?")):
        d = root / "localisation" / lang
        d.mkdir(parents=True)
        (d / f"events_l_{lang}.yml").write_text(
            f'﻿l_{lang}:\n WAR_TITLE:0 "{text}"\n WAR_DESC:0 "§YWar§! is coming, $LEADER$."\n', encoding="utf-8")
    (root / "common").mkdir()
    return root


def _fs(s):
    b = s.encode("ascii")
    return struct.pack("<i", len(b) + 1) + b + b"\0"


def locres_v1(entries):
    strings = sorted({t for _, _, t in entries}, key=lambda t: [x[2] for x in entries].index(t))
    body = b""
    by_ns = {}
    for ns, k, t in entries:
        by_ns.setdefault(ns, []).append((k, t))
    for ns, keys in by_ns.items():
        body += _fs(ns) + struct.pack("<I", len(keys))
        for k, t in keys:
            body += _fs(k) + struct.pack("<I", 0xABCD) + struct.pack("<i", strings.index(t))
    offset = 17 + 8 + 4 + len(body)
    table = struct.pack("<i", len(strings)) + b"".join(_fs(s) for s in strings)
    return MAGIC + b"\x01" + struct.pack("<q", offset) + struct.pack("<I", len(by_ns)) + body + table


def unreal_like(root: Path) -> Path:
    paks = root / "MyGame" / "Content" / "Paks"
    archives.write_patch_pak(paks / "pakchunk0-Windows.pak", {
        "MyGame/Content/Localization/Game/en/Game.locres": locres_v1([("Menu", "Start", "Start the journey"),
                                                                      ("Menu", "Quit", "Quit to desktop")]),
        "MyGame/Content/Localization/Game/de/Game.locres": locres_v1([("Menu", "Start", "Reise beginnen"),
                                                                      ("Menu", "Quit", "Beenden")]),
        "MyGame/Content/Maps/Level1.umap": b"\0" * 64,
    }, version=8)
    (root / "Engine").mkdir()
    return root


def renpy_like(root: Path) -> Path:
    game = root / "game"
    game.mkdir(parents=True)
    (game / "characters.rpy").write_text('define e = Character("Eileen")\n', encoding="utf-8")
    (game / "script.rpy").write_text(
        'label start:\n    "The rain had not stopped for days."\n    e "Are you coming, [player]? {i}Now{/i}!"\n'
        '    menu:\n        "Yes":\n            return\n        "Not yet":\n            return\n', encoding="utf-8")
    (root / "renpy").mkdir()
    (root / "renpy" / "__init__.py").write_text("", encoding="utf-8")
    return root


def rpgmaker_like(root: Path) -> Path:
    data = root / "www" / "data"
    data.mkdir(parents=True)
    (root / "www" / "js").mkdir()
    (root / "www" / "js" / "rpg_core.js").write_text("//", encoding="utf-8")
    (data / "System.json").write_text(json.dumps({"gameTitle": "Old Town Tales", "terms": {"commands": ["Fight", "Escape"]}}),
                                      encoding="utf-8")
    (data / "Map001.json").write_text(json.dumps({"displayName": "Old Town", "events": [None, {"id": 1, "pages": [{"list": [
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
        {"code": 401, "indent": 0, "parameters": ["Welcome, traveller!"]},
        {"code": 401, "indent": 0, "parameters": ["The inn is to the \\C[2]north\\C[0]."]},
        {"code": 0, "indent": 0, "parameters": []}]}]}]}), encoding="utf-8")
    return root


def unity_like(root: Path) -> Path:
    data = root / "Game_Data"
    (data / "StreamingAssets" / "Localization").mkdir(parents=True)
    (root / "UnityPlayer.dll").write_bytes(b"MZ")
    (data / "globalgamemanagers").write_bytes(b"\0")
    for lang, texts in (("en", {"menu": {"start": "Start {0}", "options": "Options"}, "hint": "Press <b>E</b> to talk"}),
                        ("fr", {"menu": {"start": "Démarrer {0}", "options": "Options"}, "hint": "Appuyez sur <b>E</b>"})):
        (data / "StreamingAssets" / "Localization" / f"{lang}.json").write_text(json.dumps(texts, indent=2), encoding="utf-8")
    return root


def bethesda_like(root: Path) -> Path:
    d = root / "Data" / "Strings"
    d.mkdir(parents=True)
    (root / "Data" / "Game.esm").write_bytes(b"TES4")
    body, directory = b"", []
    for sid, text in ((1, "Iron Sword"), (2, "Whiterun Hold")):
        directory.append((sid, len(body)))
        body += text.encode() + b"\0"
    (d / "Game_English.STRINGS").write_bytes(struct.pack("<2I", 2, len(body)) +
                                             b"".join(struct.pack("<2I", *x) for x in directory) + body)
    return root


def asset_text(column: int, key: str, text: str) -> bytes:
    """One text property as a cooked asset stores it: tag, flags, empty namespace, key, string."""
    try:
        body = text.encode("ascii") + b"\0"
        string = struct.pack("<i", len(body)) + body
    except UnicodeEncodeError:
        body = text.encode("utf-16-le") + b"\0\0"
        string = struct.pack("<i", -(len(body) // 2)) + body
    value = b"\0" * 4 + b"\0" + b"\0" * 4 + _fs(key) + string
    return struct.pack("<qqii", column, 0x35B, len(value), 0) + b"\0" + value


STORY = ["Where am I? What is this place?", "You should not have come here.", "I was looking for my father.",
         "He left this house a long time ago.", "Then why is the lamp still warm?", "Go back the way you came.",
         "Not until you tell me the truth.", "The truth is in the cellar.", "Take the key, and be quiet."]
STORY_DE = ["Wo bin ich? Was ist das für ein Ort?", "Du hättest nicht kommen sollen.", "Ich suchte meinen Vater.",
            "Er hat dieses Haus längst verlassen.", "Warum ist die Lampe dann noch warm?", "Geh zurück.",
            "Nicht bevor du mir die Wahrheit sagst.", "Die Wahrheit liegt im Keller.", "Nimm den Schlüssel und sei still."]


def unreal_assets_like(root: Path) -> Path:
    """A game without string tables: its lines are rows of a data table, one column per language."""
    rows = b"".join(asset_text(0x10, f"{i:032X}", en) + asset_text(0x11, f"{i + 100:032X}", de)
                    for i, (en, de) in enumerate(zip(STORY, STORY_DE), 1))
    paks = root / "MyGame" / "Content" / "Paks"
    archives.write_patch_pak(paks / "MyGame-WindowsNoEditor.pak", {
        "MyGame/Content/Data/DT_Story.uasset": b"\xc1\x83\x2a\x9e" + b"None\0TextProperty\0DT_Story\0" + b"\0" * 40,
        "MyGame/Content/Data/DT_Story.uexp": b"\0" * 12 + rows + b"\xc1\x83\x2a\x9e",
        "MyGame/Content/Meshes/Rock.uasset": b"\xc1\x83\x2a\x9e" + b"StaticMesh\0" + b"\0" * 40,
        "MyGame/Content/Meshes/Rock.uexp": b"\x07" * 4000,
        "Engine/Content/Localization/Engine/en/Engine.locres": locres_v1([("Editor", "Undo", "Undo the last action")]),
    }, version=4)
    (root / "Engine").mkdir()
    return root


GAMES = {"kcd": (kcd_like, "cryengine", "archive"), "paradox": (paradox_like, "paradox", "replace"),
         "unreal": (unreal_like, "unreal4", "patch-pak"), "unreal_assets": (unreal_assets_like, "unreal4", "patch-pak"),
         "renpy": (renpy_like, "renpy", "replace"),
         "rpgmaker": (rpgmaker_like, "rpgmaker_mv", "replace"), "unity": (unity_like, "unity", "replace"),
         "bethesda": (bethesda_like, "bethesda", "replace")}


@pytest.fixture()
def projects(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    return tmp_path


def _translate_all(p: Project) -> int:
    """Stand-in translation, straight into the database (markup kept, letters greekified)."""
    rows = p.conn.execute("SELECT id, source FROM units WHERE status='new'").fetchall()
    pat = p.adapter.PROTECTED
    with db.Tx(p.conn):
        for r in rows:
            src, out, pos = r["source"], [], 0
            for m in pat.finditer(src):
                out.append(greekify(src[pos:m.start()]))
                out.append(m.group(0))
                pos = m.end()
            out.append(greekify(src[pos:]))
            p.conn.execute("UPDATE units SET target=?, status='translated', origin='test' WHERE id=?", ("".join(out), r["id"]))
    return len(rows)


@pytest.mark.parametrize("game", list(GAMES))
def test_scan_create_translate_export_restore(projects, game):
    make, engine, install = GAMES[game]
    root = make(projects / f"{game}_game")
    snapshot = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    rep = scanner.scan(root, "en", "el")
    assert rep.engine["id"] == engine, rep.engine
    chosen = [r for r in rep.resources if r.selected]
    assert chosen, [(r.label, r.language, r.support, r.why) for r in rep.resources]
    assert all(r.language in ("en", None) for r in chosen)
    assert not any(r.language in ("de", "fr") for r in chosen)
    assert {r.install for r in chosen} == {install}
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == snapshot, "scanning must not change the game"

    from localie.core import gamefolder
    res = gamefolder.create_project(f"{game} Greek", "Greek", "el", str(root),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(projects / "projects" / res["slug"])
    try:
        assert p.config["game"] == "generic" and p.stats()["total"] >= 2
        n = _translate_all(p)
        assert n >= 1
        b = build.build(p)
        assert b["verified"], b
        out = gamefiles.export_to_game(p)
        assert not out["problems"], out["problems"]
        changed = {q for q in root.rglob("*") if q.is_file() and snapshot.get(q) != q.read_bytes()}
        assert changed, "the export wrote nothing"
        # the game now shows Greek where it showed English
        greek = re.compile(r"[α-ωΑ-Ω]")
        if install == "patch-pak":
            patch = next(root.rglob("Localie_el_P.pak"))
            with archives.open_archive(patch) as ar:
                data = ar.read("MyGame/Content/Localization/Game/en/Game.locres")
            assert all(greek.search(e.text) for e in formats.get("locres").read(data, {}))
        else:
            assert any(q.name.endswith(".localie-original") for q in root.rglob("*")), "no backup of the original"
        # export again: our own files are recognised and rewritten
        again = gamefiles.export_to_game(p)
        assert not again["problems"], again["problems"]
        gamefiles.restore_original(p)
        for q, data in snapshot.items():
            assert q.read_bytes() == data, f"{q.name} not restored"
        assert not list(root.rglob("Localie_el_P.pak"))
    finally:
        p.close()


def test_task_pipeline_on_a_renpy_project(projects):
    root = renpy_like(projects / "vn")
    rep = scanner.scan(root, "en", "el")
    from localie.core import gamefolder
    res = gamefolder.create_project("VN Greek", "Greek", "el", str(root),
                                    [r.__dict__ | {"id": r.id} for r in rep.resources if r.selected], rep.title, rep.engine)
    p = Project(projects / "projects" / res["slug"])
    try:
        rows = {r["source"]: dict(r) for r in p.conn.execute("SELECT * FROM units")}
        line = rows["Are you coming, [player]? {i}Now{/i}!"]
        assert line["speaker"] == "Eileen" and line["kind"] == "dialogue" and line["grp"]
        info = tasks.claim(p, agent="test")
        folder = Path(info["path"])
        brief = (folder / tasks.BRIEF).read_text(encoding="utf-8")
        assert "[player_name]" in brief and "LSTag" not in brief      # the Ren'Py markup rules, not BG3's
        man = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        work = folder / tasks.WORK
        lines = []
        for num, uid in man["items"].items():
            src = p.conn.execute("SELECT source FROM units WHERE id=?", (uid,)).fetchone()["source"]
            tr = "Έρχεσαι, [player]; {i}Τώρα{/i}!" if "[player]" in src else greekify(src)
            if "[player]" in src:
                bad = int(num)
            lines.append(f"{num}| {tasks.escape(tr)}")
        work.write_text("\n".join(lines) + "\n", encoding="utf-8")
        broken = work.read_text(encoding="utf-8").replace("[player]", "[παίκτης]")
        work.write_text(broken, encoding="utf-8")
        report = tasks.check(p, info["id"])
        assert bad in report["errors"]                                  # a broken interpolation is caught
        work.write_text("\n".join(lines) + "\n", encoding="utf-8")
        r = tasks.submit(p, info["id"])
        assert r["ok"], r
    finally:
        p.close()


def test_loose_path_containment(tmp_path: Path):
    from localie.core.gamefolder import _loose_path

    real_game = tmp_path / "real_game"
    (real_game / "game").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()

    ok = _loose_path(real_game, "game/archive.rpa", "sub/script.rpy")
    assert ok == (real_game / "game" / "sub" / "script.rpy").resolve()

    for bad_member in (
        "../../outside.txt",
        "..\\..\\outside.txt",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "C:\\Windows\\win.ini",
        "script\x00.rpy",
    ):
        with pytest.raises(ValueError):
            _loose_path(real_game, "game/archive.rpa", bad_member)

    with pytest.raises(ValueError):
        _loose_path(real_game, "archive.rpa", "../outside.txt")

    link_inside = real_game / "game" / "escape_dir"
    link_game = tmp_path / "symlink_game"
    try:
        link_inside.symlink_to(outside, target_is_directory=True)
        link_game.symlink_to(real_game, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks not supported: {exc}")

    with pytest.raises(ValueError):
        _loose_path(real_game, "game/archive.rpa", "escape_dir/pwn.txt")

    resolved_via_link = _loose_path(link_game, "game/archive.rpa", "sub/script.rpy")
    assert resolved_via_link == (real_game / "game" / "sub" / "script.rpy").resolve()


def test_loose_export_status_restore_and_containment(projects):
    from localie.core import gamefolder

    real_root = renpy_like(projects / "real_loose_game")
    rep = scanner.scan(real_root, "en", "el")
    chosen = [r.__dict__ | {"id": r.id} for r in rep.resources if r.selected and r.path.endswith("script.rpy")]
    assert chosen

    res = gamefolder.create_project("Loose Greek", "Greek", "el", str(real_root), chosen, rep.title, rep.engine)
    p = Project(projects / "projects" / res["slug"])
    try:
        _translate_all(p)

        # Configure the resource as a loose archive export inside game/
        man = p.adapter.manifest
        man["resources"][0]["install"] = "loose"
        man["resources"][0]["path"] = "game/archive.rpa"
        man["resources"][0]["member"] = "sub/script_out.rpy"
        p.adapter.manifest_path.write_text(json.dumps(man, indent=1, ensure_ascii=False), encoding="utf-8")

        # Verify status/export/restore work even when game_dir is a symlink
        link_root = projects / "symlink_loose_game"
        try:
            link_root.symlink_to(real_root, target_is_directory=True)
            p.settings["game_dir"] = str(link_root)
            p.save_config()
        except OSError:
            pass

        st = gamefolder.status(p)
        assert st["files"][0]["writes"] == [str(Path("game/sub/script_out.rpy"))]
        assert st["files"][0]["installed"] is False

        out = gamefolder.export(p)
        assert not out["problems"], out["problems"]
        exported_file = real_root / "game" / "sub" / "script_out.rpy"
        assert exported_file.is_file()

        st_after = gamefolder.status(p)
        assert st_after["files"][0]["installed"] is True

        restored = gamefolder.restore(p)
        assert "game/sub/script_out.rpy" in restored["restored"]
        assert not exported_file.exists()

        # Now tamper member path to escape game_dir and verify export refuses to write
        man["resources"][0]["member"] = "../../escaped_file.rpy"
        p.adapter.manifest_path.write_text(json.dumps(man, indent=1, ensure_ascii=False), encoding="utf-8")
        escaped_target = projects / "escaped_file.rpy"
        with pytest.raises(ValueError, match="escapes"):
            gamefolder.export(p)
        assert not escaped_target.exists()
    finally:
        p.close()


def _make_manual_generic_project(tmp_path: Path, name: str, game_dir: Path, resources: list[dict],
                                 originals: dict[str, bytes], engine: dict | None = None) -> Project:
    """Create a generic project directly from explicit resource dicts and original bytes."""
    p = Project.create(name, "generic", "Greek", "el", source_lang="English",
                       extra_config={"engine": engine or {"id": "unreal5", "name": "Unreal Engine 5"}, "game_title": name})
    try:
        orig_dir = p.folder / "originals"
        orig_dir.mkdir(parents=True, exist_ok=True)
        man_resources = []
        for r in resources:
            data = originals[r["id"]]
            rel_orig = f"originals/{r['id']}.bin"
            (p.folder / rel_orig).write_bytes(data)
            entry = dict(r)
            entry["original"] = rel_orig
            entry.setdefault("sha1", __import__("hashlib").sha1(data).hexdigest())
            man_resources.append(entry)
        manifest = {
            "version": 1,
            "title": name,
            "game_dir": str(game_dir),
            "engine": engine or {"id": "unreal5", "name": "Unreal Engine 5"},
            "source_lang": "en",
            "resources": man_resources,
        }
        man_path = p.folder / "manifest.json"
        man_path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        p.config["source_path"] = str(man_path)
        p.settings["game_dir"] = str(game_dir)
        p.save_config()
    finally:
        p.close()
    proj = Project(p.folder)
    proj.import_source()
    return proj


def test_unreal_multipak_export_merges_containers_and_fonts(projects):
    from localie.core import fontfix, gamefolder

    root = projects / "ue_multipak"
    paks = root / "MyGame" / "Content" / "Paks"
    (root / "Engine").mkdir(parents=True)
    archives.write_patch_pak(paks / "pakchunk0-Windows.pak", {
        "MyGame/Content/Localization/Game/en/Game.locres": locres_v1([
            ("Menu", "Start", "Start the journey"),
            ("Menu", "Quit", "Quit to desktop"),
        ]),
    }, version=4)
    archives.write_patch_pak(paks / "pakchunk1-Windows.pak", {
        "MyGame/Content/Localization/DLC/en/DLC.locres": locres_v1([
            ("DLC", "Title", "The Frozen North"),
            ("DLC", "Play", "Enter the tundra"),
        ]),
    }, version=8)

    rep = scanner.scan(root, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    assert len(chosen) == 2

    res = gamefolder.create_project(
        "UE MultiPak", "Greek", "el", str(root),
        [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine,
    )
    p = Project(projects / "projects" / res["slug"])
    try:
        # Simulate a v11 second pak to verify highest compatible version is capped at 9
        man = p.adapter.manifest
        for r in man["resources"]:
            if r["path"].endswith("pakchunk1-Windows.pak"):
                r["archive"]["pak_version"] = 11
        p.adapter.manifest_path.write_text(json.dumps(man, indent=1), encoding="utf-8")

        fontfix.save_replacements(p, {
            "MyGame/Content/Paks/pakchunk0-Windows.pak::MyGame/Content/Fonts/Main.ufont": {
                "font_id": "noto-sans-regular",
                "reason": "test",
                "path": "MyGame/Content/Paks/pakchunk0-Windows.pak",
                "member": "MyGame/Content/Fonts/Main.ufont",
                "container": "ue_pak",
                "install": "patch-pak",
                "name": "Main",
            },
        })

        _translate_all(p)
        out = gamefolder.export(p)
        assert not out["problems"], out["problems"]
        assert out["fonts_applied"] == 1

        patch = paks / "~mods" / "Localie_el_P.pak"
        assert patch.is_file()
        greek = re.compile(r"[α-ωΑ-Ω]")
        with archives.open_archive(patch, "ue_pak") as ar:
            assert ar.version == 9
            game_data = ar.read("MyGame/Content/Localization/Game/en/Game.locres")
            dlc_data = ar.read("MyGame/Content/Localization/DLC/en/DLC.locres")
            assert ar.read("MyGame/Content/Fonts/Main.ufont") == fontfix.font_bytes("noto-sans-regular")
        assert all(greek.search(e.text) for e in formats.get("locres").read(game_data, {}))
        assert all(greek.search(e.text) for e in formats.get("locres").read(dlc_data, {}))

        st = gamefolder.status(p)
        assert len(st["files"]) == 2
        assert all(f["installed"] for f in st["files"])

        gamefolder.restore(p)
        assert not patch.is_file()
    finally:
        p.close()


def test_font_only_unity_export_verification_and_stale_backup(projects, monkeypatch):
    from localie.core import fontfix, gamefolder

    root = unity_like(projects / "unity_font_verify")
    shared = root / "Game_Data" / "sharedassets0.assets"
    shared.write_bytes(b"ORIG_SHARED_ARCHIVE")

    rep = scanner.scan(root, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("UnityVerify", "Greek", "el", str(root),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(projects / "projects" / res["slug"])
    try:
        fontfix.save_replacements(p, {
            "Game_Data/sharedassets0.assets::tmp-multi:472": {
                "font_id": fontfix.KEEP_MULTI_ATLAS_ID,
                "reason": "Multi-atlas",
                "path": "Game_Data/sharedassets0.assets",
                "member": "TMP_FontAsset/Main (472)",
                "container": "unity",
                "install": "unity-font",
                "action": "tmp_multi_atlas",
                "path_id": 472,
                "name": "Main SDF",
            },
        })

        verify_should_fail = True

        class VerifyingUnityArchive:
            def __init__(self, path: Path):
                self.path = Path(path)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def rebuild(self, out_path, replace, font_patches=None):
                Path(out_path).write_bytes(b"REBUILT_SHARED_ARCHIVE")
                return {"replaced": 0, "fonts": len(font_patches or [])}

            def verify_font_patches(self, patches):
                return ["TMP_FontAsset 472 multi-atlas not enabled"] if verify_should_fail else []

        monkeypatch.setattr(archives, "open_archive", lambda path, kind=None, **kw: VerifyingUnityArchive(Path(path)))

        # 1. Failed read-back verification deletes .localie-build, preserves live file, records problem
        exp_fail = gamefiles.export_to_game(p)
        assert any("did not verify" in pr for pr in exp_fail["problems"]), exp_fail["problems"]
        assert shared.read_bytes() == b"ORIG_SHARED_ARCHIVE"
        assert not shared.with_name(shared.name + ".localie-build").exists()

        # 2. Successful read-back verification replaces live file
        verify_should_fail = False
        exp_ok = gamefiles.export_to_game(p)
        assert not exp_ok["problems"], exp_ok["problems"]
        assert exp_ok["fonts_applied"] == 1
        assert shared.read_bytes() == b"REBUILT_SHARED_ARCHIVE"

        # 3. External game patch modifying live file is refused by stale-backup _original_ok check
        shared.write_bytes(b"PATCHED_BY_GAME_UPDATE")
        exp_stale = gamefiles.export_to_game(p)
        assert any("changed by someone else" in pr for pr in exp_stale["problems"]), exp_stale["problems"]
        assert shared.read_bytes() == b"PATCHED_BY_GAME_UPDATE"
    finally:
        p.close()


def test_flag_not_stored_chunks_and_skips_existing_format_flags(projects):
    root = renpy_like(projects / "vn_flags")
    rep = scanner.scan(root, "en", "el")
    from localie.core import gamefolder
    res = gamefolder.create_project("VN Flags", "Greek", "el", str(root),
                                    [r.__dict__ | {"id": r.id} for r in rep.resources if r.selected], rep.title, rep.engine)
    p = Project(projects / "projects" / res["slug"])
    try:
        # Empty input is a no-op.
        before = p.conn.total_changes
        gamefolder._flag_not_stored(p, {})
        assert p.conn.total_changes == before

        # Insert 520 units to span multiple 500-item IN (...) chunks.
        extra_rows = [(f"bulk:{i}", f"Line {i}", f"h{i}", "dialogue", "translated", None) for i in range(520)]
        extra_rows[0] = ("bulk:0", "Line 0", "h0", "dialogue", "translated",
                         json.dumps([{"code": "format", "detail": "already"}]))
        extra_rows[1] = ("bulk:1", "Line 1", "h1", "dialogue", "translated",
                         json.dumps([{"code": "length", "detail": "long"}]))
        with db.Tx(p.conn):
            p.conn.executemany(
                "INSERT INTO units(uid, source, source_hash, kind, status, flags) VALUES (?,?,?,?,?,?)",
                extra_rows,
            )

        not_stored = {f"bulk:{i}": f"stored:{i}" for i in range(520)}
        not_stored["missing:uid"] = "ignored"
        gamefolder._flag_not_stored(p, not_stored)

        rows = {r["uid"]: json.loads(r["flags"]) for r in p.conn.execute("SELECT uid, flags FROM units WHERE uid LIKE 'bulk:%'")}
        assert len(rows) == 520
        assert rows["bulk:0"] == [{"code": "format", "detail": "already"}]
        assert [f["code"] for f in rows["bulk:1"]] == ["length", "format"]
        assert [f["code"] for f in rows["bulk:519"]] == ["format"]
    finally:
        p.close()


def test_unreal_patch_pak_conflicts_reported_without_overwriting(projects):
    from localie.core import gamefolder

    root = projects / "ue_pak_conflict"
    paks = root / "MyGame" / "Content" / "Paks"
    mods = paks / "~mods"
    mods.mkdir(parents=True)
    live_patch = mods / "Localie_el_P.pak"
    live_patch.write_bytes(b"PRIOR_VALID_PAK")

    loc_a = locres_v1([("Menu", "Start", "Start A")])
    loc_b = locres_v1([("Menu", "Start", "Start B")])
    member = "MyGame/Content/Localization/Game/en/Game.locres"

    # Case 1: duplicate member path with different bytes
    p = _make_manual_generic_project(
        projects, "PakConflictPayload", root,
        resources=[
            {"id": "r01", "path": "MyGame/Content/Paks/pakchunk0-Windows.pak", "member": member,
             "container": "ue_pak", "format": "locres", "options": {}, "install": "patch-pak",
             "archive": {"mount": "../../../", "pak_version": 8}},
            {"id": "r02", "path": "MyGame/Content/Paks/pakchunk1-Windows.pak", "member": member,
             "container": "ue_pak", "format": "locres", "options": {}, "install": "patch-pak",
             "archive": {"mount": "../../../", "pak_version": 8}},
        ],
        originals={"r01": loc_a, "r02": loc_b},
    )
    try:
        out = gamefolder.export(p)
        assert any("conflicting payload" in msg and member in msg for msg in out["problems"]), out["problems"]
        assert live_patch.read_bytes() == b"PRIOR_VALID_PAK"
    finally:
        p.close()

    # Case 2: duplicate member path with identical bytes succeeds
    p_same = _make_manual_generic_project(
        projects, "PakSamePayload", root,
        resources=[
            {"id": "r01", "path": "MyGame/Content/Paks/pakchunk0-Windows.pak", "member": member,
             "container": "ue_pak", "format": "locres", "options": {}, "install": "patch-pak",
             "archive": {"mount": "../../../", "pak_version": 8}},
            {"id": "r02", "path": "MyGame/Content/Paks/pakchunk1-Windows.pak", "member": member,
             "container": "ue_pak", "format": "locres", "options": {}, "install": "patch-pak",
             "archive": {"mount": "../../../", "pak_version": 8}},
        ],
        originals={"r01": loc_a, "r02": loc_a},
    )
    try:
        out = gamefolder.export(p_same)
        assert not out["problems"], out["problems"]
        with archives.open_archive(live_patch, "ue_pak") as ar:
            assert ar.read(member) == loc_a
    finally:
        p_same.close()

    # Case 3: conflicting mount points
    live_patch.write_bytes(b"PRIOR_MOUNT_PAK")
    p_mount = _make_manual_generic_project(
        projects, "PakConflictMount", root,
        resources=[
            {"id": "r01", "path": "MyGame/Content/Paks/pakchunk0-Windows.pak",
             "member": "MyGame/Content/Localization/Game/en/Game.locres",
             "container": "ue_pak", "format": "locres", "options": {}, "install": "patch-pak",
             "archive": {"mount": "../../../", "pak_version": 8}},
            {"id": "r02", "path": "MyGame/Content/Paks/pakchunk1-Windows.pak",
             "member": "MyGame/Content/Localization/DLC/en/DLC.locres",
             "container": "ue_pak", "format": "locres", "options": {}, "install": "patch-pak",
             "archive": {"mount": "../../", "pak_version": 8}},
        ],
        originals={"r01": loc_a, "r02": loc_b},
    )
    try:
        out = gamefolder.export(p_mount)
        assert any("conflicting mount" in msg for msg in out["problems"]), out["problems"]
        assert live_patch.read_bytes() == b"PRIOR_MOUNT_PAK"
    finally:
        p_mount.close()


def test_unreal_multi_iostore_export_merges_chunks_and_resolves_missing_cids(projects, monkeypatch):
    from localie.core import gamefolder
    from .test_uedatatable import _make_zen_datatable

    root = projects / "ue_multi_iostore"
    paks = root / "MyGame" / "Content" / "Paks"
    paks.mkdir(parents=True)
    src0 = paks / "pakchunk0-Windows.utoc"
    src1 = paks / "pakchunk1-Windows.utoc"
    src0.write_bytes(b"DUMMY0")
    src1.write_bytes(b"DUMMY1")

    dt0 = _make_zen_datatable([("Row_01", "Hello from chunk zero", 0)])
    dt1 = _make_zen_datatable([("Row_02", "Hello from chunk one", 0)])
    member0 = "MyGame/Content/Data/DT_Zero.uasset"
    member1 = "MyGame/Content/Data/DT_One.uasset"
    cid0 = "a1b2c3d4e5f6070800000001"
    cid1 = "b1b2c3d4e5f6070800000001"

    class FakeSourceIoStore:
        def __init__(self, path: Path):
            self.path = Path(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def chunk_id_hex(self, member: str) -> str:
            if self.path == src1 and member == member1:
                return cid1.upper()
            raise AssertionError(f"unexpected lookup: {self.path} {member}")

        def read(self, member: str) -> bytes:
            for m, data in write_calls[-1]["chunks"].values():
                if m == member:
                    return data
            raise KeyError(member)

    real_open = archives.open_archive

    def fake_open(path, kind=None, **kw):
        if kind == "ue_iostore":
            return FakeSourceIoStore(Path(path))
        return real_open(path, kind, **kw)

    write_calls: list[dict] = []

    def fake_write_iostore(out_utoc, chunks, mount="../../../", toc_version="PerfectHashWithOverflow", game_dir=None):
        out_utoc = Path(out_utoc)
        out_utoc.parent.mkdir(parents=True, exist_ok=True)
        out_utoc.write_bytes(b"MERGED_UTOC")
        out_utoc.with_suffix(".ucas").write_bytes(b"MERGED_UCAS")
        write_calls.append({
            "out_utoc": out_utoc,
            "chunks": dict(chunks),
            "mount": mount,
            "toc_version": toc_version,
            "game_dir": game_dir,
        })
        return {"path": str(out_utoc), "chunks": len(chunks), "mount": mount}

    monkeypatch.setattr(archives, "open_archive", fake_open)
    monkeypatch.setattr(archives, "write_patch_iostore", fake_write_iostore)

    p = _make_manual_generic_project(
        projects, "UE MultiIoStore", root,
        resources=[
            {"id": "r01", "path": "MyGame/Content/Paks/pakchunk0-Windows.utoc", "member": member0,
             "container": "ue_iostore", "format": "uedatatable", "options": {"chunk_id": cid0},
             "install": "patch-iostore", "archive": {"mount": "../../../", "toc_version": "PerfectHashWithOverflow"}},
            {"id": "r02", "path": "MyGame/Content/Paks/pakchunk1-Windows.utoc", "member": member1,
             "container": "ue_iostore", "format": "uedatatable", "options": {},
             "install": "patch-iostore", "archive": {"mount": "../../../", "toc_version": "PerfectHashWithOverflow"}},
        ],
        originals={"r01": dt0, "r02": dt1},
    )
    try:
        _translate_all(p)
        out = gamefolder.export(p)
        assert not out["problems"], out["problems"]
        assert len(write_calls) == 1
        call = write_calls[0]
        assert call["out_utoc"].name == "Localie_el_P.utoc"
        assert (paks / "~mods" / "Localie_el_P.utoc").is_file()
        assert set(call["chunks"].keys()) == {cid0, cid1}
        assert call["chunks"][cid0][0] == member0
        assert call["chunks"][cid1][0] == member1
        assert (paks / "~mods" / "Localie_el_P.pak").is_file()
    finally:
        p.close()


def test_unreal_mixed_patch_pak_and_iostore_preserves_pak_members(projects, monkeypatch):
    from localie.core import gamefolder
    from .test_uedatatable import _make_zen_datatable

    root = projects / "ue_mixed"
    paks = root / "MyGame" / "Content" / "Paks"
    paks.mkdir(parents=True)

    dt = _make_zen_datatable([("Row_01", "DataTable line", 0)])
    loc = locres_v1([("Menu", "Start", "Start Game")])
    loc_member = "MyGame/Content/Localization/Game/en/Game.locres"
    dt_member = "MyGame/Content/Data/DT_Main.uasset"
    dt_cid = "c1c2c3d4e5f6070800000001"

    staged_chunks: dict[str, bytes] = {}

    def fake_write_iostore(out_utoc, chunks, mount="../../../", toc_version="PerfectHashWithOverflow", game_dir=None):
        out_utoc = Path(out_utoc)
        out_utoc.parent.mkdir(parents=True, exist_ok=True)
        out_utoc.write_bytes(b"IO_UTOC")
        out_utoc.with_suffix(".ucas").write_bytes(b"IO_UCAS")
        for m, data in chunks.values():
            staged_chunks[m] = data
        return {"path": str(out_utoc), "chunks": len(chunks), "mount": mount}

    real_open = archives.open_archive

    class FakeStagedIoStore:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, member: str) -> bytes:
            return staged_chunks[member]

    def fake_open(path, kind=None, **kw):
        if kind == "ue_iostore":
            return FakeStagedIoStore()
        return real_open(path, kind, **kw)

    monkeypatch.setattr(archives, "open_archive", fake_open)
    monkeypatch.setattr(archives, "write_patch_iostore", fake_write_iostore)

    # Put patch-iostore FIRST in manifest to verify companion .pak never overwrites patch-pak members
    p = _make_manual_generic_project(
        projects, "UE Mixed", root,
        resources=[
            {"id": "r01", "path": "MyGame/Content/Paks/pakchunk0-Windows.utoc", "member": dt_member,
             "container": "ue_iostore", "format": "uedatatable", "options": {"chunk_id": dt_cid},
             "install": "patch-iostore", "archive": {"mount": "../../../", "toc_version": "PerfectHashWithOverflow"}},
            {"id": "r02", "path": "MyGame/Content/Paks/pakchunk0-Windows.pak", "member": loc_member,
             "container": "ue_pak", "format": "locres", "options": {},
             "install": "patch-pak", "archive": {"mount": "../../../", "pak_version": 8}},
        ],
        originals={"r01": dt, "r02": loc},
    )
    try:
        _translate_all(p)
        out = gamefolder.export(p)
        assert not out["problems"], out["problems"]
        patch_pak = paks / "~mods" / "Localie_el_P.pak"
        assert patch_pak.is_file()
        greek = re.compile(r"[α-ωΑ-Ω]")
        with archives.open_archive(patch_pak, "ue_pak") as ar:
            got = ar.read(loc_member)
        assert all(greek.search(e.text) for e in formats.get("locres").read(got, {}))
    finally:
        p.close()


def test_unreal_iostore_conflicts_reported_without_writing(projects, monkeypatch):
    from localie.core import gamefolder
    from .test_uedatatable import _make_zen_datatable

    root = projects / "ue_iostore_conflict"
    paks = root / "MyGame" / "Content" / "Paks"
    paks.mkdir(parents=True)

    dt0 = _make_zen_datatable([("Row_01", "Line A", 0)])
    dt1 = _make_zen_datatable([("Row_01", "Line B", 0)])
    cid0 = "d1d2c3d4e5f6070800000001"
    cid1 = "e1e2c3d4e5f6070800000001"

    called = []
    monkeypatch.setattr(archives, "write_patch_iostore", lambda *a, **kw: called.append((a, kw)))

    # Duplicate chunk_id with different bytes
    p_dup = _make_manual_generic_project(
        projects, "IoStoreDupChunk", root,
        resources=[
            {"id": "r01", "path": "MyGame/Content/Paks/pakchunk0-Windows.utoc",
             "member": "MyGame/Content/Data/DT_A.uasset", "container": "ue_iostore", "format": "uedatatable",
             "options": {"chunk_id": cid0}, "install": "patch-iostore",
             "archive": {"mount": "../../../", "toc_version": "PerfectHashWithOverflow"}},
            {"id": "r02", "path": "MyGame/Content/Paks/pakchunk1-Windows.utoc",
             "member": "MyGame/Content/Data/DT_A.uasset", "container": "ue_iostore", "format": "uedatatable",
             "options": {"chunk_id": cid0.upper()}, "install": "patch-iostore",
             "archive": {"mount": "../../../", "toc_version": "PerfectHashWithOverflow"}},
        ],
        originals={"r01": dt0, "r02": dt1},
    )
    try:
        out = gamefolder.export(p_dup)
        assert any("conflicting payload" in msg and cid0 in msg for msg in out["problems"]), out["problems"]
        assert not called
    finally:
        p_dup.close()

    # Conflicting mount and toc_version
    p_meta = _make_manual_generic_project(
        projects, "IoStoreConflictMeta", root,
        resources=[
            {"id": "r01", "path": "MyGame/Content/Paks/pakchunk0-Windows.utoc",
             "member": "MyGame/Content/Data/DT_A.uasset", "container": "ue_iostore", "format": "uedatatable",
             "options": {"chunk_id": cid0}, "install": "patch-iostore",
             "archive": {"mount": "../../../", "toc_version": "PerfectHashWithOverflow"}},
            {"id": "r02", "path": "MyGame/Content/Paks/pakchunk1-Windows.utoc",
             "member": "MyGame/Content/Data/DT_B.uasset", "container": "ue_iostore", "format": "uedatatable",
             "options": {"chunk_id": cid1}, "install": "patch-iostore",
             "archive": {"mount": "../../", "toc_version": "OnDemandMetaData"}},
        ],
        originals={"r01": dt0, "r02": dt1},
    )
    try:
        out = gamefolder.export(p_meta)
        assert any("conflicting mount" in msg for msg in out["problems"]), out["problems"]
        assert any("conflicting toc_version" in msg for msg in out["problems"]), out["problems"]
        assert not called
    finally:
        p_meta.close()


def test_write_patch_iostore_readback_failure_keeps_live_files_intact(tmp_path: Path, monkeypatch):
    from localie import paths
    from localie.archives import ArchiveError, iostore

    mods = tmp_path / "MyGame" / "Content" / "Paks" / "~mods"
    mods.mkdir(parents=True)
    utoc_out = mods / "Localie_el_P.utoc"
    ucas_out = mods / "Localie_el_P.ucas"
    utoc_out.write_bytes(b"PRIOR_LIVE_UTOC")
    ucas_out.write_bytes(b"PRIOR_LIVE_UCAS")

    monkeypatch.setattr(paths, "retoc_exe", lambda: "fake-retoc")

    def fake_run_retoc(retoc: str, args: list[str]) -> str:
        cmd = args[0]
        if cmd == "pack-raw":
            out_path = Path(args[2])
            out_path.write_bytes(b"NEW_TMP_UTOC")
            out_path.with_suffix(".ucas").write_bytes(b"NEW_TMP_UCAS")
            return ""
        if cmd == "info":
            return "FIoContainerId(0123456789abcdef)"
        if cmd == "verify":
            return "ok"
        raise AssertionError(f"unexpected retoc command: {args}")

    class CorruptReadbackIoStore:
        def __init__(self, path, game_dir=None, key=None):
            self.path = Path(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, name: str) -> bytes:
            return b"CORRUPTED_BYTES"

    monkeypatch.setattr(iostore, "_run_retoc", fake_run_retoc)
    monkeypatch.setattr(iostore, "IoStoreArchive", CorruptReadbackIoStore)

    cid = "b7f0e82348757be000000001"
    member = "MyGame/Content/Data/DT_Main.uasset"
    with pytest.raises(ArchiveError, match="did not verify"):
        iostore.write_patch_iostore(utoc_out, {cid: (member, b"EXPECTED_BYTES")})

    assert utoc_out.read_bytes() == b"PRIOR_LIVE_UTOC"
    assert ucas_out.read_bytes() == b"PRIOR_LIVE_UCAS"


def test_generic_import_source_writes_metadata_once_and_updates_only_changes(projects):
    root = renpy_like(projects / "vn_import")
    rep = scanner.scan(root, "en", "el")
    from localie.core import gamefolder
    res = gamefolder.create_project("VN Import", "Greek", "el", str(root),
                                    [r.__dict__ | {"id": r.id} for r in rep.resources if r.selected], rep.title, rep.engine)
    p = Project(projects / "projects" / res["slug"])
    try:
        rows = {r["source"]: dict(r) for r in p.conn.execute("SELECT * FROM units")}
        eileen = rows["Are you coming, [player]? {i}Now{/i}!"]
        assert eileen["speaker"] == "Eileen" and eileen["grp"] and eileen["ord"] is not None

        # Re-importing unchanged generic source performs zero row writes.
        before = p.conn.total_changes
        rep2 = p.import_source()
        assert rep2["added"] == 0 and rep2["changed"] == 0
        assert p.conn.total_changes - before == 0

        # Mutate metadata on one existing row; re-importing updates only that single row.
        p.conn.execute("UPDATE units SET speaker='OldSpeaker' WHERE id=?", (eileen["id"],))
        before = p.conn.total_changes
        p.import_source()
        assert p.conn.total_changes - before == 1
        assert p.conn.execute("SELECT speaker FROM units WHERE id=?", (eileen["id"],)).fetchone()["speaker"] == "Eileen"
    finally:
        p.close()
def test_loose_font_replacement_stale_backup_protection(projects):
    from localie.core import fontfix, gamefolder

    root = unity_like(projects / "loose_font_stale")
    font_path = root / "Game_Data" / "Fonts" / "game.ttf"
    font_path.parent.mkdir(parents=True)
    font_path.write_bytes(b"ORIGINAL_LOOSE_FONT")

    rep = scanner.scan(root, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("LooseFont", "Greek", "el", str(root),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(projects / "projects" / res["slug"])
    try:
        fontfix.save_replacements(p, {
            "Game_Data/Fonts/game.ttf": {
                "font_id": "open-sans-regular",
                "reason": "UI font",
                "path": "Game_Data/Fonts/game.ttf",
                "member": "",
                "container": "",
                "install": "replace",
                "name": "game",
            },
        })

        # First export creates backup and replaces loose font
        exp1 = gamefiles.export_to_game(p)
        assert not exp1["problems"], exp1["problems"]
        assert exp1["fonts_applied"] == 1
        assert font_path.with_name(font_path.name + gamefolder.BACKUP).read_bytes() == b"ORIGINAL_LOOSE_FONT"
        assert font_path.read_bytes() == fontfix.font_bytes("open-sans-regular")

        # External modification to live loose font must not be overwritten
        font_path.write_bytes(b"EXTERNAL_PATCH_FONT")
        exp2 = gamefiles.export_to_game(p)
        assert any("changed by someone else" in pr for pr in exp2["problems"]), exp2["problems"]
        assert font_path.read_bytes() == b"EXTERNAL_PATCH_FONT"
    finally:
        p.close()


def test_resolve_in_game_dir_containment(tmp_path: Path):
    from localie.core.gamefolder import resolve_in_game_dir

    real_game = tmp_path / "real_game"
    (real_game / "Game_Data").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.ttf"
    outside_file.write_bytes(b"SECRET")

    assert resolve_in_game_dir(real_game, "Game_Data/resources.assets") == (real_game / "Game_Data" / "resources.assets").resolve()
    assert resolve_in_game_dir(real_game, "Game_Data\\resources.assets") == (real_game / "Game_Data" / "resources.assets").resolve()

    for bad in (
        "",
        ".",
        "./",
        "../outside/secret.ttf",
        "Game_Data/../../outside/secret.ttf",
        "..\\outside\\secret.ttf",
        "/etc/passwd",
        "\\etc\\passwd",
        "\\\\server\\share\\file.ttf",
        "C:/Windows/win.ini",
        "C:\\Windows\\win.ini",
        "c:rel.ttf",
        "Game_Data/bad\x00.ttf",
    ):
        with pytest.raises(ValueError):
            resolve_in_game_dir(real_game, bad)

    link_dir = real_game / "Game_Data" / "escape_dir"
    link_file = real_game / "Game_Data" / "escape.ttf"
    link_game = tmp_path / "symlink_game"
    try:
        link_dir.symlink_to(outside, target_is_directory=True)
        link_file.symlink_to(outside_file)
        link_game.symlink_to(real_game, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks not supported: {exc}")

    with pytest.raises(ValueError, match="escapes"):
        resolve_in_game_dir(real_game, "Game_Data/escape_dir/secret.ttf")
    with pytest.raises(ValueError, match="escapes"):
        resolve_in_game_dir(real_game, "Game_Data/escape.ttf")

    assert resolve_in_game_dir(link_game, "Game_Data/resources.assets") == (real_game / "Game_Data" / "resources.assets").resolve()


def test_font_export_and_restore_reject_crafted_sqlite_paths(projects):
    from localie.archives.base import ArchiveError
    from localie.core import fontfix, gamefolder

    root = unity_like(projects / "font_escape_game")
    outside = projects / "outside_target.ttf"
    outside.write_bytes(b"UNTOUCHED_OUTSIDE")
    outside_bak = projects / "outside_target.ttf.localie-original"
    outside_bak.write_bytes(b"BACKUP_OUTSIDE")

    rep = scanner.scan(root, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("FontEscape", "Greek", "el", str(root),
                                    [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine)
    p = Project(projects / "projects" / res["slug"])
    try:
        # 1. Crafted replace font replacement in SQLite must raise and leave outside file untouched
        for bad_path in ("../outside_target.ttf", str(outside), "C:/Windows/win.ini", "fonts/a\x00.ttf"):
            db.set_meta(p.conn, fontfix.META_KEY, {
                "evil": {"font_id": "open-sans-regular", "path": bad_path, "install": "replace"}
            })
            with pytest.raises(ValueError):
                gamefolder.export(p)
            assert outside.read_bytes() == b"UNTOUCHED_OUTSIDE"

        # 2. Crafted unity-font replacement in SQLite must raise and leave outside file untouched
        for bad_path in ("../outside_target.ttf", str(outside), "C:/Windows/win.ini", "Game_Data/a\x00.assets"):
            db.set_meta(p.conn, fontfix.META_KEY, {
                "evil_u": {
                    "font_id": "open-sans-regular", "path": bad_path,
                    "install": "unity-font", "action": "replace_font", "path_id": 1,
                }
            })
            with pytest.raises(ValueError):
                gamefolder.export(p)
            assert outside.read_bytes() == b"UNTOUCHED_OUTSIDE"

        # 3. Crafted patch-pak member must be rejected by _patch_pak_fonts
        for bad_member in ("../../evil.ufont", "C:/evil.ufont", "Game/a\x00.ufont"):
            with pytest.raises(ArchiveError):
                gamefolder._patch_pak_fonts(
                    {"k": {"font_id": "open-sans-regular", "install": "patch-pak", "member": bad_member, "path": ""}},
                    "MyGame/Content/Paks/pakchunk0-Windows.pak",
                    [],
                )

        # 4. Crafted game_export files/pending keys in SQLite must be rejected by restore()
        db.set_meta(p.conn, fontfix.META_KEY, {})
        for section in ("files", "pending"):
            for bad_key in ("../outside_target.ttf", str(outside), "C:/Windows/win.ini", "fonts/a\x00.ttf"):
                db.set_meta(p.conn, "game_export", {section: {bad_key: "deadbeef"}})
                with pytest.raises(ValueError):
                    gamefolder.restore(p)
                assert outside.read_bytes() == b"UNTOUCHED_OUTSIDE"

        # 5. Symlinked target or .localie-original backup pointing outside game_dir must be rejected
        fonts_dir = root / "Game_Data" / "Fonts"
        fonts_dir.mkdir(parents=True, exist_ok=True)
        real_font = fonts_dir / "real.ttf"
        real_font.write_bytes(b"REAL_FONT")
        sym_font = fonts_dir / "sym.ttf"
        sym_bak = fonts_dir / "real.ttf.localie-original"
        try:
            sym_font.symlink_to(outside)
            sym_bak.symlink_to(outside_bak)
        except OSError as exc:
            pytest.skip(f"symlinks not supported: {exc}")

        # Export rejects symlinked live font and symlinked backup
        db.set_meta(p.conn, fontfix.META_KEY, {
            "sym": {"font_id": "open-sans-regular", "path": "Game_Data/Fonts/sym.ttf", "install": "replace"}
        })
        with pytest.raises(ValueError, match="escapes"):
            gamefolder.export(p)
        assert outside.read_bytes() == b"UNTOUCHED_OUTSIDE"

        db.set_meta(p.conn, fontfix.META_KEY, {
            "bak": {"font_id": "open-sans-regular", "path": "Game_Data/Fonts/real.ttf", "install": "replace"}
        })
        with pytest.raises(ValueError, match="escapes"):
            gamefolder.export(p)
        assert real_font.read_bytes() == b"REAL_FONT"

        # Restore rejects symlinked target and symlinked backup
        db.set_meta(p.conn, fontfix.META_KEY, {})
        db.set_meta(p.conn, "game_export", {"files": {"Game_Data/Fonts/sym.ttf": "deadbeef"}})
        with pytest.raises(ValueError, match="escapes"):
            gamefolder.restore(p)
        assert outside.read_bytes() == b"UNTOUCHED_OUTSIDE"

        db.set_meta(p.conn, "game_export", {"files": {"Game_Data/Fonts/real.ttf": "deadbeef"}})
        with pytest.raises(ValueError, match="escapes"):
            gamefolder.restore(p)
        assert real_font.read_bytes() == b"REAL_FONT"
    finally:
        p.close()
        db.close_all_pools()


def test_unity_catalog_for_and_patch_containment(tmp_path: Path):
    import base64

    from localie.archives import unity
    from localie.core import gamefolder

    real_game = tmp_path / "real_game"
    aa_dir = real_game / "Game_Data" / "StreamingAssets" / "aa"
    aa_dir.mkdir(parents=True)
    extra_utf16 = '{"m_Crc":12345}'.encode("utf-16-le")
    cat_bytes = ('{"m_ExtraDataString":"' + base64.b64encode(extra_utf16).decode("ascii") + '"}').encode("utf-8")
    cat_path = aa_dir / "catalog.json"
    cat_path.write_bytes(cat_bytes)

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_cat = outside / "catalog.json"
    outside_cat.write_bytes(cat_bytes)

    # Valid lookup returns resolved catalog path; non-aa returns None
    found = unity.catalog_for(real_game, "Game_Data/StreamingAssets/aa/StandaloneWindows64/fonts.bundle")
    assert found == cat_path.resolve()
    assert unity.catalog_for(real_game, "Game_Data/resources.assets") is None

    # Invalid/traversal inputs rejected
    for bad in (
        "",
        "../outside/aa/bundle.bundle",
        "Game_Data/../../outside/aa/bundle.bundle",
        "/etc/aa/bundle.bundle",
        "C:/Game/aa/bundle.bundle",
        "Game_Data/StreamingAssets/aa/bad\x00.bundle",
    ):
        with pytest.raises(ValueError):
            unity.catalog_for(real_game, bad)

    # Symlinked game_dir works with _unity_catalog() (key computed relative to game_dir.resolve())
    link_game = tmp_path / "symlink_game"
    sym_aa_dir = real_game / "Game_Data" / "StreamingAssets" / "sym_escape"
    try:
        link_game.symlink_to(real_game, target_is_directory=True)
        sym_aa_dir.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks not supported: {exc}")

    written: dict[str, str] = {}
    gamefolder._unity_catalog(link_game, "Game_Data/StreamingAssets/aa/StandaloneWindows64/fonts.bundle", written)
    assert "Game_Data/StreamingAssets/aa/catalog.json" in written
    assert (aa_dir / "catalog.json.localie-original").is_file()

    # Symlinked aa directory pointing outside game_dir is rejected
    sym_aa_parent = real_game / "Game_Data" / "Escape"
    sym_aa_parent.mkdir(parents=True)
    (sym_aa_parent / "aa").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes"):
        unity.catalog_for(real_game, "Game_Data/Escape/aa/bundle.bundle")

    # Symlinked catalog.json pointing outside game_dir is rejected
    sym_cat_dir = real_game / "Game_Data" / "SymCat" / "aa"
    sym_cat_dir.mkdir(parents=True)
    (sym_cat_dir / "catalog.json").symlink_to(outside_cat)
    with pytest.raises(ValueError, match="escapes"):
        unity.catalog_for(real_game, "Game_Data/SymCat/aa/bundle.bundle")


def test_create_manifest_and_from_scan_reject_unsafe_resource_ids_and_paths(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    from localie.adapters import generic
    from localie.core import project as proj_mod
    from localie.server import app as server, runner

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir()
    (game_dir / "strings.json").write_text('{"k": "Hello"}', encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text('{"k": "SECRET"}', encoding="utf-8")

    proj_folder = tmp_path / "manual_proj"
    proj_folder.mkdir()

    bad_rids = ["../pwn", "..\\pwn", "a/b", "a\\b", "r01\x00", "C:evil", "..", ".hidden", "r..1"]
    for bad_rid in bad_rids:
        with pytest.raises(ValueError):
            generic.create_manifest(
                proj_folder,
                game_dir,
                [{"id": bad_rid, "path": "strings.json", "format": "json"}],
                "Test",
                {"id": "custom"},
            )
    assert not (proj_folder / "pwn__strings.json").exists()
    assert not (tmp_path / "pwn__strings.json").exists()

    bad_paths = [
        "../outside.json",
        "..\\outside.json",
        str(outside),
        "/etc/passwd",
        "C:/Windows/win.ini",
        "C:\\Windows\\win.ini",
        "strings\x00.json",
    ]
    sym_in_game = game_dir / "escape.json"
    try:
        sym_in_game.symlink_to(outside)
        bad_paths.append("escape.json")
    except OSError:
        pass

    for bad_path in bad_paths:
        with pytest.raises(ValueError):
            generic.create_manifest(
                proj_folder,
                game_dir,
                [{"id": "r01", "path": bad_path, "format": "json"}],
                "Test",
                {"id": "custom"},
            )

    headers = {"X-Localie-Token": server.API_TOKEN}
    client = TestClient(server.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)

    # POST /api/projects/from-scan rejects crafted resource IDs, paths, references, and target codes with HTTP 400
    bad_bodies = [
        {"name": "BadID1", "target_code": "el", "game_dir": str(game_dir),
         "resources": [{"id": "../../pwn", "path": "strings.json", "format": "json"}]},
        {"name": "BadID2", "target_code": "el", "game_dir": str(game_dir),
         "resources": [{"id": "a\\b", "path": "strings.json", "format": "json"}]},
        {"name": "BadID3", "target_code": "el", "game_dir": str(game_dir),
         "resources": [{"id": "r01\x00", "path": "strings.json", "format": "json"}]},
        {"name": "BadPath1", "target_code": "el", "game_dir": str(game_dir),
         "resources": [{"id": "r01", "path": "../outside.json", "format": "json"}]},
        {"name": "BadPath2", "target_code": "el", "game_dir": str(game_dir),
         "resources": [{"id": "r01", "path": "C:/Windows/win.ini", "format": "json"}]},
        {"name": "BadRef", "target_code": "el", "game_dir": str(game_dir),
         "resources": [{"id": "r01", "path": "strings.json", "format": "json"}],
         "reference": [{"path": "../outside.json", "format": "json"}]},
        {"name": "BadCode", "target_code": "../el", "game_dir": str(game_dir),
         "resources": [{"id": "r01", "path": "strings.json", "format": "json"}]},
    ]
    if sym_in_game.is_symlink():
        bad_bodies.append(
            {"name": "BadSym", "target_code": "el", "game_dir": str(game_dir),
             "resources": [{"id": "r01", "path": "escape.json", "format": "json"}]}
        )

    for payload in bad_bodies:
        resp = client.post("/api/projects/from-scan", headers=headers, json=payload)
        assert resp.status_code == 400, f"expected 400 for {payload}, got {resp.status_code}: {resp.text}"
    assert list(projects_dir.iterdir()) == []


def test_read_resource_bytes_and_import_reference_resources_containment(projects):
    from localie.adapters import generic
    from localie.core import gamefolder

    game_dir = projects / "ref_game"
    game_dir.mkdir()
    (game_dir / "en.json").write_text('{"greet": "Hello world"}', encoding="utf-8")
    (game_dir / "el.json").write_text('{"greet": "Γεια σου κόσμε"}', encoding="utf-8")
    outside = projects / "outside_ref.json"
    outside.write_text('{"greet": "SECRET"}', encoding="utf-8")

    sym_ref = game_dir / "sym_ref.json"
    bad_paths = [
        "../outside_ref.json",
        "..\\outside_ref.json",
        str(outside),
        "/etc/passwd",
        "C:/Windows/win.ini",
        "el\x00.json",
    ]
    try:
        sym_ref.symlink_to(outside)
        bad_paths.append("sym_ref.json")
    except OSError:
        pass

    for bad in bad_paths:
        with pytest.raises(ValueError):
            generic.read_resource_bytes(game_dir, {"path": bad})

    res = gamefolder.create_project(
        "RefTest", "Greek", "el", str(game_dir),
        [{"id": "r01", "path": "en.json", "format": "json", "language": "en", "install": "replace"}],
        "RefTest", {"id": "custom"},
    )
    p = Project(projects / "projects" / res["slug"])
    try:
        for bad in bad_paths:
            with pytest.raises(ValueError):
                gamefolder.import_reference_resources(p, str(game_dir), [{"path": bad, "format": "json"}])
        # Valid reference inside game_dir still works
        ok = gamefolder.import_reference_resources(p, str(game_dir), [{"path": "el.json", "format": "json"}])
        assert ok["matched"] == 1
    finally:
        p.close()


def test_patch_pak_and_iostore_path_containment(tmp_path: Path):
    from localie.core.gamefolder import _patch_iostore_paths, _patch_pak_path

    game_dir = tmp_path / "ue_game"
    paks = game_dir / "MyGame" / "Content" / "Paks"
    paks.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()

    # Valid target codes and relative paths succeed
    for code in ("el", "zh-hans", "pt_BR"):
        pak = _patch_pak_path(game_dir, "MyGame/Content/Paks/pak0.pak", code)
        assert pak == (paks / "~mods" / f"Localie_{code}_P.pak").resolve()
        utoc, ucas, ppak = _patch_iostore_paths(game_dir, "MyGame/Content/Paks/pak0.utoc", code)
        assert utoc == (paks / "~mods" / f"Localie_{code}_P.utoc").resolve()
        assert ucas == (paks / "~mods" / f"Localie_{code}_P.ucas").resolve()
        assert ppak == (paks / "~mods" / f"Localie_{code}_P.pak").resolve()

    # Invalid target codes are rejected
    for bad_code in ("", "../evil", "el/../../x", "el\\x", "el\x00", "C:el", "..", "el..x", " el"):
        with pytest.raises(ValueError):
            _patch_pak_path(game_dir, "MyGame/Content/Paks/pak0.pak", bad_code)
        with pytest.raises(ValueError):
            _patch_iostore_paths(game_dir, "MyGame/Content/Paks/pak0.utoc", bad_code)

    # Traversal/absolute/drive-prefix/null-byte pak paths are rejected
    for bad_rel in ("../outside/pak0.pak", "/etc/pak0.pak", "C:/Game/pak0.pak", "MyGame/pak\x00.pak"):
        with pytest.raises(ValueError):
            _patch_pak_path(game_dir, bad_rel, "el")
        with pytest.raises(ValueError):
            _patch_iostore_paths(game_dir, bad_rel, "el")

    # Symlinked ~mods directory pointing outside game_dir is rejected
    mods_link = paks / "~mods"
    try:
        mods_link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks not supported: {exc}")

    with pytest.raises(ValueError, match="escapes"):
        _patch_pak_path(game_dir, "MyGame/Content/Paks/pak0.pak", "el")
    with pytest.raises(ValueError, match="escapes"):
        _patch_iostore_paths(game_dir, "MyGame/Content/Paks/pak0.utoc", "el")


def test_export_restore_refresh_reject_tampered_manifest_and_symlinks(projects):
    from localie.core import gamefolder

    game_dir = projects / "tamper_game"
    game_dir.mkdir()
    live = game_dir / "strings.json"
    live.write_text('{"k": "Hello world"}', encoding="utf-8")

    outside = projects / "outside_file.json"
    outside.write_text('{"k": "OUTSIDE_UNTOUCHED"}', encoding="utf-8")
    outside_bak = projects / "outside_file.json.localie-original"
    outside_bak.write_text('{"k": "OUTSIDE_BACKUP"}', encoding="utf-8")

    res = gamefolder.create_project(
        "TamperTest", "Greek", "el", str(game_dir),
        [{"id": "r01", "path": "strings.json", "format": "json", "language": "en", "install": "replace"}],
        "TamperTest", {"id": "custom"},
    )
    p = Project(projects / "projects" / res["slug"])
    try:
        _translate_all(p)
        orig_man = json.loads(p.adapter.manifest_path.read_text(encoding="utf-8"))

        # 1. Tampered manifest resource path blocks status, export, restore, and _refresh_locked
        for bad_path in ("../outside_file.json", str(outside), "C:/Windows/win.ini", "a\x00.json"):
            p.adapter.manifest["resources"][0]["path"] = bad_path
            with pytest.raises(ValueError):
                gamefolder.status(p)
            with pytest.raises(ValueError):
                gamefolder.export(p)
            with pytest.raises(ValueError):
                gamefolder.restore(p)
            with pytest.raises(ValueError):
                gamefolder._refresh_locked(p)
            assert outside.read_text(encoding="utf-8") == '{"k": "OUTSIDE_UNTOUCHED"}'

        # 2. Tampered manifest original path blocks _refresh_locked before touching backup or outside file
        p.adapter.manifest = json.loads(json.dumps(orig_man))
        live.write_text('{"k": "Updated game text"}', encoding="utf-8")
        for bad_orig in ("../../outside_file.json", str(outside), "C:/Windows/win.ini", "originals/a\x00.json"):
            p.adapter.manifest["resources"][0]["original"] = bad_orig
            with pytest.raises(ValueError):
                gamefolder._refresh_locked(p)
            assert outside.read_text(encoding="utf-8") == '{"k": "OUTSIDE_UNTOUCHED"}'

        # 3. Tampered target_code blocks patch-pak export and restore without unlinking outside file
        p.adapter.manifest = json.loads(json.dumps(orig_man))
        p.adapter.manifest["resources"][0]["install"] = "patch-pak"
        p.config["target_code"] = "../../outside"
        with pytest.raises(ValueError):
            gamefolder.export(p)
        with pytest.raises(ValueError):
            gamefolder.restore(p)

        # 4. Symlinked live file or backup file pointing outside game_dir is rejected
        p.config["target_code"] = "el"
        p.adapter.manifest = json.loads(json.dumps(orig_man))
        sym_live = game_dir / "sym_strings.json"
        sym_bak = game_dir / "strings.json.localie-original"
        try:
            sym_live.symlink_to(outside)
            sym_bak.symlink_to(outside_bak)
        except OSError as exc:
            pytest.skip(f"symlinks not supported: {exc}")

        p.adapter.manifest["resources"][0]["path"] = "sym_strings.json"
        with pytest.raises(ValueError, match="escapes"):
            gamefolder.export(p)
        with pytest.raises(ValueError, match="escapes"):
            gamefolder.restore(p)
        with pytest.raises(ValueError, match="escapes"):
            gamefolder._refresh_locked(p)
        assert outside.read_text(encoding="utf-8") == '{"k": "OUTSIDE_UNTOUCHED"}'

        p.adapter.manifest["resources"][0]["path"] = "strings.json"
        with pytest.raises(ValueError, match="escapes"):
            gamefolder.export(p)
        with pytest.raises(ValueError, match="escapes"):
            gamefolder.restore(p)
        with pytest.raises(ValueError, match="escapes"):
            gamefolder._refresh_locked(p)
        assert outside_bak.read_text(encoding="utf-8") == '{"k": "OUTSIDE_BACKUP"}'
    finally:
        p.close()
        db.close_all_pools()


def test_refresh_two_phase_aborts_cleanly_on_second_resource_read_error(projects):
    from localie.core import gamefolder

    game_dir = projects / "multi_res_abort"
    game_dir.mkdir(parents=True)
    a_live = game_dir / "a.json"
    b_live = game_dir / "b.json"
    a_live.write_text(json.dumps({"A1": "Hello world"}), encoding="utf-8")
    b_live.write_text(json.dumps({"B1": "Goodbye world"}), encoding="utf-8")

    res = gamefolder.create_project(
        name="MultiAbort",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[
            {"path": "a.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
            {"path": "b.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
        ],
        title="MultiAbort",
        engine={"id": "unknown", "name": "Unknown"},
    )
    p = Project(projects / "projects" / res["slug"])
    try:
        _translate_all(p)
        exp = gamefolder.export(p)
        assert not exp["problems"], exp["problems"]

        a_backup = game_dir / ("a.json" + gamefolder.BACKUP)
        b_backup = game_dir / ("b.json" + gamefolder.BACKUP)
        assert a_backup.is_file() and b_backup.is_file()

        a_backup_before = a_backup.read_bytes()
        a_orig_path = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][0]["original"]
        a_orig_before = a_orig_path.read_bytes()
        manifest_before = p.adapter.manifest_path.read_text(encoding="utf-8")
        manifest_mem_before = json.dumps(p.adapter.manifest, sort_keys=True)
        units_before = [
            tuple(r) for r in p.conn.execute("SELECT uid, source, status FROM units ORDER BY uid").fetchall()
        ]

        # Patch resource 1 (new game file), delete resource 2 so Phase 1 fails with FileNotFoundError
        a_live.write_text(json.dumps({"A1": "Patched hello world"}), encoding="utf-8")
        b_live.unlink()
        b_backup.unlink()

        with pytest.raises(FileNotFoundError):
            gamefolder.refresh(p)

        assert a_backup.read_bytes() == a_backup_before
        assert a_orig_path.read_bytes() == a_orig_before
        assert p.adapter.manifest_path.read_text(encoding="utf-8") == manifest_before
        assert json.dumps(p.adapter.manifest, sort_keys=True) == manifest_mem_before
        units_after = [
            tuple(r) for r in p.conn.execute("SELECT uid, source, status FROM units ORDER BY uid").fetchall()
        ]
        assert units_after == units_before
    finally:
        p.close()


def test_refresh_two_phase_rolls_back_files_when_import_source_fails(projects, monkeypatch):
    from localie.core import gamefolder

    game_dir = projects / "multi_res_rollback"
    game_dir.mkdir(parents=True)
    a_live = game_dir / "a.json"
    b_live = game_dir / "b.json"
    a_live.write_text(json.dumps({"A1": "Hello world"}), encoding="utf-8")
    b_live.write_text(json.dumps({"B1": "Goodbye world"}), encoding="utf-8")

    res = gamefolder.create_project(
        name="MultiRollback",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[
            {"path": "a.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
            {"path": "b.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
        ],
        title="MultiRollback",
        engine={"id": "unknown", "name": "Unknown"},
    )
    p = Project(projects / "projects" / res["slug"])
    try:
        _translate_all(p)
        exp = gamefolder.export(p)
        assert not exp["problems"], exp["problems"]

        a_backup = game_dir / ("a.json" + gamefolder.BACKUP)
        b_backup = game_dir / ("b.json" + gamefolder.BACKUP)
        a_backup_before = a_backup.read_bytes()
        b_backup_before = b_backup.read_bytes()
        a_orig_path = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][0]["original"]
        b_orig_path = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][1]["original"]
        a_orig_before = a_orig_path.read_bytes()
        b_orig_before = b_orig_path.read_bytes()
        manifest_before = p.adapter.manifest_path.read_text(encoding="utf-8")
        manifest_mem_before = json.dumps(p.adapter.manifest, sort_keys=True)

        # Patch both resources on disk, then fail import_source in Phase 2
        a_live.write_text(json.dumps({"A1": "Patched A"}), encoding="utf-8")
        b_live.write_text(json.dumps({"B1": "Patched B"}), encoding="utf-8")

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated sqlite failure")

        monkeypatch.setattr(p, "import_source", _boom)

        with pytest.raises(RuntimeError, match="simulated sqlite failure"):
            gamefolder.refresh(p)

        assert a_backup.read_bytes() == a_backup_before
        assert b_backup.read_bytes() == b_backup_before
        assert a_orig_path.read_bytes() == a_orig_before
        assert b_orig_path.read_bytes() == b_orig_before
        assert p.adapter.manifest_path.read_text(encoding="utf-8") == manifest_before
        assert json.dumps(p.adapter.manifest, sort_keys=True) == manifest_mem_before
    finally:
        p.close()


def test_refresh_group_aborts_cleanly_on_second_resource_read_error(projects):
    from localie.core import db, gamefolder

    game_dir = projects / "group_multi_res_abort"
    game_dir.mkdir(parents=True)
    a_live = game_dir / "a.json"
    b_live = game_dir / "b.json"
    a_live.write_text(json.dumps({"A1": "Hello world"}), encoding="utf-8")
    b_live.write_text(json.dumps({"B1": "Goodbye world"}), encoding="utf-8")

    resources = [
        {"path": "a.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
        {"path": "b.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
    ]
    res1 = gamefolder.create_project(
        name="GroupAbort-el",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=resources,
        title="GroupAbort",
        engine={"id": "unknown", "name": "Unknown"},
    )
    res2 = gamefolder.create_project(
        name="GroupAbort-fr",
        target_lang="French",
        target_code="fr",
        game_dir=str(game_dir),
        resources=resources,
        title="GroupAbort",
        engine={"id": "unknown", "name": "Unknown"},
    )
    p1 = Project(projects / "projects" / res1["slug"])
    p2 = Project(projects / "projects" / res2["slug"])
    try:
        _translate_all(p1)
        exp = gamefolder.export(p1)
        assert not exp["problems"], exp["problems"]

        a_backup = game_dir / ("a.json" + gamefolder.BACKUP)
        b_backup = game_dir / ("b.json" + gamefolder.BACKUP)
        assert a_backup.is_file() and b_backup.is_file()

        a_backup_before = a_backup.read_bytes()
        snapshots = []
        for p in (p1, p2):
            a_orig = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][0]["original"]
            snapshots.append((
                a_orig,
                a_orig.read_bytes(),
                p.adapter.manifest_path.read_text(encoding="utf-8"),
                json.dumps(p.adapter.manifest, sort_keys=True),
                db.get_meta(p.conn, "game_export"),
                [tuple(r) for r in p.conn.execute("SELECT uid, source, status FROM units ORDER BY uid").fetchall()],
            ))

        # Patch resource 1 (new game file), delete resource 2 so Phase 1 records FileNotFoundError
        a_live.write_text(json.dumps({"A1": "Patched hello world"}), encoding="utf-8")
        b_live.unlink()
        b_backup.unlink()

        out = gamefolder.refresh_group([p1, p2])
        assert out["projects"] == []
        assert {e["slug"] for e in out["errors"]} == {p1.slug, p2.slug}
        assert all("b.json" in (e.get("error") or "") for e in out["errors"])

        assert a_backup.read_bytes() == a_backup_before
        for p, (a_orig, orig_before, man_before, man_mem_before, export_before, units_before) in zip((p1, p2), snapshots):
            assert a_orig.read_bytes() == orig_before
            assert p.adapter.manifest_path.read_text(encoding="utf-8") == man_before
            assert json.dumps(p.adapter.manifest, sort_keys=True) == man_mem_before
            assert db.get_meta(p.conn, "game_export") == export_before
            units_after = [
                tuple(r) for r in p.conn.execute("SELECT uid, source, status FROM units ORDER BY uid").fetchall()
            ]
            assert units_after == units_before
    finally:
        p1.close()
        p2.close()
        db.close_all_pools()


def test_refresh_group_keeps_backups_intact_when_all_projects_fail_phase2(projects):
    from localie.core import db, gamefolder

    game_dir = projects / "group_all_fail_phase2"
    game_dir.mkdir(parents=True)
    a_live = game_dir / "a.json"
    b_live = game_dir / "b.json"
    a_live.write_text(json.dumps({"A1": "Hello world"}), encoding="utf-8")
    b_live.write_text(json.dumps({"B1": "Goodbye world"}), encoding="utf-8")

    resources = [
        {"path": "a.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
        {"path": "b.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
    ]
    res1 = gamefolder.create_project(
        name="GroupAllFail-el",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=resources,
        title="GroupAllFail",
        engine={"id": "unknown", "name": "Unknown"},
    )
    res2 = gamefolder.create_project(
        name="GroupAllFail-fr",
        target_lang="French",
        target_code="fr",
        game_dir=str(game_dir),
        resources=resources,
        title="GroupAllFail",
        engine={"id": "unknown", "name": "Unknown"},
    )
    p1 = Project(projects / "projects" / res1["slug"])
    p2 = Project(projects / "projects" / res2["slug"])
    try:
        _translate_all(p1)
        exp = gamefolder.export(p1)
        assert not exp["problems"], exp["problems"]

        a_backup = game_dir / ("a.json" + gamefolder.BACKUP)
        b_backup = game_dir / ("b.json" + gamefolder.BACKUP)
        a_backup_before = a_backup.read_bytes()
        b_backup_before = b_backup.read_bytes()
        snapshots = []
        for p in (p1, p2):
            a_orig = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][0]["original"]
            b_orig = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][1]["original"]
            snapshots.append((
                a_orig,
                a_orig.read_bytes(),
                b_orig,
                b_orig.read_bytes(),
                p.adapter.manifest_path.read_text(encoding="utf-8"),
                json.dumps(p.adapter.manifest, sort_keys=True),
                db.get_meta(p.conn, "game_export"),
            ))

        # Patch resource 1 with valid JSON and resource 2 with invalid JSON so extraction fails for every sibling
        a_live.write_text(json.dumps({"A1": "Patched A"}), encoding="utf-8")
        b_live.write_text("{not valid json", encoding="utf-8")

        result = gamefolder.refresh_group([p1, p2])
        assert result["projects"] == []
        assert len(result["errors"]) == 2
        assert {e["slug"] for e in result["errors"]} == {p1.slug, p2.slug}

        assert a_backup.read_bytes() == a_backup_before
        assert b_backup.read_bytes() == b_backup_before
        for p, (a_orig, a_before, b_orig, b_before, man_before, man_mem_before, export_before) in zip((p1, p2), snapshots):
            assert a_orig.read_bytes() == a_before
            assert b_orig.read_bytes() == b_before
            assert p.adapter.manifest_path.read_text(encoding="utf-8") == man_before
            assert json.dumps(p.adapter.manifest, sort_keys=True) == man_mem_before
            assert db.get_meta(p.conn, "game_export") == export_before
    finally:
        p1.close()
        p2.close()
        db.close_all_pools()


def test_refresh_group_partial_success_updates_only_committed_backups_and_allows_retry(projects, monkeypatch):
    from localie.core import db, gamefolder

    game_dir = projects / "group_partial_success"
    game_dir.mkdir(parents=True)
    a_live = game_dir / "a.json"
    b_live = game_dir / "b.json"
    a_live.write_text(json.dumps({"A1": "Hello world"}), encoding="utf-8")
    b_live.write_text(json.dumps({"B1": "Goodbye world"}), encoding="utf-8")

    res1 = gamefolder.create_project(
        name="GroupPartial-el",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[
            {"path": "a.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
        ],
        title="GroupPartial",
        engine={"id": "unknown", "name": "Unknown"},
    )
    res2 = gamefolder.create_project(
        name="GroupPartial-fr",
        target_lang="French",
        target_code="fr",
        game_dir=str(game_dir),
        resources=[
            {"path": "a.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
            {"path": "b.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
        ],
        title="GroupPartial",
        engine={"id": "unknown", "name": "Unknown"},
    )
    p1 = Project(projects / "projects" / res1["slug"])
    p2 = Project(projects / "projects" / res2["slug"])
    try:
        _translate_all(p2)
        assert not gamefolder.export(p2)["problems"]

        a_backup = game_dir / ("a.json" + gamefolder.BACKUP)
        b_backup = game_dir / ("b.json" + gamefolder.BACKUP)
        assert a_backup.is_file() and b_backup.is_file()
        b_backup_before = b_backup.read_bytes()

        p2_a_orig = p2.adapter.manifest_path.parent / p2.adapter.manifest["resources"][0]["original"]
        p2_b_orig = p2.adapter.manifest_path.parent / p2.adapter.manifest["resources"][1]["original"]
        p2_a_before = p2_a_orig.read_bytes()
        p2_b_before = p2_b_orig.read_bytes()
        p2_man_before = p2.adapter.manifest_path.read_text(encoding="utf-8")
        p2_export_before = db.get_meta(p2.conn, "game_export")

        # Patch both files on disk; p1 (a.json only) succeeds, p2 (a.json + b.json) fails during import_source
        patched_a = json.dumps({"A1": "Patched A"}).encode("utf-8")
        patched_b = json.dumps({"B1": "Patched B"}).encode("utf-8")
        a_live.write_bytes(patched_a)
        b_live.write_bytes(patched_b)

        orig_p2_import = p2.import_source

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated p2 failure")

        monkeypatch.setattr(p2, "import_source", _boom)

        result = gamefolder.refresh_group([p1, p2])
        assert [row["slug"] for row in result["projects"]] == [p1.slug]
        assert [row["slug"] for row in result["errors"]] == [p2.slug]

        # Committed path a.json has its backup updated; uncommitted path b.json keeps its pre-patch backup
        assert a_backup.read_bytes() == patched_a
        assert b_backup.read_bytes() == b_backup_before

        # Failed sibling p2 rolled back completely
        assert p2_a_orig.read_bytes() == p2_a_before
        assert p2_b_orig.read_bytes() == p2_b_before
        assert p2.adapter.manifest_path.read_text(encoding="utf-8") == p2_man_before
        assert db.get_meta(p2.conn, "game_export") == p2_export_before

        # Retry after transient failure: p2 catches up, b.json backup updates, and stale export hashes are cleared
        monkeypatch.setattr(p2, "import_source", orig_p2_import)
        retry = gamefolder.refresh_group([p1, p2])
        assert retry["errors"] == []
        assert {row["slug"] for row in retry["projects"]} == {p1.slug, p2.slug}
        assert b_backup.read_bytes() == patched_b
        p2_export_after = db.get_meta(p2.conn, "game_export") or {}
        assert not (p2_export_after.get("files") or {})
        p2_sources = {
            r["uid"].split(":", 1)[1]: r["source"]
            for r in p2.conn.execute("SELECT uid, source FROM units").fetchall()
        }
        assert p2_sources == {"A1": "Patched A", "B1": "Patched B"}
    finally:
        p1.close()
        p2.close()
        db.close_all_pools()


def test_refresh_group_rolls_back_partial_backup_writes_on_copy_error(projects, monkeypatch):
    from localie.core import db, gamefolder

    game_dir = projects / "group_backup_copy_rollback"
    game_dir.mkdir(parents=True)
    a_live = game_dir / "a.json"
    b_live = game_dir / "b.json"
    a_live.write_text(json.dumps({"A1": "Hello world"}), encoding="utf-8")
    b_live.write_text(json.dumps({"B1": "Goodbye world"}), encoding="utf-8")

    resources = [
        {"path": "a.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
        {"path": "b.json", "format": "json", "language": "en", "install": "replace", "strings": 1},
    ]
    res1 = gamefolder.create_project(
        name="GroupCopyErr-el",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=resources,
        title="GroupCopyErr",
        engine={"id": "unknown", "name": "Unknown"},
    )
    res2 = gamefolder.create_project(
        name="GroupCopyErr-fr",
        target_lang="French",
        target_code="fr",
        game_dir=str(game_dir),
        resources=resources,
        title="GroupCopyErr",
        engine={"id": "unknown", "name": "Unknown"},
    )
    p1 = Project(projects / "projects" / res1["slug"])
    p2 = Project(projects / "projects" / res2["slug"])
    try:
        _translate_all(p1)
        assert not gamefolder.export(p1)["problems"]

        a_backup = game_dir / ("a.json" + gamefolder.BACKUP)
        b_backup = game_dir / ("b.json" + gamefolder.BACKUP)
        a_backup_before = a_backup.read_bytes()
        b_backup_before = b_backup.read_bytes()

        a_live.write_text(json.dumps({"A1": "Patched A"}), encoding="utf-8")
        b_live.write_text(json.dumps({"B1": "Patched B"}), encoding="utf-8")

        real_atomic_copy = gamefolder.atomic_copy
        copy_calls = 0

        def _fail_second_copy(src, dst):
            nonlocal copy_calls
            copy_calls += 1
            if copy_calls == 2:
                raise OSError("simulated disk full during backup copy")
            return real_atomic_copy(src, dst)

        monkeypatch.setattr(gamefolder, "atomic_copy", _fail_second_copy)

        with pytest.raises(OSError, match="simulated disk full during backup copy"):
            gamefolder.refresh_group([p1, p2])

        assert copy_calls == 2
        assert a_backup.read_bytes() == a_backup_before
        assert b_backup.read_bytes() == b_backup_before
    finally:
        p1.close()
        p2.close()
        db.close_all_pools()



