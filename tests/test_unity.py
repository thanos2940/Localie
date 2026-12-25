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


def test_font_blob_rejects_non_sfnt_and_invalid_replacement() -> None:
    import struct
    from localie.archives.base import ArchiveError
    from localie.archives.unity import _font_blob, _font_blob_span, patch_font_raw
    from localie.core import fontfix

    # Non-SFNT blob that happens to start with \x00\x01\x00\x00 and has a matching length prefix
    fake_payload = b"\x00\x01\x00\x00" + bytes(range(256)) * 8
    raw_non_sfnt = struct.pack("<i", 8) + b"SysFont1" + b"\x00" * 12 + struct.pack("<I", len(fake_payload)) + fake_payload + b"\x00" * 16
    assert _font_blob(raw_non_sfnt) == ("SysFont1", b"")
    assert _font_blob_span(raw_non_sfnt) == ("SysFont1", b"", -1, 0, "<")
    with pytest.raises(ArchiveError, match="no embedded TTF/OTF"):
        patch_font_raw(raw_non_sfnt, fontfix.font_bytes("open-sans-regular"))

    # Valid Font object, but replacement bytes are not a valid SFNT font
    ttf = fontfix.font_bytes("open-sans-regular")
    pad = (-len(ttf)) & 3
    raw_valid = struct.pack("<i", 8) + b"RealFont" + struct.pack("<I", len(ttf)) + ttf + (b"\x00" * pad) + b"\x01\x02\x03\x04"
    with pytest.raises(ArchiveError, match="not a valid SFNT"):
        patch_font_raw(raw_valid, fake_payload)


def test_font_blob_endianness_and_metadata_preservation() -> None:
    import struct
    from types import SimpleNamespace
    from localie.archives.unity import _font_blob_span, _is_valid_sfnt, _obj_endian, patch_font_raw
    from localie.core import fontfix

    ttf = fontfix.font_bytes("open-sans-regular")
    # Ensure trailing garbage after a valid SFNT fails _is_valid_sfnt
    assert _is_valid_sfnt(ttf) is True
    assert _is_valid_sfnt(ttf + b"\x00" * 64) is False

    # Build a little-endian Font object with large trailing metadata (65280+ bytes)
    name = b"OpenSans"
    pad = (-len(ttf)) & 3
    trailer = b"META" * 17000  # 68000 bytes of trailing Unity Font metadata
    raw_le = struct.pack("<i", len(name)) + name + struct.pack("<I", len(ttf)) + ttf + (b"\x00" * pad) + trailer

    parsed_name, parsed_data, at, sz, order = _font_blob_span(raw_le, endian="<")
    assert parsed_name == "OpenSans"
    assert parsed_data == ttf
    assert sz == len(ttf)
    assert order == "<"

    replacement = fontfix.font_bytes("noto-sans-regular")
    patched_le = patch_font_raw(raw_le, replacement, endian="<")
    assert patched_le.endswith(trailer)
    _, back_data, _, _, back_order = _font_blob_span(patched_le, endian="<")
    assert back_data == replacement
    assert back_order == "<"

    # Big-endian SerializedFile handling
    raw_be = struct.pack(">i", len(name)) + name + struct.pack(">I", len(ttf)) + ttf + (b"\x00" * pad) + trailer[:64]
    assert _font_blob_span(raw_be, endian="<")[1] == b""
    be_name, be_data, _, be_sz, be_order = _font_blob_span(raw_be, endian=">")
    assert be_name == "OpenSans" and be_data == ttf and be_sz == len(ttf) and be_order == ">"

    # _obj_endian checks both header.endian (UnityPy) and header.endianness (synthetic/legacy), defaulting to '<'
    assert _obj_endian(SimpleNamespace(assets_file=SimpleNamespace(header=SimpleNamespace(endian=">")))) == ">"
    assert _obj_endian(SimpleNamespace(assets_file=SimpleNamespace(header=SimpleNamespace(endian="<")))) == "<"
    assert _obj_endian(SimpleNamespace(assets_file=SimpleNamespace(header=SimpleNamespace(endianness=1)))) == ">"
    assert _obj_endian(SimpleNamespace(assets_file=SimpleNamespace(header=SimpleNamespace(endianness=0)))) == "<"
    assert _obj_endian(SimpleNamespace(assets_file=SimpleNamespace())) == "<"


def _make_fake_unity_archive(objs: list) -> unity.UnityAssets:
    """Create a UnityAssets instance backed by synthetic objects without requiring a real .assets file."""
    from types import SimpleNamespace
    ar = object.__new__(unity.UnityAssets)
    ar.path = Path("multi.bundle")
    ar.root = None
    ar.problems = []
    ar._index = None
    ar._file_idx = {}
    ar._scripts = {}
    ar._obj_script = {}
    ar._nodes = {}
    ar.file = SimpleNamespace(files={})
    ar.env = SimpleNamespace(objects=objs)
    return ar


def test_multi_file_bundle_path_id_disambiguation() -> None:
    import struct
    from types import SimpleNamespace
    from localie.core import fontfix

    sf0 = SimpleNamespace(name="CAB-file0", header=SimpleNamespace(endian="<"), externals=[])
    sf1 = SimpleNamespace(name="CAB-file1", header=SimpleNamespace(endian="<"), externals=[])

    class FakeTextAssetObj:
        def __init__(self, af, pid: int, name: str, script_text: str):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="TextAsset")
            self._asset = SimpleNamespace(m_Name=name, m_Script=script_text, save=lambda: None)

        def read(self):
            return self._asset

    class FakeUITextObj:
        def __init__(self, af, pid: int, text: str):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="TextMesh")
            self.serialized_type = None
            self.tree = {"m_Name": f"Label_{af.name}", "m_Text": text}

        def read_typetree(self, nodes=None):
            return dict(self.tree)

        def save_typetree(self, tree, nodes=None):
            self.tree = dict(tree)

    ttf_a = fontfix.font_bytes("open-sans-regular")
    ttf_b = fontfix.font_bytes("roboto-regular")
    ttf_new = fontfix.font_bytes("noto-sans-regular")

    def _font_raw(label: bytes, ttf: bytes) -> bytes:
        npad = (-len(label)) & 3
        pad = (-len(ttf)) & 3
        return struct.pack("<i", len(label)) + label + (b"\x00" * npad) + struct.pack("<I", len(ttf)) + ttf + (b"\x00" * pad) + b"\x01\x00\x00\x00"

    class FakeFontObj:
        def __init__(self, af, pid: int, raw: bytes):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="Font")
            self._raw = raw

        def get_raw_data(self):
            return self._raw

        def set_raw_data(self, data: bytes):
            self._raw = data

    ta0 = FakeTextAssetObj(sf0, 42, "Story", "Hello from sub-file zero!")
    ta1 = FakeTextAssetObj(sf1, 42, "Story", "Hello from sub-file one!")
    ui0 = FakeUITextObj(sf0, 43, "Sub-file zero label.")
    ui1 = FakeUITextObj(sf1, 43, "Sub-file one label.")
    f0 = FakeFontObj(sf0, 44, _font_raw(b"Font0", ttf_a))
    f1 = FakeFontObj(sf1, 44, _font_raw(b"Font1", ttf_b))

    ar = _make_fake_unity_archive([ta0, ta1, ui0, ui1, f0, f1])
    index = ar._scan()

    # TextAssets with identical path_id=42 get distinct member names with file_idx
    assert "TextAsset/Story.0.42.txt" in index
    assert "TextAsset/Story.1.42.txt" in index
    assert ar.read("TextAsset/Story.0.42.txt") == b"Hello from sub-file zero!"
    assert ar.read("TextAsset/Story.1.42.txt") == b"Hello from sub-file one!"

    # UIText doc rows carry "f" and UnityTextFormat keys include file_idx
    raw_doc = ar.read("UIText/TextMesh.unitytext")
    fmt = formats.get("unitytext")
    opts = fmt.detect(raw_doc, "UIText/TextMesh.unitytext", "en")
    entries = fmt.read(raw_doc, opts)
    assert [e.key for e in entries] == ["0:43:m_Text", "1:43:m_Text"]

    # Translating only sub-file 1 updates ONLY ui1, leaving ui0 untouched
    updated_doc = fmt.write(raw_doc, {"1:43:m_Text": "Ετικέτα ένα."}, opts)
    changed = ar._apply(index["UIText/TextMesh.unitytext"], updated_doc)
    assert changed == 1
    assert ui0.tree["m_Text"] == "Sub-file zero label."
    assert ui1.tree["m_Text"] == "Ετικέτα ένα."

    # Patching Font with file_idx=1 updates ONLY f1, leaving f0 untouched
    n = ar.patch_fonts([{"action": "replace_font", "file_idx": 1, "path_id": 44, "data": ttf_new}])
    assert n == 1
    assert unity._font_blob(f0.get_raw_data())[1] == ttf_a
    assert unity._font_blob(f1.get_raw_data())[1] == ttf_new
    assert ar.verify_font_patches([{"action": "replace_font", "file_idx": 1, "path_id": 44, "data": ttf_new}]) == []

    # Legacy patch without file_idx defaults to file_idx=0
    n2 = ar.patch_fonts([{"action": "replace_font", "path_id": 44, "data": ttf_new}])
    assert n2 == 1
    assert unity._font_blob(f0.get_raw_data())[1] == ttf_new


def test_patch_fonts_isolates_unreadable_tmp_and_resets_legacy_and_cross_file() -> None:
    import struct
    from types import SimpleNamespace
    from localie.core import fontfix

    sf0 = SimpleNamespace(name="CAB-fonts", header=SimpleNamespace(endian="<"), externals=[])
    sf1 = SimpleNamespace(
        name="CAB-ui",
        header=SimpleNamespace(endian="<"),
        externals=[SimpleNamespace(path="archive:/CAB-fonts/CAB-fonts")],
    )

    ttf_old = fontfix.font_bytes("open-sans-regular")
    ttf_new = fontfix.font_bytes("noto-sans-regular")
    pad = (-len(ttf_old)) & 3
    font_raw = struct.pack("<i", 8) + b"GameFont" + struct.pack("<I", len(ttf_old)) + ttf_old + (b"\x00" * pad) + b"\x01\x00\x00\x00"

    class FakeFontObj:
        def __init__(self, af, pid: int, raw: bytes):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="Font")
            self._raw = raw

        def get_raw_data(self):
            return self._raw

        def set_raw_data(self, data: bytes):
            self._raw = data

    class FakeTMPObj:
        def __init__(self, af, pid: int, tree: dict | None, fail_read: bool = False):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="MonoBehaviour")
            self.serialized_type = SimpleNamespace(node=object())
            self.tree = tree
            self.fail_read = fail_read
            self.saved = False

        def read_typetree(self, nodes=None):
            if self.fail_read:
                raise RuntimeError("corrupt TMP typetree")
            return self.tree

        def save_typetree(self, tree, nodes=None):
            self.tree = tree
            self.saved = True

    fobj = FakeFontObj(sf0, 10, font_raw)
    broken_tmp = FakeTMPObj(sf0, 20, None, fail_read=True)
    legacy_tmp = FakeTMPObj(sf0, 21, {
        "m_Name": "LegacyTMP",
        "m_SourceFontFile": {"m_FileID": 0, "m_PathID": 10},
        "m_AtlasPopulationMode": 0,
        "m_IsMultiAtlasTexturesEnabled": False,
        "m_CharacterTable": [{"m_Unicode": 65}],
        "m_GlyphTable": [{"m_Index": 1}],
        "m_glyphInfoList": [{"id": 65}],
        "m_UsedGlyphRects": [{"m_X": 0}],
        "m_AtlasWidth": 512,
        "m_AtlasHeight": 512,
    })
    cross_tmp = FakeTMPObj(sf1, 22, {
        "m_Name": "CrossFileTMP",
        "m_SourceFontFile": {"m_FileID": 1, "m_PathID": 10},
        "m_AtlasPopulationMode": 0,
        "m_IsMultiAtlasTexturesEnabled": False,
        "m_CharacterTable": [{"m_Unicode": 66}],
        "m_GlyphTable": [{"m_Index": 2}],
        "m_UsedGlyphRects": [{"m_X": 0}],
        "m_AtlasWidth": 1024,
        "m_AtlasHeight": 1024,
    })

    ar = _make_fake_unity_archive([fobj, broken_tmp, legacy_tmp, cross_tmp])
    # Populate script cache so _script() identifies all 3 MonoBehaviours as TMP_FontAsset
    for tobj in (broken_tmp, legacy_tmp, cross_tmp):
        ar._obj_script[(id(tobj.assets_file), tobj.path_id)] = ("Unity.TextMeshPro.dll", "TMPro.TMP_FontAsset", "TMP_FontAsset")

    changed = ar.patch_fonts([{"action": "replace_font", "file_idx": 0, "path_id": 10, "data": ttf_new}])
    assert changed == 1
    assert unity._font_blob(fobj.get_raw_data())[1] == ttf_new
    # Legacy TMP asset had both modern tables and legacy m_glyphInfoList cleared
    assert legacy_tmp.saved is True
    assert legacy_tmp.tree["m_glyphInfoList"] == []
    assert legacy_tmp.tree["m_CharacterTable"] == []
    assert legacy_tmp.tree["m_AtlasPopulationMode"] == 1
    assert legacy_tmp.tree["m_IsMultiAtlasTexturesEnabled"] is True
    # Cross-file TMP asset (m_FileID=1 -> CAB-fonts) was also resolved and reset
    assert cross_tmp.saved is True
    assert cross_tmp.tree["m_CharacterTable"] == []
    assert cross_tmp.tree["m_AtlasPopulationMode"] == 1
    assert cross_tmp.tree["m_IsMultiAtlasTexturesEnabled"] is True
    # Corrupt TMP_FontAsset was isolated AND recorded in ar.problems
    assert any("TMP_FontAsset" in p and "file_idx=0" in p and "path_id=20" in p and "corrupt TMP typetree" in p for p in ar.problems)


def test_unity_assets_defines_verify_font_patches_once() -> None:
    import ast
    src = Path(unity.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "UnityAssets")
    defs = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "verify_font_patches"]
    assert len(defs) == 1


def test_cross_file_tmp_global_fallback_resolves_m_file_id_and_verifies() -> None:
    import struct
    from types import SimpleNamespace
    from localie.core import fontfix

    sf0 = SimpleNamespace(
        name="CAB-settings",
        header=SimpleNamespace(endian="<"),
        externals=[
            SimpleNamespace(path="archive:/CAB-other/CAB-other"),
            SimpleNamespace(path="archive:/CAB-fallback/CAB-fallback"),
        ],
    )
    sf1 = SimpleNamespace(
        name="CAB-fallback",
        header=SimpleNamespace(endian="<"),
        externals=[],
    )
    sf2 = SimpleNamespace(
        name="CAB-unreachable",
        header=SimpleNamespace(endian="<"),
        externals=[],
    )

    ttf_old = fontfix.font_bytes("open-sans-regular")
    ttf_new = fontfix.font_bytes("noto-sans-regular")
    pad = (-len(ttf_old)) & 3
    font_raw = struct.pack("<i", 8) + b"GameFont" + struct.pack("<I", len(ttf_old)) + ttf_old + (b"\x00" * pad) + b"\x01\x00\x00\x00"

    class FakeFontObj:
        def __init__(self, af, pid: int, raw: bytes):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="Font")
            self._raw = raw

        def get_raw_data(self):
            return self._raw

        def set_raw_data(self, data: bytes):
            self._raw = data

    class FakeMonoObj:
        def __init__(self, af, pid: int, tree: dict):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="MonoBehaviour")
            self.serialized_type = SimpleNamespace(node=object())
            self.tree = tree

        def read_typetree(self, nodes=None):
            return self.tree

        def save_typetree(self, tree, nodes=None):
            self.tree = tree

    settings_obj = FakeMonoObj(sf0, 300, {"m_defaultFontAsset": {}, "m_fallbackFontAssets": []})
    fb_font = FakeFontObj(sf1, 10, font_raw)
    fb_tmp = FakeMonoObj(sf1, 200, {
        "m_Name": "FallbackSDF",
        "m_SourceFontFile": {"m_FileID": 0, "m_PathID": 10},
        "m_AtlasPopulationMode": 1,
        "m_IsMultiAtlasTexturesEnabled": False,
        "m_CharacterTable": [{"m_Unicode": 65}],
        "m_GlyphTable": [{"m_Index": 1}],
        "m_UsedGlyphRects": [],
        "m_AtlasWidth": 512,
        "m_AtlasHeight": 512,
    })
    unreach_font = FakeFontObj(sf2, 11, font_raw)
    unreach_tmp = FakeMonoObj(sf2, 201, {
        "m_Name": "UnreachSDF",
        "m_SourceFontFile": {"m_FileID": 0, "m_PathID": 11},
        "m_AtlasPopulationMode": 1,
        "m_IsMultiAtlasTexturesEnabled": False,
        "m_CharacterTable": [],
        "m_GlyphTable": [],
        "m_UsedGlyphRects": [],
        "m_AtlasWidth": 512,
        "m_AtlasHeight": 512,
    })

    ar = _make_fake_unity_archive([settings_obj, fb_font, fb_tmp, unreach_font, unreach_tmp])
    ar._obj_script[(id(sf0), 300)] = ("Unity.TextMeshPro.dll", "TMPro.TMP_Settings", "TMP_Settings")
    ar._obj_script[(id(sf1), 200)] = ("Unity.TextMeshPro.dll", "TMPro.TMP_FontAsset", "TMP_FontAsset")
    ar._obj_script[(id(sf2), 201)] = ("Unity.TextMeshPro.dll", "TMPro.TMP_FontAsset", "TMP_FontAsset")

    # _resolve_external_file_id helper checks
    file_names = {0: "cab-settings", 1: "cab-fallback", 2: "cab-unreachable"}
    assert unity._resolve_external_file_id(settings_obj, 0, 0, file_names) == 0
    assert unity._resolve_external_file_id(settings_obj, 0, 1, file_names) == 2
    assert unity._resolve_external_file_id(settings_obj, 0, 2, file_names) is None

    # Cross-file fallback with matching external entry writes m_FileID=2 (1-based index)
    patch = {
        "action": "tmp_global_fallback",
        "settings_file_idx": 0,
        "settings_path_id": 300,
        "fallback_file_idx": 1,
        "fallback_path_id": 200,
        "font_file_idx": 1,
        "font_path_id": 10,
        "data": ttf_new,
    }
    assert ar.patch_fonts([patch]) == 1
    assert {"m_FileID": 2, "m_PathID": 200} in settings_obj.tree["m_fallbackFontAssets"]
    assert ar.verify_font_patches([patch]) == []
    assert unity.verify_font_inventory(ar.font_inventory(), [patch]) == []

    # Corrupting m_FileID to 0 while keeping m_PathID=200 must fail both verifiers
    settings_obj.tree["m_fallbackFontAssets"] = [{"m_FileID": 0, "m_PathID": 200}]
    errs = ar.verify_font_patches([patch])
    assert any("m_FileID=2" in e and "m_PathID=200" in e for e in errs)
    inv_errs = unity.verify_font_inventory(ar.font_inventory(), [patch])
    assert any("m_FileID=2" in e and "m_PathID=200" in e for e in inv_errs)

    # Cross-file fallback with NO matching external entry raises ArchiveError
    unreach_patch = {
        "action": "tmp_global_fallback",
        "settings_file_idx": 0,
        "settings_path_id": 300,
        "fallback_file_idx": 2,
        "fallback_path_id": 201,
        "font_file_idx": 2,
        "font_path_id": 11,
        "data": ttf_new,
    }
    with pytest.raises(unity.ArchiveError, match="no external reference"):
        ar.patch_fonts([unreach_patch])
    assert unity._font_blob(unreach_font.get_raw_data())[1] == ttf_old


def test_unknown_font_patch_action_rejected() -> None:
    ar = _make_fake_unity_archive([])
    with pytest.raises(unity.ArchiveError, match="unknown Unity font patch action"):
        ar.patch_fonts([{"action": "bogus_action"}])
    errs = ar.verify_font_patches([{"action": "bogus_action"}])
    assert len(errs) == 1 and "unknown Unity font patch action" in errs[0]


def test_font_parse_failures_record_deduplicated_problems() -> None:
    from types import SimpleNamespace

    sf0 = SimpleNamespace(name="CAB-broken", header=SimpleNamespace(endian="<"), externals=[])

    class BrokenFontObj:
        def __init__(self, af, pid: int):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="Font")

        def get_raw_data(self):
            raise ValueError("truncated font buffer")

    class BrokenMonoObj:
        def __init__(self, af, pid: int, msg: str):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="MonoBehaviour")
            self.serialized_type = SimpleNamespace(node=object())
            self._msg = msg

        def read_typetree(self, nodes=None):
            raise RuntimeError(self._msg)

    bad_font = BrokenFontObj(sf0, 10)
    bad_tmp = BrokenMonoObj(sf0, 20, "bad tmp layout")
    bad_settings = BrokenMonoObj(sf0, 30, "bad settings layout")

    ar = _make_fake_unity_archive([bad_font, bad_tmp, bad_settings])
    ar._obj_script[(id(sf0), 20)] = ("Unity.TextMeshPro.dll", "TMPro.TMP_FontAsset", "TMP_FontAsset")
    ar._obj_script[(id(sf0), 30)] = ("Unity.TextMeshPro.dll", "TMPro.TMP_Settings", "TMP_Settings")

    assert ar.fonts() == []
    assert any("Font" in p and "file_idx=0" in p and "path_id=10" in p and "truncated font buffer" in p for p in ar.problems)
    assert any("TMP_FontAsset" in p and "file_idx=0" in p and "path_id=20" in p and "bad tmp layout" in p for p in ar.problems)

    inv = ar.font_inventory()
    assert inv["fonts"] == [] and inv["tmp_fonts"] == [] and inv["tmp_settings"] is None
    assert any("TMP_Settings" in p and "file_idx=0" in p and "path_id=30" in p and "bad settings layout" in p for p in ar.problems)

    # Calling again does not duplicate existing diagnostics
    before = list(ar.problems)
    ar.fonts()
    ar.font_inventory()
    assert ar.problems == before


def test_unity_rebuild_writes_atomically_and_cleans_up_temp_on_error(tmp_path: Path, monkeypatch) -> None:
    import os
    from types import SimpleNamespace

    ar = _make_fake_unity_archive([])
    ar.file = SimpleNamespace(save=lambda **kw: b"REBUILT_UNITY_BYTES")

    target = tmp_path / "resources.assets"
    target.write_bytes(b"ORIGINAL_BYTES")

    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src, dst):
        replace_calls.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    res = ar.rebuild(target, {})
    assert res["path"] == str(target)
    assert target.read_bytes() == b"REBUILT_UNITY_BYTES"
    assert len(replace_calls) == 1
    assert replace_calls[0][1] == target
    assert replace_calls[0][0].parent == target.parent
    assert not replace_calls[0][0].exists()

    # On replace failure, temp file is cleaned up and target retains previous contents
    def fail_replace(src, dst):
        raise OSError("disk full or locked")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full or locked"):
        ar.rebuild(target, {})
    assert target.read_bytes() == b"REBUILT_UNITY_BYTES"
    assert [p.name for p in tmp_path.iterdir()] == ["resources.assets"]



def test_unity_doc_records_read_typetree_failures_in_problems() -> None:
    from types import SimpleNamespace

    sf = SimpleNamespace(name="resources.assets", header=SimpleNamespace(endian="<"), externals=[])

    class FailingMonoObj:
        def __init__(self, pid: int):
            self.assets_file = sf
            self.path_id = pid
            self.type = SimpleNamespace(name="MonoBehaviour")

        def read_typetree(self, nodes=None):
            raise ValueError(f"corrupt stream at object {self.path_id}")

    ar = _make_fake_unity_archive([FailingMonoObj(1), FailingMonoObj(2)])
    ar.path = Path("resources.assets")
    spec = {"type": "mono", "class": "DialogueData", "objs": [FailingMonoObj(1), FailingMonoObj(2)], "nodes": None}
    doc = ar._doc(spec)
    assert doc["rows"] == []
    assert len(ar.problems) == 1
    assert "DialogueData" in ar.problems[0]
    assert "2" in ar.problems[0]
    assert "corrupt stream" in ar.problems[0]


def test_layouts_start_preserves_worker_error_and_surfaces_in_unity_and_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    from types import SimpleNamespace
    from localie import archives
    from localie.scan import scanner

    # 1. Worker emits {"ready": false, "error": "..."}
    class FakeProc:
        def __init__(self, line: bytes):
            self.stdout = io.BytesIO(line)
            self.stdin = io.BytesIO()

        def poll(self):
            return None

        def terminate(self):
            pass

    monkeypatch.setattr(
        unity_layouts.subprocess,
        "Popen",
        lambda *a, **kw: FakeProc(b'{"ready": false, "error": "dotnet runtime missing"}\n'),
    )
    layouts = unity_layouts.Layouts(tmp_path, "2022.3.10f1")
    assert layouts.nodes("Assembly-CSharp.dll", "DialogueManager") is None
    assert layouts.dead is True
    assert layouts.error == "dotnet runtime missing"

    # 2. Launch OSError is also retained on layouts.error
    monkeypatch.setattr(
        unity_layouts.subprocess,
        "Popen",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("spawn permission denied")),
    )
    layouts2 = unity_layouts.Layouts(tmp_path, "2022.3.10f1")
    assert layouts2.nodes("Assembly-CSharp.dll", "DialogueManager") is None
    assert layouts2.dead is True
    assert "spawn permission denied" in layouts2.error

    # 3. UnityAssets._class_nodes records Layouts.error in self.problems and scanner.scan surfaces it in Report.notes
    game_dir = tmp_path / "MyUnityGame"
    data_dir = game_dir / "MyUnityGame_Data"
    data_dir.mkdir(parents=True)
    (game_dir / "MyUnityGame.exe").write_bytes(b"MZ" + b"\0" * 64)
    (game_dir / "UnityPlayer.dll").write_bytes(b"MZ" + b"\0" * 64)
    assets_file = data_dir / "resources.assets"
    assets_file.write_bytes(b"\0" * 512)

    sf = SimpleNamespace(name="resources.assets", unity_version="2022.3.10f1", header=SimpleNamespace(endian="<"), externals=[])

    class FakeMonoObj:
        def __init__(self):
            self.assets_file = sf
            self.path_id = 77
            self.type = SimpleNamespace(name="MonoBehaviour")
            self.serialized_type = SimpleNamespace(node=None)

    fake_obj = FakeMonoObj()
    fake_ar = _make_fake_unity_archive([fake_obj])
    fake_ar.path = assets_file
    fake_ar.root = game_dir
    fake_ar._obj_script[(id(sf), 77)] = ("Assembly-CSharp.dll", "DialogueManager", "DialogueManager")

    monkeypatch.setattr(unity, "_GENERATORS", {str(game_dir).lower(): layouts})
    assert fake_ar._class_nodes(fake_obj, ("Assembly-CSharp.dll", "DialogueManager", "DialogueManager")) is None
    assert any("dotnet runtime missing" in p for p in fake_ar.problems)

    # Reset and run through scanner.scan to verify Report.notes contains the worker error
    fake_ar.problems = []
    fake_ar._nodes = {}
    fake_ar._index = None
    monkeypatch.setattr(unity, "have_unitypy", lambda: True)
    monkeypatch.setattr(archives, "open_archive", lambda path, kind=None, **kw: fake_ar)
    rep = scanner.scan(game_dir, "en", "el")
    assert any("dotnet runtime missing" in n for n in rep.notes)


def test_patch_fonts_rejects_conflicting_font_targets_before_mutation() -> None:
    import struct
    from types import SimpleNamespace
    from localie.archives import ArchiveError
    from localie.core import fontfix

    sf0 = SimpleNamespace(
        name="CAB-settings",
        header=SimpleNamespace(endian="<"),
        externals=[SimpleNamespace(path="archive:/CAB-fonts/CAB-fonts")],
    )
    sf1 = SimpleNamespace(
        name="CAB-fonts",
        header=SimpleNamespace(endian="<"),
        externals=[],
    )

    ttf_orig = fontfix.font_bytes("open-sans-regular")
    ttf_serif = fontfix.font_bytes("eb-garamond-regular")
    ttf_sans = fontfix.font_bytes("noto-sans-regular")

    def _font_raw(name: bytes, ttf: bytes) -> bytes:
        npad = (-len(name)) & 3
        tpad = (-len(ttf)) & 3
        return (
            struct.pack("<i", len(name))
            + name
            + (b"\x00" * npad)
            + struct.pack("<I", len(ttf))
            + ttf
            + (b"\x00" * tpad)
            + b"\x01\x00\x00\x00"
        )

    class FakeFontObj:
        def __init__(self, af, pid: int, raw: bytes):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="Font")
            self._raw = raw

        def get_raw_data(self):
            return self._raw

        def set_raw_data(self, data: bytes):
            self._raw = data

    class FakeMonoObj:
        def __init__(self, af, pid: int, tree: dict):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="MonoBehaviour")
            self.serialized_type = SimpleNamespace(node=object())
            self.tree = tree

        def read_typetree(self, nodes=None):
            return self.tree

        def save_typetree(self, tree, nodes=None):
            self.tree = tree

    other_raw = _font_raw(b"OtherFont", ttf_orig)
    fb_raw = _font_raw(b"LiberationSerif", ttf_orig)
    other_font = FakeFontObj(sf1, 9, other_raw)
    fb_font = FakeFontObj(sf1, 10, fb_raw)
    fb_tmp = FakeMonoObj(sf1, 200, {
        "m_Name": "LiberationSerif SDF",
        "m_SourceFontFile": {"m_FileID": 0, "m_PathID": 10},
        "m_AtlasPopulationMode": 1,
        "m_IsMultiAtlasTexturesEnabled": False,
        "m_CharacterTable": [{"m_Unicode": 65}],
        "m_GlyphTable": [],
        "m_UsedGlyphRects": [],
        "m_AtlasWidth": 512,
        "m_AtlasHeight": 512,
    })
    settings_obj = FakeMonoObj(sf0, 300, {"m_defaultFontAsset": {}, "m_fallbackFontAssets": []})

    ar = _make_fake_unity_archive([settings_obj, other_font, fb_font, fb_tmp])
    ar.path = Path("multi.bundle")
    ar._obj_script[(id(sf0), 300)] = ("Unity.TextMeshPro.dll", "TMPro.TMP_Settings", "TMP_Settings")
    ar._obj_script[(id(sf1), 200)] = ("Unity.TextMeshPro.dll", "TMPro.TMP_FontAsset", "TMP_FontAsset")

    conflicting_patches = [
        {"action": "replace_font", "file_idx": 1, "path_id": 9, "data": ttf_sans},
        {"action": "replace_font", "file_idx": 1, "path_id": 10, "data": ttf_serif},
        {
            "action": "tmp_global_fallback",
            "settings_file_idx": 0,
            "settings_path_id": 300,
            "fallback_file_idx": 1,
            "fallback_path_id": 200,
            "font_file_idx": 1,
            "font_path_id": 10,
            "data": ttf_sans,
        },
    ]
    with pytest.raises(ArchiveError) as exc_info:
        ar.patch_fonts(conflicting_patches)
    assert "Font 10" in str(exc_info.value)
    assert "file_idx=1" in str(exc_info.value)

    # Archive must remain completely untouched (no half-applied edits on Font 9, Font 10, TMP, or settings)
    assert other_font._raw == other_raw
    assert fb_font._raw == fb_raw
    assert fb_tmp.tree["m_IsMultiAtlasTexturesEnabled"] is False
    assert settings_obj.tree["m_fallbackFontAssets"] == []

    # Single tmp_global_fallback patch on the styled dynamic font succeeds and passes both verifiers
    single_patch = [conflicting_patches[2]]
    assert ar.patch_fonts(single_patch) == 1
    assert ar.verify_font_patches(single_patch) == []
    assert unity.verify_font_inventory(ar.font_inventory(), single_patch) == []


def _make_fake_i2_archive(tree: dict, path_id: int = 42):
    from copy import deepcopy
    from types import SimpleNamespace

    sf0 = SimpleNamespace(name="CAB-i2", header=SimpleNamespace(endian="<"), externals=[])

    class FakeI2Obj:
        def __init__(self, af, pid: int, data: dict):
            self.assets_file = af
            self.path_id = pid
            self.type = SimpleNamespace(name="MonoBehaviour")
            self.tree = deepcopy(data)

        def read_typetree(self, nodes=None):
            return deepcopy(self.tree)

        def save_typetree(self, new_tree, nodes=None):
            self.tree = deepcopy(new_tree)

    obj = FakeI2Obj(sf0, path_id, tree)
    ar = _make_fake_unity_archive([obj])
    spec = {"type": "i2", "class": "LanguageSourceAsset", "objs": [obj], "nodes": None}
    return ar, obj, spec


def test_i2_regional_variants_and_duplicate_terms_roundtrip() -> None:
    tree = {
        "m_Name": "I2Languages",
        "mSource": {
            "mLanguages": [
                {"Name": "English (US)", "Code": "en-US"},
                {"Name": "English (UK)", "Code": "en-GB"},
                {"Name": "French", "Code": "fr"},
            ],
            "mTerms": [
                {"Term": "UI/Color", "Languages": ["Color", "Colour", "Couleur"]},
                {"Term": "UI/Dup", "Languages": ["First US", "First UK", "Premier"]},
                {"Term": "UI/Dup", "Languages": ["Second US", "Second UK", "Deuxieme"]},
            ],
        },
    }
    ar, obj, spec = _make_fake_i2_archive(tree, path_id=42)
    doc = ar._doc(spec)
    assert doc["languages"] == [
        {"index": 0, "name": "English (US)", "code": "en", "raw_code": "en-US"},
        {"index": 1, "name": "English (UK)", "code": "en", "raw_code": "en-GB"},
        {"index": 2, "name": "French", "code": "fr", "raw_code": "fr"},
    ]
    assert all("ti" in r and "li" in r for r in doc["rows"])

    raw = unity.dumps(doc)
    fmt = formats.get("unitytext")

    # detect("en") picks slot 0 (en-US) while keeping normalized language/languages for scanner
    opts = fmt.detect(raw, "I2/I2Languages.42.unitytext", "en")
    assert opts["language"] == "en"
    assert opts["languages"] == ["en", "fr"]
    assert opts["lang_index"] == 0

    # detect("en-GB") prefers exact raw_code match -> slot 1, keeping normalized language == "en"
    opts_gb = fmt.detect(raw, "I2/I2Languages.42.unitytext", "en-GB")
    assert opts_gb["language"] == "en"
    assert opts_gb["languages"] == ["en", "fr"]
    assert opts_gb["lang_index"] == 1
    entries_gb = fmt.read(raw, opts_gb)
    assert [e.text for e in entries_gb] == ["Colour", "First UK", "Second UK"]

    # read with slot 0 returns only slot 0 rows with disambiguated duplicate term keys
    entries = fmt.read(raw, opts)
    assert [e.key for e in entries] == ["42:UI/Color", "42:UI/Dup", "42:UI/Dup#2"]
    assert [e.text for e in entries] == ["Color", "First US", "Second US"]

    # Translate UI/Color and first UI/Dup only
    written = fmt.write(raw, {"42:UI/Color": "Farbe", "42:UI/Dup": "Erster"}, opts)
    written_doc = json.loads(written)
    assert all("ti" in r and "li" in r for r in written_doc["rows"])

    changed = ar._apply(spec, written)
    assert changed == 2

    m_terms = obj.tree["mSource"]["mTerms"]
    assert m_terms[0]["Languages"] == ["Farbe", "Colour", "Couleur"]
    assert m_terms[1]["Languages"] == ["Erster", "First UK", "Premier"]
    assert m_terms[2]["Languages"] == ["Second US", "Second UK", "Deuxieme"]

    # Re-reading rebuilt asset produces byte-identical .unitytext output
    rebuilt_bytes = unity.dumps(ar._doc(spec))
    assert rebuilt_bytes == written


def test_i2_apply_ignores_out_of_bounds_or_mismatched_term_coords() -> None:
    tree = {
        "mSource": {
            "mLanguages": [{"Name": "English", "Code": "en-US"}],
            "mTerms": [
                {"Term": "UI/One", "Languages": ["One"]},
                {"Term": "UI/Two", "Languages": ["Two"]},
            ],
        }
    }
    ar, obj, spec = _make_fake_i2_archive(tree, path_id=7)
    bad_doc = {
        "unity": 1,
        "type": "i2",
        "class": "LanguageSourceAsset",
        "languages": [{"index": 0, "name": "English", "code": "en", "raw_code": "en-US"}],
        "rows": [
            {"o": 7, "p": "UI/One", "l": "en", "li": 0, "ti": 1, "v": "WrongTermIdx"},
            {"o": 7, "p": "UI/One", "l": "en", "li": 5, "ti": 0, "v": "OutOfBoundsLi"},
            {"o": 7, "p": "UI/One", "l": "en", "li": 0, "ti": 99, "v": "OutOfBoundsTi"},
            {"o": 7, "p": "UI/One", "l": "en", "li": -1, "ti": 0, "v": "NegLi"},
            {"o": 7, "p": "UI/Two", "l": "en", "li": 0, "ti": 1, "v": "Zwei"},
        ],
    }
    changed = ar._apply(spec, unity.dumps(bad_doc))
    assert changed == 1
    assert obj.tree["mSource"]["mTerms"][0]["Languages"] == ["One"]
    assert obj.tree["mSource"]["mTerms"][1]["Languages"] == ["Zwei"]


def test_i2_legacy_document_without_ti_li_applies_duplicates_in_order_and_verifies() -> None:
    from localie.core.gamefolder import _unity_i2_legacy_matches

    tree = {
        "mSource": {
            "mLanguages": [
                {"Name": "English", "Code": "en-US"},
                {"Name": "French", "Code": "fr"},
            ],
            "mTerms": [
                {"Term": "UI/Dup", "Languages": ["First", "Premier"]},
                {"Term": "UI/Dup", "Languages": ["Second", "Deuxieme"]},
            ],
        }
    }
    ar, obj, spec = _make_fake_i2_archive(tree, path_id=42)
    legacy_doc = {
        "unity": 1,
        "type": "i2",
        "class": "LanguageSourceAsset",
        "languages": [
            {"name": "English", "code": "en"},
            {"name": "French", "code": "fr"},
        ],
        "rows": [
            {"o": 42, "p": "UI/Dup", "l": "en", "v": "First"},
            {"o": 42, "p": "UI/Dup", "l": "fr", "v": "Premier"},
            {"o": 42, "p": "UI/Dup", "l": "en", "v": "Second"},
            {"o": 42, "p": "UI/Dup", "l": "fr", "v": "Deuxieme"},
        ],
    }
    legacy_bytes = unity.dumps(legacy_doc)
    fmt = formats.get("unitytext")
    opts = fmt.detect(legacy_bytes, "I2/Legacy.42.unitytext", "en")
    assert opts["language"] == "en"
    assert "lang_index" not in opts

    entries = fmt.read(legacy_bytes, opts)
    assert [e.key for e in entries] == ["42:UI/Dup", "42:UI/Dup#2"]

    written = fmt.write(legacy_bytes, {"42:UI/Dup": "Erster"}, opts)
    changed = ar._apply(spec, written)
    assert changed == 1
    assert obj.tree["mSource"]["mTerms"][0]["Languages"] == ["Erster", "Premier"]
    assert obj.tree["mSource"]["mTerms"][1]["Languages"] == ["Second", "Deuxieme"]

    # Re-reading rebuilt asset produces new-format bytes with ti/li/index/raw_code;
    # legacy verification guard accepts it only when all values match.
    rebuilt_bytes = unity.dumps(ar._doc(spec))
    assert rebuilt_bytes != written
    assert _unity_i2_legacy_matches(rebuilt_bytes, written) is True
    assert _unity_i2_legacy_matches(rebuilt_bytes, legacy_bytes) is False




