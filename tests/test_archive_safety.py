"""Tests for BoundedReader, structured ArchiveError subclasses, codec wrappers, all six hardened
archive readers, and scanner resilience against malformed/unsupported archives."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import lzma
import pickle
import struct
import sys
import zlib
from pathlib import Path

import lz4.block
import lz4.frame
import pytest
import zstandard

from localie.archives import (
    ArchiveCorruptError,
    ArchiveError,
    ArchiveMissingCodecError,
    ArchiveMissingCompanionError,
    ArchiveUnsupportedVersionError,
    Ba2Archive,
    BoundedReader,
    BsaArchive,
    GodotPack,
    IoStoreArchive,
    RenpyArchive,
    TotalWarPack,
    UnrealPak,
    has_lz4,
    oodle,
)
from localie.archives.base import (
    LZ4_INSTALL_HINT,
    ZSTD_INSTALL_HINT,
    gzip_decompress,
    inflate,
    lz4_block_decompress,
    lz4_frame_decompress,
    lzma1_decompress,
    zstd_decompress,
)
from localie.archives.iostore import MAGIC as IOSTORE_MAGIC, IoStore
from localie.archives.uepak import MAGIC as UE_MAGIC, PakEntry, _pack_fstring, write_patch_pak
from localie.scan import scanner


# ================================================================================================
# 1. BoundedReader & Codec wrappers
# ================================================================================================

def test_bounded_reader_buffer_and_stream(tmp_path: Path):
    blob = b"\x01\x02\x03\x04hello\0tail"
    for src in (blob, io.BytesIO(blob)):
        r = BoundedReader(src, name="sample")
        assert r.size == len(blob)
        assert r.tell() == 0
        assert r.unpack("<I") == (0x04030201,)
        assert r.read_cstr() == b"hello"
        assert r.read_rest() == b"tail"
        assert r.remaining() == 0
        assert r.read_at(4, 5) == b"hello"

    p = tmp_path / "sample.bin"
    p.write_bytes(blob)
    with BoundedReader.open(p) as r:
        assert r.unpack_at(0, "<I") == (0x04030201,)
        assert r.read_cstr() == b"hello"


def test_bounded_reader_rejects_out_of_bounds_and_truncation(tmp_path: Path):
    r = BoundedReader(b"abcd", name="tiny")
    with pytest.raises(ArchiveCorruptError):
        r.seek(-1)
    with pytest.raises(ArchiveCorruptError):
        r.seek(5)
    with pytest.raises(ArchiveCorruptError):
        r.seek(-12, io.SEEK_END)
    with pytest.raises(ArchiveCorruptError):
        r.read_exact(-1)
    with pytest.raises(ArchiveCorruptError):
        r.read_exact(5)
    with pytest.raises(ArchiveCorruptError):
        r.unpack("<Q")
    with pytest.raises(ArchiveCorruptError):
        r.read_cstr()

    with pytest.raises(ArchiveCorruptError):
        with BoundedReader.open(tmp_path / "missing.bin"):
            pass


def test_codec_wrappers_raise_archive_error_subclasses(monkeypatch):
    with pytest.raises(ArchiveCorruptError):
        inflate(b"not-zlib")
    with pytest.raises(ArchiveCorruptError):
        lzma1_decompress(b"123", 10)
    with pytest.raises(ArchiveCorruptError):
        lzma1_decompress(b"\x5d\x00\x00\x80\x00not-lzma", 10)
    with pytest.raises(ArchiveCorruptError):
        lz4_frame_decompress(b"not-lz4")
    with pytest.raises(ArchiveCorruptError):
        lz4_block_decompress(b"\xff\xff\xff\xff", 16)
    with pytest.raises(ArchiveCorruptError):
        zstd_decompress(b"not-zstd", 16)

    # Simulate missing lz4
    monkeypatch.setitem(sys.modules, "lz4", None)
    monkeypatch.setitem(sys.modules, "lz4.frame", None)
    monkeypatch.setitem(sys.modules, "lz4.block", None)
    assert has_lz4() is False
    with pytest.raises(ArchiveMissingCodecError) as exc_lz4:
        lz4_frame_decompress(b"data")
    assert "lz4" in str(exc_lz4.value).lower()
    with pytest.raises(ArchiveMissingCodecError):
        lz4_block_decompress(b"data", 10)

    # Simulate missing zstandard
    monkeypatch.setitem(sys.modules, "compression", None)
    monkeypatch.setitem(sys.modules, "compression.zstd", None)
    monkeypatch.setitem(sys.modules, "zstandard", None)
    with pytest.raises(ArchiveMissingCodecError) as exc_zstd:
        zstd_decompress(b"data", 10)
    assert str(exc_zstd.value) == ZSTD_INSTALL_HINT


def test_base_decompression_helpers_verify_expected_size():
    payload = b"verified-payload-bytes"
    zstd_data = zstandard.ZstdCompressor().compress(payload)
    lz4f_data = lz4.frame.compress(payload)
    lz4b_data = lz4.block.compress(payload, store_size=False)
    alone = lzma.compress(payload, format=lzma.FORMAT_ALONE)
    lzma1_data = alone[:5] + alone[13:]
    zlib_data = zlib.compress(payload)
    gzip_data = gzip.compress(payload)

    # Exact expected_size succeeds
    assert zstd_decompress(zstd_data, len(payload), expected_size=len(payload)) == payload
    assert zstd_decompress(zstd_data, expected_size=len(payload)) == payload
    assert lz4_frame_decompress(lz4f_data, expected_size=len(payload)) == payload
    assert lz4_block_decompress(lz4b_data, len(payload), expected_size=len(payload)) == payload
    assert lzma1_decompress(lzma1_data, len(payload), expected_size=len(payload)) == payload
    assert inflate(zlib_data, expected_size=len(payload)) == payload
    assert gzip_decompress(gzip_data, expected_size=len(payload)) == payload

    # Corrupt gzip stream raises ArchiveCorruptError
    with pytest.raises(ArchiveCorruptError):
        gzip_decompress(b"not-gzip")

    # Short (expected > actual), oversized (expected < actual), and negative expected_size all raise
    for bad_size in (len(payload) + 10, len(payload) - 5, -1):
        with pytest.raises(ArchiveCorruptError):
            zstd_decompress(zstd_data, expected_size=bad_size)
        with pytest.raises(ArchiveCorruptError):
            lz4_frame_decompress(lz4f_data, expected_size=bad_size)
        with pytest.raises(ArchiveCorruptError):
            lz4_block_decompress(lz4b_data, max(len(payload), bad_size), expected_size=bad_size)
        with pytest.raises(ArchiveCorruptError):
            lzma1_decompress(lzma1_data, len(payload), expected_size=bad_size)
        with pytest.raises(ArchiveCorruptError):
            inflate(zlib_data, expected_size=bad_size)
        with pytest.raises(ArchiveCorruptError):
            gzip_decompress(gzip_data, expected_size=bad_size)


# ================================================================================================
# 2. GodotPack
# ================================================================================================

def _build_godot_pck(
    fmt: int,
    files: dict[str, bytes] | list[tuple[str, bytes, int]],
    files_base_extra: int = 0,
    *,
    flags: int = 0,
    files_base_offset: int = 0,
) -> bytes:
    items = [(name, data, 0) for name, data in files.items()] if isinstance(files, dict) else list(files)
    header = bytearray(b"GDPC" + struct.pack("<4I", fmt, 4, 2, 0))
    if fmt == 2:
        header += struct.pack("<IQ", flags, 0)  # flags, files_base placeholder
    header += b"\0" * 64
    header += struct.pack("<I", len(items))

    # Compute directory size first
    entries_meta = []
    dir_size = 0
    for name, data, fflags in items:
        raw_name = ("res://" + name).encode("utf-8")
        padded = raw_name + b"\0" * ((4 - len(raw_name) % 4) % 4)
        dir_size += 4 + len(padded) + 16 + 16 + (4 if fmt == 2 else 0)
        entries_meta.append((padded, data, fflags))

    data_start = len(header) + dir_size + files_base_extra
    if fmt == 2:
        struct.pack_into("<Q", header, 24, data_start + files_base_offset)

    directory = bytearray()
    payload = bytearray(b"\0" * files_base_extra)
    cur = 0 if fmt == 2 else data_start
    for padded, data, fflags in entries_meta:
        directory += struct.pack("<I", len(padded)) + padded
        directory += struct.pack("<QQ", cur, len(data))
        directory += hashlib.md5(data).digest()
        if fmt == 2:
            directory += struct.pack("<I", fflags)
        payload += data
        cur += len(data)
    return bytes(header + directory + payload)


def test_godot_format_3_rejected_with_unsupported_version(tmp_path: Path):
    p = tmp_path / "godot45.pck"
    p.write_bytes(b"GDPC" + struct.pack("<4I", 3, 4, 5, 0) + b"\0" * 100)
    with pytest.raises(ArchiveUnsupportedVersionError, match="format 3"):
        GodotPack(p)


def test_godot_embedded_format_1_applies_base_offset(tmp_path: Path):
    pck = _build_godot_pck(1, {"locale/en.csv": b"id,en\nhi,Hello\n"})
    exe_stub = b"MZ" + b"\x90" * 126  # 128-byte executable prefix
    embedded = exe_stub + pck + struct.pack("<Q", len(pck)) + b"GDPC"
    p = tmp_path / "game.exe"
    p.write_bytes(embedded)
    with GodotPack(p) as ar:
        assert ar.read("locale/en.csv") == b"id,en\nhi,Hello\n"


def test_godot_tiny_file_and_truncated_payload(tmp_path: Path):
    tiny = tmp_path / "tiny.pck"
    tiny.write_bytes(b"XXXX")  # < 12 bytes, non-GDPC
    with pytest.raises(ArchiveCorruptError):
        GodotPack(tiny)

    pck = _build_godot_pck(2, {"a.txt": b"A" * 50})
    trunc = tmp_path / "trunc.pck"
    trunc.write_bytes(pck[:-40])  # only 10 bytes of payload remain
    with GodotPack(trunc) as ar:
        with pytest.raises(ArchiveCorruptError, match="truncated"):
            ar.read("a.txt")


def test_godot_embedded_format_2_pack_rel_filebase(tmp_path: Path):
    exe_stub = b"MZ" + b"\x90" * 126  # 128-byte executable prefix
    payload = b"id,en\nhi,Hello from v2\n"

    # flags=0: files_base is an absolute file offset (already includes len(exe_stub))
    pck_abs = _build_godot_pck(2, {"locale/en.csv": payload}, flags=0, files_base_offset=len(exe_stub))
    p_abs = tmp_path / "game_abs.exe"
    p_abs.write_bytes(exe_stub + pck_abs + struct.pack("<Q", len(pck_abs)) + b"GDPC")
    with GodotPack(p_abs) as ar:
        assert ar.read("locale/en.csv") == payload

    # flags=2 (PACK_REL_FILEBASE): files_base is relative to the embedded PCK start
    pck_rel = _build_godot_pck(2, {"locale/en.csv": payload}, flags=2, files_base_offset=0)
    p_rel = tmp_path / "game_rel.exe"
    p_rel.write_bytes(exe_stub + pck_rel + struct.pack("<Q", len(pck_rel)) + b"GDPC")
    with GodotPack(p_rel) as ar:
        assert ar.read("locale/en.csv") == payload


def test_godot_format_2_skips_pack_file_removal_tombstones(tmp_path: Path):
    pck = _build_godot_pck(
        2,
        [
            ("locale/keep.csv", b"keep", 0),
            ("locale/deleted.csv", b"old-content", 0),
            ("locale/deleted.csv", b"", 2),      # PACK_FILE_REMOVAL removes prior entry
            ("locale/never_existed.csv", b"", 2),  # standalone tombstone
        ],
    )
    p = tmp_path / "patch.pck"
    p.write_bytes(pck)
    with GodotPack(p) as ar:
        assert [m.name for m in ar.members()] == ["locale/keep.csv"]
        assert ar.read("locale/keep.csv") == b"keep"
        with pytest.raises(ArchiveError, match="not in"):
            ar.read("locale/deleted.csv")
        with pytest.raises(ArchiveError, match="not in"):
            ar.read("locale/never_existed.csv")


# ================================================================================================
# 3. IoStore & IoStoreArchive
# ================================================================================================

def _build_utoc(
    *,
    version: int = 5,
    chunks: list[tuple[bytes, int, int]] | None = None,
    blocks: list[tuple[int, int, int, int]] | None = None,
    methods: list[str] | None = None,
    signature: bytes = b"",
    dir_bytes: bytes = b"",
    block_size: int = 65536,
    flags: int = 8,  # _INDEXED
) -> bytes:
    chunks = chunks or []
    blocks = blocks or []
    methods = methods or []
    method_len = 32 if methods else 0
    header_size = 144
    hdr = bytearray(header_size)
    hdr[0:16] = IOSTORE_MAGIC
    struct.pack_into(
        "<B3xIIIIIIIII",
        hdr,
        16,
        version,
        header_size,
        len(chunks),
        len(blocks),
        12,
        len(methods),
        method_len,
        block_size,
        len(dir_bytes),
        1,
    )
    hdr[80] = flags
    struct.pack_into("<IQI", hdr, 84, 0, 0, 0)

    body = bytearray()
    for cid, _, _ in chunks:
        body += cid
    for _, off, length in chunks:
        body += off.to_bytes(5, "big") + length.to_bytes(5, "big")
    for boff, bstored, bsize, bmethod in blocks:
        body += (
            boff.to_bytes(5, "little")
            + bstored.to_bytes(3, "little")
            + bsize.to_bytes(3, "little")
            + bytes([bmethod])
        )
    for m in methods:
        raw = m.encode("ascii")[:method_len]
        body += raw + b"\0" * (method_len - len(raw))
    body += signature
    body += dir_bytes
    return bytes(hdr + body)


def _build_iostore_dir(mount: str, files: list[tuple[str, int]]) -> bytes:
    out = bytearray()
    out += _pack_fstring(mount)
    # 1 root dir (name_idx=none, first_child=none, next_sib=none, first_file=0)
    none = 0xFFFFFFFF
    out += struct.pack("<I", 1)
    out += struct.pack("<IIII", none, none, none, 0 if files else none)
    out += struct.pack("<I", len(files))
    for i, (_, chunk) in enumerate(files):
        nxt = i + 1 if i + 1 < len(files) else none
        out += struct.pack("<III", i, nxt, chunk)
    out += struct.pack("<I", len(files))
    for name, _ in files:
        out += _pack_fstring(name)
    return bytes(out)


def test_iostore_unknown_version_and_corrupt_directory(tmp_path: Path):
    p = tmp_path / "future.utoc"
    p.write_bytes(_build_utoc(version=99, flags=0))
    with pytest.raises(ArchiveUnsupportedVersionError, match="TOC version 99"):
        IoStoreArchive(p)

    # Corrupt directory index must raise ArchiveCorruptError instead of returning empty dicts
    with pytest.raises(ArchiveCorruptError):
        IoStore._directory_full(b"\x10\x00\x00\x00short")

    # Truncated chunk table must raise ArchiveCorruptError instead of IndexError
    trunc = tmp_path / "trunc.utoc"
    valid = _build_utoc(chunks=[(b"\x01" * 12, 0, 10)], blocks=[(0, 10, 10, 0)], flags=0)
    trunc.write_bytes(valid[:150])
    with pytest.raises(ArchiveCorruptError):
        IoStoreArchive(trunc)


def test_iostore_signed_toc_skips_signatures(tmp_path: Path):
    payload = b"hello signed iostore"
    dir_blob = _build_iostore_dir("../../../", [("msg.uasset", 0)])
    hash_size = 32
    sig_blob = (
        struct.pack("<i", hash_size)
        + b"\xaa" * hash_size
        + b"\xbb" * hash_size
        + b"\xcc" * 20  # 1 compression block -> 20-byte SHA1 hash
    )
    utoc = tmp_path / "Signed.utoc"
    utoc.with_suffix(".ucas").write_bytes(payload)
    utoc.write_bytes(
        _build_utoc(
            chunks=[(b"\x01" * 11 + b"\x01", 0, len(payload))],
            blocks=[(0, len(payload), len(payload), 0)],
            signature=sig_blob,
            dir_bytes=dir_blob,
            flags=4 | 8,  # _SIGNED | _INDEXED
        )
    )
    with IoStoreArchive(utoc) as ar:
        assert ar.io.signed is True
        assert ar.mount == "../../../"
        assert ar.io.names == {0: "msg.uasset"}
        assert ar.read("msg.uasset") == payload


def test_iostore_signed_toc_rejects_truncated_and_negative_hash_size(tmp_path: Path):
    # Truncated before 4-byte hash_size
    trunc_hdr = tmp_path / "trunc_sig_hdr.utoc"
    trunc_hdr.write_bytes(_build_utoc(signature=b"\x20\x00", flags=4))
    with pytest.raises(ArchiveCorruptError):
        IoStoreArchive(trunc_hdr)

    # Truncated inside TocSignature / BlockSignature / SHA1 block hashes
    trunc_sig = tmp_path / "trunc_sig_body.utoc"
    trunc_sig.write_bytes(
        _build_utoc(
            chunks=[(b"\x01" * 12, 0, 10)],
            blocks=[(0, 10, 10, 0)],
            signature=struct.pack("<i", 32) + b"\xaa" * (2 * 32 + 19),
            flags=4,
        )
    )
    with pytest.raises(ArchiveCorruptError):
        IoStoreArchive(trunc_sig)

    # Negative hash_size with 0 blocks
    neg_zero = tmp_path / "neg_hash_zero_blocks.utoc"
    neg_zero.write_bytes(_build_utoc(signature=struct.pack("<i", -1), flags=4))
    with pytest.raises(ArchiveCorruptError, match="negative TOC signature hash size"):
        IoStoreArchive(neg_zero)

    # Negative hash_size that would cancel out 20 * blocks (2 * -10 + 20 * 1 == 0)
    neg_cancel = tmp_path / "neg_hash_cancel.utoc"
    neg_cancel.write_bytes(
        _build_utoc(
            chunks=[(b"\x01" * 12, 0, 10)],
            blocks=[(0, 10, 10, 0)],
            signature=struct.pack("<i", -10),
            flags=4,
        )
    )
    with pytest.raises(ArchiveCorruptError, match="negative TOC signature hash size"):
        IoStoreArchive(neg_cancel)


def test_iostore_missing_ucas_and_codec_readability(tmp_path: Path, monkeypatch):
    dir_blob = _build_iostore_dir("../../../", [("msg.uasset", 0)])
    utoc = tmp_path / "Game.utoc"
    utoc.write_bytes(
        _build_utoc(
            chunks=[(b"\x01" * 11 + b"\x01", 0, 10)],
            blocks=[(0, 10, 10, 1)],  # method 1 = Oodle
            methods=["Oodle"],
            dir_bytes=dir_blob,
        )
    )

    # Without oodle backend, members() must report readable=False with install hint
    monkeypatch.setitem(sys.modules, "ooz", None)
    monkeypatch.setattr(oodle, "_ooz", None)
    monkeypatch.setattr(oodle, "find", lambda extra_dirs=None: None)
    monkeypatch.setattr(oodle, "_LIB", None)
    with IoStoreArchive(utoc) as ar:
        ms = ar.members()
        assert len(ms) == 1
        assert ms[0].readable is False
        assert ms[0].why == oodle.INSTALL_HINT
        # Reading without .ucas raises ArchiveMissingCompanionError (never FileNotFoundError)
        with pytest.raises(ArchiveMissingCompanionError, match="Game.ucas"):
            ar.read("msg.uasset")


def test_iostore_mismatched_zlib_block_length_raises_corrupt_error(tmp_path: Path):
    dir_blob = _build_iostore_dir("../../../", [("msg.uasset", 0)])

    # Block 0 declares 16 uncompressed bytes but zlib stream inflates to only 5 bytes.
    # Block 1 is valid (16 bytes). Without length validation, reading 20 bytes would silently
    # concatenate block 1 into block 0's missing bytes.
    short_z = zlib.compress(b"SHORT")
    ok_z = zlib.compress(b"B" * 16)
    ucas_data = short_z + ok_z
    utoc = tmp_path / "ShortZlib.utoc"
    utoc.with_suffix(".ucas").write_bytes(ucas_data)
    utoc.write_bytes(
        _build_utoc(
            chunks=[(b"\x01" * 11 + b"\x01", 0, 20)],
            blocks=[
                (0, len(short_z), 16, 1),
                (len(short_z), len(ok_z), 16, 1),
            ],
            methods=["Zlib"],
            dir_bytes=dir_blob,
            block_size=16,
        )
    )
    with IoStoreArchive(utoc) as ar:
        with pytest.raises(ArchiveCorruptError, match=r"ShortZlib\.utoc.*block 0.*5.*expected 16"):
            ar.read("msg.uasset")

    # Oversized zlib block (20 bytes instead of declared 16) must also be rejected
    long_z = zlib.compress(b"X" * 20)
    utoc_long = tmp_path / "LongZlib.utoc"
    utoc_long.with_suffix(".ucas").write_bytes(long_z)
    utoc_long.write_bytes(
        _build_utoc(
            chunks=[(b"\x01" * 11 + b"\x01", 0, 16)],
            blocks=[(0, len(long_z), 16, 1)],
            methods=["Zlib"],
            dir_bytes=dir_blob,
            block_size=16,
        )
    )
    with IoStoreArchive(utoc_long) as ar:
        with pytest.raises(ArchiveCorruptError, match=r"LongZlib\.utoc.*block 0.*20.*expected 16"):
            ar.read("msg.uasset")

    # Exact-length zlib block succeeds
    utoc_ok = tmp_path / "GoodZlib.utoc"
    utoc_ok.with_suffix(".ucas").write_bytes(ok_z)
    utoc_ok.write_bytes(
        _build_utoc(
            chunks=[(b"\x01" * 11 + b"\x01", 0, 16)],
            blocks=[(0, len(ok_z), 16, 1)],
            methods=["Zlib"],
            dir_bytes=dir_blob,
            block_size=16,
        )
    )
    with IoStoreArchive(utoc_ok) as ar:
        assert ar.read("msg.uasset") == b"B" * 16


# ================================================================================================
# 4. UnrealPak
# ================================================================================================

def test_uepak_truncated_index_and_payload_and_lz4_why(tmp_path: Path, monkeypatch):
    pak_path = tmp_path / "test.pak"
    write_patch_pak(pak_path, {"Game/Content/a.txt": b"A" * 50})
    raw = bytearray(pak_path.read_bytes())

    # Corrupt index_offset in footer to point past EOF
    bad_idx = tmp_path / "bad_idx.pak"
    bad = bytearray(raw)
    # v8 footer is 221 bytes; index_offset is at footer_start + 17 + 8
    fstart = len(bad) - 221
    struct.pack_into("<q", bad, fstart + 17 + 8, 999999)
    bad_idx.write_bytes(bytes(bad))
    with pytest.raises(ArchiveCorruptError):
        UnrealPak(bad_idx)

    # Truncated uncompressed read: alter entry size in index so it exceeds file
    with UnrealPak(pak_path) as ar:
        ar.entries["Game/Content/a.txt"].size = 5000
        with pytest.raises(ArchiveCorruptError, match="truncated"):
            ar.read("Game/Content/a.txt")

    # _why() must check has_lz4() for LZ4 entries
    monkeypatch.setitem(sys.modules, "lz4", None)
    monkeypatch.setitem(sys.modules, "lz4.frame", None)
    monkeypatch.setitem(sys.modules, "lz4.block", None)
    pak = object.__new__(UnrealPak)
    pak.key = None
    pak.game_dir = None
    entry = PakEntry(offset=0, size=10, usize=10, method="LZ4")
    assert pak._why(entry) == LZ4_INSTALL_HINT


def _build_compressed_uepak(
    path: Path,
    entries: list[tuple[str, str, int, int, list[bytes]]],
    *,
    mount: str = "../../../",
) -> Path:
    """Build a synthetic v8 UnrealPak with compressed entries.

    entries: list of (name, method, usize, block_size, block_payloads)
    """
    methods = ["Zlib", "Gzip", "LZ4", "Oodle", ""]
    method_to_idx = {m: i + 1 for i, m in enumerate(methods) if m}

    def serialize_entry(offset: int, size: int, usize: int, m_idx: int, blocks: list[tuple[int, int]], bsize: int) -> bytes:
        e = struct.pack("<qqqI", offset, size, usize, m_idx)
        e += b"\0" * 20  # sha1
        if m_idx:
            e += struct.pack("<i", len(blocks))
            for bs, be in blocks:
                e += struct.pack("<qq", bs, be)
        e += b"\0" + struct.pack("<I", bsize)
        return e

    body = bytearray()
    index_records: list[tuple[str, bytes]] = []
    for name, method, usize, block_size, block_payloads in entries:
        m_idx = method_to_idx[method]
        offset = len(body)
        # Header size for v8 (uint8_method=False): 24 + 4 + 20 + 4 + 16*nblocks + 1 + 4
        hdr_size = 24 + 4 + 20 + 4 + 16 * len(block_payloads) + 1 + 4
        blocks: list[tuple[int, int]] = []
        pos = hdr_size
        for bp in block_payloads:
            blocks.append((pos, pos + len(bp)))
            pos += len(bp)
        stored_size = sum(len(bp) for bp in block_payloads)
        local_hdr = serialize_entry(0, stored_size, usize, m_idx, blocks, block_size)
        assert len(local_hdr) == hdr_size
        body += local_hdr
        for bp in block_payloads:
            body += bp
        index_hdr = serialize_entry(offset, stored_size, usize, m_idx, blocks, block_size)
        index_records.append((name, index_hdr))

    index = bytearray(_pack_fstring(mount) + struct.pack("<i", len(index_records)))
    for name, index_hdr in index_records:
        index += _pack_fstring(name) + index_hdr

    index_offset = len(body)
    footer = b"\0" * 16 + b"\0"  # encryption key guid + encrypted_index=0
    footer += struct.pack("<IIqq", UE_MAGIC, 8, index_offset, len(index)) + hashlib.sha1(index).digest()
    for m in methods:
        raw_m = m.encode("ascii")
        footer += raw_m + b"\0" * (32 - len(raw_m))
    assert len(footer) == 221
    path.write_bytes(bytes(body) + bytes(index) + footer)
    return path


def test_uepak_read_enforces_exact_block_and_total_lengths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pak_path = _build_compressed_uepak(
        tmp_path / "compressed.pak",
        [
            # Valid single-block and multi-block entries
            ("ok_zlib_single.bin", "Zlib", 10, 64, [zlib.compress(b"A" * 10)]),
            ("ok_zlib_multi.bin", "Zlib", 50, 32, [zlib.compress(b"B" * 32), zlib.compress(b"C" * 18)]),
            ("ok_gzip.bin", "Gzip", 12, 64, [gzip.compress(b"G" * 12)]),
            ("ok_lz4.bin", "LZ4", 16, 64, [lz4.block.compress(b"L" * 16, store_size=False)]),
            # Single-block oversized and short Zlib / Gzip / LZ4
            ("over_zlib.bin", "Zlib", 10, 64, [zlib.compress(b"X" * 100)]),
            ("short_zlib.bin", "Zlib", 50, 64, [zlib.compress(b"X" * 10)]),
            ("over_gzip.bin", "Gzip", 10, 64, [gzip.compress(b"X" * 100)]),
            ("short_gzip.bin", "Gzip", 50, 64, [gzip.compress(b"X" * 10)]),
            ("over_lz4.bin", "LZ4", 10, 64, [lz4.block.compress(b"X" * 100, store_size=False)]),
            ("short_lz4.bin", "LZ4", 50, 64, [lz4.block.compress(b"X" * 10, store_size=False)]),
            # Multi-block overflow: block 0 decompresses to 100 bytes when block_size=32, usize=50
            ("multi_over_zlib.bin", "Zlib", 50, 32, [zlib.compress(b"Y" * 100), zlib.compress(b"Z" * 18)]),
            # Multi-block final block overflow: block 0 is 32, block 1 is 32 (expected 18)
            ("multi_tail_over_gzip.bin", "Gzip", 50, 32, [gzip.compress(b"Y" * 32), gzip.compress(b"Z" * 32)]),
            # Extra block when left == 0
            (
                "extra_block_zlib.bin",
                "Zlib",
                32,
                32,
                [zlib.compress(b"A" * 32), zlib.compress(b"B" * 1)],
            ),
            # Missing block (total output < e.usize)
            ("missing_block_zlib.bin", "Zlib", 50, 32, [zlib.compress(b"A" * 32)]),
            # Oodle entries (tested with mocked oodle backend below)
            ("oodle_ok.bin", "Oodle", 16, 16, [b"raw-oodle-ok"]),
            ("oodle_short.bin", "Oodle", 16, 16, [b"raw-oodle-short"]),
            ("oodle_over.bin", "Oodle", 16, 16, [b"raw-oodle-over"]),
        ],
    )

    monkeypatch.setattr(oodle, "available", lambda _dirs=None: True)

    def fake_oodle(raw: bytes, want: int, _dirs=None) -> bytes:
        if raw == b"raw-oodle-ok":
            return b"O" * want
        if raw == b"raw-oodle-short":
            return b"O" * (want - 4)
        return b"O" * (want + 4)

    monkeypatch.setattr(oodle, "decompress", fake_oodle)

    with UnrealPak(pak_path) as ar:
        assert ar.read("ok_zlib_single.bin") == b"A" * 10
        assert ar.read("ok_zlib_multi.bin") == b"B" * 32 + b"C" * 18
        assert ar.read("ok_gzip.bin") == b"G" * 12
        assert ar.read("ok_lz4.bin") == b"L" * 16
        assert ar.read("oodle_ok.bin") == b"O" * 16

        for bad_name in (
            "over_zlib.bin",
            "short_zlib.bin",
            "over_gzip.bin",
            "short_gzip.bin",
            "over_lz4.bin",
            "short_lz4.bin",
            "multi_over_zlib.bin",
            "multi_tail_over_gzip.bin",
            "extra_block_zlib.bin",
            "missing_block_zlib.bin",
            "oodle_short.bin",
            "oodle_over.bin",
        ):
            with pytest.raises(ArchiveCorruptError):
                ar.read(bad_name)


# ================================================================================================
# 5. Bethesda BSA & BA2
# ================================================================================================

def _build_bsa(
    version: int,
    aflags: int,
    files: list[tuple[str, str, bytes]],
    *,
    file_names_override: bytes | None = None,
) -> bytes:
    # Single folder per entry for simplicity
    folder_rec_size = 24 if version == 105 else 16
    folders_count = len(files)
    file_records_size = 0
    folder_names_size = 0
    file_names_blob = bytearray()
    for folder, fname, _ in files:
        if aflags & 0x1:
            folder_names_size += 1 + len(folder.encode("cp1252")) + 1
        file_records_size += 16
        file_names_blob += fname.encode("cp1252") + b"\0"
    if file_names_override is not None:
        file_names_blob = bytearray(file_names_override)

    folder_off = 36
    data_start = folder_off + folders_count * folder_rec_size + folder_names_size + file_records_size + (
        len(file_names_blob) if aflags & 0x2 else 0
    )

    hdr = b"BSA\0" + struct.pack(
        "<8I",
        version,
        folder_off,
        aflags,
        folders_count,
        len(files),
        folder_names_size,
        len(file_names_blob) if aflags & 0x2 else 0,
        0,
    )
    folder_recs = bytearray()
    for _ in files:
        if version == 105:
            folder_recs += struct.pack("<QIIQ", 0, 1, 0, 0)
        else:
            folder_recs += struct.pack("<QII", 0, 1, 0)

    blocks = bytearray()
    payloads = bytearray()
    cur_off = data_start
    for folder, _, body in files:
        if aflags & 0x1:
            fb = folder.encode("cp1252") + b"\0"
            blocks += bytes([len(fb)]) + fb
        blocks += struct.pack("<QII", 0, len(body), cur_off)
        payloads += body
        cur_off += len(body)

    names_sec = bytes(file_names_blob) if aflags & 0x2 else b""
    return bytes(hdr + folder_recs + blocks + names_sec + payloads)


def _build_ba2(
    version: int,
    files: list[tuple[str, bytes, int]],
    *,
    comp_method: int = 0,
    omit_names: bool = False,
) -> bytes:
    extra = b""
    if version == 2:
        extra = struct.pack("<II", 0, 0)
    elif version == 3:
        extra = struct.pack("<III", 0, 0, comp_method)
    recs_start = 24 + len(extra)
    data_start = recs_start + 36 * len(files)

    recs = bytearray()
    payloads = bytearray()
    cur_off = data_start
    for _, stored_bytes, usize in files:
        packed = len(stored_bytes) if usize != len(stored_bytes) else 0
        recs += struct.pack("<I4sIIQIII", 0, b"txt\0", 0, 0, cur_off, packed, usize, 0xBAADF00D)
        payloads += stored_bytes
        cur_off += len(stored_bytes)

    names_blob = bytearray()
    for name, _, _ in files:
        nb = name.encode("utf-8")
        names_blob += struct.pack("<H", len(nb)) + nb

    names_off = 0 if omit_names else cur_off
    hdr = b"BTDX" + struct.pack("<I4sIQ", version, b"GNRL", len(files), names_off)
    return bytes(hdr + extra + recs + payloads + (b"" if omit_names else names_blob))


def test_bsa_embedded_empty_filename_and_v105_lz4_check(tmp_path: Path, monkeypatch):
    # BSA v104 with embedded filename flag (0x100) and empty 0-byte payload
    p = tmp_path / "empty_embed.bsa"
    p.write_bytes(_build_bsa(104, 0x1 | 0x2 | 0x100, [("strings", "a.strings", b"")]))
    with BsaArchive(p) as ar:
        with pytest.raises(ArchiveCorruptError, match="embedded filename"):
            ar.read("strings/a.strings")

    # BSA v105 compressed entry checks has_lz4()
    raw_text = b"Hello Skyrim SE"
    lz4_body = struct.pack("<I", len(raw_text)) + lz4.frame.compress(raw_text)
    p105 = tmp_path / "se.bsa"
    p105.write_bytes(_build_bsa(105, 0x1 | 0x2 | 0x4, [("strings", "en.txt", lz4_body)]))
    with BsaArchive(p105) as ar:
        assert ar.members()[0].readable is True
        assert ar.read("strings/en.txt") == raw_text

    monkeypatch.setitem(sys.modules, "lz4", None)
    monkeypatch.setitem(sys.modules, "lz4.frame", None)
    monkeypatch.setitem(sys.modules, "lz4.block", None)
    with BsaArchive(p105) as ar:
        m = ar.members()[0]
        assert m.readable is False
        assert m.why == LZ4_INSTALL_HINT
        with pytest.raises(ArchiveMissingCodecError):
            ar.read("strings/en.txt")


def test_bsa_corrupt_file_name_table_and_nameless_fallback(tmp_path: Path):
    two_files = [("data", "a.txt", b"AAA"), ("data", "b.txt", b"BBB")]

    # Truncated file-name table (fewer names than entries) raises ArchiveCorruptError
    p_short = tmp_path / "short_names.bsa"
    p_short.write_bytes(_build_bsa(104, 0x1 | 0x2, two_files, file_names_override=b"a.txt\0"))
    with pytest.raises(ArchiveCorruptError, match="unterminated"):
        BsaArchive(p_short)

    # Unterminated file-name table (missing trailing NUL) raises ArchiveCorruptError
    p_unterm = tmp_path / "unterm_names.bsa"
    p_unterm.write_bytes(_build_bsa(104, 0x1 | 0x2, [("data", "a.txt", b"AAA")], file_names_override=b"a.txt"))
    with pytest.raises(ArchiveCorruptError, match="unterminated"):
        BsaArchive(p_unterm)

    # Empty filename entry in file-name table raises ArchiveCorruptError
    p_empty_entry = tmp_path / "empty_name.bsa"
    p_empty_entry.write_bytes(_build_bsa(104, 0x1 | 0x2, two_files, file_names_override=b"a.txt\0\0"))
    with pytest.raises(ArchiveCorruptError, match="empty file name"):
        BsaArchive(p_empty_entry)

    # Nameless BSA (flag 0x2 unset) preserves file{i} fallback
    p_nameless = tmp_path / "nameless.bsa"
    p_nameless.write_bytes(_build_bsa(104, 0x1, two_files))
    with BsaArchive(p_nameless) as ar:
        assert [m.name for m in ar.members()] == ["data/file0", "data/file1"]
        assert ar.read("data/file0") == b"AAA"
        assert ar.read("data/file1") == b"BBB"

    # Empty BSA with flag 0x2 set succeeds with no members
    p_zero = tmp_path / "empty.bsa"
    p_zero.write_bytes(_build_bsa(104, 0x1 | 0x2, []))
    with BsaArchive(p_zero) as ar:
        assert ar.members() == []


def test_ba2_v3_starfield_lz4_and_nameless_and_v2(tmp_path: Path, monkeypatch):
    payload = b"Hello Starfield Localization!" * 4
    lz4_payload = lz4.frame.compress(payload)
    p3 = tmp_path / "starfield.ba2"
    p3.write_bytes(_build_ba2(3, [("strings/en.txt", lz4_payload, len(payload))], comp_method=3))
    with Ba2Archive(p3) as ar:
        assert ar.members()[0].readable is True
        assert ar.read("strings/en.txt") == payload

    # Without lz4 installed: readable=False, read() raises ArchiveMissingCodecError (never zlib.error)
    monkeypatch.setitem(sys.modules, "lz4", None)
    monkeypatch.setitem(sys.modules, "lz4.frame", None)
    monkeypatch.setitem(sys.modules, "lz4.block", None)
    with Ba2Archive(p3) as ar:
        m = ar.members()[0]
        assert m.readable is False
        assert m.why == LZ4_INSTALL_HINT
        with pytest.raises(ArchiveMissingCodecError):
            ar.read("strings/en.txt")

    # BA2 v2 with zlib
    z_payload = zlib.compress(payload)
    p2 = tmp_path / "starfield_v2.ba2"
    p2.write_bytes(_build_ba2(2, [("strings/en.txt", z_payload, len(payload))]))
    with Ba2Archive(p2) as ar:
        assert ar.read("strings/en.txt") == payload

    # Nameless BA2 (names_off == 0) must raise ArchiveCorruptError instead of reading BTDX header
    nameless = tmp_path / "nameless.ba2"
    nameless.write_bytes(_build_ba2(1, [("strings/en.txt", payload, len(payload))], omit_names=True))
    with pytest.raises(ArchiveCorruptError, match="names_off=0"):
        Ba2Archive(nameless)


def test_bsa_and_ba2_short_decompressed_payloads_raise_corrupt_error(tmp_path: Path):
    # BSA v104 (zlib): header declares 100 bytes, stream inflates to 5 bytes
    bsa104_short = tmp_path / "short104.bsa"
    bsa104_body = struct.pack("<I", 100) + zlib.compress(b"short")
    bsa104_short.write_bytes(_build_bsa(104, 0x1 | 0x2 | 0x4, [("strings", "en.txt", bsa104_body)]))
    with BsaArchive(bsa104_short) as ar:
        with pytest.raises(ArchiveCorruptError, match=r"short104\.bsa.*strings/en\.txt.*5.*expected 100"):
            ar.read("strings/en.txt")

    # BSA v105 (LZ4): header declares 100 bytes, stream decompresses to 5 bytes
    bsa105_short = tmp_path / "short105.bsa"
    bsa105_body = struct.pack("<I", 100) + lz4.frame.compress(b"short")
    bsa105_short.write_bytes(_build_bsa(105, 0x1 | 0x2 | 0x4, [("strings", "en.txt", bsa105_body)]))
    with BsaArchive(bsa105_short) as ar:
        with pytest.raises(ArchiveCorruptError, match=r"short105\.bsa.*strings/en\.txt.*5.*expected 100"):
            ar.read("strings/en.txt")

    # BSA streams with trailing bytes still slice to declared usize
    bsa104_pad = tmp_path / "pad104.bsa"
    bsa104_pad.write_bytes(
        _build_bsa(104, 0x1 | 0x2 | 0x4, [("strings", "en.txt", struct.pack("<I", 5) + zlib.compress(b"helloEXTRA"))])
    )
    with BsaArchive(bsa104_pad) as ar:
        assert ar.read("strings/en.txt") == b"hello"

    bsa105_pad = tmp_path / "pad105.bsa"
    bsa105_pad.write_bytes(
        _build_bsa(105, 0x1 | 0x2 | 0x4, [("strings", "en.txt", struct.pack("<I", 5) + lz4.frame.compress(b"helloEXTRA"))])
    )
    with BsaArchive(bsa105_pad) as ar:
        assert ar.read("strings/en.txt") == b"hello"

    # BA2 zlib: record declares 100 bytes, stream inflates to 5 bytes
    ba2_zlib_short = tmp_path / "short_zlib.ba2"
    ba2_zlib_short.write_bytes(_build_ba2(1, [("strings/en.txt", zlib.compress(b"short"), 100)]))
    with Ba2Archive(ba2_zlib_short) as ar:
        with pytest.raises(ArchiveCorruptError, match=r"short_zlib\.ba2.*strings/en\.txt.*5.*expected 100"):
            ar.read("strings/en.txt")

    # BA2 v3 LZ4: record declares 100 bytes, stream decompresses to 5 bytes
    ba2_lz4_short = tmp_path / "short_lz4.ba2"
    ba2_lz4_short.write_bytes(_build_ba2(3, [("strings/en.txt", lz4.frame.compress(b"short"), 100)], comp_method=3))
    with Ba2Archive(ba2_lz4_short) as ar:
        with pytest.raises(ArchiveCorruptError, match=r"short_lz4\.ba2.*strings/en\.txt.*5.*expected 100"):
            ar.read("strings/en.txt")

    # BA2 streams with trailing bytes still slice to declared size
    ba2_zlib_pad = tmp_path / "pad_zlib.ba2"
    ba2_zlib_pad.write_bytes(_build_ba2(1, [("strings/en.txt", zlib.compress(b"helloEXTRA"), 5)]))
    with Ba2Archive(ba2_zlib_pad) as ar:
        assert ar.read("strings/en.txt") == b"hello"

    ba2_lz4_pad = tmp_path / "pad_lz4.ba2"
    ba2_lz4_pad.write_bytes(_build_ba2(3, [("strings/en.txt", lz4.frame.compress(b"helloEXTRA"), 5)], comp_method=3))
    with Ba2Archive(ba2_lz4_pad) as ar:
        assert ar.read("strings/en.txt") == b"hello"


# ================================================================================================
# 6. RenpyArchive & TotalWarPack
# ================================================================================================

def test_rpa_malformed_headers_index_and_truncation(tmp_path: Path):
    # Missing offset token
    p1 = tmp_path / "bad_hdr.rpa"
    p1.write_bytes(b"RPA-3.0\n")
    with pytest.raises(ArchiveCorruptError):
        RenpyArchive(p1)

    # Non-hex token
    p2 = tmp_path / "bad_hex.rpa"
    p2.write_bytes(b"RPA-3.0 zzzz 0000\n")
    with pytest.raises(ArchiveCorruptError):
        RenpyArchive(p2)

    # Unsupported version
    p3 = tmp_path / "future.rpa"
    p3.write_bytes(b"RPA-4.0 00000010 00000000\n")
    with pytest.raises(ArchiveUnsupportedVersionError):
        RenpyArchive(p3)

    # Malformed unpickled index shape (not a dict)
    p4 = tmp_path / "bad_shape.rpa"
    idx_bytes = zlib.compress(pickle.dumps(["not", "a", "dict"]))
    hdr = f"RPA-2.0 {25:016x}\n".encode("ascii")
    assert len(hdr) == 25
    p4.write_bytes(hdr + idx_bytes)
    with pytest.raises(ArchiveCorruptError, match="expected dict"):
        RenpyArchive(p4)

    # Truncated member payload
    p5 = tmp_path / "trunc.rpa"
    hdr = f"RPA-2.0 {35:016x}\n".encode("ascii")
    # 10 bytes of data, but index claims 500 bytes (past EOF)
    idx_bytes = zlib.compress(pickle.dumps({"script.rpy": [(len(hdr), 500, b"")]}))
    p5.write_bytes(hdr + b"0123456789" + idx_bytes)
    with RenpyArchive(p5) as ar:
        with pytest.raises(ArchiveCorruptError, match="truncated"):
            ar.read("script.rpy")


def test_twpack_truncated_index_and_payload(tmp_path: Path):
    # Unsupported version
    p0 = tmp_path / "old.pack"
    p0.write_bytes(b"PFH3" + b"\0" * 44)
    with pytest.raises(ArchiveUnsupportedVersionError):
        TotalWarPack(p0)

    # Truncated file index (count=1, index_size=2)
    p1 = tmp_path / "trunc_idx.pack"
    p1.write_bytes(b"PFH5" + struct.pack("<6I", 0, 0, 0, 1, 2, 0) + b"\x01\x00")
    with pytest.raises(ArchiveCorruptError):
        TotalWarPack(p1)

    # Truncated uncompressed payload (entry declares 50 bytes, file has 10 bytes)
    p2 = tmp_path / "trunc_data.pack"
    idx = struct.pack("<I", 50) + b"\x00" + b"text/en.loc\0"
    hdr = b"PFH5" + struct.pack("<6I", 0, 0, 0, 1, len(idx), 0)
    p2.write_bytes(hdr + idx + b"0123456789")
    with TotalWarPack(p2) as ar:
        with pytest.raises(ArchiveCorruptError, match="truncated"):
            ar.read("text/en.loc")


# ================================================================================================
# 7. Scanner resilience integration test
# ================================================================================================

def test_scanner_finishes_with_malformed_and_unsupported_archives(tmp_path: Path):
    game = tmp_path / "BrokenArchivesGame"
    (game / "localization" / "en").mkdir(parents=True)
    # Valid loose JSON with enough prose strings to be discovered
    strings = {f"line_{i}": f"This is a sample dialogue line number {i} for the game." for i in range(60)}
    (game / "localization" / "en" / "dialogue.json").write_text(json.dumps(strings), encoding="utf-8")

    # Malformed / unsupported archives across all 6 formats
    (game / "localization_godot45.pck").write_bytes(b"GDPC" + struct.pack("<4I", 3, 4, 5, 0) + b"\0" * 100)
    (game / "localization_nameless.ba2").write_bytes(
        _build_ba2(1, [("strings/en.txt", b"hello", 5)], omit_names=True)
    )
    (game / "localization_bad.rpa").write_bytes(b"RPA-3.0\n")
    (game / "localization_bad.pack").write_bytes(b"PFH5" + struct.pack("<6I", 0, 0, 0, 1, 2, 0) + b"\x01\x00")

    # Malformed UE5 .pak + future .utoc pair
    paks = game / "Game" / "Content" / "Paks"
    paks.mkdir(parents=True)
    write_patch_pak(paks / "Game-Windows.pak", {"Game/Content/a.txt": b"hello"})
    (paks / "Game-Windows.utoc").write_bytes(_build_utoc(version=99, flags=0))

    rep = scanner.scan(game, "en", "el")
    # Valid loose localization file was found
    assert any(r.path.endswith("dialogue.json") and r.format == "json" for r in rep.resources)
    # Malformed localization-named archives recorded structured failure reasons instead of crashing
    failed_paths = {r.path: r.why for r in rep.resources if r.support == "detected" and r.why}
    assert "localization_godot45.pck" in failed_paths
    assert "format 3" in failed_paths["localization_godot45.pck"]
    assert "localization_nameless.ba2" in failed_paths
    assert "localization_bad.rpa" in failed_paths
    assert "localization_bad.pack" in failed_paths


def _build_oodle_pak(out_path: Path, member_name: str, compressed_block: bytes, uncompressed_size: int) -> None:
    """Write a minimal UE v8 .pak containing a single Oodle-compressed entry."""
    block_count = 1
    header_size = 24 + 20 + 4 + 1 + 4 + 4 + 16 * block_count
    block_start = header_size
    block_end = block_start + len(compressed_block)

    def _entry_bytes(offset: int) -> bytes:
        e = struct.pack("<qqq", offset, len(compressed_block), uncompressed_size)
        e += struct.pack("<I", 1)  # method index 1 -> "Oodle"
        e += hashlib.sha1(compressed_block).digest()
        e += struct.pack("<i", block_count)
        e += struct.pack("<qq", block_start, block_end)
        e += b"\0" + struct.pack("<I", uncompressed_size)  # flags, block_size
        return e

    body = _entry_bytes(0) + compressed_block
    index = _pack_fstring("../../../") + struct.pack("<i", 1) + _pack_fstring(member_name) + _entry_bytes(0)
    methods_raw = b"Oodle".ljust(32, b"\0") + b"\0" * (32 * 4)
    footer = (
        b"\0" * 16
        + b"\0"
        + struct.pack("<IIqq", UE_MAGIC, 8, len(body), len(index))
        + hashlib.sha1(index).digest()
        + methods_raw
    )
    out_path.write_bytes(body + index + footer)


def _plant_decoy_oodle_dlls(game_dir: Path) -> None:
    (game_dir / "oo2core_9_win64.dll").write_bytes(b"MZdecoy-root")
    third_party = game_dir / "Engine" / "Binaries" / "ThirdParty" / "Oodle" / "Win64"
    third_party.mkdir(parents=True, exist_ok=True)
    (third_party / "oo2core_9_win64.dll").write_bytes(b"MZdecoy-engine")


def test_untrusted_game_folder_oodle_dll_ignored_in_pak_iostore_and_scan(tmp_path: Path, monkeypatch):
    import ctypes
    import types

    monkeypatch.delenv("LOCALIE_OODLE", raising=False)
    monkeypatch.setattr(oodle, "ROOT", tmp_path / "empty_localie_root")
    monkeypatch.setattr(oodle, "_ooz", None)
    monkeypatch.setattr(oodle, "_LIB", None)
    monkeypatch.setattr(oodle, "_TRIED", set())
    monkeypatch.setattr(oodle, "_is_windows", lambda: True)

    windll_calls: list[str] = []
    monkeypatch.setattr(ctypes, "WinDLL", lambda path: windll_calls.append(path), raising=False)

    game = tmp_path / "UntrustedGame"
    paks = game / "Game" / "Content" / "Paks"
    paks.mkdir(parents=True)
    _plant_decoy_oodle_dlls(game)

    pak_path = paks / "Game-Windows.pak"
    _build_oodle_pak(pak_path, "Game/Content/Localization/Game/en/Game.locres", b"fake-oodle", 12)

    utoc_path = paks / "Game-Windows.utoc"
    utoc_path.with_suffix(".ucas").write_bytes(b"fake-oodle")
    dir_blob = _build_iostore_dir("../../../", [("Game/Content/Localization/Game/en/Game.locres", 0)])
    utoc_path.write_bytes(
        _build_utoc(
            chunks=[(b"\x01" * 11 + b"\x01", 0, 12)],
            blocks=[(0, 10, 12, 1)],  # method 1 = Oodle
            methods=["Oodle"],
            dir_bytes=dir_blob,
        )
    )

    # Case 1: pyooz absent -> members() reports INSTALL_HINT, read() fails without WinDLL, scanner never loads DLL
    monkeypatch.setitem(sys.modules, "ooz", None)

    with UnrealPak(pak_path, game_dir=game) as pak:
        assert pak.game_dir == game
        ms = pak.members()
        assert len(ms) == 1
        assert ms[0].readable is False
        assert ms[0].why == oodle.INSTALL_HINT
        with pytest.raises(ArchiveError, match="Oodle-compressed"):
            pak.read("Game/Content/Localization/Game/en/Game.locres")

    with IoStoreArchive(utoc_path, game_dir=game) as io_ar:
        assert io_ar.io.game_dir == game
        ms = io_ar.members()
        assert len(ms) == 1
        assert ms[0].readable is False
        assert ms[0].why == oodle.INSTALL_HINT
        with pytest.raises(ArchiveMissingCodecError) as exc_info:
            io_ar.read("Game/Content/Localization/Game/en/Game.locres")
        assert str(exc_info.value) == oodle.INSTALL_HINT

    rep = scanner.scan(game, "en", "el")
    assert any("tools/oodle/" in n and "LOCALIE_OODLE" in n for n in rep.notes)
    assert windll_calls == []

    # Case 2: pyooz raises during decompression -> fallback must NOT load decoy DLL from game_dir
    fake_ooz = types.ModuleType("ooz")

    def failing_decompress(data, uncompressed_size):
        raise RuntimeError("pyooz decode error")

    fake_ooz.decompress = failing_decompress
    monkeypatch.setitem(sys.modules, "ooz", fake_ooz)
    monkeypatch.setattr(oodle, "_ooz", None)
    monkeypatch.setattr(oodle, "_LIB", None)
    monkeypatch.setattr(oodle, "_TRIED", set())

    with UnrealPak(pak_path, game_dir=game) as pak:
        with pytest.raises(ArchiveCorruptError, match="could not decompress"):
            pak.read("Game/Content/Localization/Game/en/Game.locres")

    with IoStoreArchive(utoc_path, game_dir=game) as io_ar:
        with pytest.raises(ArchiveCorruptError, match="could not decompress"):
            io_ar.read("Game/Content/Localization/Game/en/Game.locres")

    assert windll_calls == []

    # Case 3: trusted DLL via LOCALIE_OODLE still decodes both UnrealPak and IoStoreArchive
    trusted_dll = tmp_path / "trusted" / "oo2core_9_win64.dll"
    trusted_dll.parent.mkdir(parents=True)
    trusted_dll.write_bytes(b"MZtrusted")
    monkeypatch.setenv("LOCALIE_OODLE", str(trusted_dll))
    monkeypatch.setitem(sys.modules, "ooz", None)
    monkeypatch.setattr(oodle, "_ooz", None)
    monkeypatch.setattr(oodle, "_LIB", None)
    monkeypatch.setattr(oodle, "_TRIED", set())

    def fake_trusted_windll(path: str):
        windll_calls.append(path)

        class _FakeLib:
            @staticmethod
            def OodleLZ_Decompress(data, dlen, out, size, *args):
                ctypes.memmove(out, b"decoded_text", 12)
                return 12

        return _FakeLib()

    monkeypatch.setattr(ctypes, "WinDLL", fake_trusted_windll, raising=False)

    with UnrealPak(pak_path, game_dir=game) as pak:
        assert pak.members()[0].readable is True
        assert pak.read("Game/Content/Localization/Game/en/Game.locres") == b"decoded_text"

    with IoStoreArchive(utoc_path, game_dir=game) as io_ar:
        assert io_ar.members()[0].readable is True
        assert io_ar.read("Game/Content/Localization/Game/en/Game.locres") == b"decoded_text"

    assert windll_calls == [str(trusted_dll)]

