"""Unreal text inside assets: found by its shape, kept to the source language, written as a new string table."""
from __future__ import annotations

import zlib

from localie import archives, formats
from localie.archives import ueassettext
from localie.formats import locres, uetext
from localie.scan import scanner

from .test_gamefolder import STORY, STORY_DE, asset_text, unreal_assets_like


def test_source_hash_is_unreals_string_crc():
    assert uetext.source_hash("") == 0
    assert uetext.source_hash("A") == zlib.crc32(b"A\0\0\0")
    assert uetext.source_hash("Γ") == zlib.crc32("Γ".encode("utf-16-le") + b"\0\0")


def test_texts_are_found_with_their_column_and_namespace():
    body = b"\x05" * 20 + asset_text(7, "A" * 32, "Open the door.") + asset_text(8, "B" * 32, "Öffne die Tür.")
    assert ueassettext.texts_in(body) == [("", "A" * 32, "Open the door.", 7), ("", "B" * 32, "Öffne die Tür.", 8)]
    named = b"\0" * 9 + b"\x05\x00\x00\x00Menu\0" + b"\x21\x00\x00\x00" + b"C" * 32 + b"\0" + b"\x05\x00\x00\x00Quit\0"
    assert ueassettext.texts_in(named) == [("Menu", "C" * 32, "Quit", None)]
    assert ueassettext.texts_in(b"\x21\x00\x00\x00" + b"D" * 32 + b"\0" + b"\xff" * 8) == []      # no string after the key


def test_other_languages_are_left_out_text_by_text():
    found = [("", f"{i:032X}", t, 5) for i, t in enumerate(STORY + STORY_DE + [
        "La víctima se está desangrando.", "Ele investiu contra mim com uma faca.", "Kerosene", "Koniec po wejściu"])]
    kept = [t for _, _, t in ueassettext.source_columns(found)]
    assert kept == STORY + ["Kerosene"]
    assert ueassettext.foreign_text("Nimm den Schlüssel und sei still.")
    assert not ueassettext.foreign_text("Take the key, and be quiet.") and not ueassettext.foreign_text("Kerosene")


def test_the_document_reads_in_order_and_writes_a_string_table():
    doc = uetext.dump([{"ns": "", "key": "A" * 32, "text": "Where am I?", "file": "DT_Story"},
                       {"ns": "Menu", "key": "Quit", "text": "Quit", "file": "W_Menu"},
                       {"ns": "", "key": "B" * 32, "text": "Line one\r\nLine two", "file": "DT_Story"}])
    fmt = formats.get("uetext")
    assert formats.best("x/Game.locres", doc[:200]).id == "uetext"
    entries = fmt.read(doc, fmt.detect(doc, "x"))
    assert [(e.key, e.group, e.order) for e in entries] == [("A" * 32, "DT_Story", 1), ("Menu::Quit", "W_Menu", 1),
                                                           ("B" * 32, "DT_Story", 2)]
    assert entries[2].text == "Line one\nLine two"
    table = fmt.write(doc, {"A" * 32: "Πού είμαι;", "B" * 32: "Γραμμή ένα\nΓραμμή δύο"})
    assert table[:16] == locres.MAGIC
    back = {e.key: e.text for e in fmt.read(table, {"view": "written"})}
    assert back == {"A" * 32: "Πού είμαι;", "Menu::Quit": "Quit", "B" * 32: "Γραμμή ένα\r\nΓραμμή δύο"}
    parsed = locres._Locres(table)
    assert parsed.version == 1 and len(parsed.entries) == 3
    at = table.index(b"A" * 32) + 33                                      # the source hash follows the key
    assert int.from_bytes(table[at:at + 4], "little") == uetext.source_hash("Where am I?")


def test_a_game_without_string_tables_is_read_from_its_assets(tmp_path):
    root = unreal_assets_like(tmp_path / "game")
    rep = scanner.scan(root, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    assert [(r.format, r.member, r.strings, r.install) for r in chosen] == [
        ("uetext", "MyGame/Content/Localization/Game/en/Game.locres", len(STORY), "patch-pak")]
    assert any("collected from its assets" in n for n in rep.notes)
    engine = next(r for r in rep.resources if r.member.startswith("Engine/"))
    assert not engine.selected
    with archives.open_archive(next(root.rglob("*.pak")), "ue_pak", game_dir=root) as ar:
        doc = ar.read(chosen[0].member)                                  # the made-up member returns the document
    assert [e.text for e in formats.get("uetext").read(doc)] == STORY


def write_container(utoc, chunks: list[tuple[int, bytes]], block: int = 4096) -> None:
    """A minimal UE5 container (version 5, not compressed): ``chunks`` are ``(kind, bytes)``."""
    import struct

    body, places, blocks = b"", [], b""
    for _, data in chunks:
        while len(body) % block:
            body += b"\0"                                   # every chunk starts on a block boundary
        places.append((len(body), len(data)))
        body += data
    for at in range(0, len(body), block):
        size = len(body[at:at + block])
        blocks += at.to_bytes(5, "little") + size.to_bytes(3, "little") + size.to_bytes(3, "little") + b"\0"
    head = b"-==--==--==--==-" + struct.pack("<B3xIIIIIIIII", 5, 144, len(chunks), len(blocks) // 12, 12, 0, 32, block, 0, 1)
    head += b"\0" * 8 + b"\0" * 16 + b"\0" * 4 + struct.pack("<IQI", 0, 0, 0)
    head += b"\0" * (144 - len(head))
    ids = b"".join(i.to_bytes(8, "little") + b"\0\0\0" + bytes([kind]) for i, (kind, _) in enumerate(chunks))
    where = b"".join(o.to_bytes(5, "big") + n.to_bytes(5, "big") for o, n in places)
    utoc.write_bytes(head + ids + where + blocks)
    utoc.with_suffix(".ucas").write_bytes(body)


def test_a_ue5_container_is_read_chunk_by_chunk(tmp_path):
    from localie.archives import iostore

    first, second = bytes(range(256)) * 30, b"second package " * 500
    write_container(tmp_path / "Game-Windows.utoc", [(1, first), (2, b"bulk" * 5000), (1, second)])
    with iostore.IoStore(tmp_path / "Game-Windows.utoc") as io:
        assert sorted(io.packages()) == [0, 2]                           # the bulk chunk is not a package
        assert io.read(0) == first and io.read(2) == second
        assert io.read(2, limit=10) == second[:10]


def test_a_ue5_game_is_read_from_its_container_and_internal_labels_are_left_out(tmp_path):
    root = tmp_path / "game"
    paks = root / "MyGame" / "Content" / "Paks"
    archives.write_patch_pak(paks / "MyGame-Windows.pak", {"MyGame/Config/DefaultGame.ini": b"[/Script/Engine]\n"}, version=11)
    story = b"\x07" * 30 + b"".join(asset_text(3, f"{i:032X}", t) for i, t in enumerate(STORY, 1))
    labels = b"".join(asset_text(4, f"{i + 500:032X}", t) for i, t in enumerate(
        ["None", "GirlStolenCar1", "House1", "Walking", "Sit1", "PhaseZero", "Voodoo1", "Voodoo2", "Bread"]))
    write_container(paks / "MyGame-Windows.utoc", [(1, story), (1, labels), (2, b"\0" * 9000)])
    rep = scanner.scan(root, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    assert [(r.format, r.path.rsplit("/", 1)[-1], r.member, r.strings) for r in chosen] == [
        ("uetext", "MyGame-Windows.pak", "MyGame/Content/Localization/Game/en/Game.locres", len(STORY))]


def test_enumeration_labels_are_recognised():
    assert ueassettext.internal_names("E_DialogueName", ["Any text at all."])
    assert ueassettext.internal_names("BP_States", ["Walking", "Sit1", "None", "A_1", "B2", "C3", "D4", "E5"])
    assert not ueassettext.internal_names("W_Note", ["Loaf of bread", "Hi again!", "Apply"])


def test_a_game_with_its_own_tables_is_not_read_from_assets(tmp_path):
    from .test_gamefolder import unreal_like

    root = unreal_like(tmp_path / "game")
    with archives.open_archive(next(root.rglob("*.pak")), "ue_pak", game_dir=root) as ar:
        assert ar.asset_text() is None


def test_uetext_colliding_keys_roundtrip_without_drops_or_overwrites():
    doc = uetext.dump([
        {"ns": "", "key": "UI::Start", "text": "Root UI Start", "file": "DT_UI"},
        {"ns": "UI", "key": "Start", "text": "Namespace UI Start", "file": "DT_UI"},
        {"ns": "A::B", "key": "C", "text": "AB C", "file": "DT_UI"},
        {"ns": "A", "key": "B::C", "text": "A BC", "file": "DT_UI"},
        {"ns": "UI", "key": "Start", "text": "Duplicate exact pair", "file": "DT_UI"},
    ])
    fmt = formats.get("uetext")
    entries = fmt.read(doc)
    assert len(entries) == 4
    by_key = {e.key: e.text for e in entries}
    assert by_key == {
        locres.entry_key("", "UI::Start"): "Root UI Start",
        locres.entry_key("UI", "Start"): "Namespace UI Start",
        locres.entry_key("A::B", "C"): "AB C",
        locres.entry_key("A", "B::C"): "A BC",
    }

    updates = {
        locres.entry_key("", "UI::Start"): "Translated Root UI Start",
        locres.entry_key("UI", "Start"): "Translated Namespace UI Start",
        locres.entry_key("A::B", "C"): "Translated AB C",
        locres.entry_key("A", "B::C"): "Translated A BC",
    }
    table = fmt.write(doc, updates)
    back = {e.key: e.text for e in fmt.read(table, {"view": "written"})}
    assert back == updates


def test_uetext_write_rejects_embedded_nul():
    import pytest
    from localie.formats.base import FormatError

    doc = uetext.dump([{"ns": "Menu", "key": "Quit", "text": "Quit", "file": "W_Menu"}])
    fmt = formats.get("uetext")
    with pytest.raises(FormatError, match=r"embedded NUL"):
        fmt.write(doc, {"Menu::Quit": "Quit\x00Now"})

    table = fmt.write(doc, {"Menu::Quit": "Exit"})
    with pytest.raises(FormatError, match=r"embedded NUL"):
        fmt.write(table, {"Menu::Quit": "Exit\x00Now"})
