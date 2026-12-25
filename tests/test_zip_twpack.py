"""Regression tests for ZipArchive and TotalWarPack atomic rebuilds, metadata preservation, and error handling."""
from __future__ import annotations

import lzma
import os
import struct
import sys
import zipfile
from pathlib import Path

import lz4.frame
import pytest
import zstandard

from localie.archives.base import (
    LZ4_INSTALL_HINT,
    ZSTD_INSTALL_HINT,
    ArchiveCorruptError,
    ArchiveError,
    ArchiveMissingCodecError,
)
from localie.archives.twpack import F_BIG_HEADER, F_TIMESTAMPS, TotalWarPack
from localie.archives.zipfmt import ZipArchive


def _make_twpack(
    path: Path,
    entries: list[tuple[str, bytes, int, int | None]],
    *,
    magic: bytes = b"PFH5",
    flags: int = 0,
    pack_index: bytes = b"",
    pf_count: int = 0,
    timestamp: int = 123456,
    truncate_by: int = 0,
) -> Path:
    """Build a synthetic PFH4/PFH5 Total War .pack file.

    entries: list of (name, payload_bytes, compressed_flag, entry_timestamp)
    """
    index = bytearray()
    for name, data, compressed, ts in entries:
        index += struct.pack("<I", len(data))
        if flags & F_TIMESTAMPS:
            index += struct.pack("<I", ts or 0)
        if magic == b"PFH5":
            index += bytes([compressed])
        index += name.encode("utf-8") + b"\0"

    header = bytearray(
        magic + struct.pack("<6I", flags, pf_count, len(pack_index), len(entries), len(index), timestamp)
    )
    if flags & F_BIG_HEADER:
        header += b"\x00" * 20

    blob = bytearray(header)
    blob += pack_index
    blob += index
    for _, data, _, _ in entries:
        blob += data
    if truncate_by:
        blob = blob[:-truncate_by]
    path.write_bytes(bytes(blob))
    return path


def _make_zip_with_metadata(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.comment = b"archive-comment"

        zi_dir = zipfile.ZipInfo("dir/", date_time=(2024, 1, 2, 3, 4, 6))
        zi_dir.external_attr = 0o755 << 16
        zf.writestr(zi_dir, b"")

        specs = [
            ("dir/stored.txt", b"stored payload " * 10, zipfile.ZIP_STORED, b"\x55\x54\x05\x00\x01\x01\x01\x01\x01", 1, 20, 20, b"c-stored"),
            ("dir/deflated.txt", b"deflated payload " * 20, zipfile.ZIP_DEFLATED, b"\x55\x54\x05\x00\x02\x02\x02\x02\x02", 1, 20, 20, b"c-deflated"),
            ("dir/bzip2.txt", b"bzip2 payload " * 20, zipfile.ZIP_BZIP2, b"\x55\x54\x05\x00\x03\x03\x03\x03\x03", 1, 46, 46, b"c-bz2"),
            ("dir/lzma.txt", b"lzma payload " * 20, zipfile.ZIP_LZMA, b"\x55\x54\x05\x00\x04\x04\x04\x04\x04", 1, 63, 63, b"c-lzma"),
            ("dir/unchanged_lzma.txt", b"unchanged lzma " * 20, zipfile.ZIP_LZMA, b"\x55\x54\x05\x00\x05\x05\x05\x05\x05", 1, 63, 63, b"c-keep"),
        ]
        for fname, data, ctype, extra, iattr, cver, ever, comment in specs:
            zi = zipfile.ZipInfo(fname, date_time=(2024, 6, 7, 8, 9, 10))
            zi.compress_type = ctype
            zi.extra = extra
            zi.internal_attr = iattr
            zi.external_attr = 0o644 << 16
            zi.create_system = 3
            zi.create_version = cver
            zi.extract_version = ever
            zi.comment = comment
            zf.writestr(zi, data)
    return path


# ---------------------------------------------------------------------------
# ZipArchive tests
# ---------------------------------------------------------------------------


def test_zip_rebuild_in_place_preserves_entries_and_reopens(tmp_path: Path):
    zp = _make_zip_with_metadata(tmp_path / "game.pak")
    with ZipArchive(zp) as ar:
        res = ar.rebuild(zp, {"dir/deflated.txt": b"translated text!"})
        assert res == {"members": 5, "replaced": 1}
        # Same ZipArchive instance remains usable after in-place rebuild
        assert ar.read("dir/deflated.txt") == b"translated text!"
        assert ar.read("dir/stored.txt") == b"stored payload " * 10
        assert ar.read("dir/bzip2.txt") == b"bzip2 payload " * 20
        assert ar.read("dir/lzma.txt") == b"lzma payload " * 20
        assert ar.read("dir/unchanged_lzma.txt") == b"unchanged lzma " * 20

    # No leftover temporary files
    assert [p.name for p in tmp_path.iterdir()] == ["game.pak"]

    with zipfile.ZipFile(zp, "r") as zf:
        assert zf.testzip() is None
        assert zf.comment == b"archive-comment"
        assert [i.filename for i in zf.infolist()] == [
            "dir/",
            "dir/stored.txt",
            "dir/deflated.txt",
            "dir/bzip2.txt",
            "dir/lzma.txt",
            "dir/unchanged_lzma.txt",
        ]


def test_zip_rebuild_preserves_compression_and_metadata(tmp_path: Path):
    zp = _make_zip_with_metadata(tmp_path / "meta.zip")
    out_path = tmp_path / "out.zip"
    with ZipArchive(zp) as ar:
        res = ar.rebuild(
            out_path,
            {
                "dir/stored.txt": b"new stored",
                "dir/deflated.txt": b"new deflated " * 15,
                "dir/bzip2.txt": b"new bzip2 " * 15,
                "dir/lzma.txt": b"new lzma " * 15,
            },
        )
        assert res == {"members": 5, "replaced": 4}

    with zipfile.ZipFile(zp, "r") as orig_zf, zipfile.ZipFile(out_path, "r") as new_zf:
        assert new_zf.testzip() is None
        assert new_zf.comment == orig_zf.comment
        orig_by = {i.filename: i for i in orig_zf.infolist()}
        new_by = {i.filename: i for i in new_zf.infolist()}
        assert list(new_by.keys()) == list(orig_by.keys())

        assert new_by["dir/stored.txt"].compress_type == zipfile.ZIP_STORED
        assert new_by["dir/deflated.txt"].compress_type == zipfile.ZIP_DEFLATED
        assert new_by["dir/bzip2.txt"].compress_type == zipfile.ZIP_BZIP2
        assert new_by["dir/lzma.txt"].compress_type == zipfile.ZIP_LZMA
        assert new_by["dir/unchanged_lzma.txt"].compress_type == zipfile.ZIP_LZMA

        for fname in ("dir/stored.txt", "dir/deflated.txt", "dir/bzip2.txt", "dir/lzma.txt", "dir/unchanged_lzma.txt"):
            oi, ni = orig_by[fname], new_by[fname]
            assert ni.extra == oi.extra
            assert ni.internal_attr == oi.internal_attr
            assert ni.external_attr == oi.external_attr
            assert ni.create_system == oi.create_system
            assert ni.create_version == oi.create_version
            assert ni.extract_version == oi.extract_version
            assert ni.comment == oi.comment
            assert ni.date_time == oi.date_time
            assert not (ni.flag_bits & 0x1)
            assert not (ni.flag_bits & 0x8)


def test_zip_rebuild_clears_data_descriptor_flag_bit(tmp_path: Path):
    zp = tmp_path / "dd.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("a.txt", b"hello")
        zf.writestr("b.txt", b"world")

    with ZipArchive(zp) as ar:
        # Simulate source entries carrying data-descriptor bit 0x8
        for info in ar.zf.infolist():
            info.flag_bits |= 0x8
        out_path = tmp_path / "rebuilt.zip"
        ar.rebuild(out_path, {"a.txt": b"updated"})

    with zipfile.ZipFile(out_path, "r") as zf:
        assert zf.testzip() is None
        for info in zf.infolist():
            assert not (info.flag_bits & 0x8)
            assert not (info.flag_bits & 0x1)
        assert zf.read("a.txt") == b"updated"
        assert zf.read("b.txt") == b"world"


def test_zip_read_wraps_errors_as_archive_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    zp = tmp_path / "err.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("a.txt", b"hello")

    with ZipArchive(zp) as ar:
        for exc_cls in (zipfile.BadZipFile, RuntimeError, OSError):
            monkeypatch.setattr(ar.zf, "open", lambda _info, e=exc_cls: (_ for _ in ()).throw(e("boom")))
            with pytest.raises(ArchiveError, match="boom"):
                ar.read("a.txt")


def test_zip_rebuild_cleans_up_temp_file_on_write_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    zp = _make_zip_with_metadata(tmp_path / "fail.zip")
    original_bytes = zp.read_bytes()

    with ZipArchive(zp) as ar:
        def boom(_self, _info, _out):
            raise OSError("disk full")

        monkeypatch.setattr(ZipArchive, "_copy_raw", boom)
        with pytest.raises(OSError, match="disk full"):
            ar.rebuild(zp, {"dir/stored.txt": b"x"})

        # Original file is intact and no temp file remains
        assert zp.read_bytes() == original_bytes
        assert [p.name for p in tmp_path.iterdir()] == ["fail.zip"]
        assert ar.read("dir/stored.txt") == b"stored payload " * 10


def test_zip_rebuild_cleans_up_temp_file_on_replace_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    zp = _make_zip_with_metadata(tmp_path / "replace_fail.zip")
    original_bytes = zp.read_bytes()

    with ZipArchive(zp) as ar:
        monkeypatch.setattr(os, "replace", lambda _src, _dst: (_ for _ in ()).throw(PermissionError("locked")))
        with pytest.raises(PermissionError, match="locked"):
            ar.rebuild(zp, {"dir/stored.txt": b"x"})

        assert zp.read_bytes() == original_bytes
        assert [p.name for p in tmp_path.iterdir()] == ["replace_fail.zip"]
        # Archive reopened cleanly after failed in-place replace
        assert ar.read("dir/stored.txt") == b"stored payload " * 10


def _corrupt_zip_member_payload(path: Path, member: str, replacement_byte: int = 0xFF) -> None:
    """Overwrite the compressed payload bytes of a member in-place inside a ZIP file."""
    with zipfile.ZipFile(path, "r") as zf:
        info = zf.getinfo(member)
        hdr_off = info.header_offset
        comp_size = info.compress_size
    raw = bytearray(path.read_bytes())
    fname_len, extra_len = struct.unpack_from("<HH", raw, hdr_off + 26)
    data_off = hdr_off + 30 + fname_len + extra_len
    raw[data_off:data_off + comp_size] = bytes([replacement_byte]) * comp_size
    path.write_bytes(bytes(raw))


def _patch_zip_member_method(path: Path, member: str, method: int) -> None:
    """Patch the compression method in both the local header and central directory for a member."""
    with zipfile.ZipFile(path, "r") as zf:
        info = zf.getinfo(member)
        hdr_off = info.header_offset
    raw = bytearray(path.read_bytes())
    # Local file header compression method at +8
    struct.pack_into("<H", raw, hdr_off + 8, method)
    # Central directory header for this member
    fname_bytes = member.encode("utf-8")
    pos = raw.find(b"PK\x01\x02")
    while pos != -1:
        fn_len, ex_len, cm_len = struct.unpack_from("<HHH", raw, pos + 28)
        if raw[pos + 46:pos + 46 + fn_len] == fname_bytes:
            struct.pack_into("<H", raw, pos + 10, method)
            break
        pos = raw.find(b"PK\x01\x02", pos + 46 + fn_len + ex_len + cm_len)
    path.write_bytes(bytes(raw))


def test_zip_read_wraps_corrupt_deflate_lzma_and_eof_as_corrupt_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    zp = tmp_path / "corrupt.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zi_d = zipfile.ZipInfo("deflate.txt")
        zi_d.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(zi_d, b"deflate test payload " * 30)

        zi_l = zipfile.ZipInfo("lzma.txt")
        zi_l.compress_type = zipfile.ZIP_LZMA
        zf.writestr(zi_l, b"lzma test payload " * 30)

        zf.writestr("ok.txt", b"valid")

    _corrupt_zip_member_payload(zp, "deflate.txt", 0xFF)
    _corrupt_zip_member_payload(zp, "lzma.txt", 0xFF)

    with ZipArchive(zp) as ar:
        with pytest.raises(ArchiveCorruptError, match="deflate.txt"):
            ar.read("deflate.txt")
        with pytest.raises(ArchiveCorruptError, match="lzma.txt"):
            ar.read("lzma.txt")

        # EOFError is also wrapped as ArchiveCorruptError
        monkeypatch.setattr(ar.zf, "open", lambda _info: (_ for _ in ()).throw(EOFError("unexpected eof")))
        with pytest.raises(ArchiveCorruptError, match="unexpected eof"):
            ar.read("ok.txt")


def test_zip_deflate64_read_and_rebuild_wrap_not_implemented_error(tmp_path: Path):
    zp = tmp_path / "deflate64.zip"
    with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("keep.txt", b"unchanged deflate64 member " * 10)
        zf.writestr("replace.txt", b"replaceable member")

    # Compression method 9 = Deflate64 (unsupported by Python's zipfile -> NotImplementedError)
    _patch_zip_member_method(zp, "keep.txt", 9)
    original_bytes = zp.read_bytes()

    with ZipArchive(zp) as ar:
        with pytest.raises(ArchiveError, match="keep.txt") as exc_read:
            ar.read("keep.txt")
        assert not isinstance(exc_read.value, ArchiveCorruptError)

        # Rebuilding in-place while copying the Deflate64 member must raise ArchiveError,
        # clean up the temp file, and leave the original archive intact.
        with pytest.raises(ArchiveError, match="keep.txt") as exc_rebuild:
            ar.rebuild(zp, {"replace.txt": b"updated"})
        assert not isinstance(exc_rebuild.value, ArchiveCorruptError)

        assert zp.read_bytes() == original_bytes
        assert [p.name for p in tmp_path.iterdir()] == ["deflate64.zip"]
        assert ar.read("replace.txt") == b"replaceable member"


def test_zip_rebuild_wraps_corrupt_member_as_corrupt_error_and_cleans_up(tmp_path: Path):
    zp = tmp_path / "corrupt_rebuild.zip"
    with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bad.txt", b"corrupt deflate stream " * 20)
        zf.writestr("good.txt", b"good member")

    _corrupt_zip_member_payload(zp, "bad.txt", 0xFF)
    original_bytes = zp.read_bytes()

    with ZipArchive(zp) as ar:
        with pytest.raises(ArchiveCorruptError, match="bad.txt"):
            ar.rebuild(zp, {"good.txt": b"updated"})

        assert zp.read_bytes() == original_bytes
        assert [p.name for p in tmp_path.iterdir()] == ["corrupt_rebuild.zip"]
        assert ar.read("good.txt") == b"good member"


# ---------------------------------------------------------------------------
# TotalWarPack tests
# ---------------------------------------------------------------------------


def test_twpack_rebuild_in_place_pfh5(tmp_path: Path):
    pack_path = _make_twpack(
        tmp_path / "mod.pack",
        [
            ("text/a.loc", b"original-a", 0, None),
            ("text/b.loc", b"original-b-longer-content", 0, None),
            ("text/c.loc", b"original-c", 0, None),
        ],
        magic=b"PFH5",
        flags=F_BIG_HEADER,
        pack_index=b"dep.pack\0",
        pf_count=1,
    )

    pack = TotalWarPack(pack_path)
    res = pack.rebuild(pack_path, {"text/a.loc": b"replaced-with-much-longer-payload"})
    assert res == {"members": 3, "replaced": 1}

    # No leftover temp files
    assert [p.name for p in tmp_path.iterdir()] == ["mod.pack"]

    # Same instance and freshly opened instance both read updated data
    assert pack.read("text/a.loc") == b"replaced-with-much-longer-payload"
    assert pack.read("text/b.loc") == b"original-b-longer-content"
    assert pack.read("text/c.loc") == b"original-c"

    reopened = TotalWarPack(pack_path)
    assert reopened.read("text/a.loc") == b"replaced-with-much-longer-payload"
    assert reopened.read("text/b.loc") == b"original-b-longer-content"
    assert reopened.read("text/c.loc") == b"original-c"


def test_twpack_rebuild_in_place_pfh4_with_timestamps(tmp_path: Path):
    pack_path = _make_twpack(
        tmp_path / "old.pack",
        [
            ("a.txt", b"hello world", 0, 111),
            ("b.txt", b"second entry", 0, 222),
        ],
        magic=b"PFH4",
        flags=F_TIMESTAMPS,
    )

    pack = TotalWarPack(pack_path)
    res = pack.rebuild(pack_path, {"a.txt": b"hi"})
    assert res == {"members": 2, "replaced": 1}
    assert pack.read("a.txt") == b"hi"
    assert pack.read("b.txt") == b"second entry"

    reopened = TotalWarPack(pack_path)
    assert reopened.read("a.txt") == b"hi"
    assert reopened.read("b.txt") == b"second entry"


def test_twpack_read_raises_archive_error_on_short_read(tmp_path: Path):
    pack_path = _make_twpack(
        tmp_path / "truncated.pack",
        [("data.bin", b"A" * 50, 0, None)],
        truncate_by=40,
    )
    pack = TotalWarPack(pack_path)
    with pytest.raises(ArchiveError, match="truncated"):
        pack.read("data.bin")


def test_twpack_init_wraps_parse_and_os_errors(tmp_path: Path):
    # Missing file -> OSError wrapped as ArchiveError
    with pytest.raises(ArchiveError):
        TotalWarPack(tmp_path / "missing.pack")

    # Truncated header -> struct.error wrapped as ArchiveError
    short_hdr = tmp_path / "short_hdr.pack"
    short_hdr.write_bytes(b"PFH5\x00\x00")
    with pytest.raises(ArchiveError):
        TotalWarPack(short_hdr)

    # Index missing null terminator -> ValueError wrapped as ArchiveError
    bad_idx = tmp_path / "bad_idx.pack"
    index_bytes = struct.pack("<I", 4) + b"\x00" + b"no_null_terminator"
    header = b"PFH5" + struct.pack("<6I", 0, 0, 0, 1, len(index_bytes), 0)
    bad_idx.write_bytes(header + index_bytes)
    with pytest.raises(ArchiveError):
        TotalWarPack(bad_idx)

    # Index truncated before PFH5 compressed byte -> IndexError wrapped as ArchiveError
    short_idx = tmp_path / "short_idx.pack"
    index_bytes = struct.pack("<I", 4)
    header = b"PFH5" + struct.pack("<6I", 0, 0, 0, 1, len(index_bytes), 0)
    short_idx.write_bytes(header + index_bytes)
    with pytest.raises(ArchiveError):
        TotalWarPack(short_idx)


def test_twpack_read_wraps_codec_and_struct_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Compressed entry with fewer than 4 bytes -> struct.error wrapped as ArchiveError
    p_short = _make_twpack(tmp_path / "short_comp.pack", [("c.bin", b"\x01\x02", 1, None)])
    with pytest.raises(ArchiveError):
        TotalWarPack(p_short).read("c.bin")

    # LZ4 frame entry when lz4 module is missing -> ModuleNotFoundError wrapped as ArchiveError
    lz4_payload = struct.pack("<I", 5) + b"\x04\x22\x4d\x18" + b"\x00" * 8
    p_lz4 = _make_twpack(tmp_path / "lz4.pack", [("c.bin", lz4_payload, 1, None)])
    import localie.archives.twpack as twpack_mod

    monkeypatch.setattr(
        twpack_mod,
        "lz4_frame_decompress",
        lambda _b, *_a, **_kw: (_ for _ in ()).throw(ModuleNotFoundError("No module named 'lz4'")),
    )
    with pytest.raises(ArchiveError, match="lz4"):
        TotalWarPack(p_lz4).read("c.bin")

    # Corrupt LZMA1 stream -> lzma.LZMAError wrapped as ArchiveError
    bad_lzma = struct.pack("<I", 10) + b"\x5d\x00\x00\x80\x00" + b"not-valid-lzma"
    p_lzma = _make_twpack(tmp_path / "lzma.pack", [("c.bin", bad_lzma, 1, None)])
    with pytest.raises(ArchiveError):
        TotalWarPack(p_lzma).read("c.bin")


def test_twpack_rebuild_cleans_up_temp_file_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Truncated source triggers ArchiveError mid-rebuild -> temp file cleaned up, original intact
    pack_path = _make_twpack(
        tmp_path / "fail.pack",
        [("a.txt", b"aaa", 0, None), ("b.txt", b"B" * 50, 0, None)],
        truncate_by=20,
    )
    original_bytes = pack_path.read_bytes()
    pack = TotalWarPack(pack_path)
    with pytest.raises(ArchiveError, match="ended early"):
        pack.rebuild(pack_path, {"a.txt": b"new"})

    assert pack_path.read_bytes() == original_bytes
    assert [p.name for p in tmp_path.iterdir()] == ["fail.pack"]

    # Simulated os.replace failure -> temp file cleaned up, original intact
    good_path = _make_twpack(
        tmp_path / "good.pack",
        [("a.txt", b"aaa", 0, None), ("b.txt", b"bbb", 0, None)],
    )
    good_orig = good_path.read_bytes()
    good_pack = TotalWarPack(good_path)
    monkeypatch.setattr(os, "replace", lambda _src, _dst: (_ for _ in ()).throw(PermissionError("locked")))
    with pytest.raises(PermissionError, match="locked"):
        good_pack.rebuild(good_path, {"a.txt": b"ccc"})

    assert good_path.read_bytes() == good_orig
    assert sorted(p.name for p in tmp_path.iterdir()) == ["fail.pack", "good.pack"]


def _lzma1_body(payload: bytes) -> bytes:
    alone = lzma.compress(payload, format=lzma.FORMAT_ALONE)
    return alone[:5] + alone[13:]


def test_twpack_read_enforces_exact_length_for_zstd_lz4_and_lzma1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    payload = b"hello"
    zstd_body = zstandard.ZstdCompressor().compress(payload)
    lz4_body = lz4.frame.compress(payload)
    lzma_body = _lzma1_body(payload)
    lzma_long = _lzma1_body(b"Hello world! " * 10)

    pack_path = _make_twpack(
        tmp_path / "codecs.pack",
        [
            ("ok_zstd.loc", struct.pack("<I", len(payload)) + zstd_body, 1, None),
            ("ok_lz4.loc", struct.pack("<I", len(payload)) + lz4_body, 1, None),
            ("ok_lzma.loc", struct.pack("<I", len(payload)) + lzma_body, 1, None),
            # Short streams: declared usize larger than actual decompressed output
            ("short_zstd.loc", struct.pack("<I", 999) + zstd_body, 1, None),
            ("short_lz4.loc", struct.pack("<I", 999) + lz4_body, 1, None),
            ("short_lzma.loc", struct.pack("<I", 999) + lzma_body, 1, None),
            ("trunc_lzma.loc", struct.pack("<I", 130) + lzma_long[:-10], 1, None),
            # Oversized streams: declared usize smaller than actual decompressed output
            ("over_zstd.loc", struct.pack("<I", 3) + zstd_body, 1, None),
            ("over_lz4.loc", struct.pack("<I", 3) + lz4_body, 1, None),
            ("over_lzma.loc", struct.pack("<I", 3) + lzma_body, 1, None),
        ],
    )

    pack = TotalWarPack(pack_path)
    assert pack.read("ok_zstd.loc") == payload
    assert pack.read("ok_lz4.loc") == payload
    assert pack.read("ok_lzma.loc") == payload

    for bad_name in (
        "short_zstd.loc",
        "short_lz4.loc",
        "short_lzma.loc",
        "trunc_lzma.loc",
        "over_zstd.loc",
        "over_lz4.loc",
        "over_lzma.loc",
    ):
        with pytest.raises(ArchiveCorruptError):
            pack.read(bad_name)

    # Missing optional codecs still propagate ArchiveMissingCodecError directly
    monkeypatch.setitem(sys.modules, "compression", None)
    monkeypatch.setitem(sys.modules, "compression.zstd", None)
    monkeypatch.setitem(sys.modules, "zstandard", None)
    with pytest.raises(ArchiveMissingCodecError) as exc_zstd:
        pack.read("ok_zstd.loc")
    assert str(exc_zstd.value) == ZSTD_INSTALL_HINT

    monkeypatch.setitem(sys.modules, "lz4", None)
    monkeypatch.setitem(sys.modules, "lz4.frame", None)
    monkeypatch.setitem(sys.modules, "lz4.block", None)
    with pytest.raises(ArchiveMissingCodecError) as exc_lz4:
        pack.read("ok_lz4.loc")
    assert str(exc_lz4.value) == LZ4_INSTALL_HINT

    # Built-in LZMA1 still succeeds when both optional codecs are absent
    assert pack.read("ok_lzma.loc") == payload


@pytest.mark.parametrize(
    ("zstd_avail", "lz4_avail"),
    [
        (True, True),
        (False, True),
        (True, False),
        (False, False),
    ],
)
def test_twpack_members_reports_per_entry_codec_availability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    zstd_avail: bool,
    lz4_avail: bool,
):
    payload = b"localization text"
    pack_path = _make_twpack(
        tmp_path / "mixed.pack",
        [
            ("plain.loc", payload, 0, None),
            ("zstd.loc", struct.pack("<I", len(payload)) + zstandard.ZstdCompressor().compress(payload), 1, None),
            ("lz4.loc", struct.pack("<I", len(payload)) + lz4.frame.compress(payload), 1, None),
            ("lzma.loc", struct.pack("<I", len(payload)) + _lzma1_body(payload), 1, None),
        ],
    )

    import localie.archives.twpack as twpack_mod

    monkeypatch.setattr(twpack_mod, "has_zstd", lambda: zstd_avail)
    monkeypatch.setattr(twpack_mod, "has_lz4", lambda: lz4_avail)

    by_name = {m.name: m for m in TotalWarPack(pack_path).members()}

    assert by_name["plain.loc"].readable is True
    assert by_name["plain.loc"].why == ""

    # Built-in LZMA1 is always readable regardless of optional codecs
    assert by_name["lzma.loc"].readable is True
    assert by_name["lzma.loc"].why == ""

    assert by_name["zstd.loc"].readable is zstd_avail
    assert by_name["zstd.loc"].why == ("" if zstd_avail else ZSTD_INSTALL_HINT)

    assert by_name["lz4.loc"].readable is lz4_avail
    assert by_name["lz4.loc"].why == ("" if lz4_avail else LZ4_INSTALL_HINT)


def test_lzma1_end_marker_is_read_by_an_older_liblzma(monkeypatch: pytest.MonkeyPatch):
    """liblzma before 5.2.6 calls a stream corrupt that states its size and also ends with a marker."""
    import lzma

    from localie.archives import base

    real = lzma.LZMADecompressor

    class Old:
        def __init__(self, format):
            self._d = real(format=format)

        def decompress(self, data, max_length=-1):
            if data[5:13] != b"\xff" * 8:
                raise lzma.LZMAError("Corrupt input data")
            return self._d.decompress(data, max_length=max_length)

        @property
        def eof(self):
            return self._d.eof

    monkeypatch.setattr(base.lzma, "LZMADecompressor", Old)
    payload = b"Hello world! " * 10
    body = _lzma1_body(payload)
    assert base.lzma1_decompress(body, len(payload), expected_size=len(payload)) == payload
    for data, size in ((body, 999), (body, 3), (body[:-10], len(payload)), (b"\x5d\x00\x00\x80\x00not-lzma", 10)):
        with pytest.raises(ArchiveCorruptError):
            base.lzma1_decompress(data, size, expected_size=size)


def test_twpack_colliding_case_paths_read_and_rebuild_exact_entry_only(tmp_path: Path):
    lower_payload = b"lower-case-original"
    upper_payload = b"upper-case-original"
    zstd_lower = struct.pack("<I", len(lower_payload)) + zstandard.ZstdCompressor().compress(lower_payload)
    pack_path = _make_twpack(
        tmp_path / "case_collide.pack",
        [
            ("Data/A.loc", upper_payload, 0, None),
            ("data/a.loc", zstd_lower, 1, None),
        ],
        magic=b"PFH5",
    )

    pack = TotalWarPack(pack_path)
    assert pack.read("Data/A.loc") == upper_payload
    assert pack.read("data/a.loc") == lower_payload
    # Case-insensitive fallback still resolves when exact casing is absent
    assert pack.read("DATA/A.LOC") == lower_payload

    out_path = tmp_path / "case_collide_rebuilt.pack"
    res = pack.rebuild(out_path, {"Data/A.loc": b"upper-case-updated"})
    assert res == {"members": 2, "replaced": 1}

    rebuilt = TotalWarPack(out_path)
    assert rebuilt.read("Data/A.loc") == b"upper-case-updated"
    assert rebuilt.read("data/a.loc") == lower_payload
    # Untouched entry kept its compression flag intact
    by_exact = {e.name: e for e in rebuilt.entries}
    assert by_exact["Data/A.loc"].compressed == 0
    assert by_exact["data/a.loc"].compressed == 1


def test_zip_colliding_normalized_paths_replace_only_targeted_entry(tmp_path: Path):
    zp = tmp_path / "collide.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("a.txt", b"plain-a")
        zf.writestr("./a.txt", b"dot-slash-a")
        zf.writestr(zipfile.ZipInfo("foo/"), b"")
        zf.writestr("foo", b"file-named-foo")

    with ZipArchive(zp) as ar:
        assert ar.read("a.txt") == b"plain-a"
        assert ar.read("./a.txt") == b"dot-slash-a"
        assert ar.read("foo") == b"file-named-foo"

        out_path = tmp_path / "collide_rebuilt.zip"
        res = ar.rebuild(out_path, {"a.txt": b"plain-a-updated", "foo": b"file-foo-updated"})
        assert res == {"members": 2, "replaced": 2}

    with zipfile.ZipFile(out_path, "r") as zf:
        assert zf.testzip() is None
        infos = zf.infolist()
        assert [i.filename for i in infos] == ["a.txt", "./a.txt", "foo/", "foo"]
        assert zf.read(infos[0]) == b"plain-a-updated"
        assert zf.read(infos[1]) == b"dot-slash-a"
        assert infos[2].is_dir() is True
        assert zf.read(infos[2]) == b""
        assert zf.read(infos[3]) == b"file-foo-updated"

    # Verify targeting ./a.txt leaves a.txt intact
    with ZipArchive(zp) as ar:
        out2 = tmp_path / "collide_rebuilt_dot.zip"
        ar.rebuild(out2, {"./a.txt": b"dot-slash-updated"})

    with zipfile.ZipFile(out2, "r") as zf:
        infos = zf.infolist()
        assert zf.read(infos[0]) == b"plain-a"
        assert zf.read(infos[1]) == b"dot-slash-updated"

