"""Game files in place: original backup, export into the game, game updates, conversations."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from localie.adapters import bg3
from localie.adapters.bg3.loca import LocaEntry, write_loca
from localie.adapters.bg3.pak import write_pak
from localie.core import context, db, gamefiles, glossary, prompts, tasks
from localie.core.project import Project
from localie.server import runner as runner_mod
from localie.server.runner import Runner

from .fixtures import STRINGS, make_game

FAKE = [sys.executable, str(Path(__file__).with_name("fake_agy.py"))]


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    game = make_game(tmp_path / "Baldurs Gate 3")
    live = game / "Data" / "Localization" / "English.pak"
    p = Project.create("Game Test", "bg3", "Greek", "el", source_path=str(live))
    p.import_source()
    p.update_settings({"game_dir": str(game)})
    yield p, game, live
    p.close()


def translate_all(p: Project, prefix: str = "Ελληνικά") -> None:
    p.conn.execute("UPDATE units SET target=? || ' ' || id, status='translated' WHERE status='new'", (prefix,))


def test_status_backup_and_source(setup):
    p, game, live = setup
    st = gamefiles.status(p)
    assert st["source"]["language"] == "source" and not st["backup"]["exists"]
    res = gamefiles.ensure_original(p)
    backup = live.with_name("English.pak.localie-original")
    assert backup.is_file() and res["copied_from"] == str(live)
    assert p.config["source_path"] == str(backup)
    assert gamefiles.status(p)["using_backup"]


def test_never_backs_up_a_translation(setup, tmp_path):
    p, game, live = setup
    translate_all(p)
    gamefiles.export_to_game(p)            # backs up the original first, then writes the translation
    live.with_name("English.pak.localie-original").unlink()
    p.config["source_path"] = str(live)    # pretend the only file left is the translated one
    with pytest.raises(ValueError, match="No original"):
        gamefiles.ensure_original(p)


def test_export_in_place_and_game_update(setup):
    p, game, live = setup
    translate_all(p)
    res = gamefiles.export_to_game(p)
    out = {e.uid: e.text for e in bg3.extract(live)}
    assert out["h0001"].startswith("Ελληνικά") and res["counts"]["translated"] >= 15
    assert not live.with_name("English.pak.localie-tmp").exists()
    assert db.get_meta(p.conn, "last_export")["size"] == live.stat().st_size
    # a game patch replaces English.pak with a new original where one line changed
    entries = [LocaEntry(uid, 2 if uid == "h0012" else 1, "The grove is burning!" if uid == "h0012" else text)
               for uid, text in STRINGS]
    time.sleep(0.05)
    write_pak(live, [("Localization/English/english.loca", write_loca(entries))])
    res = gamefiles.export_to_game(p)
    assert res["game_updated"]["changed"] == 1
    assert {e.uid: e.text for e in bg3.extract(live.with_name("English.pak.localie-original"))}["h0012"] == "The grove is burning!"
    row = p.conn.execute("SELECT status FROM units WHERE uid='h0012'").fetchone()
    assert row["status"] == "new"  # the changed line goes back to the queue; the rest stays translated
    assert {e.uid: e.text for e in bg3.extract(live)}["h0012"] == "The grove is burning!"


def test_game_running_postpones_export(setup, monkeypatch):
    p, game, live = setup
    translate_all(p)
    before = live.read_bytes()

    real_replace = os.replace

    def locked(src, dst, *a, **k):  # the running game holds English.pak open
        if Path(dst) == live:
            raise PermissionError("in use")
        return real_replace(src, dst, *a, **k)
    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(gamefiles.GameLocked):
        gamefiles.export_to_game(p)
    assert live.read_bytes() == before
    assert not live.with_name("English.pak.localie-tmp").exists()


def test_conversations_are_read_in_place(setup):
    p, game, live = setup
    glossary.ingest_new_terms(p.conn, [{"term": "Shadowheart", "translation": "Σάντοουχαρτ", "type": "character",
                                        "gender": "feminine"}], "test")
    dialogs = list(bg3.iter_dialogs([game / "Data" / "Gustav.pak"]))
    assert len(dialogs) == 1 and [l.handle for l in dialogs[0].lines] == ["h0001", "h0006", "h0002", "h0019"]
    summary = context.apply(p, dialogs, {"char-shadowheart": "Shadowheart"}, set())
    assert summary["dialogs"] == 1 and summary["lines"] == 4
    rows = {r["uid"]: r for r in p.conn.execute("SELECT * FROM units WHERE grp IS NOT NULL")}
    assert rows["h0001"]["speaker"] == "Shadowheart" and rows["h0006"]["speaker"] == "Player (choice)"
    assert rows["h0002"]["speaker"] == "Narrator" and rows["h0002"]["context"] == "The tadpole stirs."
    assert rows["h0006"]["kind"] == "dialogue"  # was 'name'; it is a dialogue option
    assert p.import_source()["reclassified"] == 0  # a re-import must not undo what the conversations decided
    assert p.conn.execute("SELECT kind FROM units WHERE uid='h0006'").fetchone()[0] == "dialogue"
    info = tasks.claim(p, agent="test", commands=False)
    assert info["id"].endswith("-mixed")
    first_claimed = p.conn.execute(
        "SELECT u.kind, u.grp FROM task_items t JOIN units u ON u.id=t.ref_id WHERE t.task_id=? ORDER BY t.n",
        (info["id"],),
    ).fetchone()
    assert first_claimed["kind"] == "name" and first_claimed["grp"] is None  # standalone names still come first
    tasks.release(p, info["id"])
    p.conn.execute("UPDATE units SET status='skip' WHERE grp IS NULL AND kind='name'")
    info = tasks.claim(p, agent="test", commands=False)
    assert info["id"].endswith("-mixed")
    ctx = tasks.batch_context(p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone())
    manifest = json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources = {int(k): v for k, v in manifest["sources"].items()}
    text = prompts.translate_prompt(p, ctx, sorted(sources), sources)
    assert "# === Conversation: Camp/CAMP_Shadowheart_Talk ===" in text
    assert "# About: Shadowheart wants to talk about the Absolute." in text
    assert "# Shadowheart (f):" in text and "# Player (choice):" in text and "stage note: The tadpole stirs." in text
    lines = [l for l in text.splitlines() if l[:1].isdigit()]
    assert [sources[int(l.split("|")[0])] for l in lines][0].startswith("Shadowheart, wait!")
    # one line sent back to be translated again: it comes with its translated neighbours
    tasks.release(p, info["id"])
    p.conn.execute("UPDATE units SET status='translated', target='Μετάφραση ' || uid WHERE grp IS NOT NULL AND uid != 'h0002'")
    info = tasks.claim(p, agent="test", commands=False)
    assert info["unit_count"] >= 1
    ctx = tasks.batch_context(p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone())
    src = json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))["sources"]["1"]
    text = prompts.translate_prompt(p, ctx, [1], {1: src})
    block = text.split("## Lines to translate", 1)[1].splitlines()
    i = next(k for k, l in enumerate(block) if l.startswith("1| "))
    assert any("(already translated) Shadowheart: Shadowheart, wait!" in l and "Μετάφραση h0001" in l for l in block[:i])
    assert any("(already translated) Player (choice): Ask Shadowheart" in l for l in block[i + 1:])
    work = (Path(info["path"]) / tasks.WORK).read_text(encoding="utf-8")
    assert "(already translated) Player (choice): <i>Leave.</i> → Μετάφραση h0006" in work


def test_runner_exports_automatically(setup):
    p, game, live = setup
    p.update_settings({"export_mode": "batch", "export_min_gap": 1})
    r = Runner(p.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "narration"})
    end = time.time() + 60
    while (r.running() or (r.export_thread and r.export_thread.is_alive())) and time.time() < end:
        time.sleep(0.2)
    texts = {e.uid: e.text for e in bg3.extract(live)}
    assert texts["h0002"].startswith("*") and any("α" <= c <= "ω" for c in texts["h0002"])
    assert any("Exported to the game" in e["text"] for e in r.log_lines)
    assert live.with_name("English.pak.localie-original").is_file()


def test_restore_original_atomic_and_preserves_live_on_gamelocked(setup, monkeypatch):
    p, game, live = setup
    orig = live.read_bytes()
    translate_all(p)
    gamefiles.export_to_game(p)
    translated = live.read_bytes()
    assert translated != orig

    real_replace = os.replace
    replaced_via_tmp = []

    def locked(src, dst, *a, **k):
        if Path(dst) == live:
            assert Path(src).parent == live.parent
            assert Path(src).name.startswith(f".{live.name}.") and Path(src).name.endswith(".tmp")
            raise PermissionError("in use")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(gamefiles.GameLocked):
        gamefiles.restore_original(p)
    assert live.read_bytes() == translated
    assert not list(live.parent.glob(f".{live.name}.*.tmp"))
    assert db.get_meta(p.conn, "last_export") is not None

    def track_replace(src, dst, *a, **k):
        if Path(dst) == live:
            replaced_via_tmp.append(Path(src).name)
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", track_replace)
    res = gamefiles.restore_original(p)
    assert res["restored"] == str(live)
    assert len(replaced_via_tmp) == 1
    assert replaced_via_tmp[0].startswith(f".{live.name}.") and replaced_via_tmp[0].endswith(".tmp")
    assert live.read_bytes() == orig
    assert db.get_meta(p.conn, "last_export") is None


def test_ensure_original_and_patch_refresh_use_atomic_copy_and_gamelocked(setup, monkeypatch):
    p, game, live = setup
    backup = live.with_name("English.pak.localie-original")
    prev = live.with_name("English.pak.localie-original.prev")
    real_replace = os.replace

    # ensure_original raises GameLocked and cleans up temp file when backup replacement is locked
    def lock_backup(src, dst, *a, **k):
        if Path(dst) == backup:
            assert Path(src).parent == backup.parent
            assert Path(src).name.startswith(f".{backup.name}.") and Path(src).name.endswith(".tmp")
            raise PermissionError("locked")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", lock_backup)
    with pytest.raises(gamefiles.GameLocked):
        gamefiles.ensure_original(p)
    assert not backup.exists()
    assert not list(backup.parent.glob(f".{backup.name}.*.tmp"))

    # ensure_original succeeds atomically via an exclusive sibling temp file
    seen: list[tuple[str, Path]] = []

    def track_replace(src, dst, *a, **k):
        seen.append((Path(src).name, Path(dst)))
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", track_replace)
    gamefiles.ensure_original(p)
    assert any(name.startswith(f".{backup.name}.") and name.endswith(".tmp") and dst == backup for name, dst in seen)

    # export_to_game patch refresh copies .prev and backup atomically and raises GameLocked on lock
    translate_all(p)
    gamefiles.export_to_game(p)
    entries = [LocaEntry(uid, 2 if uid == "h0012" else 1, "Updated line!" if uid == "h0012" else text)
               for uid, text in STRINGS]
    time.sleep(0.05)
    write_pak(live, [("Localization/English/english.loca", write_loca(entries))])

    monkeypatch.setattr(os, "replace", lock_backup)
    with pytest.raises(gamefiles.GameLocked):
        gamefiles.export_to_game(p)
    assert not list(backup.parent.glob(f".{backup.name}.*.tmp"))

    seen.clear()
    monkeypatch.setattr(os, "replace", track_replace)
    res = gamefiles.export_to_game(p)
    assert res["game_updated"]["changed"] == 1
    assert any(name.startswith(f".{prev.name}.") and name.endswith(".tmp") and dst == prev for name, dst in seen)
    assert any(name.startswith(f".{backup.name}.") and name.endswith(".tmp") and dst == backup for name, dst in seen)


def test_build_install_and_restore_use_atomic_copy_and_gamelocked(setup, monkeypatch, tmp_path):
    from localie.core import build

    p, game, live = setup
    orig = live.read_bytes()
    build_dir = p.path("build")
    build_dir.mkdir(parents=True, exist_ok=True)
    built = build_dir / "English.pak"
    bg3.build(live, built, {"h0001": "Μετάφραση"})
    built_bytes = built.read_bytes()
    backup = live.with_name("English.pak.localie-original")
    real_replace = os.replace

    # build.install raises GameLocked on locked target, cleans temp file, and leaves live untouched
    def lock_live(src, dst, *a, **k):
        if Path(dst) == live:
            assert Path(src).parent == live.parent
            assert Path(src).name.startswith(f".{live.name}.") and Path(src).name.endswith(".tmp")
            raise PermissionError("locked")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", lock_live)
    with pytest.raises(gamefiles.GameLocked):
        build.install(p, str(built), str(game))
    assert live.read_bytes() == orig
    assert backup.read_bytes() == orig
    assert not list(live.parent.glob(f".{live.name}.*.tmp"))

    # build.install succeeds atomically
    seen: list[tuple[str, Path]] = []

    def track_replace(src, dst, *a, **k):
        seen.append((Path(src).name, Path(dst)))
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", track_replace)
    backup.unlink()
    inst = build.install(p, str(built), str(game))
    assert inst["backup_created"] is True
    assert any(name.startswith(f".{backup.name}.") and name.endswith(".tmp") and dst == backup for name, dst in seen)
    assert any(name.startswith(f".{live.name}.") and name.endswith(".tmp") and dst == live for name, dst in seen)
    assert live.read_bytes() == built_bytes

    # build.restore raises GameLocked on locked target, cleans temp file, and leaves live untouched
    monkeypatch.setattr(os, "replace", lock_live)
    with pytest.raises(gamefiles.GameLocked):
        build.restore(p, str(game), "English.pak")
    assert live.read_bytes() == built_bytes
    assert not list(live.parent.glob(f".{live.name}.*.tmp"))

    # build.restore succeeds atomically
    seen.clear()
    monkeypatch.setattr(os, "replace", track_replace)
    rest = build.restore(p, str(game), "English.pak")
    assert rest["restored"] == str(live)
    assert any(name.startswith(f".{live.name}.") and name.endswith(".tmp") and dst == live for name, dst in seen)
    assert live.read_bytes() == orig


def test_gamefiles_settings_and_paths_containment(setup, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from localie.server import app as server

    p, game, live = setup
    monkeypatch.setattr(server, "PROJECTS_DIR", tmp_path / "projects")
    headers = {"X-Localie-Token": server.API_TOKEN}
    client = TestClient(server.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_pak = outside_dir / "secret.pak"
    outside_pak.write_bytes(b"SECRET_PAK")

    # 1. Valid default sibling Localie-work, game_dir, and project folder work_dir are accepted
    default_work = bg3.default_work_dir(game)
    assert gamefiles.paths(p)["work"] == default_work.resolve()

    for valid_work in (str(default_work), str(default_work / "sub"), str(game), str(game / "tmp"), str(p.folder), str(p.folder / "scratch")):
        resp = client.put(f"/api/p/{p.slug}/game", headers=headers, json={"work_dir": valid_work})
        assert resp.status_code == 200, f"expected 200 for valid work_dir={valid_work!r}, got {resp.status_code}: {resp.text}"

    # Valid source and context files inside game_dir (absolute or relative) are accepted
    resp = client.put(
        f"/api/p/{p.slug}/game",
        headers=headers,
        json={
            "game_source_file": str(live),
            "game_context_files": f"{game / 'Data' / 'Gustav.pak'};Data/Shared.pak",
            "work_dir": "",
        },
    )
    assert resp.status_code == 200

    # Valid project still exports and restores cleanly using default sibling Localie-work
    translate_all(p)
    exp = gamefiles.export_to_game(p)
    assert exp["counts"]["translated"] >= 15
    rest = gamefiles.restore_original(p)
    assert rest["restored"] == str(live)

    # 2. Invalid game_source_file, game_context_files, and work_dir rejected by PUT /api/p/{slug}/game
    bad_source_values = [
        str(outside_pak),
        "../outside/secret.pak",
        "..\\outside\\secret.pak",
        "C:/Windows/win.ini",
        "C:\\Windows\\win.ini",
        "Data/bad\x00.pak",
        str(game),
    ]
    bad_work_values = [
        str(outside_dir),
        "../outside",
        "..\\outside",
        "C:/Windows/Temp",
        "work\x00dir",
    ]

    sym_source = game / "Data" / "sym_escape.pak"
    sym_work_in_game = game / "sym_work"
    try:
        sym_source.symlink_to(outside_pak)
        sym_work_in_game.symlink_to(outside_dir, target_is_directory=True)
        bad_source_values.append(str(sym_source))
        bad_source_values.append("Data/sym_escape.pak")
        bad_work_values.append(str(sym_work_in_game))
    except OSError:
        pass

    for bad_src in bad_source_values:
        r_src = client.put(f"/api/p/{p.slug}/game", headers=headers, json={"game_source_file": bad_src})
        assert r_src.status_code == 400, f"expected 400 for game_source_file={bad_src!r}"
        r_ctx = client.put(f"/api/p/{p.slug}/game", headers=headers, json={"game_context_files": f"{game / 'Data' / 'Gustav.pak'};{bad_src}"})
        assert r_ctx.status_code == 400, f"expected 400 for game_context_files={bad_src!r}"

    for bad_work in bad_work_values:
        r_work = client.put(f"/api/p/{p.slug}/game", headers=headers, json={"work_dir": bad_work})
        assert r_work.status_code == 400, f"expected 400 for work_dir={bad_work!r}"

    # 3. Tampered settings on disk are rejected by paths(), ensure_original(), export_to_game(), restore_original()
    orig_settings = dict(p.settings)
    try:
        for bad_src in bad_source_values:
            p.settings["game_source_file"] = bad_src
            with pytest.raises(ValueError):
                gamefiles.paths(p)
            with pytest.raises(ValueError):
                gamefiles.ensure_original(p)
            with pytest.raises(ValueError):
                gamefiles.export_to_game(p)
            with pytest.raises(ValueError):
                gamefiles.restore_original(p)
            assert outside_pak.read_bytes() == b"SECRET_PAK"

        p.settings.update(orig_settings)
        for bad_work in bad_work_values:
            p.settings["work_dir"] = bad_work
            with pytest.raises(ValueError):
                gamefiles.paths(p)
            # ... but the game page still opens, says why, and so lets the user correct the setting.
            st = gamefiles.status(p)
            assert st["configured"] is False
            assert "work directory" in st["problem"]

        # Symlinked default Localie-work pointing outside must also be rejected
        p.settings.update(orig_settings)
        p.settings["work_dir"] = ""
        if not default_work.exists():
            try:
                default_work.symlink_to(outside_dir, target_is_directory=True)
            except OSError:
                pass
            else:
                with pytest.raises(ValueError, match="escapes"):
                    gamefiles.paths(p)
                default_work.unlink()
    finally:
        p.settings.update(orig_settings)
        db.close_all_pools()


