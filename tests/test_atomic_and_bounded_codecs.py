"""Regression tests for shared atomic file helpers, symlink defense, and bounded decompression."""
from __future__ import annotations

import gzip
import io
import json
import lzma
import os
import pickle
import struct
import sys
import types
import zipfile
import zlib
from pathlib import Path

import lz4.block
import lz4.frame
import pytest
import zstandard
from starlette.testclient import TestClient

from localie import paths
from localie.archives import (
    ArchiveCorruptError,
    Ba2Archive,
    BsaArchive,
    IoStoreArchive,
    RenpyArchive,
    TotalWarPack,
    UnrealPak,
    ZipArchive,
    base as archive_base,
    iostore,
)
from localie.archives.base import (
    gzip_decompress,
    inflate,
    lz4_block_decompress,
    lz4_frame_decompress,
    lzma1_decompress,
    zstd_decompress,
)
from localie.archives.uepak import PakEntry
from localie.core import atomic, db, gamefiles, gamefolder, tasks
from localie.core.project import Project
from localie.server import app as server_app
from localie.server import runner as runner_mod

from .test_archive_safety import _build_ba2, _build_bsa, _build_iostore_dir, _build_utoc


# ================================================================================================
# 1. Shared atomic helpers & symlink defense
# ================================================================================================

def test_atomic_helpers_use_exclusive_sibling_and_preserve_on_failure(tmp_path: Path, monkeypatch):
    dst = tmp_path / "data.txt"
    dst.write_text("original", encoding="utf-8")

    seen_replace: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def track_replace(src, target, *a, **k):
        seen_replace.append((Path(src), Path(target)))
        return real_replace(src, target, *a, **k)

    monkeypatch.setattr(os, "replace", track_replace)
    atomic.atomic_write_text(dst, "updated")
    assert dst.read_text(encoding="utf-8") == "updated"
    assert len(seen_replace) == 1
    src_p, dst_p = seen_replace[0]
    assert dst_p == dst
    assert src_p.parent == dst.parent
    assert src_p.name != f"{dst.name}.localie-tmp"
    assert src_p.name.startswith(f".{dst.name}.") and src_p.name.endswith(".tmp")
    assert not list(tmp_path.glob(f".{dst.name}.*.tmp"))

    # Mid-stream failure during os.replace leaves original intact and removes temp file
    def fail_replace(src, target, *a, **k):
        raise OSError("simulated crash")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated crash"):
        atomic.atomic_write_text(dst, "corrupted-partial")
    assert dst.read_text(encoding="utf-8") == "updated"
    assert not list(tmp_path.glob(f".{dst.name}.*.tmp"))

    # PermissionError maps to GameLocked when requested
    def lock_replace(src, target, *a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr(os, "replace", lock_replace)
    with pytest.raises(gamefiles.GameLocked, match="custom lock"):
        atomic.atomic_write_bytes(
            dst, b"new", on_permission_error=gamefiles.GameLocked, locked_msg="custom lock"
        )
    assert dst.read_text(encoding="utf-8") == "updated"
    assert not list(tmp_path.glob(f".{dst.name}.*.tmp"))


def test_staged_file_cleans_up_on_error_and_replaces_when_requested(tmp_path: Path):
    dst = tmp_path / "archive.pak"
    dst.write_bytes(b"old")

    with pytest.raises(RuntimeError, match="build failed"):
        with atomic.staged_file(dst, suffix=".build", replace=True) as tmp:
            assert tmp.parent == dst.parent
            assert tmp.name != f"{dst.name}.localie-build"
            tmp.write_bytes(b"partial")
            raise RuntimeError("build failed")

    assert dst.read_bytes() == b"old"
    assert not list(tmp_path.glob(f".{dst.name}.*.build"))

    with atomic.staged_file(dst, suffix=".build", replace=True) as tmp:
        tmp.write_bytes(b"verified")
    assert dst.read_bytes() == b"verified"
    assert not list(tmp_path.glob(f".{dst.name}.*.build"))


def test_atomic_helpers_and_exports_defend_against_symlinks(tmp_path: Path):
    victim = tmp_path / "victim.txt"
    victim.write_text("DO NOT TOUCH", encoding="utf-8")

    # 1. Direct symlink destination is rejected
    sym_dst = tmp_path / "target.txt"
    sym_dst.symlink_to(victim)
    with pytest.raises(ValueError, match="symlink"):
        atomic.atomic_write_text(sym_dst, "overwritten")
    with pytest.raises(ValueError, match="symlink"):
        atomic.atomic_write_bytes(sym_dst, b"overwritten")
    src = tmp_path / "src.txt"
    src.write_bytes(b"source-bytes")
    with pytest.raises(ValueError, match="symlink"):
        gamefiles.atomic_copy(src, sym_dst)
    with pytest.raises(ValueError, match="symlink"):
        with atomic.staged_file(sym_dst):
            pass
    assert victim.read_text(encoding="utf-8") == "DO NOT TOUCH"

    # 2. Pre-existing symlinks with legacy predictable sibling names are NEVER followed or clobbered
    real_dst = tmp_path / "game.pak"
    real_dst.write_bytes(b"initial")
    for legacy_suffix in (".localie-tmp", ".localie-build", ".localie-prev"):
        (tmp_path / f"{real_dst.name}{legacy_suffix}").symlink_to(victim)

    gamefiles.atomic_copy(src, real_dst)
    assert real_dst.read_bytes() == b"source-bytes"
    assert victim.read_text(encoding="utf-8") == "DO NOT TOUCH"

    gamefolder._atomic_write(real_dst, b"atomic-bytes")
    assert real_dst.read_bytes() == b"atomic-bytes"
    assert victim.read_text(encoding="utf-8") == "DO NOT TOUCH"

    # _write_pak_atomic ignores legacy .localie-tmp symlink
    pak_out = tmp_path / "Localie_el_P.pak"
    (tmp_path / f"{pak_out.name}.localie-tmp").symlink_to(victim)
    gamefolder._write_pak_atomic(pak_out, {"Game/Content/a.txt": b"hello"}, "../../../", 8)
    assert pak_out.is_file()
    assert victim.read_text(encoding="utf-8") == "DO NOT TOUCH"


def test_iostore_replace_and_write_defend_against_symlinks_and_use_exclusive_prev(tmp_path: Path, monkeypatch):
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"SENTINEL")

    mods = tmp_path / "mods"
    mods.mkdir()
    utoc_out = mods / "Localie_el_P.utoc"
    ucas_out = mods / "Localie_el_P.ucas"
    utoc_out.write_bytes(b"OLD_UTOC")
    ucas_out.write_bytes(b"OLD_UCAS")

    # Pre-plant legacy symlinks in mods dir
    (mods / f"{utoc_out.name}.localie-tmp").symlink_to(victim)
    (mods / f"{ucas_out.name}.localie-tmp").symlink_to(victim)
    (mods / f"{ucas_out.name}.localie-prev").symlink_to(victim)

    # Setup fake retoc for write_patch_iostore
    monkeypatch.setattr(paths, "retoc_exe", lambda: "fake-retoc")

    def fake_run_retoc(_retoc, args):
        if args[0] == "pack-raw":
            p = Path(args[2])
            p.write_bytes(b"NEW_UTOC")
            p.with_suffix(".ucas").write_bytes(b"NEW_UCAS")
            return ""
        if args[0] == "info":
            return "FIoContainerId(0123456789abcdef)"
        if args[0] == "verify":
            return "ok"
        raise AssertionError(args)

    class _FakeCheck:
        def __init__(self, path, game_dir=None, key=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, _name):
            return b"PAYLOAD"

    monkeypatch.setattr(iostore, "_run_retoc", fake_run_retoc)
    monkeypatch.setattr(iostore, "IoStoreArchive", _FakeCheck)

    iostore.write_patch_iostore(utoc_out, {"b7f0e82348757be000000001": ("Data/a.uasset", b"PAYLOAD")})
    assert utoc_out.read_bytes() == b"NEW_UTOC"
    assert ucas_out.read_bytes() == b"NEW_UCAS"
    assert victim.read_bytes() == b"SENTINEL"

    # Symlink target for out_utoc / out_ucas is rejected
    sym_utoc = mods / "sym.utoc"
    sym_ucas = mods / "sym.ucas"
    sym_utoc.symlink_to(victim)
    stage_u = mods / "st.utoc"
    stage_c = mods / "st.ucas"
    stage_u.write_bytes(b"x")
    stage_c.write_bytes(b"y")
    with pytest.raises(ValueError, match="symlink"):
        iostore.replace_iostore_pair(stage_c, stage_u, sym_ucas, sym_utoc)
    assert victim.read_bytes() == b"SENTINEL"


# ================================================================================================
# 2. Project config, docs, and server task file atomic writes
# ================================================================================================

def test_project_config_docs_and_task_files_write_atomically(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server_app, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir()
    (game_dir / "strings.json").write_text(json.dumps({"k1": "Hello world"}), encoding="utf-8")
    res = gamefolder.create_project(
        "AtomicProj", "Greek", "el", str(game_dir),
        [{"id": "r1", "path": "strings.json", "format": "json", "install": "replace", "options": {}, "strings": 1}],
        "AtomicProj", {"id": "generic"},
    )
    slug = res["slug"]
    p = Project(projects_dir / slug)
    try:
        orig_cfg = p.config_path.read_text(encoding="utf-8")
        p.write_text("style_rules.md", "initial rules")
        info = tasks.claim(p, agent="test", commands=False)
        task_id = info["id"]
        work_file = Path(info["path"]) / tasks.WORK
        orig_work = work_file.read_text(encoding="utf-8")

        # Mid-write failure leaves project.json, style_rules.md, and work file intact
        real_replace = os.replace

        def boom_replace(src, dst, *a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", boom_replace)

        p.config["custom_flag"] = True
        with pytest.raises(OSError, match="disk full"):
            p.save_config()
        assert p.config_path.read_text(encoding="utf-8") == orig_cfg
        assert not list(p.folder.glob(".project.json.*.tmp"))

        with pytest.raises(OSError, match="disk full"):
            p.write_text("style_rules.md", "broken rules")
        assert p.read_text("style_rules.md") == "initial rules"

        with TestClient(server_app.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False) as client:
            hdrs = {"X-Localie-Token": server_app.API_TOKEN}
            r_doc = client.put(f"/api/p/{slug}/docs/style_rules", headers=hdrs, json={"text": "broken doc"})
            assert r_doc.status_code == 500
            assert p.read_text("style_rules.md") == "initial rules"

            r_task = client.put(
                f"/api/p/{slug}/tasks/{task_id}/file",
                headers=hdrs,
                json={"name": tasks.WORK, "text": "broken work"},
            )
            assert r_task.status_code == 500
            assert work_file.read_text(encoding="utf-8") == orig_work

            # Restore os.replace and confirm writes succeed atomically
            replaced: list[tuple[Path, Path]] = []

            def track_replace(src, dst, *a, **k):
                replaced.append((Path(src), Path(dst)))
                return real_replace(src, dst, *a, **k)

            monkeypatch.setattr(os, "replace", track_replace)

            r_doc_ok = client.put(f"/api/p/{slug}/docs/style_rules", headers=hdrs, json={"text": "new rules"})
            assert r_doc_ok.status_code == 200
            assert p.read_text("style_rules.md") == "new rules"

            r_task_ok = client.put(
                f"/api/p/{slug}/tasks/{task_id}/file",
                headers=hdrs,
                json={"name": tasks.WORK, "text": orig_work + "\n"},
            )
            assert r_task_ok.status_code == 200
            assert work_file.read_text(encoding="utf-8") == orig_work + "\n"

            assert any(dst == p.path("style_rules.md") and src.parent == dst.parent for src, dst in replaced)
            assert any(dst == work_file and src.parent == work_file.parent for src, dst in replaced)
    finally:
        p.close()
        db.close_all_pools()


# ================================================================================================
# 3. Bounded codec decompression (zlib, gzip, zstd [zstandard & py3.14+], lz4, lzma)
# ================================================================================================

def test_bounded_codecs_accept_valid_and_reject_decompression_bombs(monkeypatch):
    bomb_raw = b"\x00" * (2 * 1024 * 1024)  # 2 MiB of zeros compresses to a few KB
    cap = 4096

    # zlib (standard + raw deflate)
    z_ok = zlib.compress(b"hello zlib")
    assert inflate(z_ok, max_size=cap) == b"hello zlib"
    z_bomb = zlib.compress(bomb_raw)
    with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
        inflate(z_bomb, max_size=cap)

    co = zlib.compressobj(level=9, wbits=-15)
    raw_bomb = co.compress(bomb_raw) + co.flush()
    with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
        inflate(raw_bomb, raw=True, max_size=cap)

    # gzip
    gz_ok = gzip.compress(b"hello gzip")
    assert gzip_decompress(gz_ok, max_size=cap) == b"hello gzip"
    gz_bomb = gzip.compress(bomb_raw)
    with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
        gzip_decompress(gz_bomb, max_size=cap)
    with pytest.raises(ArchiveCorruptError):
        gzip_decompress(b"not-gzip", max_size=cap)

    # zstandard (both framed and streaming without content size)
    cctx = zstandard.ZstdCompressor()
    zs_ok = cctx.compress(b"hello zstd")
    assert zstd_decompress(zs_ok, max_size=cap) == b"hello zstd"
    buf = io.BytesIO()
    with cctx.stream_writer(buf, closefd=False) as w:
        w.write(bomb_raw)
    zs_bomb = buf.getvalue()
    with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
        zstd_decompress(zs_bomb, max_size=cap)
    with pytest.raises(ArchiveCorruptError, match="exceeds maximum output size"):
        zstd_decompress(zs_ok, size=cap + 1, max_size=cap)

    # LZ4 frame & block
    lz4_ok = lz4.frame.compress(b"hello lz4")
    assert lz4_frame_decompress(lz4_ok, max_size=cap) == b"hello lz4"
    lz4_bomb = lz4.frame.compress(bomb_raw)
    with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
        lz4_frame_decompress(lz4_bomb, max_size=cap)

    blk = lz4.block.compress(b"hello block", store_size=False)
    assert lz4_block_decompress(blk, 11, max_size=cap) == b"hello block"
    with pytest.raises(ArchiveCorruptError, match="exceeds maximum output size"):
        lz4_block_decompress(blk, cap + 1, max_size=cap)

    # LZMA1
    lzma_full = lzma.compress(b"hello lzma", format=lzma.FORMAT_ALONE)
    lzma1_body = lzma_full[:5] + lzma_full[13:]
    assert lzma1_decompress(lzma1_body, 10, max_size=cap) == b"hello lzma"
    with pytest.raises(ArchiveCorruptError, match="exceeds maximum output size"):
        lzma1_decompress(lzma1_body, cap + 1, max_size=cap)


def test_zstd_decompress_python_314_path_enforces_max_length(monkeypatch):
    """Simulate Python 3.14+ compression.zstd and verify bounded incremental decompression."""
    calls: list[int] = []

    class _FakeZstdDecompressor:
        def __init__(self):
            self.eof = False
            self.needs_input = False

        def decompress(self, data: bytes, max_length: int = -1) -> bytes:
            calls.append(max_length)
            assert max_length > 0, "must never call unbounded decompress"
            if data == b"SMALL":
                self.eof = True
                return b"ok"
            # Simulate a bomb producing more bytes than cap
            return b"A" * max_length

    fake_zstd = types.SimpleNamespace(
        ZstdDecompressor=_FakeZstdDecompressor,
        decompress=lambda _d: (_ for _ in ()).throw(AssertionError("unbounded zstd.decompress must not be called")),
    )
    fake_compression = types.SimpleNamespace(zstd=fake_zstd)
    monkeypatch.setitem(sys.modules, "compression", fake_compression)
    monkeypatch.setitem(sys.modules, "compression.zstd", fake_zstd)

    assert zstd_decompress(b"SMALL", max_size=64) == b"ok"
    assert calls[-1] == 65

    with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
        zstd_decompress(b"BOMB", max_size=64)
    assert calls[-1] == 65


# ================================================================================================
# 4. Bounded archive format readers
# ================================================================================================

def test_zip_archive_rejects_oversized_member(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(archive_base, "DEFAULT_MAX_DECOMPRESSED_BYTES", 4096)
    zp = tmp_path / "bomb.zip"
    with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("small.txt", b"ok")
        zf.writestr("bomb.txt", b"\x00" * (2 * 1024 * 1024))

    with ZipArchive(zp) as ar:
        assert ar.read("small.txt") == b"ok"
        with pytest.raises(ArchiveCorruptError, match="exceeds maximum decompressed size"):
            ar.read("bomb.txt")


def test_rpa_archive_rejects_oversized_index(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(archive_base, "DEFAULT_MAX_INDEX_BYTES", 2048)
    big_index = {f"file_{i}.rpy": [(0, 0, b"")] for i in range(400)}
    idx_bytes = zlib.compress(pickle.dumps(big_index))
    hdr = f"RPA-2.0 {25:016x}\n".encode("ascii")
    p = tmp_path / "bomb.rpa"
    p.write_bytes(hdr + idx_bytes)

    with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
        RenpyArchive(p)


def test_uepak_rejects_oversized_zlib_and_gzip_blocks(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(archive_base, "DEFAULT_MAX_DECOMPRESSED_BYTES", 4096)
    bomb_raw = b"\x00" * (64 * 1024)
    z_bomb = zlib.compress(bomb_raw)
    gz_bomb = gzip.compress(bomb_raw)

    pak_file = tmp_path / "bomb.pak"
    pak_file.write_bytes(z_bomb + gz_bomb)

    pak = object.__new__(UnrealPak)
    pak.path = pak_file
    pak.version = 8
    pak.key = None
    pak.game_dir = None
    pak._asset_text = None
    pak.entries = {
        "z_bomb.bin": PakEntry(offset=0, size=len(z_bomb), usize=1024, method="Zlib",
                               blocks=[(0, len(z_bomb))], block_size=1024),
        "gz_bomb.bin": PakEntry(offset=len(z_bomb), size=len(gz_bomb), usize=1024, method="Gzip",
                                blocks=[(0, len(gz_bomb))], block_size=1024),
        "huge_decl.bin": PakEntry(offset=0, size=len(z_bomb), usize=8192, method="Zlib",
                                  blocks=[(0, len(z_bomb))], block_size=8192),
    }

    with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
        pak.read("z_bomb.bin")
    with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
        pak.read("gz_bomb.bin")
    with pytest.raises(ArchiveCorruptError, match="exceeds maximum allowed size"):
        pak.read("huge_decl.bin")


def test_bsa_and_ba2_reject_oversized_members(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(archive_base, "DEFAULT_MAX_DECOMPRESSED_BYTES", 4096)
    bomb_raw = b"\x00" * (64 * 1024)

    # BSA v104 zlib bomb
    bsa104 = tmp_path / "bomb104.bsa"
    bsa104.write_bytes(_build_bsa(104, 0x1 | 0x2 | 0x4, [("strings", "en.txt", struct.pack("<I", 100) + zlib.compress(bomb_raw))]))
    with BsaArchive(bsa104) as ar:
        with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
            ar.read("strings/en.txt")

    # BSA v105 LZ4 bomb
    bsa105 = tmp_path / "bomb105.bsa"
    bsa105.write_bytes(_build_bsa(105, 0x1 | 0x2 | 0x4, [("strings", "en.txt", struct.pack("<I", 100) + lz4.frame.compress(bomb_raw))]))
    with BsaArchive(bsa105) as ar:
        with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
            ar.read("strings/en.txt")

    # BA2 zlib bomb
    ba2_z = tmp_path / "bomb_z.ba2"
    ba2_z.write_bytes(_build_ba2(1, [("strings/en.txt", zlib.compress(bomb_raw), 100)]))
    with Ba2Archive(ba2_z) as ar:
        with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
            ar.read("strings/en.txt")

    # BA2 v3 LZ4 bomb
    ba2_lz4 = tmp_path / "bomb_lz4.ba2"
    ba2_lz4.write_bytes(_build_ba2(3, [("strings/en.txt", lz4.frame.compress(bomb_raw), 100)], comp_method=3))
    with Ba2Archive(ba2_lz4) as ar:
        with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
            ar.read("strings/en.txt")


def test_iostore_rejects_oversized_zlib_block(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(archive_base, "DEFAULT_MAX_DECOMPRESSED_BYTES", 4096)
    dir_blob = _build_iostore_dir("../../../", [("msg.uasset", 0)])
    z_bomb = zlib.compress(b"\x00" * (64 * 1024))
    utoc = tmp_path / "Bomb.utoc"
    utoc.with_suffix(".ucas").write_bytes(z_bomb)
    utoc.write_bytes(
        _build_utoc(
            chunks=[(b"\x01" * 12, 0, 100)],
            blocks=[(0, len(z_bomb), 100, 1)],
            methods=["Zlib"],
            dir_bytes=dir_blob,
            block_size=4096,
        )
    )
    with IoStoreArchive(utoc) as ar:
        with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
            ar.read("msg.uasset")


def test_twpack_rejects_oversized_zstd_lz4_and_lzma_members(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(archive_base, "DEFAULT_MAX_DECOMPRESSED_BYTES", 4096)
    bomb_raw = b"\x00" * (64 * 1024)

    def _make_pack(path: Path, body: bytes, declared_usize: int) -> None:
        payload = struct.pack("<I", declared_usize) + body
        idx = struct.pack("<I", len(payload)) + b"\x01" + b"text/en.loc\0"
        hdr = b"PFH5" + struct.pack("<6I", 0, 0, 0, 1, len(idx), 0)
        path.write_bytes(hdr + idx + payload)

    # Zstd bomb (claims 100 bytes, expands to 64 KiB)
    p_zstd = tmp_path / "zstd_bomb.pack"
    _make_pack(p_zstd, zstandard.ZstdCompressor().compress(bomb_raw), 100)
    with TotalWarPack(p_zstd) as ar:
        with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
            ar.read("text/en.loc")

    # LZ4 bomb
    p_lz4 = tmp_path / "lz4_bomb.pack"
    _make_pack(p_lz4, lz4.frame.compress(bomb_raw), 100)
    with TotalWarPack(p_lz4) as ar:
        with pytest.raises(ArchiveCorruptError, match="exceeded maximum output size"):
            ar.read("text/en.loc")

    # LZMA declared size > cap
    lzma_full = lzma.compress(b"hello", format=lzma.FORMAT_ALONE)
    p_lzma = tmp_path / "lzma_huge.pack"
    _make_pack(p_lzma, lzma_full[:5] + lzma_full[13:], 8192)
    with TotalWarPack(p_lzma) as ar:
        with pytest.raises(ArchiveCorruptError, match="exceeds maximum allowed size"):
            ar.read("text/en.loc")
