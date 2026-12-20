"""Tests for UE5 Zen FString DataTables and IoStore patch containers."""
from __future__ import annotations

import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from localie import archives, formats, paths
from localie.archives.iostore import IoStore, IoStoreArchive, write_patch_iostore
from localie.formats.uedatatable import _ZEN_TRAILER, _pack_fstring


def _build_namemap(names: list[str]) -> bytes:
    hashes = bytearray()
    headers = bytearray()
    strings = bytearray()
    for idx, s in enumerate(names):
        hashes += struct.pack("<Q", idx + 1)
        try:
            raw = s.encode("ascii")
            is_wide = 0
            length = len(raw)
        except UnicodeEncodeError:
            raw = s.encode("utf-16-le")
            is_wide = 0x80
            length = len(raw) // 2
        headers += bytes([is_wide | (length >> 8), length & 0xFF])
        strings += raw
    return struct.pack("<IIQ", len(names), len(strings), 0xC1640000) + bytes(hashes) + bytes(headers) + bytes(strings)


def _make_zen_datatable(rows: list[tuple[str, str, int]]) -> bytes:
    """Synthetic UE5 Zen UDataTable asset with (4, 4, 8, FString) row layout.

    ``rows``: list of ``(row_name, text, zero_mask)`` where ``zero_mask`` 0 = all present,
    4 = FName field omitted, 2 = second int omitted, 8 = FString omitted.
    """
    pkg_name = "/Game/MasterData/Message/en_US/messageData"
    exp_name = "messageData"
    all_names = []
    name_index: dict[str, int] = {}
    for s in [r[0] for r in rows] + [exp_name, pkg_name]:
        if s not in name_index:
            name_index[s] = len(all_names)
            all_names.append(s)

    nm = _build_namemap(all_names)
    summary_size = 52
    imp_pub_off = summary_size + len(nm)
    # align to 8 bytes
    pad = (-imp_pub_off) & 7
    imp_pub_off += pad
    imp_map_off = imp_pub_off
    exp_map_off = imp_map_off
    exp_bnd_off = exp_map_off + 72
    dep_hdr_off = exp_bnd_off + 16
    dep_ent_off = dep_hdr_off + 16
    imp_pkg_off = dep_ent_off
    header_size = imp_pkg_off + 4

    body = bytearray(b"\x00\x03\xfb\xff\xff\xff\x00\x00\x00\x00")
    body += struct.pack("<I", len(rows))
    for i, (rname, text, zmask) in enumerate(rows):
        body += struct.pack("<II", name_index[rname], 0)
        if zmask == 0:
            body += struct.pack("<H", 0x0900)  # skip=0, has_zero=0, is_last=1, val_num=4
        else:
            body += struct.pack("<HB", 0x0980, zmask)  # has_zero=1
        if not (zmask & 1):
            body += struct.pack("<I", 100 + i)
        if not (zmask & 2):
            body += struct.pack("<I", 200 + i)
        if not (zmask & 4):
            body += struct.pack("<Q", 0x1AF9)
        if not (zmask & 8):
            body += _pack_fstring(text)

    summary = struct.pack(
        "<13I",
        0,
        header_size,
        name_index[pkg_name],
        0,
        0x80002200,
        header_size,
        imp_pub_off,
        imp_map_off,
        exp_map_off,
        exp_bnd_off,
        dep_hdr_off,
        dep_ent_off,
        imp_pkg_off,
    )
    export_entry = bytearray(72)
    struct.pack_into("<QQII", export_entry, 0, 0, len(body), name_index[exp_name], 0)
    tail_hdr = bytearray(header_size - exp_bnd_off)
    return bytes(summary + nm + b"\x00" * pad + export_entry + tail_hdr + body + _ZEN_TRAILER)


def test_uedatatable_sniff_read_write_roundtrip():
    rows = [
        ("V_P0001_intro_01", "I've got this!", 0),
        ("V_P0001_intro_02", "Keep <var 1> safe.", 4),
        ("ActionBonus_0010_01head", "Empty omitted", 8),
        ("WorldMap_0020_01head", "Καλημέρα!", 2),
    ]
    raw = _make_zen_datatable(rows)
    fmt = formats.get("uedatatable")

    assert fmt.sniff("APK2/Content/MasterData/Message/PLAT_W/en_US/messageData.uasset", raw[:4096]) >= 0.8
    assert fmt.sniff("Engine/Localization/Engine.locres", raw[:4096]) == 0.0

    opts = fmt.detect(raw, "messageData.uasset", "en")
    assert opts["rows"] == 4

    entries = fmt.read(raw, opts)
    assert [e.key for e in entries] == ["V_P0001_intro_01", "V_P0001_intro_02", "WorldMap_0020_01head"]
    assert [e.group for e in entries] == ["V_P0001", "V_P0001", "WorldMap"]
    assert entries[0].text == "I've got this!"
    assert entries[1].text == "Keep <var 1> safe."
    assert entries[2].text == "Καλημέρα!"

    patched = fmt.write(raw, {
        "V_P0001_intro_01": "Το έχω!",
        "V_P0001_intro_02": "Κράτα το <var 1> ασφαλές.",
    }, opts)
    assert patched != raw

    entries_after = fmt.read(patched, opts)
    assert [e.text for e in entries_after] == [
        "Το έχω!",
        "Κράτα το <var 1> ασφαλές.",
        "Καλημέρα!",
    ]
    # Unchanged input returns original bytes
    assert fmt.write(raw, {"V_P0001_intro_01": "I've got this!"}, opts) == raw


def test_uedatatable_write_enforces_max_text_and_rejects_embedded_nul():
    from localie.formats.base import FormatError
    from localie.formats.uedatatable import MAX_TEXT

    raw = _make_zen_datatable([("V_P0001_01", "Short text", 0)])
    fmt = formats.get("uedatatable")

    # Embedded NUL is rejected
    with pytest.raises(FormatError, match=r"embedded NUL"):
        fmt.write(raw, {"V_P0001_01": "Bad\x00Text"})

    # Length == MAX_TEXT (20000) -> 20001 units including NUL terminator -> rejected
    with pytest.raises(FormatError, match=r"exceeds maximum"):
        fmt.write(raw, {"V_P0001_01": "A" * MAX_TEXT})
    with pytest.raises(FormatError, match=r"exceeds maximum"):
        fmt.write(raw, {"V_P0001_01": "Ω" * MAX_TEXT})
    # Surrogate pairs: 10000 emoji = 20000 UTF-16 code units -> 20001 with NUL -> rejected
    with pytest.raises(FormatError, match=r"exceeds maximum"):
        fmt.write(raw, {"V_P0001_01": "😀" * (MAX_TEXT // 2)})

    # Length == MAX_TEXT - 1 (19999) -> 20000 units including NUL -> accepted and round-trips cleanly
    max_ascii = "A" * (MAX_TEXT - 1)
    patched_ascii = fmt.write(raw, {"V_P0001_01": max_ascii})
    assert [e.text for e in fmt.read(patched_ascii)] == [max_ascii]

    max_utf16 = "Ω" * (MAX_TEXT - 1)
    patched_utf16 = fmt.write(raw, {"V_P0001_01": max_utf16})
    assert [e.text for e in fmt.read(patched_utf16)] == [max_utf16]


def test_iostore_directory_full():
    def fstr(s: str) -> bytes:
        b = s.encode("ascii") + b"\x00"
        return struct.pack("<i", len(b)) + b

    NONE = 0xFFFFFFFF
    strings = ["Game", "Content", "en_US", "messageData.uasset"]
    # dirs: 0=root(child=1), 1=Game(child=2), 2=Content(child=3), 3=en_US(file=0)
    dirs = [
        (NONE, 1, NONE, NONE),
        (0, 2, NONE, NONE),
        (1, 3, NONE, NONE),
        (2, NONE, NONE, 0),
    ]
    files = [(3, NONE, 42)]
    blob = bytearray(fstr("../../../"))
    blob += struct.pack("<I", len(dirs))
    for d in dirs:
        blob += struct.pack("<IIII", *d)
    blob += struct.pack("<I", len(files))
    for f in files:
        blob += struct.pack("<III", *f)
    blob += struct.pack("<I", len(strings))
    for s in strings:
        blob += fstr(s)

    mount, names, full_paths = IoStore._directory_full(bytes(blob))
    assert mount == "../../../"
    assert names == {42: "messageData.uasset"}
    assert full_paths == {42: "Game/Content/en_US/messageData.uasset"}


def test_write_patch_iostore_roundtrip(tmp_path: Path):
    retoc = paths.retoc_exe()
    if not retoc:
        pytest.skip("retoc.exe not available")
    raw = _make_zen_datatable([
        ("V_P0001_01", "Water Breathing!", 0),
        ("V_P0001_02", "First Form!", 4),
    ])
    fmt = formats.get("uedatatable")
    patched = fmt.write(raw, {"V_P0001_01": "Αναπνοή του Νερού!"})

    member = "APK2/Content/MasterData/Message/PLAT_W/en_US/messageData.uasset"
    cid = "b7f0e82348757be000000001"
    utoc_out = tmp_path / "~mods" / "Localie_el_P.utoc"
    write_patch_iostore(utoc_out, {cid: (member, patched)}, mount="../../../", toc_version="PerfectHashWithOverflow")

    assert utoc_out.is_file()
    assert utoc_out.with_suffix(".ucas").is_file()

    proc = subprocess.run([retoc, "verify", str(utoc_out)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr

    with IoStoreArchive(utoc_out) as ar:
        assert ar.mount == "../../../"
        assert ar.chunk_id_hex(member) == cid
        got = ar.read(member)
        assert got == patched
        entries = fmt.read(got)
        assert [e.text for e in entries] == ["Αναπνοή του Νερού!", "First Form!"]


def test_iostore_scan_create_export_restore(tmp_path: Path, monkeypatch):
    retoc = paths.retoc_exe()
    if not retoc:
        pytest.skip("retoc.exe not available")
    from localie.core import build, db, gamefolder
    from localie.core.project import Project
    from localie.scan import scanner

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game_dir = tmp_path / "DS2_Game"
    paks = game_dir / "APK2" / "Content" / "Paks"
    paks.mkdir(parents=True)
    (game_dir / "Engine").mkdir()

    en_rows = [(f"V_P0001_{i:02d}", f"English battle line number {i}!", 0) for i in range(12)]
    de_rows = [(f"V_P0001_{i:02d}", f"Deutsche Zeile Nummer {i}!", 0) for i in range(12)]
    en_uasset = _make_zen_datatable(en_rows)
    de_uasset = _make_zen_datatable(de_rows)

    en_member = "APK2/Content/MasterData/Message/PLAT_W/en_US/messageData.uasset"
    de_member = "APK2/Content/MasterData/Message/PLAT_W/de_DE/messageData.uasset"
    en_cid = "b7f0e82348757be000000001"
    de_cid = "c7f0e82348757be000000001"

    archives.write_patch_pak(paks / "pakchunk0-Windows.pak", {
        "Engine/Content/Localization/Engine/en/Engine.locres": b"",
    }, version=8)
    write_patch_iostore(paks / "pakchunk0-Windows.utoc", {
        en_cid: (en_member, en_uasset),
        de_cid: (de_member, de_uasset),
    })

    rep = scanner.scan(game_dir, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    assert len(chosen) == 1
    assert chosen[0].format == "uedatatable"
    assert chosen[0].container == "ue_iostore"
    assert chosen[0].install == "patch-iostore"
    assert chosen[0].strings == 12
    assert any(r.support == "other-language" and r.language == "de" for r in rep.resources)

    created = gamefolder.create_project(
        "DS2 Greek", "Greek", "el", str(game_dir),
        [r.__dict__ | {"id": r.id} for r in chosen], rep.title, rep.engine,
    )
    p = Project(tmp_path / "projects" / created["slug"])
    try:
        assert p.stats()["total"] == 12
        rows = p.conn.execute("SELECT id, source FROM units").fetchall()
        with db.Tx(p.conn):
            for r in rows:
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='test' WHERE id=?",
                    (f"Ελληνικά: {r['source']}", r["id"]),
                )
        b = build.build(p)
        assert b["verified"], b

        st_before = gamefolder.status(p)
        assert st_before["files"][0]["installed"] is False

        out = gamefolder.export(p)
        assert not out["problems"], out["problems"]
        mods = paks / "~mods"
        assert (mods / "Localie_el_P.utoc").is_file()
        assert (mods / "Localie_el_P.ucas").is_file()
        assert (mods / "Localie_el_P.pak").is_file()

        st_after = gamefolder.status(p)
        assert st_after["files"][0]["installed"] is True

        with IoStoreArchive(mods / "Localie_el_P.utoc", game_dir=game_dir) as ar:
            got = ar.read(en_member)
            entries = formats.get("uedatatable").read(got)
            assert len(entries) == 12
            assert entries[0].text == "Ελληνικά: English battle line number 0!"

        # Second export succeeds cleanly
        again = gamefolder.export(p)
        assert not again["problems"], again["problems"]

        rest = gamefolder.restore(p)
        assert not (mods / "Localie_el_P.utoc").is_file()
        assert not (mods / "Localie_el_P.ucas").is_file()
        assert not (mods / "Localie_el_P.pak").is_file()
        assert len(rest["restored"]) == 3
    finally:
        p.close()
