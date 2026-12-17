"""Tests for Unity support: unitytext format, archives/unity, scanner unity helpers, and layouts."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from localie import formats
from localie.archives import unity, unity_layouts
from localie.archives.unity import (
    _guess_ext,
    _lang_fields,
    _string_fields,
    _wanted,
    catalog_for,
    looks_like_unity,
    patch_catalog_crc,
)
from localie.core.gamefolder import BACKUP, _unity_catalog
from localie.formats.unitytext import _strength, pattern
from localie.scan.scanner import Resource, _unity_choice, _unity_files


# ---- 1. i2 document -----------------------------------------------------------------------------
def test_i2_document() -> None:
    doc = {
        "unity": 1,
        "type": "i2",
        "class": "LanguageSourceAsset",
        "languages": [{"name": "English", "code": "en"}, {"name": "French", "code": "fr"}],
        "rows": [
            {"o": 101, "p": "UI/Start", "l": "en", "v": "Start Game"},
            {"o": 101, "p": "UI/Start", "l": "fr", "v": "Commencer le jeu"},
            {"o": 101, "p": "UI/Options", "l": "en", "v": "Options"},
            {"o": 101, "p": "UI/Options", "l": "fr", "v": "Options"},
            {"o": 101, "p": "UI/Quit", "l": "en", "v": "Quit"},
            {"o": 101, "p": "UI/Quit", "l": "fr", "v": "Quitter"},
        ],
    }
    data = unity.dumps(doc)
    fmt = formats.get("unitytext")

    # sniff is 1.0
    assert fmt.sniff("test.unitytext", data) == 1.0

    # detect(..., "en") gives language == "en" and languages == ["en", "fr"]
    opts = fmt.detect(data, "test.unitytext", "en")
    assert opts["language"] == "en"
    assert opts["languages"] == ["en", "fr"]

    # read returns only English rows, keys "<o>:<term>"
    entries = fmt.read(data, opts)
    assert [e.key for e in entries] == ["101:UI/Start", "101:UI/Options", "101:UI/Quit"]
    assert [e.text for e in entries] == ["Start Game", "Options", "Quit"]

    # write with {} returns the input bytes unchanged
    assert fmt.write(data, {}, opts) == data

    # write with translations changes only English rows (French rows identical)
    translations = {"101:UI/Start": "Έναρξη", "101:UI/Options": "Ρυθμίσεις", "101:UI/Quit": "Έξοδος"}
    written = fmt.write(data, translations, opts)
    doc_back = json.loads(written)
    fr_rows = [r for r in doc_back["rows"] if r["l"] == "fr"]
    orig_fr_rows = [r for r in doc["rows"] if r["l"] == "fr"]
    assert fr_rows == orig_fr_rows
    en_rows = [r for r in doc_back["rows"] if r["l"] == "en"]
    assert [r["v"] for r in en_rows] == ["Έναρξη", "Ρυθμίσεις", "Έξοδος"]

    # reading written document with the same options returns translations
    back_entries = fmt.read(written, opts)
    assert [e.key for e in back_entries] == ["101:UI/Start", "101:UI/Options", "101:UI/Quit"]
    assert [e.text for e in back_entries] == ["Έναρξη", "Ρυθμίσεις", "Έξοδος"]

    # detect(..., "de") picks the first listed language
    opts_de = fmt.detect(data, "test.unitytext", "de")
    assert opts_de["language"] == "en"

    # Also check when French is first in listed languages
    doc_fr_first = {
        "unity": 1,
        "type": "i2",
        "languages": [{"name": "French", "code": "fr"}, {"name": "English", "code": "en"}],
        "rows": doc["rows"],
    }
    data_fr = unity.dumps(doc_fr_first)
    assert fmt.detect(data_fr, "test.unitytext", "de")["language"] == "fr"
    assert fmt.detect(data_fr, "test.unitytext", "en")["language"] == "en"


# ---- 2. stringtable document --------------------------------------------------------------------
def test_stringtable_document() -> None:
    doc = {
        "unity": 1,
        "type": "stringtable",
        "class": "StringTable",
        "lang": "en",
        "name": "GameUI",
        "rows": [
            {"o": 201, "p": "1001", "v": "New Game"},
            {"o": 201, "p": "1002", "v": "Continue"},
            {"o": 201, "p": "1003", "v": "Load Game"},
        ],
    }
    data = unity.dumps(doc)
    fmt = formats.get("unitytext")

    # detect -> language en
    opts = fmt.detect(data, "test.unitytext")
    assert opts["language"] == "en"

    # keys are "<o>:<id>"
    entries = fmt.read(data, opts)
    assert [e.key for e in entries] == ["201:1001", "201:1002", "201:1003"]
    assert [e.text for e in entries] == ["New Game", "Continue", "Load Game"]

    # round trip
    assert fmt.write(data, {}, opts) == data
    texts = {"201:1001": "Νέο Παιχνίδι", "201:1002": "Συνέχεια", "201:1003": "Φόρτωση"}
    written = fmt.write(data, texts, opts)
    back = {e.key: e.text for e in fmt.read(written, opts)}
    assert back == texts


# ---- 3. mono document ---------------------------------------------------------------------------
def test_mono_document() -> None:
    doc = {
        "unity": 1,
        "type": "mono",
        "class": "DialogueScript",
        "rows": [
            # Object 301: 2 selected rows (Messages.0.English, Messages.1.English)
            {"o": 301, "p": "Messages.0.English", "l": "en", "v": "Welcome, adventurer!", "n": "NPC1"},
            {"o": 301, "p": "Messages.0.French", "l": "fr", "v": "Bienvenue, aventurier!", "n": "NPC1"},
            {"o": 301, "p": "Messages.0.Chinese", "l": "?chinese", "v": "欢迎，冒险者！", "n": "NPC1"},
            {"o": 301, "p": "Messages.1.English", "l": "en", "v": "The quest begins now.", "n": "NPC1"},
            {"o": 301, "p": "Messages.1.French", "l": "fr", "v": "La quête commence.", "n": "NPC1"},
            {"o": 301, "p": "assetPath", "v": "Assets/UI/icon_01.png"},
            # Object 302: 1 selected row (m_Text)
            {"o": 302, "p": "m_Text", "v": "Press any key to continue.", "n": "Prompt"},
            {"o": 302, "p": "assetPath", "v": "Assets/UI/icon_02.png"},
        ],
    }
    data = unity.dumps(doc)
    fmt = formats.get("unitytext")

    # detect selects prose fields and not assetPath
    opts = fmt.detect(data, "test.unitytext", "en")
    assert "assetPath" not in opts.get("fields", [])
    assert opts["fields"] == ["Messages.*.English", "m_Text"]

    # read: only English Messages rows read, ?chinese rows never read, assetPath not read
    entries = fmt.read(data, opts)
    assert [e.key for e in entries] == ["301:Messages.0.English", "301:Messages.1.English", "302:m_Text"]
    assert [e.text for e in entries] == [
        "Welcome, adventurer!",
        "The quest begins now.",
        "Press any key to continue.",
    ]

    # Object 301 (two selected rows) gets group and increasing order; 302 (one row) gets no group
    assert entries[0].group == "301" and entries[0].order == 1
    assert entries[1].group == "301" and entries[1].order == 2
    assert entries[2].group == "" and entries[2].order is None

    # after translating to Greek and writing, reading with SAME options returns same keys
    translations = {
        "301:Messages.0.English": "Καλωσήρθες, περιπετειητή!",
        "301:Messages.1.English": "Η αποστολή αρχίζει τώρα.",
        "302:m_Text": "Πατήστε ένα πλήκτρο.",
    }
    written = fmt.write(data, translations, opts)
    back_entries = fmt.read(written, opts)
    assert [e.key for e in back_entries] == [e.key for e in entries]
    assert [e.text for e in back_entries] == [
        "Καλωσήρθες, περιπετειητή!",
        "Η αποστολή αρχίζει τώρα.",
        "Πατήστε ένα πλήκτρο.",
    ]


# ---- 4. pattern and _strength -------------------------------------------------------------------
def test_pattern_and_strength() -> None:
    assert pattern("Messages.12.English") == "Messages.*.English"
    assert _strength("This is a full sentence for the player.") == 2
    assert _strength("ui_button_ok") == 0
    assert _strength("Assets/Textures/a.png") == 0
    assert _strength("Start") == 1


# ---- 5. CRLF handling ---------------------------------------------------------------------------
def test_crlf_handling() -> None:
    doc = {
        "unity": 1,
        "type": "stringtable",
        "class": "StringTable",
        "lang": "en",
        "rows": [{"o": 501, "p": "intro", "v": "Line one\r\nLine two"}],
    }
    data = unity.dumps(doc)
    fmt = formats.get("unitytext")
    opts = fmt.detect(data, "test.unitytext")

    # read gives \n
    entries = fmt.read(data, opts)
    assert entries[0].text == "Line one\nLine two"

    # writing a translation with \n stores \r\n
    written = fmt.write(data, {"501:intro": "Γραμμή πρώτη\nΓραμμή δεύτερη"}, opts)
    doc_back = json.loads(written)
    assert doc_back["rows"][0]["v"] == "Γραμμή πρώτη\r\nΓραμμή δεύτερη"

    # reading back also produces \n
    back = fmt.read(written, opts)
    assert back[0].text == "Γραμμή πρώτη\nΓραμμή δεύτερη"


# ---- 6. patch_catalog_crc -----------------------------------------------------------------------
def test_patch_catalog_crc() -> None:
    extra_text = '[{"m_Crc":123456789},{"m_Crc":42}]'
    extra_b64 = base64.b64encode(extra_text.encode("utf-16-le")).decode("ascii")
    catalog_doc = {"m_InternalIds": ["id1", "id2"], "m_ExtraDataString": extra_b64}
    data = json.dumps(catalog_doc).encode("utf-8")

    patched, count = patch_catalog_crc(data)
    assert count == 2
    assert len(patched) == len(data)

    patched_doc = json.loads(patched)
    decoded = base64.b64decode(patched_doc["m_ExtraDataString"]).decode("utf-16-le")
    objs = json.loads(decoded)
    assert objs[0]["m_Crc"] == 0
    assert objs[1]["m_Crc"] == 0

    patched_again, count2 = patch_catalog_crc(patched)
    assert count2 == 0
    assert patched_again == patched

    no_field = json.dumps({"m_InternalIds": ["id1"]}).encode("utf-8")
    res, n = patch_catalog_crc(no_field)
    assert n == 0
    assert res == no_field


# ---- 7. catalog_for ------------------------------------------------------------------------------
def test_catalog_for(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    rel = "X_Data/StreamingAssets/aa/StandaloneWindows64/a.bundle"

    # Missing file returns None
    assert catalog_for(game_dir, rel) is None

    # Path without /aa/ returns None
    assert catalog_for(game_dir, "X_Data/StreamingAssets/bundles/a.bundle") is None

    # Finds catalog.json when it exists
    cat_file = game_dir / "X_Data" / "StreamingAssets" / "aa" / "catalog.json"
    cat_file.parent.mkdir(parents=True)
    cat_file.write_text("{}", encoding="utf-8")

    assert catalog_for(game_dir, rel) == cat_file
    assert catalog_for(game_dir, rel.replace("/", "\\")) == cat_file


# ---- 8. looks_like_unity -------------------------------------------------------------------------
def test_looks_like_unity() -> None:
    assert looks_like_unity(Path("archive.dat"), b"UnityFS\x00extra") is True
    assert looks_like_unity(Path("foo.assets"), b"") is True
    assert looks_like_unity(Path("Game_Data/level3"), b"") is True

    assert looks_like_unity(Path("Game_Data/readme.txt"), b"") is False
    assert looks_like_unity(Path("other/level3"), b"") is False


# ---- 9. _lang_fields -----------------------------------------------------------------------------
def test_lang_fields() -> None:
    rows = [
        {"o": 1, "p": "Messages.0.English", "v": "Hello"},
        {"o": 1, "p": "Messages.0.French", "v": "Bonjour"},
        {"o": 1, "p": "Messages.0.Klingon", "v": "nuqneH"},
        {"o": 1, "p": "Title.English", "v": "My Game"},
    ]
    _lang_fields(rows)
    assert rows[0].get("l") == "en"
    assert rows[1].get("l") == "fr"
    assert rows[2].get("l") == "?klingon"
    assert "l" not in rows[3]


# ---- 10. _guess_ext ------------------------------------------------------------------------------
def test_guess_ext() -> None:
    assert _guess_ext(b'{"key": "value"}') == ".json"
    assert _guess_ext(b'[1, 2, 3]') == ".json"
    assert _guess_ext(b"<root><item>Hello</item></root>") == ".xml"
    assert _guess_ext(b"id\ttext\n1\tHello\n2\tWorld\n") == ".tsv"
    assert _guess_ext(b"id,text\n1,Hello\n2,World\n") == ".csv"
    assert _guess_ext(b"id;text\n1;Hello\n2;World\n") == ".csv"
    assert _guess_ext(b"Just plain text without delimiter.\nSecond line.\n") == ".txt"


# ---- 11. _string_fields and _wanted --------------------------------------------------------------
def test_string_fields_and_wanted() -> None:
    class Node:
        def __init__(self, typ: str, name: str, children: list | None = None):
            self.m_Type = typ
            self.m_Name = name
            self.m_Children = children or []

    english = Node("string", "English", [Node("Array", "Array")])
    french = Node("string", "French", [Node("Array", "Array")])
    data = Node("MessageData", "data", [english, french])
    size = Node("int", "size")
    array = Node("Array", "Array", [size, data])
    messages = Node("vector", "Messages", [array])
    root = Node("MonoBehaviour", "Base", [messages])

    fields = _string_fields(root)
    assert fields == ["Messages.*.English", "Messages.*.French"]
    assert _wanted("Foo", fields) is True
    assert _wanted("UnityEngine.UI.Thing", fields) is False
    assert _wanted("Foo", ["path"]) is False


# ---- 12. _unity_files ----------------------------------------------------------------------------
def test_unity_files() -> None:
    pairs = [
        ("StreamingAssets/sounds.bundle", 5000),
        ("Game_Data/resources.assets", 4000),
        ("Game_Data/level0", 1500),
        ("StreamingAssets/localization_bundle.bundle", 3000),
        ("Game_Data/sharedassets0.assets.resS", 10000),
        ("StreamingAssets/tiny.bundle", 100),
    ]
    res = _unity_files(pairs)
    assert res == [
        ("StreamingAssets/localization_bundle.bundle", 3000),
        ("Game_Data/level0", 1500),
        ("Game_Data/resources.assets", 4000),
        ("StreamingAssets/sounds.bundle", 5000),
    ]


# ---- 13. _unity_choice ---------------------------------------------------------------------------
def test_unity_choice() -> None:
    path = "Game_Data/resources.assets"
    r_i2 = Resource(path=path, member="I2/Source.1.unitytext", container="unity", selected=True)
    r_ui1 = Resource(path=path, member="UIText/Text.2.unitytext", container="unity", selected=True)
    _unity_choice([r_i2, r_ui1])
    assert r_i2.selected is True
    assert r_ui1.selected is False

    r_ui2 = Resource(path=path, member="UIText/Text.3.unitytext", container="unity", selected=True)
    r_mono = Resource(path=path, member="Mono/Quest.4.unitytext", container="unity", selected=True)
    _unity_choice([r_ui2, r_mono])
    assert r_ui2.selected is True
    assert r_mono.selected is True


# ---- 14. Layouts worker failure ------------------------------------------------------------------
def test_layouts_worker_cannot_start(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def fail_popen(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise OSError("worker failed to start")

    monkeypatch.setattr(unity_layouts.subprocess, "Popen", fail_popen)

    layouts = unity_layouts.Layouts(Path("/dummy/game"), "2021.3.0f1")
    res1 = layouts.nodes("A.dll", "B")
    assert res1 is None
    assert layouts.dead is True
    assert calls == 1

    # Second call with another class does not try to start again
    res2 = layouts.nodes("Other.dll", "C")
    assert res2 is None
    assert layouts.dead is True
    assert calls == 1

    # Call with original class also returns cached None without starting
    res3 = layouts.nodes("A.dll", "B")
    assert res3 is None
    assert calls == 1


# ---- Extra: _unity_catalog integration -----------------------------------------------------------
def test_gamefolder_unity_catalog(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    aa_dir = game_dir / "Game_Data" / "StreamingAssets" / "aa"
    aa_dir.mkdir(parents=True)
    catalog = aa_dir / "catalog.json"

    extra_json = '[{"m_Crc":123456789}]'
    extra_b64 = base64.b64encode(extra_json.encode("utf-16-le")).decode("ascii")
    raw_cat = json.dumps({"m_InternalIds": ["bundle1"], "m_ExtraDataString": extra_b64}).encode("utf-8")
    catalog.write_bytes(raw_cat)

    written: dict[str, str] = {}
    rel = "Game_Data/StreamingAssets/aa/StandaloneWindows64/bundle.bundle"
    _unity_catalog(game_dir, rel, written)

    backup = catalog.with_name(catalog.name + BACKUP)
    assert backup.is_file()
    assert backup.read_bytes() == raw_cat

    patched = catalog.read_bytes()
    assert patched != raw_cat
    rel_cat = "Game_Data/StreamingAssets/aa/catalog.json"
    assert rel_cat in written


def test_font_blob_span_and_patch_font_raw() -> None:
    import struct
    from localie.archives.unity import _font_blob, _font_blob_span, patch_font_raw
    from localie.core import fontfix

    ttf = fontfix.font_bytes("noto-sans-regular")
    # Simulate Unity Font raw bytes with a false \x00\x01\x00\x00 header before an OTTO font
    name = b"TestFont"
    prefix = struct.pack("<i", len(name)) + name + b"\x00\x00\x00\x00" + b"\x00\x01\x00\x00" + b"\x10\x00\x00\x00"
    fake_otto = b"OTTO" + ttf[4:]
    pad = (-len(fake_otto)) & 3
    trailer = b"\x01\x00\x00\x00\x08\x00\x00\x00TestFont\x00\x00\x00\x01"
    raw = prefix + struct.pack("<I", len(fake_otto)) + fake_otto + (b"\x00" * pad) + trailer

    parsed_name, parsed_data = _font_blob(raw)
    assert parsed_name == "TestFont"
    assert parsed_data == fake_otto

    _, _, at, sz, order = _font_blob_span(raw)
    assert order == "<"
    assert sz == len(fake_otto)
    assert raw[at:at + 4] == b"OTTO"

    replacement = fontfix.font_bytes("open-sans-regular")
    patched = patch_font_raw(raw, replacement)
    p_name, p_data = _font_blob(patched)
    assert p_name == "TestFont"
    assert p_data == replacement
    assert patched.endswith(trailer)
