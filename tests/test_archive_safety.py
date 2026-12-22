"""Tests for BoundedReader, structured ArchiveError subclasses, codec wrappers, all six hardened
archive readers, and scanner resilience against malformed/unsupported archives."""
from __future__ import annotations

import hashlib
import io
import json
import pickle
import struct
import sys
import zlib
from pathlib import Path

import lz4.block
import lz4.frame
import pytest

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


# ================================================================================================
# 2. GodotPack
# ================================================================================================

def _build_godot_pck(fmt: int, files: dict[str, bytes], files_base_extra: int = 0) -> bytes:
    header = bytearray(b"GDPC" + struct.pack("<4I", fmt, 4, 2, 0))
    if fmt == 2:
        header += struct.pack("<IQ", 0, 0)  # flags, files_base placeholder
    header += b"\0" * 64
    header += struct.pack("<I", len(files))

    # Compute directory size first
    entries_meta = []
    dir_size = 0
    for name, data in files.items():
        raw_name = ("res://" + name).encode("utf-8")
        padded = raw_name + b"\0" * ((4 - len(raw_name) % 4) % 4)
        dir_size += 4 + len(padded) + 16 + 16 + (4 if fmt == 2 else 0)
        entries_meta.append((padded, data))

    data_start = len(header) + dir_size + files_base_extra
    if fmt == 2:
        struct.pack_into("<Q", header, 24, data_start)

    directory = bytearray()
    payload = bytearray(b"\0" * files_base_extra)
    cur = 0 if fmt == 2 else data_start
    for padded, data in entries_meta:
        directory += struct.pack("<I", len(padded)) + padded
        directory += struct.pack("<QQ", cur, len(data))
        directory += hashlib.md5(data).digest()
        if fmt == 2:
            directory += struct.pack("<I", 0)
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


# ================================================================================================
# 3. IoStore & IoStoreArchive
# ================================================================================================

def _build_utoc(
    *,
    version: int = 5,
    chunks: list[tuple[bytes, int, int]] | None = None,
    blocks: list[tuple[int, int, int, int]] | None = None,
    methods: list[str] | None = None,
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


# ================================================================================================
# 5. Bethesda BSA & BA2
# ================================================================================================

def _build_bsa(version: int, aflags: int, files: list[tuple[str, str, bytes]]) -> bytes:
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

