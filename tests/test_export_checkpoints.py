"""Tests for per-target export checkpoints, write-ahead pending recovery, staged IoStore
verification, guarded refresh(), and atomic resumable restore()."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import zipfile
from pathlib import Path

import pytest

from localie import archives
from localie.core import db, fontfix, gamefiles, gamefolder
from localie.core.project import Project


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _make_two_file_replace_project(tmp_path: Path, monkeypatch) -> tuple[Project, Path, Path, Path]:
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    loc = game_dir / "Localization"
    loc.mkdir(parents=True)
    a_path = loc / "a.json"
    b_path = loc / "b.json"
    a_orig = json.dumps({"greet": "Hello world"}, indent=2).encode("utf-8")
    b_orig = json.dumps({"bye": "Goodbye world"}, indent=2).encode("utf-8")
    a_path.write_bytes(a_orig)
    b_path.write_bytes(b_orig)

    resources = [
        {
            "id": "r_a",
            "path": "Localization/a.json",
            "format": "json",
            "install": "replace",
            "options": {},
            "strings": 1,
        },
        {
            "id": "r_b",
            "path": "Localization/b.json",
            "format": "json",
            "install": "replace",
            "options": {},
            "strings": 1,
        },
    ]
    res = gamefolder.create_project("TwoReplace", "Greek", "el", str(game_dir), resources, "TwoReplace", {"id": "custom"})
    p = Project(tmp_path / "projects" / res["slug"])
    with db.Tx(p.conn):
        p.conn.execute("UPDATE units SET target='Γεια σου κόσμε', status='translated' WHERE source='Hello world'")
        p.conn.execute("UPDATE units SET target='Αντίο κόσμε', status='translated' WHERE source='Goodbye world'")
    return p, game_dir, a_path, b_path


def _make_two_file_loose_project(tmp_path: Path, monkeypatch) -> tuple[Project, Path, Path, Path]:
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    arc = data_dir / "pack.zip"
    with zipfile.ZipFile(arc, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("a.json", json.dumps({"greet": "Hello loose"}))
        z.writestr("b.json", json.dumps({"bye": "Goodbye loose"}))

    resources = [
        {
            "id": "r_a",
            "path": "Data/pack.zip",
            "member": "a.json",
            "container": "zip",
            "format": "json",
            "install": "loose",
            "options": {},
            "strings": 1,
        },
        {
            "id": "r_b",
            "path": "Data/pack.zip",
            "member": "b.json",
            "container": "zip",
            "format": "json",
            "install": "loose",
            "options": {},
            "strings": 1,
        },
    ]
    res = gamefolder.create_project("TwoLoose", "Greek", "el", str(game_dir), resources, "TwoLoose", {"id": "custom"})
    p = Project(tmp_path / "projects" / res["slug"])
    with db.Tx(p.conn):
        p.conn.execute("UPDATE units SET target='Γεια χαλαρά', status='translated' WHERE source='Hello loose'")
        p.conn.execute("UPDATE units SET target='Αντίο χαλαρά', status='translated' WHERE source='Goodbye loose'")
    return p, game_dir, data_dir / "a.json", data_dir / "b.json"


def _make_two_archive_project(tmp_path: Path, monkeypatch) -> tuple[Project, Path, Path, Path]:
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    loc = game_dir / "Localization"
    loc.mkdir(parents=True)
    a_arc = loc / "a.zip"
    b_arc = loc / "b.zip"
    with zipfile.ZipFile(a_arc, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("a.json", json.dumps({"k1": "First archive"}))
    with zipfile.ZipFile(b_arc, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("b.json", json.dumps({"k2": "Second archive"}))

    resources = [
        {
            "id": "r_a",
            "path": "Localization/a.zip",
            "member": "a.json",
            "container": "zip",
            "format": "json",
            "install": "archive",
            "options": {},
            "strings": 1,
        },
        {
            "id": "r_b",
            "path": "Localization/b.zip",
            "member": "b.json",
            "container": "zip",
            "format": "json",
            "install": "archive",
            "options": {},
            "strings": 1,
        },
    ]
    res = gamefolder.create_project("TwoArchive", "Greek", "el", str(game_dir), resources, "TwoArchive", {"id": "custom"})
    p = Project(tmp_path / "projects" / res["slug"])
    with db.Tx(p.conn):
        p.conn.execute("UPDATE units SET target='Πρώτο αρχείο', status='translated' WHERE source='First archive'")
        p.conn.execute("UPDATE units SET target='Δεύτερο αρχείο', status='translated' WHERE source='Second archive'")
    return p, game_dir, a_arc, b_arc


def test_replace_mid_export_gamelocked_retry_and_refresh(tmp_path: Path, monkeypatch):
    p, game_dir, a_path, b_path = _make_two_file_replace_project(tmp_path, monkeypatch)
    try:
        a_orig = a_path.read_bytes()
        b_orig = b_path.read_bytes()
        real_replace = os.replace

        def lock_b(src, dst, *a, **k):
            if Path(dst) == b_path:
                raise PermissionError("locked by game")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", lock_b)
        with pytest.raises(gamefiles.GameLocked):
            gamefolder.export(p)

        meta = db.get_meta(p.conn, "game_export")
        assert meta is not None
        assert meta["in_progress"] is True
        assert meta["files"]["Localization/a.json"] == _sha1(a_path.read_bytes())
        assert "Localization/b.json" not in meta["files"]
        assert meta["pending"] == {}
        assert b_path.read_bytes() == b_orig

        # refresh() must NOT overwrite a.json.localie-original or DB source text
        ref = gamefolder.refresh(p)
        assert ref["changed"] == []
        assert a_path.with_name(a_path.name + gamefolder.BACKUP).read_bytes() == a_orig
        sources = {r["source"] for r in p.conn.execute("SELECT source FROM units")}
        assert sources == {"Hello world", "Goodbye world"}

        # Retry export after closing the game succeeds cleanly
        monkeypatch.setattr(os, "replace", real_replace)
        info = gamefolder.export(p)
        assert not info["problems"]
        assert info["in_progress"] is False
        assert "Localization/a.json" in info["files"]
        assert "Localization/b.json" in info["files"]
        assert "Γεια σου κόσμε" in a_path.read_text(encoding="utf-8")
        assert "Αντίο κόσμε" in b_path.read_text(encoding="utf-8")

        # Restore returns both files to original
        gamefolder.restore(p)
        assert a_path.read_bytes() == a_orig
        assert b_path.read_bytes() == b_orig
        assert db.get_meta(p.conn, "game_export") is None
    finally:
        p.close()


def test_loose_mid_export_gamelocked_restore_and_retry(tmp_path: Path, monkeypatch):
    p, game_dir, a_out, b_out = _make_two_file_loose_project(tmp_path, monkeypatch)
    try:
        real_replace = os.replace

        def lock_b(src, dst, *a, **k):
            if Path(dst) == b_out:
                raise PermissionError("locked")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", lock_b)
        with pytest.raises(gamefiles.GameLocked):
            gamefolder.export(p)

        assert a_out.is_file()
        assert not b_out.exists()
        meta = db.get_meta(p.conn, "game_export")
        assert meta["in_progress"] is True
        assert meta["files"]["Data/a.json"] == _sha1(a_out.read_bytes())

        # restore() removes the partially written a.json with zero orphans
        res = gamefolder.restore(p)
        assert "Data/a.json" in res["restored"]
        assert not res["kept"]
        assert not a_out.exists()
        assert not b_out.exists()
        assert db.get_meta(p.conn, "game_export") is None

        # Also test retry after mid-export GameLocked
        monkeypatch.setattr(os, "replace", lock_b)
        with pytest.raises(gamefiles.GameLocked):
            gamefolder.export(p)
        monkeypatch.setattr(os, "replace", real_replace)
        info = gamefolder.export(p)
        assert not info["problems"]
        assert info["in_progress"] is False
        assert a_out.is_file() and b_out.is_file()
    finally:
        p.close()


def test_simulated_crash_between_replace_and_commit_replace_mode(tmp_path: Path, monkeypatch):
    p, game_dir, a_path, b_path = _make_two_file_replace_project(tmp_path, monkeypatch)
    try:
        a_orig = a_path.read_bytes()
        real_commit = db.commit_export_file
        calls = 0

        def crash_on_commit(conn, path, sha1):
            nonlocal calls
            calls += 1
            # Crash on post-replace commit for a.json while pending row is already persisted
            if calls == 1:
                raise RuntimeError("simulated power loss")
            return real_commit(conn, path, sha1)

        monkeypatch.setattr(db, "commit_export_file", crash_on_commit)
        with pytest.raises(RuntimeError, match="simulated power loss"):
            gamefolder.export(p)

        # Disk already has translated a.json, DB only has pending SHA-1
        assert "Γεια σου κόσμε" in a_path.read_text(encoding="utf-8")
        meta = db.get_meta(p.conn, "game_export")
        assert meta["in_progress"] is True
        assert meta["files"] == {}
        assert meta["pending"]["Localization/a.json"] == _sha1(a_path.read_bytes())

        monkeypatch.setattr(db, "commit_export_file", real_commit)

        # 1. refresh() recognizes pending SHA-1 and keeps backup + DB source intact
        ref = gamefolder.refresh(p)
        assert ref["changed"] == []
        assert a_path.with_name(a_path.name + gamefolder.BACKUP).read_bytes() == a_orig

        # 2. retry export() recognizes pending SHA-1 and completes cleanly
        info = gamefolder.export(p)
        assert not info["problems"]
        assert info["in_progress"] is False
        assert info["pending"] == {}
        assert "Localization/a.json" in info["files"]
        assert "Localization/b.json" in info["files"]

        # 3. Simulate crash again and verify restore() resolves from pending
        gamefolder.restore(p)
        calls = 0
        monkeypatch.setattr(db, "commit_export_file", crash_on_commit)
        with pytest.raises(RuntimeError, match="simulated power loss"):
            gamefolder.export(p)
        monkeypatch.setattr(db, "commit_export_file", real_commit)
        res = gamefolder.restore(p)
        assert "Localization/a.json" in res["restored"]
        assert a_path.read_bytes() == a_orig
        assert db.get_meta(p.conn, "game_export") is None
    finally:
        p.close()


def test_simulated_crash_between_replace_and_commit_loose_mode(tmp_path: Path, monkeypatch):
    p, game_dir, a_out, b_out = _make_two_file_loose_project(tmp_path, monkeypatch)
    try:
        real_commit = db.commit_export_file
        calls = 0

        def crash_on_commit(conn, path, sha1):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("simulated crash")
            return real_commit(conn, path, sha1)

        monkeypatch.setattr(db, "commit_export_file", crash_on_commit)
        with pytest.raises(RuntimeError, match="simulated crash"):
            gamefolder.export(p)

        assert a_out.is_file()
        meta = db.get_meta(p.conn, "game_export")
        assert meta["files"] == {}
        assert meta["pending"]["Data/a.json"] == _sha1(a_out.read_bytes())

        monkeypatch.setattr(db, "commit_export_file", real_commit)

        # restore() deletes a.json via pending SHA-1
        res = gamefolder.restore(p)
        assert "Data/a.json" in res["restored"]
        assert not a_out.exists()
        assert not res["kept"]

        # Retry after a crashed pending loose write also succeeds without false conflict
        calls = 0
        monkeypatch.setattr(db, "commit_export_file", crash_on_commit)
        with pytest.raises(RuntimeError, match="simulated crash"):
            gamefolder.export(p)
        monkeypatch.setattr(db, "commit_export_file", real_commit)
        info = gamefolder.export(p)
        assert not info["problems"]
        assert a_out.is_file() and b_out.is_file()
    finally:
        p.close()


def test_archive_mid_export_failure_and_recovery(tmp_path: Path, monkeypatch):
    p, game_dir, a_arc, b_arc = _make_two_archive_project(tmp_path, monkeypatch)
    try:
        a_orig = a_arc.read_bytes()
        b_orig = b_arc.read_bytes()
        real_replace = os.replace

        def lock_b(src, dst, *a, **k):
            if Path(dst) == b_arc:
                raise PermissionError("locked archive")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", lock_b)
        with pytest.raises(gamefiles.GameLocked):
            gamefolder.export(p)

        meta = db.get_meta(p.conn, "game_export")
        assert meta["in_progress"] is True
        assert meta["files"]["Localization/a.zip"] == _sha1(a_arc.read_bytes())
        assert "Localization/b.zip" not in meta["files"]
        assert b_arc.read_bytes() == b_orig

        # refresh() keeps a.zip.localie-original intact
        ref = gamefolder.refresh(p)
        assert ref["changed"] == []
        assert a_arc.with_name(a_arc.name + gamefolder.BACKUP).read_bytes() == a_orig

        # retry succeeds cleanly
        monkeypatch.setattr(os, "replace", real_replace)
        info = gamefolder.export(p)
        assert not info["problems"]
        assert info["in_progress"] is False

        gamefolder.restore(p)
        assert a_arc.read_bytes() == a_orig
        assert b_arc.read_bytes() == b_orig
    finally:
        p.close()


def test_patch_pak_write_ahead_checkpoint_and_partial_restore(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    paks1 = game_dir / "PaksA"
    paks2 = game_dir / "PaksB"
    from tests.test_gamefolder import locres_v1

    archives.write_patch_pak(
        paks1 / "pak0.pak",
        {"Game/Content/Localization/Game/en/Game.locres": locres_v1([("Menu", "Start", "Start game")])},
        version=8,
    )
    archives.write_patch_pak(
        paks2 / "pak1.pak",
        {"Game/Content/Localization/Game/en/Extra.locres": locres_v1([("Menu", "Quit", "Quit game")])},
        version=8,
    )
    resources = [
        {
            "id": "r1",
            "path": "PaksA/pak0.pak",
            "member": "Game/Content/Localization/Game/en/Game.locres",
            "container": "ue_pak",
            "format": "locres",
            "install": "patch-pak",
            "options": {},
            "strings": 1,
        },
        {
            "id": "r2",
            "path": "PaksB/pak1.pak",
            "member": "Game/Content/Localization/Game/en/Extra.locres",
            "container": "ue_pak",
            "format": "locres",
            "install": "patch-pak",
            "options": {},
            "strings": 1,
        },
    ]
    res = gamefolder.create_project("TwoPak", "Greek", "el", str(game_dir), resources, "TwoPak", {"id": "unreal4"})
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Έναρξη', status='translated' WHERE source='Start game'")
            p.conn.execute("UPDATE units SET target='Έξοδος', status='translated' WHERE source='Quit game'")

        out1 = paks1 / "~mods" / "Localie_el_P.pak"
        out2 = paks2 / "~mods" / "Localie_el_P.pak"
        real_replace = os.replace
        seen_pending_before_replace = []

        def intercept_replace(src, dst, *a, **k):
            dst_p = Path(dst)
            if dst_p == out1:
                seen_pending_before_replace.append(dict((db.get_meta(p.conn, "game_export") or {}).get("pending") or {}))
            if dst_p == out2:
                raise PermissionError("locked pak2")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", intercept_replace)
        with pytest.raises(gamefiles.GameLocked):
            gamefolder.export(p)

        assert seen_pending_before_replace == [{"PaksA/~mods/Localie_el_P.pak": _sha1(out1.read_bytes())}]
        meta = db.get_meta(p.conn, "game_export")
        assert meta["in_progress"] is True
        assert "PaksA/~mods/Localie_el_P.pak" in meta["files"]
        assert out1.is_file() and not out2.exists()

        gamefolder.restore(p)
        assert not out1.exists()
        assert db.get_meta(p.conn, "game_export") is None
    finally:
        p.close()


def test_patch_iostore_staged_verification_preserves_valid_patch_and_checkpoints(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    paks = game_dir / "MyGame" / "Content" / "Paks"
    paks.mkdir(parents=True)
    orig_utoc = paks / "pakchunk0-Windows.utoc"
    orig_utoc.write_bytes(b"ORIG_UTOC")
    (paks / "pakchunk0-Windows.ucas").write_bytes(b"ORIG_UCAS")

    raw_asset = json.dumps({"k": "Hello UE5"}).encode("utf-8")

    class FakeIoStore:
        mount = "../../../"
        toc_version = "PerfectHashWithOverflow"

        def __init__(self, path: Path, verify_ok: bool = True):
            self.path = Path(path)
            self.verify_ok = verify_ok

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, member: str) -> bytes:
            if self.path == orig_utoc:
                return raw_asset
            if not self.verify_ok:
                return b"CORRUPT_DATA"
            return self.path.with_suffix(".ucas").read_bytes()

        def chunk_id_hex(self, member: str) -> str:
            return "0123456789abcdef01234567"

    verify_flag = {"ok": True}

    def fake_open_archive(path, kind=None, **kw):
        if kind == "ue_iostore" or Path(path).suffix == ".utoc":
            return FakeIoStore(Path(path), verify_ok=verify_flag["ok"])
        return real_open_archive(path, kind=kind, **kw)

    real_open_archive = archives.open_archive
    monkeypatch.setattr(archives, "open_archive", fake_open_archive)

    def fake_write_patch_iostore(out_utoc, chunks, mount="../../../", toc_version="PerfectHashWithOverflow"):
        out_utoc = Path(out_utoc)
        out_ucas = out_utoc.with_suffix(".ucas")
        _, payload = next(iter(chunks.values()))
        out_utoc.write_bytes(b"UTOC:" + payload)
        out_ucas.write_bytes(payload)
        return {"path": str(out_utoc), "chunks": len(chunks), "mount": mount}

    monkeypatch.setattr(archives, "write_patch_iostore", fake_write_patch_iostore)

    resources = [
        {
            "id": "r_io",
            "path": "MyGame/Content/Paks/pakchunk0-Windows.utoc",
            "member": "MyGame/Content/Data/DT_Test.uasset",
            "container": "ue_iostore",
            "format": "json",
            "install": "patch-iostore",
            "options": {"chunk_id": "0123456789abcdef01234567"},
            "strings": 1,
        }
    ]
    res = gamefolder.create_project("IoStoreTest", "Greek", "el", str(game_dir), resources, "IoStoreTest", {"id": "unreal5"})
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Γεια UE5', status='translated' WHERE source='Hello UE5'")

        # First export succeeds and writes valid .utoc / .ucas / .pak
        info = gamefolder.export(p)
        assert not info["problems"]
        mods = paks / "~mods"
        utoc_out = mods / "Localie_el_P.utoc"
        ucas_out = mods / "Localie_el_P.ucas"
        assert utoc_out.is_file() and ucas_out.is_file()
        valid_utoc_bytes = utoc_out.read_bytes()
        valid_ucas_bytes = ucas_out.read_bytes()

        # Second export fails verification: previously valid .utoc/.ucas MUST NOT be deleted or overwritten
        verify_flag["ok"] = False
        with pytest.raises(RuntimeError, match="did not verify"):
            gamefolder.export(p)
        assert utoc_out.is_file() and utoc_out.read_bytes() == valid_utoc_bytes
        assert ucas_out.is_file() and ucas_out.read_bytes() == valid_ucas_bytes

        # Now test partial GameLocked on .utoc after .ucas was replaced: .ucas must roll back
        verify_flag["ok"] = True
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Νέα μετάφραση', status='translated' WHERE source='Hello UE5'")
        real_replace = os.replace

        def lock_utoc(src, dst, *a, **k):
            if Path(dst) == utoc_out:
                raise PermissionError("utoc locked")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", lock_utoc)
        with pytest.raises(gamefiles.GameLocked):
            gamefolder.export(p)

        assert ucas_out.read_bytes() == valid_ucas_bytes
        assert utoc_out.read_bytes() == valid_utoc_bytes
        assert not ucas_out.with_name(ucas_out.name + ".localie-prev").exists()
        assert not [f for f in mods.iterdir() if ".localie-" in f.name]

        meta = db.get_meta(p.conn, "game_export")
        assert meta["in_progress"] is True
        ucas_key = "MyGame/Content/Paks/~mods/Localie_el_P.ucas"
        utoc_key = "MyGame/Content/Paks/~mods/Localie_el_P.utoc"
        assert meta["files"][ucas_key] == _sha1(valid_ucas_bytes)
        assert meta["files"][utoc_key] == _sha1(valid_utoc_bytes)
        assert ucas_key not in (meta.get("pending") or {})
        assert utoc_key not in (meta.get("pending") or {})

        # Subsequent export after the game closes succeeds cleanly and commits both new hashes
        monkeypatch.setattr(os, "replace", real_replace)
        info2 = gamefolder.export(p)
        assert not info2["problems"]
        assert ucas_out.read_bytes() != valid_ucas_bytes
        assert utoc_out.read_bytes() != valid_utoc_bytes
        meta2 = db.get_meta(p.conn, "game_export")
        assert meta2["in_progress"] is False
        assert meta2["files"][ucas_key] == _sha1(ucas_out.read_bytes())
        assert meta2["files"][utoc_key] == _sha1(utoc_out.read_bytes())

        gamefolder.restore(p)
        assert not utoc_out.exists() and not ucas_out.exists()
    finally:
        p.close()


def test_font_patching_and_unity_catalog_checkpoints_and_restore(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    aa_dir = game_dir / "Game_Data" / "StreamingAssets" / "aa"
    bundle_dir = aa_dir / "StandaloneWindows64"
    fonts_dir = game_dir / "Game_Data" / "Fonts"
    bundle_dir.mkdir(parents=True)
    fonts_dir.mkdir(parents=True)

    bundle_path = bundle_dir / "fonts.bundle"
    bundle_orig = b"ORIG_FONT_BUNDLE"
    bundle_path.write_bytes(bundle_orig)

    extra_json = '[{"m_Crc":123456789}]'
    extra_b64 = base64.b64encode(extra_json.encode("utf-16-le")).decode("ascii")
    cat_orig = json.dumps({"m_InternalIds": ["bundle1"], "m_ExtraDataString": extra_b64}).encode("utf-8")
    cat_path = aa_dir / "catalog.json"
    cat_path.write_bytes(cat_orig)

    loose_font = fonts_dir / "ui.ttf"
    loose_font_orig = b"ORIG_TTF_BYTES"
    loose_font.write_bytes(loose_font_orig)

    text_file = game_dir / "Game_Data" / "strings.json"
    text_file.write_text(json.dumps({"k": "Hello"}), encoding="utf-8")

    class FakeUnityFontArchive:
        def __init__(self, path: Path):
            self.path = Path(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def rebuild(self, out_path, replace, font_patches=None):
            Path(out_path).write_bytes(b"PATCHED_UNITY_BUNDLE")
            return {"replaced": 0}

    monkeypatch.setattr(archives, "open_archive", lambda path, kind=None, **kw: FakeUnityFontArchive(Path(path)))

    resources = [
        {
            "id": "r1",
            "path": "Game_Data/strings.json",
            "format": "json",
            "install": "replace",
            "options": {},
            "strings": 1,
        }
    ]
    res = gamefolder.create_project("UnityFonts", "Greek", "el", str(game_dir), resources, "UnityFonts", {"id": "unity"})
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Γεια', status='translated' WHERE source='Hello'")
        fontfix.save_replacements(
            p,
            {
                "f1": {
                    "install": "unity-font",
                    "path": "Game_Data/StreamingAssets/aa/StandaloneWindows64/fonts.bundle",
                    "path_id": 10,
                    "font_id": "noto-sans-regular",
                },
                "f2": {
                    "install": "replace",
                    "path": "Game_Data/Fonts/ui.ttf",
                    "font_id": "noto-sans-regular",
                },
            },
        )

        real_replace = os.replace

        def lock_loose_font(src, dst, *a, **k):
            if Path(dst) == loose_font:
                raise PermissionError("font locked")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", lock_loose_font)
        with pytest.raises(gamefiles.GameLocked):
            gamefolder.export(p)

        meta = db.get_meta(p.conn, "game_export")
        assert meta["in_progress"] is True
        assert "Game_Data/StreamingAssets/aa/StandaloneWindows64/fonts.bundle" in meta["files"]
        assert "Game_Data/StreamingAssets/aa/catalog.json" in meta["files"]
        assert "Game_Data/Fonts/ui.ttf" not in meta["files"]
        assert bundle_path.read_bytes() == b"PATCHED_UNITY_BUNDLE"
        assert cat_path.read_bytes() != cat_orig
        assert loose_font.read_bytes() == loose_font_orig

        monkeypatch.setattr(os, "replace", real_replace)
        gamefolder.restore(p)
        assert bundle_path.read_bytes() == bundle_orig
        assert cat_path.read_bytes() == cat_orig
        assert loose_font.read_bytes() == loose_font_orig
        assert db.get_meta(p.conn, "game_export") is None
    finally:
        p.close()


def test_refresh_blocks_destructive_overwrite_when_in_progress_and_backward_compat(tmp_path: Path, monkeypatch):
    p, game_dir, a_path, b_path = _make_two_file_replace_project(tmp_path, monkeypatch)
    try:
        a_orig = a_path.read_bytes()
        # Complete an export first
        gamefolder.export(p)
        a_backup = a_path.with_name(a_path.name + gamefolder.BACKUP)
        assert a_backup.read_bytes() == a_orig

        # Mark export incomplete and put unexpected bytes in live a.json
        meta = db.get_meta(p.conn, "game_export")
        meta["in_progress"] = True
        db.set_meta(p.conn, "game_export", meta)
        a_path.write_text(json.dumps({"greet": "Corrupted or untracked"}), encoding="utf-8")

        # refresh() must block destructive backup overwrite when in_progress=True
        ref = gamefolder.refresh(p)
        assert ref["changed"] == []
        assert a_backup.read_bytes() == a_orig

        # Backward compatibility: legacy game_export dict without pending/in_progress keys
        legacy = {k: v for k, v in meta.items() if k not in ("pending", "in_progress")}
        db.set_meta(p.conn, "game_export", legacy)
        patched_bytes = json.dumps({"greet": "Patched by game"}, indent=2).encode("utf-8")
        a_path.write_bytes(patched_bytes)
        ref2 = gamefolder.refresh(p)
        assert "Localization/a.json" in ref2["changed"]
        assert a_backup.read_bytes() == patched_bytes
    finally:
        p.close()


def test_restore_mid_way_gamelocked_persists_progress_and_does_not_truncate(tmp_path: Path, monkeypatch):
    p, game_dir, a_path, b_path = _make_two_file_replace_project(tmp_path, monkeypatch)
    try:
        a_orig = a_path.read_bytes()
        b_orig = b_path.read_bytes()
        gamefolder.export(p)
        b_translated = b_path.read_bytes()

        real_replace = os.replace

        def lock_b(src, dst, *a, **k):
            if Path(dst) == b_path:
                raise PermissionError("b is locked")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", lock_b)
        with pytest.raises(gamefiles.GameLocked):
            gamefolder.restore(p)

        # a.json restored and removed from game_export; b.json untouched (not truncated) and still tracked
        assert a_path.read_bytes() == a_orig
        assert b_path.read_bytes() == b_translated
        assert not b_path.with_name(b_path.name + ".localie-tmp").exists()
        meta = db.get_meta(p.conn, "game_export")
        assert meta is not None
        assert "Localization/a.json" not in meta["files"]
        assert "Localization/b.json" in meta["files"]

        # Second restore completes cleanly and clears game_export
        monkeypatch.setattr(os, "replace", real_replace)
        res = gamefolder.restore(p)
        assert "Localization/b.json" in res["restored"]
        assert b_path.read_bytes() == b_orig
        assert db.get_meta(p.conn, "game_export") is None
    finally:
        p.close()


def test_write_patch_iostore_utoc_permission_error_rolls_back_ucas(tmp_path: Path, monkeypatch):
    from localie import paths
    from localie.archives import iostore

    mods = tmp_path / "MyGame" / "Content" / "Paks" / "~mods"
    mods.mkdir(parents=True)
    utoc_out = mods / "Localie_el_P.utoc"
    ucas_out = mods / "Localie_el_P.ucas"
    utoc_out.write_bytes(b"OLD_UTOC_V1")
    ucas_out.write_bytes(b"OLD_UCAS_V1")

    monkeypatch.setattr(paths, "retoc_exe", lambda: "fake-retoc")

    def fake_run_retoc(retoc: str, args: list[str]) -> str:
        cmd = args[0]
        if cmd == "pack-raw":
            out_path = Path(args[2])
            out_path.write_bytes(b"NEW_UTOC_V2")
            out_path.with_suffix(".ucas").write_bytes(b"NEW_UCAS_V2")
            return ""
        if cmd == "info":
            return "FIoContainerId(0123456789abcdef)"
        if cmd == "verify":
            return "ok"
        raise AssertionError(f"unexpected retoc command: {args}")

    class OkReadbackIoStore:
        def __init__(self, path, game_dir=None, key=None):
            self.path = Path(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, name: str) -> bytes:
            return b"EXPECTED_BYTES"

    monkeypatch.setattr(iostore, "_run_retoc", fake_run_retoc)
    monkeypatch.setattr(iostore, "IoStoreArchive", OkReadbackIoStore)

    real_replace = os.replace

    def lock_utoc(src, dst, *a, **k):
        if Path(dst) == utoc_out:
            raise PermissionError("utoc locked")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", lock_utoc)

    cid = "b7f0e82348757be000000001"
    member = "MyGame/Content/Data/DT_Main.uasset"
    with pytest.raises((PermissionError, gamefiles.GameLocked), match="in use|utoc locked"):
        iostore.write_patch_iostore(utoc_out, {cid: (member, b"EXPECTED_BYTES")})

    # Previous pair must remain intact and no temp/snapshot files may remain
    assert ucas_out.read_bytes() == b"OLD_UCAS_V1"
    assert utoc_out.read_bytes() == b"OLD_UTOC_V1"
    assert sorted(p.name for p in mods.iterdir()) == ["Localie_el_P.ucas", "Localie_el_P.utoc"]

    # First-time write (no prior files) must unlink partial .ucas on .utoc failure
    utoc_out.unlink()
    ucas_out.unlink()
    with pytest.raises((PermissionError, gamefiles.GameLocked), match="in use|utoc locked"):
        iostore.write_patch_iostore(utoc_out, {cid: (member, b"EXPECTED_BYTES")})
    assert list(mods.iterdir()) == []


def test_patch_iostore_export_rolls_back_ucas_on_utoc_lock_and_surfaces_rollback_error(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    paks = game_dir / "MyGame" / "Content" / "Paks"
    paks.mkdir(parents=True)
    orig_utoc = paks / "pakchunk0-Windows.utoc"
    orig_utoc.write_bytes(b"ORIG_UTOC")
    (paks / "pakchunk0-Windows.ucas").write_bytes(b"ORIG_UCAS")
    raw_asset = json.dumps({"k": "Hello UE5"}).encode("utf-8")

    class FakeIoStore:
        mount = "../../../"
        toc_version = "PerfectHashWithOverflow"

        def __init__(self, path: Path):
            self.path = Path(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, member: str) -> bytes:
            if self.path == orig_utoc:
                return raw_asset
            return self.path.with_suffix(".ucas").read_bytes()

        def chunk_id_hex(self, member: str) -> str:
            return "0123456789abcdef01234567"

    real_open_archive = archives.open_archive

    def fake_open_archive(path, kind=None, **kw):
        if kind == "ue_iostore" or Path(path).suffix == ".utoc":
            return FakeIoStore(Path(path))
        return real_open_archive(path, kind=kind, **kw)

    def fake_write_patch_iostore(out_utoc, chunks, mount="../../../", toc_version="PerfectHashWithOverflow"):
        out_utoc = Path(out_utoc)
        out_ucas = out_utoc.with_suffix(".ucas")
        _, payload = next(iter(chunks.values()))
        out_utoc.write_bytes(b"UTOC:" + payload)
        out_ucas.write_bytes(payload)
        return {"path": str(out_utoc), "chunks": len(chunks), "mount": mount}

    monkeypatch.setattr(archives, "open_archive", fake_open_archive)
    monkeypatch.setattr(archives, "write_patch_iostore", fake_write_patch_iostore)

    resources = [
        {
            "id": "r_io",
            "path": "MyGame/Content/Paks/pakchunk0-Windows.utoc",
            "member": "MyGame/Content/Data/DT_Test.uasset",
            "container": "ue_iostore",
            "format": "json",
            "install": "patch-iostore",
            "options": {"chunk_id": "0123456789abcdef01234567"},
            "strings": 1,
        }
    ]
    res = gamefolder.create_project("IoStoreRollback", "Greek", "el", str(game_dir), resources, "IoStoreRollback", {"id": "unreal5"})
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Έκδοση 1', status='translated' WHERE source='Hello UE5'")
        gamefolder.export(p)

        mods = paks / "~mods"
        utoc_out = mods / "Localie_el_P.utoc"
        ucas_out = mods / "Localie_el_P.ucas"
        v1_utoc = utoc_out.read_bytes()
        v1_ucas = ucas_out.read_bytes()

        # Second export hits PermissionError on .utoc: must record both pending keys first, then roll back .ucas
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Έκδοση 2', status='translated' WHERE source='Hello UE5'")

        real_replace = os.replace
        pending_at_ucas_replace = []

        def lock_utoc(src, dst, *a, **k):
            dst_p = Path(dst)
            if dst_p == ucas_out and not str(src).endswith(".prev"):
                pending_at_ucas_replace.append(dict((db.get_meta(p.conn, "game_export") or {}).get("pending") or {}))
            if dst_p == utoc_out:
                raise PermissionError("utoc locked")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", lock_utoc)
        with pytest.raises(gamefiles.GameLocked):
            gamefolder.export(p)

        ucas_key = "MyGame/Content/Paks/~mods/Localie_el_P.ucas"
        utoc_key = "MyGame/Content/Paks/~mods/Localie_el_P.utoc"
        assert len(pending_at_ucas_replace) == 1
        assert set(pending_at_ucas_replace[0]) == {ucas_key, utoc_key}
        assert ucas_out.read_bytes() == v1_ucas
        assert utoc_out.read_bytes() == v1_utoc
        assert not list(mods.glob(f".{ucas_out.name}.*.prev"))
        meta = db.get_meta(p.conn, "game_export")
        assert meta["pending"] == {}
        assert meta["files"][ucas_key] == _sha1(v1_ucas)
        assert meta["files"][utoc_key] == _sha1(v1_utoc)

        # If rollback of .ucas itself hits PermissionError, surface IoStoreRollbackError and keep recovery artifacts
        def lock_utoc_and_rollback(src, dst, *a, **k):
            dst_p = Path(dst)
            if dst_p == utoc_out:
                raise PermissionError("utoc locked")
            if dst_p == ucas_out and str(src).endswith(".prev"):
                raise PermissionError("ucas rollback locked")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", lock_utoc_and_rollback)
        with pytest.raises(archives.IoStoreRollbackError, match="failed to roll back") as rb_exc:
            gamefolder.export(p)

        prev_snaps = list(mods.glob(f".{ucas_out.name}.*.prev"))
        assert len(prev_snaps) == 1 and prev_snaps[0].read_bytes() == v1_ucas
        assert rb_exc.value.prev_path == prev_snaps[0]
        meta_after_fail = db.get_meta(p.conn, "game_export")
        assert set(meta_after_fail["pending"]) == {ucas_key, utoc_key}

        # restore() cleans up all patch-iostore artifacts including exclusive .prev snapshots
        monkeypatch.setattr(os, "replace", real_replace)
        gamefolder.restore(p)
        assert not utoc_out.exists()
        assert not ucas_out.exists()
        assert not prev_snaps[0].exists()
        assert db.get_meta(p.conn, "game_export") is None
    finally:
        p.close()


def test_font_export_retry_promotes_pending_for_unity_and_loose_fonts(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    bundle_dir = game_dir / "Game_Data" / "StreamingAssets"
    fonts_dir = game_dir / "Game_Data" / "Fonts"
    bundle_dir.mkdir(parents=True)
    fonts_dir.mkdir(parents=True)

    bundle_path = bundle_dir / "fonts.bundle"
    bundle_orig = b"ORIG_UNITY_FONT_BUNDLE"
    bundle_path.write_bytes(bundle_orig)

    loose_font = fonts_dir / "ui.ttf"
    loose_font_orig = b"ORIG_LOOSE_TTF"
    loose_font.write_bytes(loose_font_orig)

    text_file = game_dir / "Game_Data" / "strings.json"
    text_file.write_text(json.dumps({"k": "Hello"}), encoding="utf-8")

    class FakeUnityFontArchive:
        def __init__(self, path: Path):
            self.path = Path(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def rebuild(self, out_path, replace, font_patches=None):
            Path(out_path).write_bytes(b"PATCHED_UNITY_BUNDLE_V1")
            return {"replaced": 0}

    monkeypatch.setattr(archives, "open_archive", lambda path, kind=None, **kw: FakeUnityFontArchive(Path(path)))

    resources = [
        {
            "id": "r1",
            "path": "Game_Data/strings.json",
            "format": "json",
            "install": "replace",
            "options": {},
            "strings": 1,
        }
    ]
    res = gamefolder.create_project("FontPendingRetry", "Greek", "el", str(game_dir), resources, "FontPendingRetry", {"id": "unity"})
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Γεια', status='translated' WHERE source='Hello'")
        unity_rel = "Game_Data/StreamingAssets/fonts.bundle"
        loose_rel = "Game_Data/Fonts/ui.ttf"
        fontfix.save_replacements(
            p,
            {
                "f_unity": {
                    "install": "unity-font",
                    "path": unity_rel,
                    "path_id": 10,
                    "font_id": "noto-sans-regular",
                    "sha1": _sha1(bundle_orig),
                },
                "f_loose": {
                    "install": "replace",
                    "path": loose_rel,
                    "font_id": "noto-sans-regular",
                    "sha1": _sha1(loose_font_orig),
                },
            },
        )

        # Simulate interrupted export where both fonts were replaced on disk but only recorded in pending
        bundle_path.with_name(bundle_path.name + gamefolder.BACKUP).write_bytes(bundle_orig)
        bundle_path.write_bytes(b"PATCHED_UNITY_BUNDLE_V1")
        loose_font.with_name(loose_font.name + gamefolder.BACKUP).write_bytes(loose_font_orig)
        loose_font.write_bytes(fontfix.font_bytes("noto-sans-regular"))
        db.set_meta(
            p.conn,
            "game_export",
            {
                "at": db.now(),
                "reason": "manual",
                "counts": {},
                "files": {},
                "pending": {
                    unity_rel: _sha1(bundle_path.read_bytes()),
                    loose_rel: _sha1(loose_font.read_bytes()),
                },
                "in_progress": True,
                "problems": [],
                "not_stored": [],
                "fonts_applied": 0,
            },
        )

        info = gamefolder.export(p)
        assert not info["problems"]
        assert info["in_progress"] is False
        assert info["pending"] == {}
        assert info["files"][unity_rel] == _sha1(bundle_path.read_bytes())
        assert info["files"][loose_rel] == _sha1(loose_font.read_bytes())
        assert info["fonts_applied"] == 2
    finally:
        p.close()


def test_refresh_updates_archive_sha1_when_non_localization_member_changes(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True)
    arc = game_dir / "data.zip"
    with zipfile.ZipFile(arc, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("loc/a.json", json.dumps({"greet": "Hello archive"}))
        z.writestr("loc/b.json", json.dumps({"bye": "Bye archive"}))
        z.writestr("assets/texture.bin", b"TEXTURE_V1")

    resources = [
        {
            "id": "r1",
            "path": "data.zip",
            "member": "loc/a.json",
            "container": "zip",
            "format": "json",
            "install": "archive",
            "options": {},
            "strings": 1,
        },
        {
            "id": "r2",
            "path": "data.zip",
            "member": "loc/b.json",
            "container": "zip",
            "format": "json",
            "install": "archive",
            "options": {},
            "strings": 1,
        },
    ]
    res = gamefolder.create_project("ZipPatch", "Greek", "el", str(game_dir), resources, "ZipPatch", {"id": "custom"})
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Γεια αρχείο', status='translated' WHERE source='Hello archive'")
            p.conn.execute("UPDATE units SET target='Αντίο αρχείο', status='translated' WHERE source='Bye archive'")

        # Initial export succeeds
        info1 = gamefolder.export(p)
        assert not info1["problems"]
        assert "data.zip" in info1["files"]

        # Game patch modifies ONLY a non-localization member inside data.zip
        with zipfile.ZipFile(arc, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("loc/a.json", json.dumps({"greet": "Hello archive"}))
            z.writestr("loc/b.json", json.dumps({"bye": "Bye archive"}))
            z.writestr("assets/texture.bin", b"TEXTURE_V2_PATCHED")
        patched_zip_sha1 = _sha1(arc.read_bytes())

        from localie.adapters import generic

        facts_calls = 0
        real_archive_facts = generic._archive_facts

        def counting_archive_facts(gd, r):
            nonlocal facts_calls
            facts_calls += 1
            return real_archive_facts(gd, r)

        monkeypatch.setattr(generic, "_archive_facts", counting_archive_facts)

        ref = gamefolder.refresh(p)
        assert ref["changed"] == []
        assert facts_calls == 1
        assert arc.with_name(arc.name + gamefolder.BACKUP).read_bytes() == arc.read_bytes()

        # Both resources in manifest.json must have updated archive sha1 and stale checkpoint entry cleared
        saved_man = json.loads(p.adapter.manifest_path.read_text(encoding="utf-8"))
        for r in saved_man["resources"]:
            assert r["archive"]["sha1"] == patched_zip_sha1
        meta_after_refresh = db.get_meta(p.conn, "game_export")
        assert "data.zip" not in (meta_after_refresh or {}).get("files", {})

        # Subsequent export succeeds cleanly with zero problems and preserves the patched texture
        info2 = gamefolder.export(p)
        assert not info2["problems"]
        with zipfile.ZipFile(arc, "r") as z:
            assert z.read("assets/texture.bin") == b"TEXTURE_V2_PATCHED"
            assert "Γεια αρχείο" in z.read("loc/a.json").decode("utf-8")
    finally:
        p.close()


def test_refresh_ue_iostore_passes_game_dir_and_updates_archive_and_chunk_id(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    paks = game_dir / "MyGame" / "Content" / "Paks"
    paks.mkdir(parents=True)
    orig_utoc = paks / "pakchunk0-Windows.utoc"
    orig_utoc.write_bytes(b"IOSTORE_UTOC_V1")
    (paks / "pakchunk0-Windows.ucas").write_bytes(b"IOSTORE_UCAS_V1")

    state = {
        "payload": json.dumps({"k": "Hello UE5"}).encode("utf-8"),
        "chunk_id": "111111111111111111111111",
        "toc_version": "PerfectHash",
        "seen_game_dirs": [],
    }

    class FakeIoStore:
        mount = "../../../"

        def __init__(self, path: Path, game_dir=None):
            self.path = Path(path)
            self.toc_version = state["toc_version"]
            state["seen_game_dirs"].append(game_dir)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, member: str) -> bytes:
            return state["payload"]

        def chunk_id_hex(self, member: str) -> str:
            return state["chunk_id"]

    real_open_archive = archives.open_archive

    def fake_open_archive(path, kind=None, **kw):
        if kind == "ue_iostore" or Path(path).suffix == ".utoc":
            return FakeIoStore(Path(path), game_dir=kw.get("game_dir"))
        return real_open_archive(path, kind=kind, **kw)

    monkeypatch.setattr(archives, "open_archive", fake_open_archive)

    resources = [
        {
            "id": "r_io",
            "path": "MyGame/Content/Paks/pakchunk0-Windows.utoc",
            "member": "MyGame/Content/Data/DT_Test.uasset",
            "container": "ue_iostore",
            "format": "json",
            "install": "patch-iostore",
            "options": {},
            "strings": 1,
        }
    ]
    res = gamefolder.create_project("IoStoreRefresh", "Greek", "el", str(game_dir), resources, "IoStoreRefresh", {"id": "unreal5"})
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        # Patch container bytes, chunk_id, and toc_version while keeping localization payload unchanged
        orig_utoc.write_bytes(b"IOSTORE_UTOC_V2_PATCHED")
        state["chunk_id"] = "222222222222222222222222"
        state["toc_version"] = "PerfectHashWithOverflow"
        state["seen_game_dirs"].clear()

        ref = gamefolder.refresh(p)
        assert ref["changed"] == []
        assert state["seen_game_dirs"] and all(gd == game_dir for gd in state["seen_game_dirs"])

        saved_man = json.loads(p.adapter.manifest_path.read_text(encoding="utf-8"))
        r = saved_man["resources"][0]
        assert r["options"]["chunk_id"] == "222222222222222222222222"
        assert r["archive"]["sha1"] == _sha1(b"IOSTORE_UTOC_V2_PATCHED")
        assert r["archive"]["toc_version"] == "PerfectHashWithOverflow"
    finally:
        p.close()


def test_refresh_ue_iostore_dry_run_passes_game_dir_without_mutating_manifest(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    paks = game_dir / "MyGame" / "Content" / "Paks"
    paks.mkdir(parents=True)
    orig_utoc = paks / "pakchunk0-Windows.utoc"
    orig_utoc.write_bytes(b"IOSTORE_UTOC_V1")
    (paks / "pakchunk0-Windows.ucas").write_bytes(b"IOSTORE_UCAS_V1")

    state = {
        "payload": json.dumps({"k": "Hello UE5"}).encode("utf-8"),
        "chunk_id": "111111111111111111111111",
        "toc_version": "PerfectHash",
        "seen_game_dirs": [],
    }

    class FakeIoStore:
        mount = "../../../"

        def __init__(self, path: Path, game_dir=None):
            self.path = Path(path)
            self.toc_version = state["toc_version"]
            state["seen_game_dirs"].append(game_dir)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, member: str) -> bytes:
            return state["payload"]

        def chunk_id_hex(self, member: str) -> str:
            return state["chunk_id"]

    real_open_archive = archives.open_archive

    def fake_open_archive(path, kind=None, **kw):
        if kind == "ue_iostore" or Path(path).suffix == ".utoc":
            return FakeIoStore(Path(path), game_dir=kw.get("game_dir"))
        return real_open_archive(path, kind=kind, **kw)

    monkeypatch.setattr(archives, "open_archive", fake_open_archive)

    resources = [
        {
            "id": "r_io",
            "path": "MyGame/Content/Paks/pakchunk0-Windows.utoc",
            "member": "MyGame/Content/Data/DT_Test.uasset",
            "container": "ue_iostore",
            "format": "json",
            "install": "patch-iostore",
            "options": {},
            "strings": 1,
        }
    ]
    res = gamefolder.create_project("IoStoreDryRun", "Greek", "el", str(game_dir), resources, "IoStoreDryRun", {"id": "unreal5"})
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        manifest_before = p.adapter.manifest_path.read_text(encoding="utf-8")
        orig_file = p.adapter.manifest_path.parent / p.adapter.manifest["resources"][0]["original"]
        orig_bytes_before = orig_file.read_bytes()

        # Update container metadata AND localization payload, then run dry_run=True
        orig_utoc.write_bytes(b"IOSTORE_UTOC_V2_PATCHED")
        state["payload"] = json.dumps({"k": "Hello UE5 Updated"}).encode("utf-8")
        state["chunk_id"] = "222222222222222222222222"
        state["toc_version"] = "PerfectHashWithOverflow"
        state["seen_game_dirs"].clear()

        preview = gamefolder.refresh(p, dry_run=True)
        assert preview["dry_run"] is True
        assert preview["changed"] == ["MyGame/Content/Data/DT_Test.uasset"]
        assert state["seen_game_dirs"] and all(gd == game_dir for gd in state["seen_game_dirs"])

        # manifest.json, cached original, and in-memory manifest metadata must remain untouched
        assert p.adapter.manifest_path.read_text(encoding="utf-8") == manifest_before
        assert orig_file.read_bytes() == orig_bytes_before
        assert p.adapter.manifest["resources"][0]["options"]["chunk_id"] == "111111111111111111111111"
        assert p.adapter.manifest["resources"][0]["archive"]["toc_version"] == "PerfectHash"
    finally:
        p.close()


def test_patch_iostore_rollback_error_persists_pending_in_export_file_state_on_reload(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    paks = game_dir / "MyGame" / "Content" / "Paks"
    paks.mkdir(parents=True)
    orig_utoc = paks / "pakchunk0-Windows.utoc"
    orig_utoc.write_bytes(b"ORIG_UTOC")
    (paks / "pakchunk0-Windows.ucas").write_bytes(b"ORIG_UCAS")

    chunk_id = "abcdef0123456789abcdef01"
    orig_payload = json.dumps({"k": "Hello UE5"}).encode("utf-8")

    class FakeIoStore:
        mount = "../../../"
        toc_version = "PerfectHashWithOverflow"

        def __init__(self, path: Path):
            self.path = Path(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, member: str) -> bytes:
            raw = self.path.read_bytes()
            if raw.startswith(b"FAKE_UTOC:"):
                return raw[len(b"FAKE_UTOC:"):]
            return orig_payload

        def chunk_id_hex(self, member: str) -> str:
            return chunk_id

    def fake_write_patch_iostore(out_utoc, chunks, mount="../../../", toc_version="PerfectHashWithOverflow"):
        out_utoc = Path(out_utoc)
        _, data = next(iter(chunks.values()))
        out_utoc.with_suffix(".ucas").write_bytes(b"FAKE_UCAS:" + data)
        out_utoc.write_bytes(b"FAKE_UTOC:" + data)

    real_open_archive = archives.open_archive

    def fake_open_archive(path, kind=None, **kw):
        if kind == "ue_iostore" or Path(path).suffix == ".utoc":
            return FakeIoStore(Path(path))
        return real_open_archive(path, kind=kind, **kw)

    monkeypatch.setattr(archives, "open_archive", fake_open_archive)
    monkeypatch.setattr(archives, "write_patch_iostore", fake_write_patch_iostore)

    resources = [
        {
            "id": "r_io",
            "path": "MyGame/Content/Paks/pakchunk0-Windows.utoc",
            "member": "MyGame/Content/Data/DT_Test.uasset",
            "container": "ue_iostore",
            "format": "json",
            "install": "patch-iostore",
            "options": {"chunk_id": chunk_id},
            "strings": 1,
        }
    ]
    res = gamefolder.create_project("IoStoreReload", "Greek", "el", str(game_dir), resources, "IoStoreReload", {"id": "unreal5"})
    project_dir = tmp_path / "projects" / res["slug"]
    p = Project(project_dir)
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Γεια v1', status='translated' WHERE source='Hello UE5'")
        gamefolder.export(p)

        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Γεια v2', status='translated' WHERE source='Hello UE5'")

        ucas_out = paks / "~mods" / "Localie_el_P.ucas"
        utoc_out = paks / "~mods" / "Localie_el_P.utoc"
        ucas_key = "MyGame/Content/Paks/~mods/Localie_el_P.ucas"
        utoc_key = "MyGame/Content/Paks/~mods/Localie_el_P.utoc"

        real_replace = os.replace

        def lock_utoc_and_rollback(src, dst, *a, **k):
            dst_p = Path(dst)
            if dst_p == utoc_out:
                raise PermissionError("utoc locked")
            if dst_p == ucas_out and str(src).endswith(".localie-prev"):
                raise PermissionError("ucas rollback locked")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", lock_utoc_and_rollback)
        with pytest.raises(archives.IoStoreRollbackError):
            gamefolder.export(p)
        monkeypatch.setattr(os, "replace", real_replace)
    finally:
        p.close()

    # Close pooled connections and reload from SQLite on a fresh connection
    db.close_pool(project_dir / "localie.db")
    p2 = Project(project_dir)
    try:
        files_state, pending_state = db.get_export_file_state(p2.conn)
        assert set(pending_state) == {ucas_key, utoc_key}
        assert set(files_state) >= {ucas_key, utoc_key}
        reloaded = db.get_meta(p2.conn, "game_export")
        assert reloaded["in_progress"] is True
        assert set(reloaded["pending"]) == {ucas_key, utoc_key}
    finally:
        p2.close()
        db.close_pool(project_dir / "localie.db")


