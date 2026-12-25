"""Validation tests for shared binary/schema helpers, hardened parsers, scanner diagnostics, and GenericAdapter."""
from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from localie import formats
from localie.adapters import generic
from localie.formats import bethesda, gettext, jsonspan, locres, twloc, uetext, unitytext
from localie.formats.base import (
    BinaryReader,
    Format,
    FormatError,
    optional_field,
    parse_json_object,
    require_codec,
    require_field,
    validate_schema,
)
from localie.scan import scanner
from localie.scan.scanner import Resource


# ---- helpers -------------------------------------------------------------------------------------
def _mo(pairs: list[tuple[str, str]], endian: str = "<") -> bytes:
    pairs = sorted(pairs)
    n = len(pairs)
    blob, heads, theads = b"", [], []
    off = 28 + 16 * n
    for o, _ in pairs:
        raw = o.encode("utf-8")
        heads.append((len(raw), off + len(blob)))
        blob += raw + b"\x00"
    for _, t in pairs:
        raw = t.encode("utf-8")
        theads.append((len(raw), off + len(blob)))
        blob += raw + b"\x00"
    magic = 0x950412DE
    out = struct.pack(endian + "7I", magic, 0, n, 28, 28 + 8 * n, 0, off)
    return out + b"".join(struct.pack(endian + "2I", *h) for h in heads + theads) + blob


def _tw_str(text: str) -> bytes:
    raw = text.encode("utf-16-le")
    return struct.pack("<H", len(raw) // 2) + raw


def _bethesda(entries: list[tuple[int, str]], lengthed: bool = False) -> bytes:
    body, directory = b"", []
    for sid, text in entries:
        raw = text.encode("cp1252")
        directory.append((sid, len(body)))
        body += (struct.pack("<I", len(raw) + 1) if lengthed else b"") + raw + b"\x00"
    return struct.pack("<2I", len(entries), len(body)) + b"".join(struct.pack("<2I", *d) for d in directory) + body


# ---- 1. Shared helpers in base.py ----------------------------------------------------------------
def test_binary_reader_bounds_and_diagnostics():
    r = BinaryReader(b"\x01\x02\x00abc", "demo")
    assert r.read_u8() == 1
    assert r.read_u8() == 2
    assert r.read_cstr() == b""
    assert r.read_bytes(3) == b"abc"
    assert r.remaining == 0

    with pytest.raises(FormatError, match=r"demo at offset 6"):
        r.read_u8("tail")
    with pytest.raises(FormatError, match=r"demo at offset 6"):
        r.unpack("<I", "count")
    with pytest.raises(FormatError, match=r"demo at offset 4"):
        r.slice_at(4, 10, "span")
    with pytest.raises(FormatError, match=r"demo at offset 3"):
        r.read_cstr_at(3, "unterminated")
    with pytest.raises(FormatError, match=r"demo at offset -1"):
        BinaryReader(b"abc", "demo", pos=-1)
    with pytest.raises(FormatError, match=r"demo at offset 10"):
        r.seek(10)


def test_binary_reader_length_prefixed_errors():
    r_neg = BinaryReader(struct.pack("<i", -3) + b"abcdef", "demo")
    with pytest.raises(FormatError, match=r"demo at offset 0: negative"):
        r_neg.read_len_bytes("<i")

    r_short = BinaryReader(struct.pack("<H", 10) + b"ab", "demo")
    with pytest.raises(FormatError, match=r"demo at offset 2"):
        r_short.read_len_str("<H", "utf-16-le", unit_size=2)


def test_require_codec_and_json_schema_helpers():
    assert require_codec("utf-8", "mo") == "utf-8"
    assert require_codec("cp1252", "bethesda") == "cp1252"
    with pytest.raises(FormatError, match=r"mo:.*no-such-charset"):
        require_codec("no-such-charset", "mo")
    with pytest.raises(FormatError, match=r"mo:.*invalid charset"):
        require_codec("", "mo")

    assert parse_json_object(b'{"a": 1}', "demo") == {"a": 1}
    with pytest.raises(FormatError, match=r"demo: invalid JSON"):
        parse_json_object(b"{broken", "demo")
    with pytest.raises(FormatError, match=r"demo: expected a JSON object"):
        parse_json_object(b"[1, 2]", "demo")

    obj = {"id": 5, "flag": True, "name": "ok"}
    assert require_field(obj, "id", int, "demo") == 5
    assert optional_field(obj, "missing", str, "demo", default="d") == "d"
    with pytest.raises(FormatError, match=r"missing required field 'nope'"):
        require_field(obj, "nope", str, "demo")
    with pytest.raises(FormatError, match=r"field 'flag'.*must be int, got bool"):
        require_field(obj, "flag", int, "demo")
    with pytest.raises(FormatError, match=r"field 'name' in row\[0\] must be int, got str"):
        validate_schema(obj, {"name": int}, "demo", context="row[0]")


# ---- 2. LocresFormat -----------------------------------------------------------------------------
@pytest.mark.parametrize("payload", [
    b"",                                                                        # empty
    b"\x01\x00",                                                                # truncated legacy header
    locres.MAGIC,                                                               # missing version byte
    locres.MAGIC + b"\x02",                                                     # truncated array_offset
    locres.MAGIC + b"\x04" + struct.pack("<q", 25),                             # unsupported version 4
    locres.MAGIC + b"\x01" + struct.pack("<q", 0),                              # bad string table offset 0
    locres.MAGIC + b"\x01" + struct.pack("<q", -10),                            # negative string table offset
    locres.MAGIC + b"\x01" + struct.pack("<q", 9999),                           # out-of-bounds string table offset
    locres.MAGIC + b"\x01" + struct.pack("<q", 29) + struct.pack("<I", 0) + struct.pack("<i", -1),  # negative table count
    struct.pack("<I", 1) + struct.pack("<i", 50) + b"abc",                      # truncated positive FString
    struct.pack("<I", 1) + struct.pack("<i", -50) + b"a\x00b\x00",              # truncated negative UTF-16 FString
])
def test_locres_malformed_raises_format_error(payload: bytes):
    fmt = locres.LocresFormat()
    with pytest.raises(FormatError):
        fmt.read(payload)


def test_locres_out_of_range_string_index_raises_format_error():
    # Version 1 locres with 1 string in table, but entry references index 5
    body = (
        struct.pack("<I", 1)                     # ns_count = 1
        + struct.pack("<i", 0)                   # ns = ""
        + struct.pack("<I", 1)                   # key_count = 1
        + struct.pack("<i", 2) + b"k\x00"        # key = "k"
        + struct.pack("<I", 0x1234)              # source hash
        + struct.pack("<i", 5)                   # out-of-range string index!
    )
    offset = 16 + 1 + 8 + len(body)
    table = struct.pack("<i", 1) + struct.pack("<i", 3) + b"hi\x00"
    data = locres.MAGIC + bytes([1]) + struct.pack("<q", offset) + body + table
    with pytest.raises(FormatError, match=r"string table index 5 out of range"):
        locres.LocresFormat().read(data)


def test_locres_entry_key_legacy_compatibility_and_injectivity():
    assert locres.entry_key("Menu", "Quit") == "Menu::Quit"
    assert locres.entry_key("", "A" * 32) == "A" * 32
    assert locres.entry_key("UI", "Quest:1") == "UI::Quest:1"

    parts = ["", "A", "UI", "Start", ":", "::", ":::", "\\", "\\:", "\\::", "A:", ":A", "UI::Start", "A::B", "B::C"]
    pairs = [(ns, key) for ns in parts for key in parts]
    encoded = [locres.entry_key(ns, key) for ns, key in pairs]
    assert len(set(encoded)) == len(pairs)


@pytest.mark.parametrize("version", [0, 1, 2, 3])
def test_locres_colliding_namespace_and_key_roundtrip(version: int):
    from .test_formats import _locres

    data = _locres(version, [
        ("", [("UI::Start", "Root UI Start"), ("A::B::C", "Root ABC")]),
        ("UI", [("Start", "UI Start")]),
        ("A::B", [("C", "AB then C")]),
        ("A", [("B::C", "A then BC")]),
        ("A:", [("B", "A-colon then B")]),
        ("A", [(":B", "A then colon-B")]),
    ])
    fmt = locres.LocresFormat()
    entries = fmt.read(data)
    assert len(entries) == 7
    by_key = {e.key: e.text for e in entries}
    assert by_key == {
        locres.entry_key("", "UI::Start"): "Root UI Start",
        locres.entry_key("", "A::B::C"): "Root ABC",
        locres.entry_key("UI", "Start"): "UI Start",
        locres.entry_key("A::B", "C"): "AB then C",
        locres.entry_key("A", "B::C"): "A then BC",
        locres.entry_key("A:", "B"): "A-colon then B",
        locres.entry_key("A", ":B"): "A then colon-B",
    }

    updates = {
        locres.entry_key("", "UI::Start"): "Ρίζα UI Start",
        locres.entry_key("UI", "Start"): "Μενού Start",
        locres.entry_key("A::B", "C"): "AB->C",
        locres.entry_key("A", "B::C"): "A->BC",
        locres.entry_key("A:", "B"): "A:->B",
        locres.entry_key("A", ":B"): "A->:B",
    }
    patched = fmt.write(data, updates)
    back = {e.key: e.text for e in fmt.read(patched)}
    for k, expected in updates.items():
        assert back[k] == expected
    assert back[locres.entry_key("", "A::B::C")] == "Root ABC"


@pytest.mark.parametrize("version", [0, 1, 2])
def test_locres_write_rejects_embedded_nul(version: int):
    from .test_formats import _locres

    data = _locres(version, [("Menu", [("Start", "Start")])])
    fmt = locres.LocresFormat()
    with pytest.raises(FormatError, match=r"embedded NUL"):
        fmt.write(data, {"Menu::Start": "Start\x00Hidden"})


def test_locres_read_fstring_rejects_unterminated_ascii_and_utf16():
    # Unterminated ASCII FString (length 4, no trailing NUL)
    r_ascii = BinaryReader(struct.pack("<i", 4) + b"abcd", "locres")
    with pytest.raises(FormatError, match=r"unterminated"):
        locres._read_fstring(r_ascii, "text")

    # Unterminated UTF-16-LE FString (length -3, trailing bytes not 0x00 0x00)
    r_utf16 = BinaryReader(struct.pack("<i", -3) + "abc".encode("utf-16-le"), "locres")
    with pytest.raises(FormatError, match=r"unterminated"):
        locres._read_fstring(r_utf16, "text")

    # Full legacy locres with unterminated ASCII text
    bad_ascii_locres = (
        struct.pack("<I", 1)
        + struct.pack("<i", 0)
        + struct.pack("<I", 1)
        + struct.pack("<i", 2) + b"k\x00"
        + struct.pack("<I", 0x1234)
        + struct.pack("<i", 4) + b"abcd"
    )
    with pytest.raises(FormatError, match=r"unterminated"):
        locres.LocresFormat().read(bad_ascii_locres)

    # Full legacy locres with unterminated UTF-16-LE text
    bad_utf16_locres = (
        struct.pack("<I", 1)
        + struct.pack("<i", 0)
        + struct.pack("<I", 1)
        + struct.pack("<i", 2) + b"k\x00"
        + struct.pack("<I", 0x1234)
        + struct.pack("<i", -3) + "αβγ".encode("utf-16-le")
    )
    with pytest.raises(FormatError, match=r"unterminated"):
        locres.LocresFormat().read(bad_utf16_locres)


@pytest.mark.parametrize("payload", [
    b"\x00\x00\x00\x00NOT_A_LOCRES_FILE_AT_ALL",
    b"\x00\x00\x00\x00\x01",
    struct.pack("<I", 1)
    + struct.pack("<i", 0)
    + struct.pack("<I", 1)
    + struct.pack("<i", 2) + b"k\x00"
    + struct.pack("<I", 0x1234)
    + struct.pack("<i", 3) + b"hi\x00"
    + b"EXTRA",
])
def test_locres_legacy_v0_rejects_trailing_garbage(payload: bytes):
    fmt = locres.LocresFormat()
    with pytest.raises(FormatError, match=r"trailing bytes"):
        fmt.detect(payload, "fake.locres")
    with pytest.raises(FormatError, match=r"trailing bytes"):
        fmt.read(payload)


# ---- 3. TotalWarLocFormat ------------------------------------------------------------------------
@pytest.mark.parametrize("payload, match", [
    (b"BAD", r"not a Total War"),
    (twloc.HEADER, r"tw_loc at offset 6"),                                      # truncated header
    (twloc.HEADER + struct.pack("<2I", 99, 0), r"unsupported \.loc version 99"),  # unknown version
    (twloc.HEADER + struct.pack("<2I", 1, 1) + struct.pack("<H", 10) + b"a\x00", r"tw_loc at offset"),  # truncated key
    (twloc.HEADER + struct.pack("<2I", 1, 1) + _tw_str("k") + struct.pack("<H", 10) + b"x\x00", r"tw_loc at offset"),  # truncated text
    (twloc.HEADER + struct.pack("<2I", 1, 1) + _tw_str("k") + _tw_str("v"), r"tooltip flag"),  # missing tooltip byte
])
def test_twloc_malformed_raises_format_error(payload: bytes, match: str):
    with pytest.raises(FormatError, match=match):
        twloc.TotalWarLocFormat().read(payload)


# ---- 4. BethesdaStringsFormat --------------------------------------------------------------------
def test_bethesda_malformed_raises_format_error():
    fmt = bethesda.BethesdaStringsFormat()

    # Truncated header
    with pytest.raises(FormatError):
        fmt.read(b"\x01\x00", {"variant": "strings"})

    # Out-of-bounds directory offset in .STRINGS
    bad_off_strings = struct.pack("<2I", 1, 4) + struct.pack("<2I", 1, 50) + b"hi\x00\x00"
    with pytest.raises(FormatError, match=r"bethesda_strings"):
        fmt.read(bad_off_strings, {"variant": "strings"})

    # Unterminated .STRINGS entry (missing NUL)
    unterminated = struct.pack("<2I", 1, 5) + struct.pack("<2I", 1, 0) + b"hello"
    with pytest.raises(FormatError, match=r"unterminated"):
        fmt.read(unterminated, {"variant": "strings"})

    # Out-of-bounds directory offset in .DLSTRINGS
    bad_off_dl = struct.pack("<2I", 1, 8) + struct.pack("<2I", 1, 100) + struct.pack("<I", 3) + b"hi\x00\x00"
    with pytest.raises(FormatError, match=r"bethesda_strings"):
        fmt.read(bad_off_dl, {"variant": "dlstrings"})

    # Truncated .DLSTRINGS length payload
    trunc_dl = struct.pack("<2I", 1, 8) + struct.pack("<2I", 1, 0) + struct.pack("<I", 50) + b"hi\x00\x00"
    with pytest.raises(FormatError, match=r"bethesda_strings"):
        fmt.read(trunc_dl, {"variant": "dlstrings"})

    # Truncated .ILSTRINGS length payload
    with pytest.raises(FormatError, match=r"bethesda_strings"):
        fmt.read(trunc_dl, {"variant": "ilstrings"})


def test_bethesda_write_rejects_embedded_nul():
    fmt = bethesda.BethesdaStringsFormat()
    data = _bethesda([(1, "Iron Sword")], lengthed=False)
    with pytest.raises(FormatError, match=r"embedded NUL"):
        fmt.write(data, {"00000001": "Iron\x00Sword"}, {"variant": "strings"})

    dl = _bethesda([(1, "Description")], lengthed=True)
    with pytest.raises(FormatError, match=r"embedded NUL"):
        fmt.write(dl, {"00000001": "Line1\x00Line2"}, {"variant": "dlstrings"})


# ---- 5. MoFormat ---------------------------------------------------------------------------------
def test_mo_malformed_raises_format_error():
    fmt = gettext.MoFormat()

    # Too short & bad magic
    with pytest.raises(FormatError):
        fmt.read(b"\xde\x12\x04\x95" + b"\x00" * 10)
    with pytest.raises(FormatError):
        fmt.read(b"NOPE" + b"\x00" * 30)

    # Out-of-bounds table offset
    bad_table = struct.pack("<7I", 0x950412DE, 0, 1, 999, 28, 0, 0)
    with pytest.raises(FormatError, match=r"original string table"):
        fmt.read(bad_table)

    # Out-of-bounds translation table offset
    bad_trans_table = struct.pack("<7I", 0x950412DE, 0, 1, 28, 999, 0, 0) + struct.pack("<2I", 0, 0)
    with pytest.raises(FormatError, match=r"translation string table"):
        fmt.read(bad_trans_table)

    # Out-of-bounds string span (past EOF)
    bad_span = (
        struct.pack("<7I", 0x950412DE, 0, 1, 28, 36, 0, 44)
        + struct.pack("<2I", 500, 44)   # orig length 500 past EOF
        + struct.pack("<2I", 2, 44)
        + b"hi\x00"
    )
    with pytest.raises(FormatError, match=r"original string"):
        fmt.read(bad_span)

    # Unknown charset in header raises FormatError instead of LookupError
    bad_charset = _mo([("", "Content-Type: text/plain; charset=not-a-real-charset\n"), ("Hello", "Hello")])
    with pytest.raises(FormatError, match=r"unsupported charset/encoding 'not-a-real-charset'"):
        fmt.read(bad_charset)


def test_mo_big_endian_valid_and_truncated():
    fmt = gettext.MoFormat()
    valid_be = _mo([("", "Content-Type: text/plain; charset=UTF-8\n"), ("Hello", "World")], endian=">")
    entries = fmt.read(valid_be)
    assert [e.text for e in entries] == ["Hello"]

    with pytest.raises(FormatError):
        fmt.read(valid_be[:-2])


# ---- 6. jsonspan.unquote -------------------------------------------------------------------------
@pytest.mark.parametrize("raw", [
    r'"\u12"',                  # short \u escape
    r'"\u"',                    # empty \u escape
    r'"\uZZZZ"',                # non-hex digits
    r'"\u+123"',                # sign accepted by int() but invalid JSON hex
    r'"\u 123"',                # leading space accepted by int() but invalid JSON hex
    r'"\u1_23"',                # underscore accepted by int() but invalid JSON hex
    r'"\uD83D"',                # unpaired high surrogate at end
    r'"\uD83Dabc"',             # unpaired high surrogate followed by text
    r'"\uD83D\u0041"',          # high surrogate followed by non-low surrogate
    r'"\uD83D\u12"',            # high surrogate followed by short \u
    r'"\uD83D\uZZZZ"',          # high surrogate followed by non-hex \u
    r'"\uDE00"',                # unpaired low surrogate
    '"abc\\"',                  # trailing lone backslash
])
def test_jsonspan_unquote_rejects_malformed_escapes(raw: str):
    with pytest.raises(FormatError):
        jsonspan.unquote(raw)


def test_jsonspan_unquote_valid_escapes_and_surrogates():
    assert jsonspan.unquote(r'"caf\u00e9"') == "café"
    assert jsonspan.unquote(r'"\uD83D\uDE00"') == "😀"
    parsed = jsonspan.parse(r'{"greeting": "Hello \uD83D\uDE00"}')
    assert parsed.py() == {"greeting": "Hello 😀"}


# ---- 7. UnrealAssetTextFormat (uetext) -----------------------------------------------------------
@pytest.mark.parametrize("doc", [
    {"localie": "uetext"},                                                      # missing texts
    {"localie": "uetext", "texts": "not-a-list"},                               # wrong texts type
    {"localie": "uetext", "texts": ["not-a-dict"]},                             # wrong entry type
    {"localie": "uetext", "texts": [{"text": "Hello"}]},                        # missing key
    {"localie": "uetext", "texts": [{"key": "k1"}]},                            # missing text
    {"localie": "uetext", "texts": [{"key": 123, "text": "Hello"}]},            # wrong key type
    {"localie": "uetext", "texts": [{"key": "k1", "text": 456}]},               # wrong text type
    {"localie": "uetext", "texts": [{"key": "k1", "text": "Hi", "ns": 1}]},     # wrong ns type
    {"localie": "uetext", "culture": 42, "texts": []},                          # wrong culture type
])
def test_uetext_schema_errors_raise_format_error(doc: dict):
    data = json.dumps(doc).encode("utf-8")
    fmt = uetext.UnrealAssetTextFormat()
    with pytest.raises(FormatError):
        fmt.read(data)


# ---- 8. UnityTextFormat (unitytext) --------------------------------------------------------------
@pytest.mark.parametrize("doc", [
    {"unity": True, "type": "i2", "rows": []},                                  # bool instead of int
    {"unity": 1, "rows": []},                                                   # missing type
    {"unity": 1, "type": 123, "rows": []},                                      # wrong type
    {"unity": 1, "type": "i2"},                                                 # missing rows
    {"unity": 1, "type": "i2", "rows": [123]},                                  # non-dict row
    {"unity": 1, "type": "i2", "rows": [{"p": "UI/A", "v": "Start"}]},          # missing o
    {"unity": 1, "type": "i2", "rows": [{"o": True, "p": "UI/A", "v": "Start"}]},  # bool for o
    {"unity": 1, "type": "i2", "rows": [{"o": 1, "v": "Start"}]},               # missing p
    {"unity": 1, "type": "i2", "rows": [{"o": 1, "p": "UI/A"}]},                # missing v
    {"unity": 1, "type": "i2", "rows": [{"o": 1, "p": "UI/A", "v": 99}]},       # wrong v type
    {"unity": 1, "type": "mono", "rows": [{"o": 1, "p": "m_Text", "v": "Hi", "l": 5}]},  # wrong l type
    {"unity": 1, "type": "i2", "rows": [{"o": 1, "p": "UI/A", "v": "Hi", "li": "0"}]},  # wrong li type
    {"unity": 1, "type": "i2", "rows": [{"o": 1, "p": "UI/A", "v": "Hi", "li": True}]},  # bool for li
    {"unity": 1, "type": "i2", "rows": [{"o": 1, "p": "UI/A", "v": "Hi", "li": -1}]},  # negative li
    {"unity": 1, "type": "i2", "rows": [{"o": 1, "p": "UI/A", "v": "Hi", "ti": "0"}]},  # wrong ti type
    {"unity": 1, "type": "i2", "rows": [{"o": 1, "p": "UI/A", "v": "Hi", "ti": False}]},  # bool for ti
    {"unity": 1, "type": "i2", "rows": [{"o": 1, "p": "UI/A", "v": "Hi", "ti": -2}]},  # negative ti
    {"unity": 1, "type": "i2", "languages": [{"index": "0", "code": "en"}], "rows": []},  # wrong lang index type
    {"unity": 1, "type": "i2", "languages": [{"index": True, "code": "en"}], "rows": []},  # bool lang index
    {"unity": 1, "type": "i2", "languages": [{"index": -1, "code": "en"}], "rows": []},  # negative lang index
    {"unity": 1, "type": "i2", "languages": [{"raw_code": 123, "code": "en"}], "rows": []},  # wrong raw_code type
])
def test_unitytext_schema_errors_raise_format_error(doc: dict):
    data = json.dumps(doc).encode("utf-8")
    fmt = unitytext.UnityTextFormat()
    with pytest.raises(FormatError):
        fmt.detect(data, "test.unitytext")
    with pytest.raises(FormatError):
        fmt.read(data)


# ---- 9. Scanner _evaluate and scan diagnostics ---------------------------------------------------
def test_scanner_evaluate_captures_format_error_reason():
    res = Resource(path="Game/Game.locres")
    damaged = locres.MAGIC + b"\x04" + struct.pack("<q", 25)
    scanner._evaluate(res, damaged, "Game.locres", "en", "en")
    assert res.format == ""
    assert res.support == "detected"
    assert "locres version 4 is not supported" in res.why

    res_tw = Resource(path="units.loc")
    scanner._evaluate(res_tw, twloc.HEADER + struct.pack("<2I", 99, 0), "units.loc", "en", "en")
    assert res_tw.support == "detected"
    assert "unsupported .loc version 99" in res_tw.why

    res_mo = Resource(path="en.mo")
    bad_mo = _mo([("", "Content-Type: text/plain; charset=bogus-charset\n"), ("Hi", "Hi")])
    scanner._evaluate(res_mo, bad_mo, "en.mo", "en", "en")
    assert res_mo.support == "detected"
    assert "bogus-charset" in res_mo.why


def test_scanner_scan_surfaces_damaged_binary_reason(tmp_path: Path):
    loc_dir = tmp_path / "Localization" / "en"
    loc_dir.mkdir(parents=True)
    (loc_dir / "Game.locres").write_bytes(locres.MAGIC + b"\x01" + struct.pack("<q", 9999))
    rep = scanner.scan(tmp_path, "en", "el")
    assert len(rep.resources) == 1
    assert rep.resources[0].support == "detected"
    assert "bad string table offset" in rep.resources[0].why


# ---- 10. GenericAdapter.extract and stored_as boundaries -----------------------------------------
def test_generic_adapter_extract_and_stored_as_error_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    class _BrokenFormat(Format):
        id = "broken_test"
        name = "Broken Test Format"
        exc_to_raise: Exception = IndexError("boom")

        def read(self, data: bytes, opts: dict | None = None):
            raise self.exc_to_raise

        def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
            raise self.exc_to_raise

    broken = _BrokenFormat()
    monkeypatch.setitem(formats.FORMATS, broken.id, broken)

    proj = tmp_path / "proj"
    orig_dir = proj / "source" / "originals"
    orig_dir.mkdir(parents=True)
    (orig_dir / "r01__test.bin").write_bytes(b"data")
    manifest = {
        "version": 1,
        "title": "Test",
        "engine": {"id": "unknown", "name": "Unknown"},
        "game_dir": str(tmp_path),
        "source_lang": "en",
        "resources": [{
            "id": "r01",
            "path": "test.bin",
            "member": "",
            "container": "",
            "format": broken.id,
            "options": {},
            "original": "originals/r01__test.bin",
        }],
    }
    man_path = proj / "source" / "manifest.json"
    man_path.write_text(json.dumps(manifest), encoding="utf-8")
    adapter = generic.GenericAdapter({"name": "Test"}, proj)

    for exc in (IndexError("idx"), LookupError("codec"), TypeError("typ"), struct.error("unpack")):
        broken.exc_to_raise = exc
        with pytest.raises(FormatError, match=r"test\.bin \(broken_test\)"):
            adapter.extract(man_path)
        assert adapter.stored_as({"r01:k1": "val"}) == {"r01:k1": None}


def test_generic_adapter_stored_as_catches_bethesda_nul_format_error(tmp_path: Path):
    proj = tmp_path / "proj"
    orig_dir = proj / "source" / "originals"
    orig_dir.mkdir(parents=True)
    data = _bethesda([(1, "Iron Sword")], lengthed=False)
    (orig_dir / "r01__Skyrim.STRINGS").write_bytes(data)
    manifest = {
        "version": 1,
        "title": "Skyrim",
        "engine": {"id": "bethesda", "name": "Bethesda"},
        "game_dir": str(tmp_path),
        "source_lang": "en",
        "resources": [{
            "id": "r01",
            "path": "Skyrim.STRINGS",
            "member": "",
            "container": "",
            "format": "bethesda_strings",
            "options": {"variant": "strings", "encoding": "cp1252"},
            "original": "originals/r01__Skyrim.STRINGS",
        }],
    }
    (proj / "source" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    adapter = generic.GenericAdapter({"name": "Skyrim"}, proj)
    assert adapter.stored_as({"r01:00000001": "Bad\x00Text"}) == {"r01:00000001": None}


def test_base_decode_and_bethesda_invalid_codecs_raise_format_error():
    from localie.formats.base import decode

    with pytest.raises(FormatError, match=r"unsupported charset/encoding 'no-such-codec'"):
        decode(b"hello", encoding="no-such-codec")

    fmt = bethesda.BethesdaStringsFormat()
    data = _bethesda([(1, "Iron Sword")], lengthed=False)
    with pytest.raises(FormatError, match=r"bethesda_strings:.*no-such-codec"):
        fmt.read(data, {"variant": "strings", "encoding": "no-such-codec"})
    with pytest.raises(FormatError, match=r"bethesda_strings:.*no-such-codec"):
        fmt.write(data, {"00000001": "Steel Sword"}, {"variant": "strings", "encoding": "no-such-codec"})
    with pytest.raises(FormatError, match=r"bethesda_strings:.*no-such-codec"):
        fmt.write(data, {}, {"variant": "strings", "write_encoding": "no-such-codec"})
    with pytest.raises(FormatError, match=r"bethesda_strings:.*no-such-codec"):
        fmt.write(data, {"00000001": "Steel Sword"}, {"variant": "strings", "write_encoding": "no-such-codec"})

