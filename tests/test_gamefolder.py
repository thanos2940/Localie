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
