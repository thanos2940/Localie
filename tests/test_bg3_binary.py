"""Regression tests for BG3 binary readers/writers (.loca, .pak) and LSLib checks."""
from __future__ import annotations

import os
import struct
import subprocess
import zlib
from pathlib import Path

import lz4.block
import pytest

from localie.adapters import bg3
from localie.adapters.bg3 import game as bg3_game
from localie.adapters.bg3.loca import HEAD as LOCA_HEAD, MAGIC as LOCA_MAGIC, RECORD as LOCA_RECORD
from localie.adapters.bg3.loca import LocaEntry, LocaError, read_loca, write_loca
from localie.adapters.bg3.pak import (
    ENTRY as PAK_ENTRY,
    HEADER as PAK_HEADER,
    LEVEL_DEFAULT,
    MAGIC as PAK_MAGIC,
    METHOD_LZ4,
    METHOD_NONE,
    METHOD_ZLIB,
    METHOD_ZSTD,
    VERSION as PAK_VERSION,
    PakError,
    PakReader,
    RawPakEntry,
    write_pak,
)
from localie.archives.base import DEFAULT_MAX_DECOMPRESSED_BYTES, DEFAULT_MAX_INDEX_BYTES


def _pack_custom_pak(
    path: Path,
    entries: list[tuple[str, bytes, int, int | None, int | None]],
    *,
    flags: int = 0,
    priority: int = 0,
    list_offset_override: int | None = None,
    raw_table_override: bytes | None = None,
    count_override: int | None = None,
    compressed_size_override: int | None = None,
) -> Path:
    """Build a raw LSPK v18 pak with controllable entry metadata and header fields.

    Each entry is ``(name, payload_bytes, method_flags, disk_size_override, uncompressed_size_override)``.
    """
    packed_entries: list[bytes] = []
    body = bytearray()
    for name, payload, eflags, disk_override, size_override in entries:
        offset = PAK_HEADER.size + len(body)
        body.extend(payload)
        disk_size = len(payload) if disk_override is None else disk_override
        uncomp_size = len(payload) if size_override is None else size_override
        packed_entries.append(
            PAK_ENTRY.pack(
                name.encode("utf-8").ljust(256, b"\0"),
                offset & 0xFFFFFFFF,
                offset >> 32,
                0,
                eflags,
                disk_size,
                uncomp_size,
            )
        )
    list_offset = PAK_HEADER.size + len(body) if list_offset_override is None else list_offset_override
    if raw_table_override is None:
        table = lz4.block.compress(b"".join(packed_entries), store_size=False)
    else:
        table = raw_table_override
    count = len(packed_entries) if count_override is None else count_override
    comp_size = len(table) if compressed_size_override is None else compressed_size_override
    list_bytes = struct.pack("<II", count, comp_size) + table
    header = PAK_HEADER.pack(
        PAK_MAGIC, PAK_VERSION, list_offset, len(list_bytes), flags, priority, b"\0" * 16, 1
    )
    path.write_bytes(header + bytes(body) + list_bytes)
    return path


# ---- .loca tests ---------------------------------------------------------------------------------

def test_loca_round_trip_and_empty_tables():
    assert read_loca(write_loca([])) == []

    entries = [
        LocaEntry("h0000", 0, ""),
        LocaEntry("hffff", 0xFFFF, "Hello, Faerûn!"),
    ]
    assert read_loca(write_loca(entries)) == entries


def test_loca_allows_zero_length_entry_without_nul():
    raw = (
        LOCA_HEAD.pack(LOCA_MAGIC, 1, LOCA_HEAD.size + LOCA_RECORD.size)
        + LOCA_RECORD.pack(b"hzero".ljust(64, b"\0"), 1, 0)
    )
    assert read_loca(raw) == [LocaEntry("hzero", 1, "")]


def test_read_loca_rejects_truncated_files_and_bad_offsets():
    # Truncated header
    with pytest.raises(LocaError, match="header"):
        read_loca(b"LOCA\x00\x00")

    # Truncated record table (claims 2 records, provides none)
    with pytest.raises(LocaError, match="record table"):
        read_loca(LOCA_HEAD.pack(LOCA_MAGIC, 2, LOCA_HEAD.size + 2 * LOCA_RECORD.size))

    # texts_offset overlaps record table
    valid = write_loca([LocaEntry("h1", 1, "abc")])
    bad_overlap = LOCA_HEAD.pack(LOCA_MAGIC, 1, LOCA_HEAD.size) + valid[LOCA_HEAD.size:]
    with pytest.raises(LocaError, match="texts offset"):
        read_loca(bad_overlap)

    # texts_offset past EOF
    bad_past_eof = LOCA_HEAD.pack(LOCA_MAGIC, 1, len(valid) + 10) + valid[LOCA_HEAD.size:]
    with pytest.raises(LocaError, match="texts offset"):
        read_loca(bad_past_eof)

    # Truncated text payload
    with pytest.raises(LocaError, match="truncated text"):
        read_loca(valid[:-1])


def test_read_loca_rejects_missing_or_embedded_nul_and_bad_encoding():
    # Missing trailing NUL terminator
    no_nul = (
        LOCA_HEAD.pack(LOCA_MAGIC, 1, LOCA_HEAD.size + LOCA_RECORD.size)
        + LOCA_RECORD.pack(b"h1".ljust(64, b"\0"), 1, 3)
        + b"abc"
    )
    with pytest.raises(LocaError, match="NUL terminator"):
        read_loca(no_nul)

    # Embedded NUL byte inside text
    embedded_nul = (
        LOCA_HEAD.pack(LOCA_MAGIC, 1, LOCA_HEAD.size + LOCA_RECORD.size)
        + LOCA_RECORD.pack(b"h1".ljust(64, b"\0"), 1, 5)
        + b"a\x00bc\x00"
    )
    with pytest.raises(LocaError, match="embedded NUL"):
        read_loca(embedded_nul)

    # Invalid UTF-8 text
    bad_utf8 = (
        LOCA_HEAD.pack(LOCA_MAGIC, 1, LOCA_HEAD.size + LOCA_RECORD.size)
        + LOCA_RECORD.pack(b"h1".ljust(64, b"\0"), 1, 3)
        + b"\xff\xfe\x00"
    )
    with pytest.raises(LocaError, match="UTF-8"):
        read_loca(bad_utf8)

    # Non-ASCII handle
    bad_handle = (
        LOCA_HEAD.pack(LOCA_MAGIC, 1, LOCA_HEAD.size + LOCA_RECORD.size)
        + LOCA_RECORD.pack(b"\xffbad".ljust(64, b"\0"), 1, 2)
        + b"a\x00"
    )
    with pytest.raises(LocaError, match="ASCII"):
        read_loca(bad_handle)


def test_write_loca_rejects_embedded_nul_and_invalid_versions():
    with pytest.raises(LocaError, match="NUL"):
        write_loca([LocaEntry("h1", 1, "hello\x00world")])

    with pytest.raises(LocaError, match="NUL"):
        write_loca([LocaEntry("h\x001", 1, "hello")])

    with pytest.raises(LocaError, match="version"):
        write_loca([LocaEntry("h1", -1, "hello")])

    with pytest.raises(LocaError, match="version"):
        write_loca([LocaEntry("h1", 0x10000, "hello")])


# ---- .pak tests ----------------------------------------------------------------------------------

def test_pak_empty_archive_round_trip(tmp_path: Path):
    pak = tmp_path / "empty.pak"
    write_pak(pak, [])
    reader = PakReader(pak)
    assert reader.names() == []


def test_pak_reader_rejects_invalid_offsets_and_corrupt_table(tmp_path: Path):
    # list_offset before end of header
    bad_low = _pack_custom_pak(tmp_path / "low.pak", [], list_offset_override=8)
    with pytest.raises(PakError, match="file list offset"):
        PakReader(bad_low)

    # list_offset past EOF
    bad_high = _pack_custom_pak(tmp_path / "high.pak", [], list_offset_override=99999)
    with pytest.raises(PakError, match="file list offset"):
        PakReader(bad_high)

    # Truncated file list (compressed size exceeds file)
    truncated_list = _pack_custom_pak(
        tmp_path / "trunc_list.pak",
        [("a.txt", b"hello", METHOD_NONE, None, None)],
        compressed_size_override=9999,
    )
    with pytest.raises(PakError, match="truncated file list"):
        PakReader(truncated_list)

    # Corrupt LZ4 file list
    corrupt_list = _pack_custom_pak(
        tmp_path / "corrupt_list.pak",
        [("a.txt", b"hello", METHOD_NONE, None, None)],
        raw_table_override=b"\xff\xff\xff\xff",
    )
    with pytest.raises(PakError, match="corrupt file list"):
        PakReader(corrupt_list)

    # Decompressed table shorter than count * ENTRY.size
    valid_one_entry_table = lz4.block.compress(b"\x00" * PAK_ENTRY.size, store_size=False)
    short_table = _pack_custom_pak(
        tmp_path / "short_table.pak",
        [],
        raw_table_override=valid_one_entry_table,
        count_override=2,
    )
    with pytest.raises(PakError, match="file list size mismatch"):
        PakReader(short_table)


def test_pak_read_validates_payload_sizes_and_decompression(tmp_path: Path):
    # METHOD_NONE valid
    valid_none = _pack_custom_pak(
        tmp_path / "none_ok.pak",
        [("plain.txt", b"hello world", METHOD_NONE, 11, 11)],
    )
    assert PakReader(valid_none).read("plain.txt") == b"hello world"

    # METHOD_NONE out-of-bounds disk size is rejected at load time in PakReader.__init__
    short_read = _pack_custom_pak(
        tmp_path / "short_read.pak",
        [("plain.txt", b"hello", METHOD_NONE, 5000, 5000)],
    )
    with pytest.raises(PakError, match="out of bounds"):
        PakReader(short_read)

    # METHOD_NONE size_on_disk != size
    mismatch_none = _pack_custom_pak(
        tmp_path / "none_mismatch.pak",
        [("plain.txt", b"hello", METHOD_NONE, 5, 10)],
    )
    with pytest.raises(PakError, match="uncompressed size mismatch"):
        PakReader(mismatch_none).read("plain.txt")

    # METHOD_LZ4 corrupt payload
    corrupt_lz4 = _pack_custom_pak(
        tmp_path / "bad_lz4.pak",
        [("bad.bin", b"\xff\xff\xff\xff", METHOD_LZ4 | LEVEL_DEFAULT, 4, 32)],
    )
    with pytest.raises(PakError, match="LZ4 decompression failed"):
        PakReader(corrupt_lz4).read("bad.bin")

    # METHOD_LZ4 decompressed size mismatch
    lz4_payload = lz4.block.compress(b"hello", store_size=False)
    mismatch_lz4 = _pack_custom_pak(
        tmp_path / "mismatch_lz4.pak",
        [("bad.bin", lz4_payload, METHOD_LZ4 | LEVEL_DEFAULT, len(lz4_payload), 100)],
    )
    with pytest.raises(PakError, match="decompressed size mismatch"):
        PakReader(mismatch_lz4).read("bad.bin")

    # METHOD_ZLIB valid, corrupt, and size mismatch
    zdata = zlib.compress(b"hello zlib")
    valid_zlib = _pack_custom_pak(
        tmp_path / "zlib_ok.pak",
        [("z.txt", zdata, METHOD_ZLIB, len(zdata), 10)],
    )
    assert PakReader(valid_zlib).read("z.txt") == b"hello zlib"

    corrupt_zlib = _pack_custom_pak(
        tmp_path / "zlib_bad.pak",
        [("z.txt", b"not-zlib", METHOD_ZLIB, 8, 10)],
    )
    with pytest.raises(PakError, match="zlib decompression failed"):
        PakReader(corrupt_zlib).read("z.txt")

    mismatch_zlib = _pack_custom_pak(
        tmp_path / "zlib_mismatch.pak",
        [("z.txt", zdata, METHOD_ZLIB, len(zdata), 99)],
    )
    with pytest.raises(PakError, match="decompressed size mismatch"):
        PakReader(mismatch_zlib).read("z.txt")


def test_pak_read_unsupported_method_labels_only_zstd(tmp_path: Path):
    zstd_pak = _pack_custom_pak(
        tmp_path / "zstd.pak",
        [("a.bin", b"data", METHOD_ZSTD, 4, 4)],
    )
    with pytest.raises(PakError, match=r"\(zstd\)"):
        PakReader(zstd_pak).read("a.bin")

    unknown_pak = _pack_custom_pak(
        tmp_path / "unknown.pak",
        [("a.bin", b"data", 7, 4, 4)],
    )
    with pytest.raises(PakError, match="unsupported compression method 7") as exc_info:
        PakReader(unknown_pak).read("a.bin")
    assert "(zstd)" not in str(exc_info.value)


def test_write_pak_and_bg3_build_preserve_flags_and_clean_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    src = tmp_path / "English.pak"
    loca_bytes = write_loca([LocaEntry("h1", 1, "Hello")])
    write_pak(src, [("Localization/English/english.loca", loca_bytes)], priority=5, flags=0x03)

    reader = PakReader(src)
    assert reader.flags == 0x03
    assert reader.priority == 5

    out = tmp_path / "Built.pak"
    bg3.build(src, out, {"h1": "Γεια"})
    built_reader = PakReader(out)
    assert built_reader.flags == 0x03
    assert built_reader.priority == 5

    # .tmp cleanup on write error (entry name too long)
    bad_target = tmp_path / "fail_write.pak"
    with pytest.raises(PakError, match="path too long"):
        write_pak(bad_target, [("x" * 260, b"data")])
    assert not list(tmp_path.glob(f"*{bad_target.name}*.tmp"))
    assert not bad_target.exists()

    # .tmp cleanup on replace failure (atomic staged_file uses os.replace with randomized sibling)
    replace_target = tmp_path / "fail_replace.pak"
    orig_replace = os.replace
    seen_tmps: list[Path] = []

    def failing_replace(src, dst, *a, **kw):
        if Path(dst) == replace_target:
            seen_tmps.append(Path(src))
            raise PermissionError("locked")
        return orig_replace(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(PermissionError):
        write_pak(replace_target, [("a.txt", b"ok")])
    assert not replace_target.exists()
    assert seen_tmps
    assert seen_tmps[0].parent == tmp_path
    assert seen_tmps[0].name != replace_target.name + ".tmp"
    assert not seen_tmps[0].exists()
    assert not list(tmp_path.glob(f"*{replace_target.name}*.tmp"))


def test_write_pak_rejects_embedded_nul_and_cleans_tmp(tmp_path: Path):
    target = tmp_path / "nul_name.pak"
    with pytest.raises(PakError, match="NUL"):
        write_pak(target, [("a\x00b.txt", b"payload")])
    assert not target.exists()
    assert not list(tmp_path.glob(f".{target.name}.*.tmp"))


def test_bg3_build_supports_loca_xml_backups_and_cleans_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    entries = [LocaEntry("h1", 1, "Hello"), LocaEntry("h2", 2, "World")]

    # Standalone .loca source
    src_loca = tmp_path / "english.loca"
    src_loca.write_bytes(write_loca(entries))
    out_loca = tmp_path / "out.loca"
    rep = bg3.build(src_loca, out_loca, {"h1": "Γεια"})
    assert rep == {"entries": 2, "replaced": 1, "main": "english.loca", "files": 1}
    assert bg3.extract(out_loca) == [LocaEntry("h1", 1, "Γεια"), LocaEntry("h2", 2, "World")]

    # .loca backup with .localie-original suffix (content-based detection)
    backup_loca = tmp_path / "english.loca.localie-original"
    backup_loca.write_bytes(write_loca(entries))
    out_loca_bak = tmp_path / "out_from_bak.loca"
    rep_bak = bg3.build(backup_loca, out_loca_bak, {"h2": "Κόσμος"})
    assert rep_bak == {"entries": 2, "replaced": 1, "main": "english.loca.localie-original", "files": 1}
    assert bg3.extract(out_loca_bak) == [LocaEntry("h1", 1, "Hello"), LocaEntry("h2", 2, "Κόσμος")]

    # Standalone .xml source and UTF-8 BOM .localie-original backup
    xml_text = bg3.to_xml(entries)
    src_xml = tmp_path / "english.xml"
    src_xml.write_text(xml_text, encoding="utf-8")
    out_xml = tmp_path / "out.xml"
    rep_xml = bg3.build(src_xml, out_xml, {"h1": "Γεια"})
    assert rep_xml == {"entries": 2, "replaced": 1, "main": "english.xml", "files": 1}
    assert bg3.extract(out_xml) == [LocaEntry("h1", 1, "Γεια"), LocaEntry("h2", 2, "World")]

    backup_xml = tmp_path / "english.xml.localie-original"
    backup_xml.write_bytes(b"\xef\xbb\xbf" + xml_text.encode("utf-8"))
    out_xml_bak = tmp_path / "out_from_bak.xml"
    bg3.build(backup_xml, out_xml_bak, {"h2": "Κόσμος"})
    assert bg3.extract(out_xml_bak) == [LocaEntry("h1", 1, "Hello"), LocaEntry("h2", 2, "Κόσμος")]

    # Unsupported source file raises ValueError
    unsupported = tmp_path / "notes.txt"
    unsupported.write_text("just plain text", encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported source file"):
        bg3.build(unsupported, tmp_path / "out.txt", {"h1": "Γεια"})

    # Atomic .tmp cleanup on replace failure for .loca and .xml
    fail_loca = tmp_path / "locked.loca"
    fail_xml = tmp_path / "locked.xml"
    orig_replace = os.replace
    seen_tmps: list[Path] = []

    def failing_replace(src, dst, *a, **kw):
        if Path(dst) in (fail_loca, fail_xml):
            seen_tmps.append(Path(src))
            raise PermissionError("locked")
        return orig_replace(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(PermissionError):
        bg3.build(src_loca, fail_loca, {"h1": "Γεια"})
    assert not fail_loca.exists()
    assert not list(tmp_path.glob(f"*{fail_loca.name}*.tmp"))

    with pytest.raises(PermissionError):
        bg3.build(src_xml, fail_xml, {"h1": "Γεια"})
    assert not fail_xml.exists()
    assert not list(tmp_path.glob(f"*{fail_xml.name}*.tmp"))
    assert len(seen_tmps) >= 2
    assert all(not p.exists() for p in seen_tmps)


def test_bg3_verify_build_skips_lslib_for_non_pak_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from localie.adapters.bg3 import lslib

    loca_out = tmp_path / "english.loca"
    loca_out.write_bytes(write_loca([LocaEntry("h1", 1, "Hello")]))
    xml_out = tmp_path / "english.xml"
    xml_out.write_text(bg3.to_xml([LocaEntry("h1", 1, "Hello")]), encoding="utf-8")

    monkeypatch.setattr(lslib, "available", lambda: True)
    monkeypatch.setattr(
        lslib,
        "list_package",
        lambda path: (_ for _ in ()).throw(AssertionError(f"lslib.list_package should not be called for {path}")),
    )
    assert bg3.verify_build(loca_out) == {}
    assert bg3.verify_build(xml_out) == {}


# ---- LSLib / character_names tests ---------------------------------------------------------------

def test_character_names_raises_on_divine_failure_and_cleans_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pak = tmp_path / "Gustav.pak"
    write_pak(pak, [("Mods/Gustav/Levels/Test/Characters/_merged.lsf", b"LSF!")])
    fake_divine = tmp_path / "Divine.exe"
    fake_divine.write_bytes(b"stub")
    work_dir = tmp_path / "work"

    monkeypatch.setattr(bg3_game, "LSLIB_DIVINE", fake_divine)

    def fake_run(cmd, **kwargs):
        assert kwargs.get("timeout") == 1800
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Fatal: corrupt LSF resource\n")

    monkeypatch.setattr(bg3_game.subprocess_supervisor, "run_captured", fake_run)

    with pytest.raises(RuntimeError, match=r"exit code 1.*corrupt LSF resource"):
        bg3_game.character_names([pak], work_dir, lambda _: None)

    assert not (work_dir / "characters").exists()


def test_character_names_returns_empty_without_lslib_or_files_and_cleans_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    work_dir = tmp_path / "work"
    empty_pak = tmp_path / "Empty.pak"
    write_pak(empty_pak, [("Mods/Gustav/other.txt", b"hi")])

    # No character files -> {} and scratch directory cleaned up
    assert bg3_game.character_names([empty_pak], work_dir, lambda _: None) == {}
    assert not (work_dir / "characters").exists()

    # Character file present but LSLIB_DIVINE missing -> {} and scratch directory cleaned up
    char_pak = tmp_path / "Chars.pak"
    write_pak(char_pak, [("Mods/Gustav/Levels/Test/Characters/_merged.lsf", b"LSF!")])
    monkeypatch.setattr(bg3_game, "LSLIB_DIVINE", tmp_path / "missing-divine.exe")
    assert bg3_game.character_names([char_pak], work_dir, lambda _: None) == {}
    assert not (work_dir / "characters").exists()


# ---- Hardening regression tests ------------------------------------------------------------------

def test_pak_reader_enforces_index_size_and_entry_bounds_at_load_time(tmp_path: Path):
    # 1. Oversized file list count * ENTRY.size > DEFAULT_MAX_INDEX_BYTES
    over_count = (DEFAULT_MAX_INDEX_BYTES // PAK_ENTRY.size) + 1
    oversized_index = _pack_custom_pak(
        tmp_path / "oversized_index.pak",
        [],
        raw_table_override=b"\x00",
        count_override=over_count,
    )
    with pytest.raises(PakError, match="exceeds maximum allowed size"):
        PakReader(oversized_index)

    # 2. Entry with part != 0 rejected at load time
    bad_part_entry = PAK_ENTRY.pack(
        b"a.txt".ljust(256, b"\0"), PAK_HEADER.size, 0, 99, METHOD_NONE, 4, 4
    )
    bad_part_pak = _pack_custom_pak(
        tmp_path / "bad_part.pak",
        [("dummy", b"1234", METHOD_NONE, 4, 4)],
        raw_table_override=lz4.block.compress(bad_part_entry, store_size=False),
        count_override=1,
    )
    with pytest.raises(PakError, match="multi-part entry"):
        PakReader(bad_part_pak)

    # 3. Entry with offset < HEADER.size rejected at load time
    low_off_entry = PAK_ENTRY.pack(
        b"a.txt".ljust(256, b"\0"), 4, 0, 0, METHOD_NONE, 4, 4
    )
    low_off_pak = _pack_custom_pak(
        tmp_path / "low_off.pak",
        [("dummy", b"1234", METHOD_NONE, 4, 4)],
        raw_table_override=lz4.block.compress(low_off_entry, store_size=False),
        count_override=1,
    )
    with pytest.raises(PakError, match="out of bounds"):
        PakReader(low_off_pak)

    # 4. Entry with huge offset past file_size rejected at load time
    huge_off_entry = PAK_ENTRY.pack(
        b"a.txt".ljust(256, b"\0"), 0x7FFFFFFF, 0, 0, METHOD_NONE, 4, 4
    )
    huge_off_pak = _pack_custom_pak(
        tmp_path / "huge_off.pak",
        [("dummy", b"1234", METHOD_NONE, 4, 4)],
        raw_table_override=lz4.block.compress(huge_off_entry, store_size=False),
        count_override=1,
    )
    with pytest.raises(PakError, match="out of bounds"):
        PakReader(huge_off_pak)

    # 5. Entry overlapping file list (offset + size_on_disk > list_offset) rejected at load time
    overlap_entry = PAK_ENTRY.pack(
        b"a.txt".ljust(256, b"\0"), PAK_HEADER.size, 0, 0, METHOD_NONE, 10, 10
    )
    overlap_pak = _pack_custom_pak(
        tmp_path / "overlap.pak",
        [("dummy", b"1234", METHOD_NONE, 4, 4)],
        raw_table_override=lz4.block.compress(overlap_entry, store_size=False),
        count_override=1,
    )
    with pytest.raises(PakError, match="out of bounds"):
        PakReader(overlap_pak)


def test_pak_reader_blocks_zlib_bomb_and_oversized_lz4_declaration(tmp_path: Path):
    # 50 MiB zlib bomb declaring e.size = 16 must fail without expanding past 16 bytes
    bomb_payload = zlib.compress(b"\x00" * (50 * 1024 * 1024), level=9)
    bomb_pak = _pack_custom_pak(
        tmp_path / "zlib_bomb.pak",
        [("bomb.bin", bomb_payload, METHOD_ZLIB, len(bomb_payload), 16)],
    )
    with pytest.raises(PakError, match="exceeded maximum output size"):
        PakReader(bomb_pak).read("bomb.bin")

    # LZ4 member declaring uncompressed size > DEFAULT_MAX_DECOMPRESSED_BYTES
    tiny_lz4 = lz4.block.compress(b"tiny", store_size=False)
    oversized_lz4 = _pack_custom_pak(
        tmp_path / "oversized_lz4.pak",
        [("big.bin", tiny_lz4, METHOD_LZ4 | LEVEL_DEFAULT, len(tiny_lz4), DEFAULT_MAX_DECOMPRESSED_BYTES + 1)],
    )
    with pytest.raises(PakError, match="exceeds maximum output size"):
        PakReader(oversized_lz4).read("big.bin")


def test_bg3_build_raw_passthrough_preserves_zstd_and_duplicate_entries(tmp_path: Path):
    loca_small = write_loca([LocaEntry("h0", 1, "Small")])
    loca_main = write_loca([LocaEntry("h1", 1, "Hello"), LocaEntry("h2", 2, "World")])
    loca_main_lz4 = lz4.block.compress(loca_main, store_size=False)
    loca_small_lz4 = lz4.block.compress(loca_small, store_size=False)
    zstd_raw = b"\x28\xb5\x2f\xfdFAKE_ZSTD_PAYLOAD_BYTES"
    zlib_raw = zlib.compress(b"zlib auxiliary data")
    plain_raw = b"plain auxiliary data"
    dup_one = b"duplicate-payload-1"
    dup_two = b"duplicate-payload-2-longer"

    src = _pack_custom_pak(
        tmp_path / "Mod.pak",
        [
            ("Localization/English/english.loca", loca_small_lz4, METHOD_LZ4 | LEVEL_DEFAULT, len(loca_small_lz4), len(loca_small)),
            ("Localization/English/english.loca", loca_main_lz4, METHOD_LZ4 | LEVEL_DEFAULT, len(loca_main_lz4), len(loca_main)),
            ("Mods/MyMod/meta.lsx", zstd_raw, METHOD_ZSTD | LEVEL_DEFAULT, len(zstd_raw), 1234),
            ("Mods/MyMod/data.bin", zlib_raw, METHOD_ZLIB, len(zlib_raw), len(b"zlib auxiliary data")),
            ("Mods/MyMod/readme.txt", plain_raw, METHOD_NONE, len(plain_raw), len(plain_raw)),
            ("Mods/MyMod/dup.bin", dup_one, METHOD_NONE, len(dup_one), len(dup_one)),
            ("Mods/MyMod/dup.bin", dup_two, METHOD_ZSTD, len(dup_two), 999),
        ],
        priority=7,
        flags=0x05,
    )

    out = tmp_path / "nested" / "dir" / "Mod_Built.pak"
    report = bg3.build(src, out, {"h1": "Γεια"})
    assert report == {
        "entries": 2,
        "replaced": 1,
        "main": "Localization/English/english.loca",
        "files": 7,
    }

    built = PakReader(out)
    assert built.priority == 7
    assert built.flags == 0x05
    assert len(built.entries) == 7

    # Duplicate smaller .loca entry was preserved raw; larger main .loca was updated
    assert built.read_entry(built.entries[0]) == loca_small
    assert bg3.extract(out) == [LocaEntry("h1", 1, "Γεια"), LocaEntry("h2", 2, "World")]

    # ZSTD auxiliary entry kept verbatim bytes, flags, size_on_disk, and declared size
    zstd_entry = built.entries[2]
    assert zstd_entry.name == "Mods/MyMod/meta.lsx"
    assert zstd_entry.flags == (METHOD_ZSTD | LEVEL_DEFAULT)
    assert zstd_entry.size_on_disk == len(zstd_raw)
    assert zstd_entry.size == 1234
    assert built.read_raw(zstd_entry) == zstd_raw

    # Zlib and plain auxiliary entries kept verbatim
    assert built.entries[3].flags == METHOD_ZLIB
    assert built.read_entry(built.entries[3]) == b"zlib auxiliary data"
    assert built.entries[4].flags == METHOD_NONE
    assert built.read_entry(built.entries[4]) == plain_raw

    # Duplicate entries preserved independently with original payloads and flags
    assert built.entries[5].name == "Mods/MyMod/dup.bin"
    assert built.entries[5].flags == METHOD_NONE
    assert built.read_raw(built.entries[5]) == dup_one
    assert built.entries[6].name == "Mods/MyMod/dup.bin"
    assert built.entries[6].flags == METHOD_ZSTD
    assert built.entries[6].size == 999
    assert built.read_raw(built.entries[6]) == dup_two

    # Direct write_pak with RawPakEntry also works cleanly
    raw_out = tmp_path / "direct_raw" / "out.pak"
    write_pak(raw_out, [RawPakEntry("z.bin", zstd_raw, METHOD_ZSTD, 42)])
    raw_reader = PakReader(raw_out)
    assert raw_reader.entries[0].flags == METHOD_ZSTD
    assert raw_reader.entries[0].size == 42
    assert raw_reader.read_raw(raw_reader.entries[0]) == zstd_raw


def test_write_pak_and_bg3_build_create_parents_and_reject_symlinks(tmp_path: Path):
    # Creates missing nested parent directories
    nested_pak = tmp_path / "a" / "b" / "c" / "out.pak"
    write_pak(nested_pak, [("hello.txt", b"world")])
    assert PakReader(nested_pak).read("hello.txt") == b"world"

    # Rejects symlink destination for write_pak and _write_atomic/bg3.build
    real_target = tmp_path / "real.pak"
    real_target.write_bytes(b"original-sentinel")
    link_pak = tmp_path / "link.pak"
    try:
        link_pak.symlink_to(real_target)
    except OSError:
        pytest.skip("symlinks not permitted in this environment")

    with pytest.raises(ValueError, match="symlink"):
        write_pak(link_pak, [("a.txt", b"overwrite")])
    assert real_target.read_bytes() == b"original-sentinel"

    src_loca = tmp_path / "src.loca"
    src_loca.write_bytes(write_loca([LocaEntry("h1", 1, "Hi")]))
    link_loca = tmp_path / "link.loca"
    link_loca.symlink_to(real_target)
    with pytest.raises(ValueError, match="symlink"):
        bg3.build(src_loca, link_loca, {"h1": "Γεια"})
    assert real_target.read_bytes() == b"original-sentinel"


def test_read_xml_rejects_malformed_missing_uid_and_bad_version(tmp_path: Path):
    # Malformed XML
    malformed = tmp_path / "malformed.xml"
    malformed.write_text('<?xml version="1.0"?><contentList><content contentuid="h1">unclosed', encoding="utf-8")
    with pytest.raises(LocaError, match="malformed XML"):
        bg3.extract(malformed)
    with pytest.raises(LocaError, match="malformed XML"):
        bg3.build(malformed, tmp_path / "out1.xml", {})

    # Missing contentuid attribute
    missing_uid = tmp_path / "missing_uid.xml"
    missing_uid.write_text('<?xml version="1.0"?><contentList><content version="1">Hello</content></contentList>', encoding="utf-8")
    with pytest.raises(LocaError, match="contentuid"):
        bg3.extract(missing_uid)
    with pytest.raises(LocaError, match="contentuid"):
        bg3.build(missing_uid, tmp_path / "out2.xml", {})

    # Empty / whitespace contentuid attribute
    empty_uid = tmp_path / "empty_uid.xml"
    empty_uid.write_text('<?xml version="1.0"?><contentList><content contentuid="   " version="1">Hello</content></contentList>', encoding="utf-8")
    with pytest.raises(LocaError, match="contentuid"):
        bg3.extract(empty_uid)

    # Non-integer version
    bad_ver = tmp_path / "bad_ver.xml"
    bad_ver.write_text('<?xml version="1.0"?><contentList><content contentuid="h1" version="abc">Hello</content></contentList>', encoding="utf-8")
    with pytest.raises(LocaError, match="invalid version"):
        bg3.extract(bad_ver)

    # Out-of-range version (negative and > 0xFFFF)
    neg_ver = tmp_path / "neg_ver.xml"
    neg_ver.write_text('<?xml version="1.0"?><contentList><content contentuid="h1" version="-1">Hello</content></contentList>', encoding="utf-8")
    with pytest.raises(LocaError, match="version out of range"):
        bg3.extract(neg_ver)

    high_ver = tmp_path / "high_ver.xml"
    high_ver.write_text('<?xml version="1.0"?><contentList><content contentuid="h1" version="70000">Hello</content></contentList>', encoding="utf-8")
    with pytest.raises(LocaError, match="version out of range"):
        bg3.extract(high_ver)


# ---- Safety hardening tests (bounded decompression, pathguard, atomic staging) -------------------

def test_pak_reader_enforces_index_and_decompression_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from localie.adapters.bg3 import pak as bg3_pak
    from localie.archives.base import ArchiveMissingCodecError, DEFAULT_MAX_DECOMPRESSED_BYTES, DEFAULT_MAX_INDEX_BYTES

    # 1. File list count * ENTRY.size exceeding DEFAULT_MAX_INDEX_BYTES fails cleanly with PakError
    too_many_entries = (DEFAULT_MAX_INDEX_BYTES // PAK_ENTRY.size) + 1
    oversized_index = _pack_custom_pak(
        tmp_path / "huge_index.pak",
        [],
        raw_table_override=b"\x00",
        count_override=too_many_entries,
    )
    with pytest.raises(PakError, match="exceeds maximum"):
        PakReader(oversized_index)

    # 2. Entry offset before HEADER.size or past EOF fails cleanly
    bad_off_pak = _pack_custom_pak(
        tmp_path / "bad_off.pak",
        [("a.txt", b"hello", METHOD_NONE, 5, 5)],
    )
    reader = PakReader(bad_off_pak)
    reader.entries[0].offset = 4
    with pytest.raises(PakError, match="out of bounds"):
        reader.read("a.txt")

    # 3. METHOD_NONE declared size above DEFAULT_MAX_DECOMPRESSED_BYTES fails with PakError
    none_big = _pack_custom_pak(
        tmp_path / "none_big.pak",
        [("big.bin", b"abcd", METHOD_NONE, 4, DEFAULT_MAX_DECOMPRESSED_BYTES + 1)],
    )
    with pytest.raises(PakError, match="exceeds maximum"):
        PakReader(none_big).read("big.bin")

    # 4. METHOD_LZ4 declared size above DEFAULT_MAX_DECOMPRESSED_BYTES fails with PakError
    lz4_small = lz4.block.compress(b"hello", store_size=False)
    lz4_big = _pack_custom_pak(
        tmp_path / "lz4_big.pak",
        [("bomb.lz4", lz4_small, METHOD_LZ4 | LEVEL_DEFAULT, len(lz4_small), DEFAULT_MAX_DECOMPRESSED_BYTES + 1)],
    )
    with pytest.raises(PakError, match="exceeds maximum"):
        PakReader(lz4_big).read("bomb.lz4")

    # 5. METHOD_ZLIB declared size above DEFAULT_MAX_DECOMPRESSED_BYTES fails with PakError
    z_small = zlib.compress(b"hello")
    z_big_declared = _pack_custom_pak(
        tmp_path / "z_big_decl.pak",
        [("bomb_decl.z", z_small, METHOD_ZLIB, len(z_small), DEFAULT_MAX_DECOMPRESSED_BYTES + 1)],
    )
    with pytest.raises(PakError, match="exceeds maximum"):
        PakReader(z_big_declared).read("bomb_decl.z")

    # 6. METHOD_ZLIB bomb expanding beyond its declared e.size fails with PakError
    z_bomb = zlib.compress(b"A" * 4096)
    z_bomb_pak = _pack_custom_pak(
        tmp_path / "z_bomb.pak",
        [("bomb.z", z_bomb, METHOD_ZLIB, len(z_bomb), 16)],
    )
    with pytest.raises(PakError, match="exceeded maximum output size"):
        PakReader(z_bomb_pak).read("bomb.z")

    # 7. ArchiveMissingCodecError is translated to PakError
    valid_lz4 = _pack_custom_pak(
        tmp_path / "valid_lz4.pak",
        [("ok.txt", lz4_small, METHOD_LZ4 | LEVEL_DEFAULT, len(lz4_small), 5)],
    )
    reader_lz4 = PakReader(valid_lz4)
    monkeypatch.setattr(
        bg3_pak,
        "lz4_block_decompress",
        lambda *a, **kw: (_ for _ in ()).throw(ArchiveMissingCodecError("lz4 missing")),
    )
    with pytest.raises(PakError, match="lz4 missing"):
        reader_lz4.read("ok.txt")


def test_bg3_install_target_rejects_traversal_and_symlink_escapes(tmp_path: Path):
    game_dir = tmp_path / "bg3"
    loc_dir = game_dir / "Data" / "Localization"
    loc_dir.mkdir(parents=True)

    # Valid filename resolves inside Data/Localization
    assert bg3.install_target(game_dir, "English.pak") == (loc_dir / "English.pak").resolve()

    # Traversal, absolute, Windows drive prefix, empty, and NUL byte are rejected
    for bad in (
        "../outside.pak",
        "sub/../../outside.pak",
        "/etc/passwd",
        "\\server\\share\\evil.pak",
        "C:evil.pak",
        "C:\\evil.pak",
        "",
        "bad\x00.pak",
    ):
        with pytest.raises(ValueError):
            bg3.install_target(game_dir, bad)

    # Symlink escape inside Data/Localization is rejected
    outside = tmp_path / "outside.pak"
    outside.write_bytes(b"outside")
    escaped_link = loc_dir / "escape.pak"
    try:
        escaped_link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    with pytest.raises(ValueError):
        bg3.install_target(game_dir, "escape.pak")

    # Direct symlink inside Data/Localization is also rejected
    inside = loc_dir / "real.pak"
    inside.write_bytes(b"real")
    inside_link = loc_dir / "alias.pak"
    inside_link.symlink_to(inside)
    with pytest.raises(ValueError, match="symlink"):
        bg3.install_target(game_dir, "alias.pak")


def test_bg3_write_pak_and_write_atomic_reject_symlinks_and_use_randomized_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    victim = tmp_path / "victim.txt"
    victim.write_text("DO NOT TOUCH", encoding="utf-8")

    # Reject direct symlink destinations
    sym_pak = tmp_path / "sym.pak"
    sym_loca = tmp_path / "sym.loca"
    try:
        sym_pak.symlink_to(victim)
        sym_loca.symlink_to(victim)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    with pytest.raises(ValueError, match="symlink"):
        write_pak(sym_pak, [("a.txt", b"data")])
    with pytest.raises(ValueError, match="symlink"):
        bg3._write_atomic(sym_loca, b"data")
    assert victim.read_text(encoding="utf-8") == "DO NOT TOUCH"

    # Pre-existing legacy .tmp symlinks are ignored because randomized sibling temp files are used
    out_pak = tmp_path / "safe.pak"
    out_loca = tmp_path / "safe.loca"
    (tmp_path / "safe.pak.tmp").symlink_to(victim)
    (tmp_path / "safe.loca.tmp").symlink_to(victim)

    recorded_srcs: list[Path] = []
    orig_replace = os.replace

    def spy_replace(src, dst):
        recorded_srcs.append(Path(src))
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    write_pak(out_pak, [("a.txt", b"hello")])
    bg3._write_atomic(out_loca, b"loca-bytes")

    assert victim.read_text(encoding="utf-8") == "DO NOT TOUCH"
    assert PakReader(out_pak).read("a.txt") == b"hello"
    assert out_loca.read_bytes() == b"loca-bytes"
    assert len(recorded_srcs) == 2
    assert recorded_srcs[0].name.startswith(".safe.pak.") and recorded_srcs[0].name.endswith(".tmp")
    assert recorded_srcs[1].name.startswith(".safe.loca.") and recorded_srcs[1].name.endswith(".tmp")
