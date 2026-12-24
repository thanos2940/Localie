"""Tests for per-project game-file locking, delete-wait restore, and transactional IoStore swaps."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from localie import archives, paths
from localie.archives import iostore
from localie.core import db, gamefiles, gamefolder
from localie.core.project import Project
from localie.server import app as server_app
from localie.server import runner as runner_mod


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _make_generic_project(tmp_path: Path, monkeypatch, name: str = "LockTest") -> tuple[Project, Path, Path]:
    projects_dir = tmp_path / "projects"
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server_app, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    loc = game_dir / "Localization"
    loc.mkdir(parents=True)
    a_path = loc / "a.json"
    a_path.write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")

    resources = [
        {
            "id": "r1",
            "path": "Localization/a.json",
            "format": "json",
            "install": "replace",
            "options": {},
            "strings": 1,
        }
    ]
    res = gamefolder.create_project(name, "Greek", "el", str(game_dir), resources, name, {"id": "generic"})
    p = Project(projects_dir / res["slug"])
    with db.Tx(p.conn):
        p.conn.execute("UPDATE units SET target='Γεια σου κόσμε', status='translated' WHERE source='Hello world'")
    return p, game_dir, a_path


def test_restore_refresh_and_export_fail_fast_while_export_holds_lock(tmp_path: Path, monkeypatch):
    p, game_dir, a_path = _make_generic_project(tmp_path, monkeypatch, "BusyExport")
    entered = threading.Event()
    release = threading.Event()
    real_export = gamefolder.export

    def blocking_export(proj, *args, **kwargs):
        entered.set()
        assert release.wait(timeout=5.0)
        return real_export(proj, *args, **kwargs)

    monkeypatch.setattr(gamefolder, "export", blocking_export)

    errors: list[BaseException] = []
    result_box: list[dict] = []

    def run_export():
        proj = Project(p.folder)
        try:
            result_box.append(gamefiles.export_to_game(proj))
        except BaseException as exc:
            errors.append(exc)
        finally:
            proj.close()

    t = threading.Thread(target=run_export)
    t.start()
    try:
        assert entered.wait(timeout=5.0)
        orig_bytes = a_path.read_bytes()

        with pytest.raises(gamefiles.GameBusy):
            gamefiles.restore_original(p)
        with pytest.raises(gamefiles.GameBusy):
            gamefolder.refresh(p)
        with pytest.raises(gamefiles.GameBusy):
            gamefiles.export_to_game(p)

        # HTTP restore endpoint maps GameBusy to HTTP 400 (USER_ERRORS), not HTTP 500
        with TestClient(server_app.app, base_url="http://127.0.0.1", raise_server_exceptions=False) as client:
            resp = client.post(
                f"/api/p/{p.slug}/game/restore",
                headers={"x-localie-token": server_app.API_TOKEN},
            )
        assert resp.status_code == 400
        assert "already running" in resp.json()["error"].lower()
        assert a_path.read_bytes() == orig_bytes
    finally:
        release.set()
        t.join(timeout=5.0)
        p.close()
        db.close_all_pools()

    assert not errors
    assert len(result_box) == 1
    assert json.loads(a_path.read_text(encoding="utf-8"))["k1"] == "Γεια σου κόσμε"


def test_export_fails_fast_while_refresh_holds_lock(tmp_path: Path, monkeypatch):
    p, game_dir, a_path = _make_generic_project(tmp_path, monkeypatch, "BusyRefresh")
    entered = threading.Event()
    release = threading.Event()

    def slow_progress(msg: str) -> None:
        entered.set()
        assert release.wait(timeout=5.0)

    errors: list[BaseException] = []

    def run_refresh():
        proj = Project(p.folder)
        try:
            gamefolder.refresh(proj, progress=slow_progress)
        except BaseException as exc:
            errors.append(exc)
        finally:
            proj.close()

    t = threading.Thread(target=run_refresh)
    t.start()
    try:
        assert entered.wait(timeout=5.0)
        with pytest.raises(gamefiles.GameBusy):
            gamefiles.export_to_game(p)
        with pytest.raises(gamefiles.GameBusy):
            gamefiles.restore_original(p)
    finally:
        release.set()
        t.join(timeout=5.0)
        p.close()
        db.close_all_pools()

    assert not errors


def test_siblings_sharing_game_dir_share_lock_and_serialize_exports(tmp_path: Path, monkeypatch):
    p_el, game_dir, _a_path = _make_generic_project(tmp_path, monkeypatch, "SharedLock Greek")
    res_fr = gamefolder.create_project(
        "SharedLock French",
        "French",
        "fr",
        str(game_dir) + os.sep,
        [{
            "id": "r1",
            "path": "Localization/a.json",
            "format": "json",
            "install": "replace",
            "options": {},
            "strings": 1,
        }],
        "SharedLock",
        {"id": "generic"},
    )
    p_fr = Project(p_el.folder.parent / res_fr["slug"])
    try:
        # Siblings sharing one normalized game_dir receive the exact same threading.Lock instance
        assert gamefiles._lock(p_el) is gamefiles._lock(p_fr)

        # Fallback to project.slug when game_dir is empty
        p_el.settings["game_dir"] = ""
        p_fr.settings["game_dir"] = ""
        assert gamefiles._lock(p_el) is not gamefiles._lock(p_fr)
        p_el.settings["game_dir"] = str(game_dir)
        p_fr.settings["game_dir"] = str(game_dir)

        entered = threading.Event()
        release = threading.Event()
        real_export = gamefolder.export

        def blocking_export(proj, *args, **kwargs):
            entered.set()
            assert release.wait(timeout=5.0)
            return real_export(proj, *args, **kwargs)

        monkeypatch.setattr(gamefolder, "export", blocking_export)

        errors: list[BaseException] = []

        def run_el_export():
            proj = Project(p_el.folder)
            try:
                gamefiles.export_to_game(proj)
            except BaseException as exc:
                errors.append(exc)
            finally:
                proj.close()

        t = threading.Thread(target=run_el_export)
        t.start()
        try:
            assert entered.wait(timeout=5.0)
            with pytest.raises(gamefiles.GameBusy):
                gamefiles.export_to_game(p_fr)
            with pytest.raises(gamefiles.GameBusy):
                gamefolder.refresh(p_fr)
            with pytest.raises(gamefiles.GameBusy):
                gamefiles.restore_original(p_fr)
        finally:
            release.set()
            t.join(timeout=5.0)

        assert not errors
    finally:
        p_el.close()
        p_fr.close()
        db.close_all_pools()


def test_delete_one_project_stops_runner_waits_for_lock_and_restores(tmp_path: Path, monkeypatch):
    p, game_dir, a_path = _make_generic_project(tmp_path, monkeypatch, "DeleteWait")
    orig_bytes = a_path.read_bytes()
    slug = p.slug
    folder = p.folder
    try:
        # Initial export creates .localie-original backup and writes translation
        gamefiles.export_to_game(p)
        assert a_path.read_bytes() != orig_bytes

        # Register a runner for this project to verify runner.drop stops it before restore
        r = runner_mod.get(folder)
        stopped_flag = {"called": False}
        real_stop = r.stop

        def track_stop(*args, **kwargs):
            stopped_flag["called"] = True
            return real_stop(*args, **kwargs)

        monkeypatch.setattr(r, "stop", track_stop)
        monkeypatch.setattr(r, "running", lambda: True)

        # Simulate an active auto-export holding gamefiles._lock(p)
        lock = gamefiles._lock(p)
        p.close()
        assert lock.acquire(blocking=False)
        released_at = {"t": 0.0}

        def release_later():
            time.sleep(0.15)
            released_at["t"] = time.monotonic()
            lock.release()

        holder = threading.Thread(target=release_later)
        holder.start()
        try:
            res = server_app.delete_one_project(slug, restore=True)
            done_at = time.monotonic()
        finally:
            holder.join(timeout=5.0)

        assert res["ok"] is True
        assert res["deleted"] == slug
        assert res["restored"] is not None
        assert "Localization/a.json" in res["restored"]["restored"]
        assert stopped_flag["called"] is True
        assert done_at >= released_at["t"]
        assert a_path.read_bytes() == orig_bytes
        assert not folder.exists()
    finally:
        p.close()
        runner_mod.drop(slug)
        db.close_all_pools()


def _setup_fake_retoc(monkeypatch):
    monkeypatch.setattr(paths, "retoc_exe", lambda: "fake-retoc")

    def fake_run_retoc(retoc: str, args: list[str]) -> str:
        cmd = args[0]
        if cmd == "pack-raw":
            out_path = Path(args[2])
            out_path.write_bytes(b"NEW_UTOC_PAYLOAD")
            out_path.with_suffix(".ucas").write_bytes(b"NEW_UCAS_PAYLOAD")
            return ""
        if cmd == "info":
            return "FIoContainerId(0123456789abcdef)"
        if cmd == "verify":
            return "ok"
        raise AssertionError(f"unexpected retoc command: {args}")

    class GoodReadbackIoStore:
        def __init__(self, path, game_dir=None, key=None):
            self.path = Path(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, name: str) -> bytes:
            return b"EXPECTED_BYTES"

    monkeypatch.setattr(iostore, "_run_retoc", fake_run_retoc)
    monkeypatch.setattr(iostore, "IoStoreArchive", GoodReadbackIoStore)


@pytest.mark.parametrize("fail_hardlink", [False, True])
def test_write_patch_iostore_rolls_back_existing_ucas_on_utoc_permission_error(
    tmp_path: Path, monkeypatch, fail_hardlink: bool
):
    _setup_fake_retoc(monkeypatch)
    mods = tmp_path / "MyGame" / "Content" / "Paks" / "~mods"
    mods.mkdir(parents=True)
    utoc_out = mods / "Localie_el_P.utoc"
    ucas_out = mods / "Localie_el_P.ucas"
    utoc_out.write_bytes(b"PRIOR_UTOC")
    ucas_out.write_bytes(b"PRIOR_UCAS")

    if fail_hardlink:
        def no_link(src, dst):
            raise OSError("hard links unsupported")

        monkeypatch.setattr(os, "link", no_link)

    real_replace = os.replace

    def lock_utoc(src, dst, *a, **k):
        if Path(dst) == utoc_out:
            raise PermissionError("utoc locked")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", lock_utoc)

    cid = "b7f0e82348757be000000001"
    with pytest.raises(gamefiles.GameLocked):
        iostore.write_patch_iostore(utoc_out, {cid: ("MyGame/Content/Data/DT.uasset", b"EXPECTED_BYTES")})

    assert ucas_out.read_bytes() == b"PRIOR_UCAS"
    assert utoc_out.read_bytes() == b"PRIOR_UTOC"
    assert not [f for f in mods.iterdir() if ".localie-" in f.name]


def test_write_patch_iostore_unlinks_new_ucas_on_utoc_permission_error(tmp_path: Path, monkeypatch):
    _setup_fake_retoc(monkeypatch)
    mods = tmp_path / "MyGame" / "Content" / "Paks" / "~mods"
    mods.mkdir(parents=True)
    utoc_out = mods / "Localie_el_P.utoc"
    ucas_out = mods / "Localie_el_P.ucas"

    real_replace = os.replace

    def lock_utoc(src, dst, *a, **k):
        if Path(dst) == utoc_out:
            raise PermissionError("utoc locked")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", lock_utoc)

    cid = "b7f0e82348757be000000001"
    with pytest.raises(gamefiles.GameLocked):
        iostore.write_patch_iostore(utoc_out, {cid: ("MyGame/Content/Data/DT.uasset", b"EXPECTED_BYTES")})

    assert not ucas_out.exists()
    assert not utoc_out.exists()
    assert not [f for f in mods.iterdir() if ".localie-" in f.name]


def test_gamefolder_first_iostore_export_unlinks_new_ucas_and_keeps_checkpoint_uncommitted(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "game"
    paks = game_dir / "MyGame" / "Content" / "Paks"
    paks.mkdir(parents=True)
    (paks / "pakchunk0-Windows.utoc").write_bytes(b"ORIG_UTOC")
    (paks / "pakchunk0-Windows.ucas").write_bytes(b"ORIG_UCAS")

    initial_payload = json.dumps({"msg": "Hello UE5"}).encode("utf-8")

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
            if self.path.name == "pakchunk0-Windows.utoc":
                return initial_payload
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
    res = gamefolder.create_project("IoStoreFirst", "Greek", "el", str(game_dir), resources, "IoStoreFirst", {"id": "unreal5"})
    p = Project(tmp_path / "projects" / res["slug"])
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Γεια UE5', status='translated' WHERE source='Hello UE5'")

        mods = paks / "~mods"
        utoc_out = mods / "Localie_el_P.utoc"
        ucas_out = mods / "Localie_el_P.ucas"
        ucas_key = "MyGame/Content/Paks/~mods/Localie_el_P.ucas"
        utoc_key = "MyGame/Content/Paks/~mods/Localie_el_P.utoc"

        real_replace = os.replace

        def lock_utoc(src, dst, *a, **k):
            if Path(dst) == utoc_out:
                raise PermissionError("utoc locked on first export")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", lock_utoc)
        with pytest.raises(gamefiles.GameLocked):
            gamefolder.export(p)

        assert not ucas_out.exists()
        assert not utoc_out.exists()
        assert not [f for f in mods.iterdir() if ".localie-" in f.name]

        meta = db.get_meta(p.conn, "game_export")
        assert meta["in_progress"] is True
        assert ucas_key not in (meta.get("files") or {})
        assert utoc_key not in (meta.get("files") or {})
        assert ucas_key not in (meta.get("pending") or {})
        assert utoc_key not in (meta.get("pending") or {})

        # Retry after game closes succeeds cleanly and commits both hashes
        monkeypatch.setattr(os, "replace", real_replace)
        info = gamefolder.export(p)
        assert not info["problems"]
        assert ucas_out.is_file() and utoc_out.is_file()
        meta2 = db.get_meta(p.conn, "game_export")
        assert meta2["in_progress"] is False
        assert meta2["files"][ucas_key] == _sha1(ucas_out.read_bytes())
        assert meta2["files"][utoc_key] == _sha1(utoc_out.read_bytes())
    finally:
        p.close()
        db.close_all_pools()
