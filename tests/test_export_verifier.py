"""Tests for the unified export verifier: full-resource round-trip checks, baseline-gated strict
XML/YAML validation, standalone build filtering, BG3 untranslated-entry verification, font hash
tracking / _original_ok guards, and Unity rebuilt font-patch verification."""
from __future__ import annotations

import hashlib
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from localie import archives, formats
from localie.adapters import bg3
from localie.adapters.bg3.loca import LocaEntry, write_loca
from localie.adapters.bg3.pak import write_pak
from localie.archives import unity
from localie.core import build, db, fontfix, gamefiles, gamefolder
from localie.core.project import Project
from localie.formats.base import Entry, Format, FormatError

from .fixtures import STRINGS, make_game


@pytest.fixture()
def projects(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    return tmp_path


def _make_single_file_project(root: Path, name: str, rel: str, data: bytes, fmt_id: str) -> tuple[Project, Path]:
    game_dir = root / f"game_{name}"
    file_path = game_dir / rel
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(data)
    fmt = formats.get(fmt_id)
    opts = fmt.detect(data, rel, "en")
    entries = fmt.read(data, opts)
    resource = {
        "id": "r01",
        "path": rel,
        "format": fmt_id,
        "options": opts,
        "language": "en",
        "install": "replace",
        "strings": len(entries),
    }
    res = gamefolder.create_project(
        name, "Greek", "el", str(game_dir), [resource], name, {"id": "unknown", "name": "Test"}
    )
    return Project(root / "projects" / res["slug"]), file_path


# ---- 1. GenericAdapter.stored_as: siblings, duplicates, count mismatch, exceptions ----------------
def test_stored_as_detects_ini_newline_corrupting_sibling_and_isolates(projects):
    data = b"[UI]\nFirst=Hello\nSecond=World\nThird=Untranslated\n"
    p, _ = _make_single_file_project(projects, "ini_sib", "loc/ui.ini", data, "ini")
    try:
        # Injecting a newline in First creates an extra key or alters Second; Second is valid.
        got = p.adapter.stored_as({
            "r01:UI/First": "Γεια\nThird=Corrupted",
            "r01:UI/Second": "Κόσμος",
        })
        assert "r01:UI/First" in got
        assert "r01:UI/Second" not in got
    finally:
        p.close()


def test_stored_as_detects_dropped_sibling_duplicate_keys_and_parser_exception(projects, monkeypatch):
    data = b'{"a": "Alpha", "b": "Beta", "c": "Gamma"}\n'
    p, _ = _make_single_file_project(projects, "json_edge", "loc/en.json", data, "json")
    try:
        real_fmt = formats.get("json")

        # Case A: dropped untranslated sibling ("c" disappears when "a" is translated)
        class DropSiblingFmt(Format):
            id = "json"
            def read(self, raw, opts=None):
                entries = real_fmt.read(raw, opts)
                if any(e.key == "a" and e.text == "DROP_SIB" for e in entries):
                    return [e for e in entries if e.key != "c"]
                return entries
            def write(self, raw, texts, opts=None):
                return real_fmt.write(raw, texts, opts)

        monkeypatch.setattr(formats, "get", lambda fid: DropSiblingFmt() if fid == "json" else real_fmt)
        lost = p.adapter.stored_as({"r01:a": "DROP_SIB", "r01:b": "Βήτα"})
        assert lost == {"r01:a": None}

        # Case B: duplicate-key collision introduced on read-back
        class DupKeyFmt(Format):
            id = "json"
            def read(self, raw, opts=None):
                entries = real_fmt.read(raw, opts)
                if any(e.key == "a" and e.text == "DUP" for e in entries):
                    return entries + [Entry(key="b", text="Beta")]
                return entries
            def write(self, raw, texts, opts=None):
                return real_fmt.write(raw, texts, opts)

        monkeypatch.setattr(formats, "get", lambda fid: DupKeyFmt() if fid == "json" else real_fmt)
        lost = p.adapter.stored_as({"r01:a": "DUP", "r01:b": "Βήτα"})
        assert lost == {"r01:a": None}

        # Case C: uncaught ET.ParseError during read-back does not crash stored_as
        class ParseErrorFmt(Format):
            id = "json"
            def read(self, raw, opts=None):
                if b"CRASH" in raw:
                    raise ET.ParseError("not well-formed")
                return real_fmt.read(raw, opts)
            def write(self, raw, texts, opts=None):
                return real_fmt.write(raw, texts, opts)

        monkeypatch.setattr(formats, "get", lambda fid: ParseErrorFmt() if fid == "json" else real_fmt)
        lost = p.adapter.stored_as({"r01:a": "CRASH", "r01:b": "Βήτα"})
        assert lost == {"r01:a": None}
    finally:
        p.close()


def test_stored_as_preserves_baseline_duplicate_keys_and_rejects_partial_or_new_dups(projects, monkeypatch):
    po_data = (
        b'msgid ""\n'
        b'msgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\n'
        b'msgid "Hello"\n'
        b'msgstr ""\n\n'
        b'msgid "World"\n'
        b'msgstr ""\n\n'
        b'msgid "Hello"\n'
        b'msgstr ""\n'
    )
    p, _ = _make_single_file_project(projects, "po_dups", "loc/en.po", po_data, "po")
    try:
        # Valid translation of a baseline duplicate key is preserved across stored_as, write_resource, filter_texts
        texts = {"r01:Hello": "Γεια", "r01:World": "Κόσμος"}
        assert p.adapter.stored_as(texts) == {}

        kept, not_stored = p.adapter.filter_texts(texts)
        assert kept == texts
        assert not_stored == {}

        res = p.adapter.manifest["resources"][0]
        written_bytes, lost = p.adapter.write_resource(res, p.adapter.manifest_path.parent, texts)
        assert lost == {}
        written_entries = formats.get("po").read(written_bytes, {**res["options"], "view": "written"})
        assert [(e.key, e.text) for e in written_entries] == [
            ("Hello", "Γεια"),
            ("World", "Κόσμος"),
            ("Hello", "Γεια"),
        ]

        real_po = formats.get("po")

        # Partial update of a baseline duplicate key (only one occurrence updated) is rejected
        class PartialDupPoFmt(Format):
            id = "po"
            def read(self, raw, opts=None):
                entries = real_po.read(raw, opts)
                if (opts or {}).get("view") == "written":
                    seen = 0
                    out = []
                    for e in entries:
                        if e.key == "Hello":
                            seen += 1
                            if seen == 2 and e.text == "Γεια":
                                out.append(Entry(key=e.key, text="Hello", note=e.note))
                                continue
                        out.append(e)
                    return out
                return entries
            def write(self, raw, texts_map, opts=None):
                return real_po.write(raw, texts_map, opts)

        monkeypatch.setattr(formats, "get", lambda fid: PartialDupPoFmt() if fid == "po" else real_po)
        assert p.adapter.stored_as({"r01:Hello": "Γεια", "r01:World": "Κόσμος"}) == {"r01:Hello": "Hello"}

        # Newly introduced duplicate on a previously unique key is rejected
        class NewDupPoFmt(Format):
            id = "po"
            def read(self, raw, opts=None):
                entries = real_po.read(raw, opts)
                if (opts or {}).get("view") == "written" and any(e.key == "World" and e.text == "Κόσμος" for e in entries):
                    return entries + [Entry(key="World", text="Κόσμος")]
                return entries
            def write(self, raw, texts_map, opts=None):
                return real_po.write(raw, texts_map, opts)

        monkeypatch.setattr(formats, "get", lambda fid: NewDupPoFmt() if fid == "po" else real_po)
        assert p.adapter.stored_as({"r01:Hello": "Γεια", "r01:World": "Κόσμος"}) == {"r01:World": None}
    finally:
        p.close()


# ---- 2. Format.validate & baseline-gated XML / YAML syntax checks ---------------------------------
def test_xml_validate_and_baseline_gating(projects):
    valid_xml = (
        b"<Table>\n"
        b"  <Row><Cell>k1</Cell><Cell>Hello <b>world</b></Cell></Row>\n"
        b"  <Row><Cell>k2</Cell><Cell>Plain text</Cell></Row>\n"
        b"</Table>\n"
    )
    fmt = formats.get("xml_table")
    fmt.validate(valid_xml)
    with pytest.raises(FormatError):
        fmt.validate(b"<Table><Row><Cell>k1</Cell><Cell>bad\x0bchar</Cell></Row></Table>")
    with pytest.raises(FormatError):
        fmt.validate(b"<Table><Row><Cell>k1</Cell><Cell><b>Tom & Jerry</b></Cell></Row></Table>")

    p, game_file = _make_single_file_project(projects, "xml_strict", "loc/strings.xml", valid_xml, "xml_table")
    try:
        # Illegal XML 1.0 control char (\x0b) and unescaped inline & are caught; valid sibling is kept
        lost_ctrl = p.adapter.stored_as({
            "r01:k1": "Γεια <b>κόσμε</b>",
            "r01:k2": "Κακό\x0bκείμενο",
        })
        assert lost_ctrl == {"r01:k2": None}

        # PR #13 escapes bare '&' inside inline XML markup cleanly so it round-trips as valid XML.
        assert p.adapter.stored_as({
            "r01:k1": "Γεια <b>Tom & Jerry</b>",
            "r01:k2": "Κανονικό κείμενο",
        }) == {}

        # Export preserves valid translation and flags only the offending control-char key
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target=?, status='translated' WHERE uid=?", ("Κακό\x0bκείμενο", "r01:k1"))
            p.conn.execute("UPDATE units SET target=?, status='translated' WHERE uid=?", ("Κανονικό κείμενο", "r01:k2"))
        exp = gamefolder.export(p)
        assert exp["not_stored"] == ["r01:k1"]
        written_text = game_file.read_text(encoding="utf-8")
        assert "Κανονικό κείμενο" in written_text
        assert "Hello <b>world</b>" in written_text
        ET.fromstring(written_text)
    finally:
        p.close()

    # Baseline-gated: non-standard original XML (already fails strict ET.fromstring) remains exportable
    nonstandard_xml = (
        b"<Table>\n"
        b"  <!-- unescaped & in attribute on unrelated node -->\n"
        b'  <Meta note="A & B"/>\n'
        b"  <Row><Cell>k1</Cell><Cell>Plain text</Cell></Row>\n"
        b"</Table>\n"
    )
    with pytest.raises(FormatError):
        fmt.validate(nonstandard_xml)
    p2, _ = _make_single_file_project(projects, "xml_nonstd", "loc/nonstd.xml", nonstandard_xml, "xml_table")
    try:
        assert p2.adapter.stored_as({"r01:k1": "Απλό κείμενο"}) == {}
    finally:
        p2.close()


def test_yaml_validate_and_baseline_gating(projects, monkeypatch):
    valid_yaml = b"en:\n  greeting: Hello\n  farewell: Goodbye\n"
    fmt = formats.get("yaml")
    fmt.validate(valid_yaml)
    with pytest.raises(FormatError):
        fmt.validate(b"en:\n  greeting: Hello:\n")
    with pytest.raises(FormatError):
        fmt.validate(b"en:\n  greeting: Hello\tworld\n")

    # Degrades gracefully when PyYAML is unavailable
    monkeypatch.setitem(sys.modules, "yaml", None)
    fmt.validate(valid_yaml)
    with pytest.raises(FormatError):
        fmt.validate(b"en:\n  greeting: Hello:\n")

    p, _ = _make_single_file_project(projects, "yaml_strict", "loc/en.yml", valid_yaml, "yaml")
    try:
        # PR #13 quotes YAML scalars containing ':' so they serialize and round-trip cleanly.
        assert p.adapter.stored_as({
            "r01:en.greeting": "Γεια σου:",
            "r01:en.farewell": "Αντίο",
        }) == {}

        assert p.adapter.stored_as({
            "r01:en.greeting": "Γεια\tσου",
            "r01:en.farewell": "Αντίο",
        }) == {}
    finally:
        p.close()

    # Baseline-gated: original YAML with a custom tag (valid event stream, fails strict safe_load_all) stays exportable
    nonstandard_yaml = b"en:\n  legacy: !custom AlreadyHasTag\n  farewell: Goodbye\n"
    with pytest.raises(FormatError):
        fmt.validate(nonstandard_yaml)
    p2, _ = _make_single_file_project(projects, "yaml_nonstd", "loc/nonstd.yml", nonstandard_yaml, "yaml")
    try:
        assert p2.adapter.stored_as({"r01:en.farewell": "Αντίο"}) == {}
    finally:
        p2.close()


# ---- 3. build.build: round-trip filtering, CRLF normalization, full-resource verification ----------
def test_build_filters_ini_newlines_and_normalizes_crlf(projects):
    data = b"[UI]\r\nBad=Original bad\r\nGood=Original good\r\nUntouched=Stay same\r\n"
    p, _ = _make_single_file_project(projects, "build_ini", "loc/ui.ini", data, "ini")
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target=?, status='translated' WHERE uid=?", ("Line1\nLine2", "r01:UI/Bad"))
            p.conn.execute("UPDATE units SET target=?, status='translated' WHERE uid=?", ("Καλή μετάφραση", "r01:UI/Good"))
        rep = build.build(p)
        assert rep["verified"] is True
        assert rep["mismatches"] == 0
        assert rep["not_stored"] == ["r01:UI/Bad"]
        assert any("1 strings could not be stored" in msg for msg in rep["problems"])

        built_manifest = Path(rep["path"])
        built_ini = built_manifest.parent / "files" / Path(p.adapter.manifest["resources"][0]["original"]).name
        content = built_ini.read_text(encoding="utf-8")
        assert "Original bad" in content
        assert "Line1\nLine2" not in content
        assert "Καλή μετάφραση" in content
        assert "Stay same" in content
    finally:
        p.close()


# ---- 4. BG3 gamefiles.export_to_game verifies untranslated entries and total entry counts ----------
def test_bg3_export_detects_corrupted_untranslated_entry_and_count_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game = make_game(tmp_path / "Baldurs Gate 3")
    live = game / "Data" / "Localization" / "English.pak"
    p = Project.create("BG3 Verify", "bg3", "Greek", "el", source_path=str(live))
    try:
        p.import_source()
        p.update_settings({"game_dir": str(game)})
        # Translate only one entry, leave the rest untranslated
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Μετάφραση', status='translated' WHERE uid='h0001'")

        orig_bytes = live.read_bytes()
        real_build = bg3.build

        # Case A: rebuilt pak alters an untranslated sibling (h0002)
        def corrupt_sibling_build(source_path, out_path, texts, fast=False):
            return real_build(source_path, out_path, {**texts, "h0002": "CORRUPTED SIBLING"}, fast=fast)

        monkeypatch.setattr(bg3, "build", corrupt_sibling_build)
        with pytest.raises(RuntimeError, match="did not verify"):
            gamefiles.export_to_game(p)
        assert live.read_bytes() == orig_bytes
        assert not live.with_name("English.pak.localie-tmp").exists()

        # Case B: rebuilt pak drops an untranslated entry (entry count mismatch)
        def drop_entry_build(source_path, out_path, texts, fast=False):
            entries = [LocaEntry(uid, 1, texts.get(uid, text)) for uid, text in STRINGS[:-1]]
            write_pak(out_path, [("Localization/English/english.loca", write_loca(entries))])
            return {"entries": len(entries)}

        monkeypatch.setattr(bg3, "build", drop_entry_build)
        with pytest.raises(RuntimeError, match="did not verify"):
            gamefiles.export_to_game(p)
        assert live.read_bytes() == orig_bytes
        assert not live.with_name("English.pak.localie-tmp").exists()
    finally:
        p.close()


# ---- 5. Font hashes & _original_ok enforcement on loose fonts and font-only Unity assets -----------
def test_loose_font_sha1_and_original_ok_blocks_patched_overwrite(projects):
    data = b'{"hello": "Hello"}\n'
    p, _ = _make_single_file_project(projects, "loose_font", "loc/en.json", data, "json")
    try:
        game_dir = Path(p.settings["game_dir"])
        font_rel = "Fonts/ui.ttf"
        font_path = game_dir / font_rel
        font_path.parent.mkdir(parents=True, exist_ok=True)
        orig_font = b"\x00\x01\x00\x00ORIGINAL_FONT_BYTES"
        font_path.write_bytes(orig_font)

        # save_replacements persists original sha1 automatically when omitted
        saved = fontfix.save_replacements(p, {
            font_rel: {
                "font_id": "noto-sans-regular",
                "reason": "UI sans",
                "path": font_rel,
                "member": "",
                "container": "",
                "install": "replace",
                "name": "UI Font",
            }
        })
        assert saved[font_rel]["sha1"] == hashlib.sha1(orig_font).hexdigest()

        # Simulate a game patch modifying the loose font BEFORE first export
        patched_font = b"\x00\x01\x00\x00GAME_PATCHED_FONT"
        font_path.write_bytes(patched_font)
        exp = gamefolder.export(p)
        assert any(font_rel in msg and "changed" in msg for msg in exp["problems"])
        assert font_path.read_bytes() == patched_font
        assert not font_path.with_name(font_path.name + gamefolder.BACKUP).exists()

        # Restore original font, export succeeds, then external edit AFTER export is also blocked
        font_path.write_bytes(orig_font)
        exp2 = gamefolder.export(p)
        assert not exp2["problems"]
        assert exp2["fonts_applied"] == 1
        assert font_path.read_bytes() == fontfix.font_bytes("noto-sans-regular")

        font_path.write_bytes(patched_font)
        exp3 = gamefolder.export(p)
        assert any(font_rel in msg and "not overwritten" in msg for msg in exp3["problems"])
        assert font_path.read_bytes() == patched_font
    finally:
        p.close()


# ---- 6. Unity archive rebuild font verification & font-only _original_ok ---------------------------
def test_unity_verify_font_inventory_checks_all_patch_actions():
    font_data = b"\x00\x01\x00\x00FAKE_TTF"
    good_inv = {
        "fonts": [{"path_id": 10, "data": font_data}, {"path_id": 20, "data": font_data}],
        "tmp_fonts": [
            {"path_id": 100, "multi_atlas": True, "pop_mode": 1, "src_font": {"m_PathID": 10}},
            {"path_id": 200, "multi_atlas": True, "pop_mode": 1, "src_font": {"m_PathID": 20}},
        ],
        "tmp_settings": {"path_id": 300, "fallbacks": [{"m_FileID": 0, "m_PathID": 200}]},
    }
    patches = [
        {"action": "replace_font", "path_id": 10, "data": font_data},
        {"action": "tmp_multi_atlas", "path_id": 100},
        {"action": "tmp_global_fallback", "settings_path_id": 300, "fallback_path_id": 200, "font_path_id": 20, "data": font_data},
    ]
    assert unity.verify_font_inventory(good_inv, patches) == []

    bad_inv = {
        "fonts": [{"path_id": 10, "data": b"WRONG"}],
        "tmp_fonts": [{"path_id": 100, "multi_atlas": False, "pop_mode": 0, "src_font": {"m_PathID": 10}}],
        "tmp_settings": {"path_id": 300, "fallbacks": []},
    }
    errs = unity.verify_font_inventory(bad_inv, patches)
    assert len(errs) >= 4


def test_unity_verify_font_inventory_multifile_collisions_m_file_id_and_unknown_action():
    good_bytes = b"\x00\x01\x00\x00GOOD_TTF"
    stale_bytes = b"\x00\x01\x00\x00STALE_TTF"

    # Colliding path_id=10 across file_idx=0 (stale) and file_idx=1 (matching): must fail for file_idx=0
    colliding_inv = {
        "fonts": [
            {"file_idx": 0, "path_id": 10, "file_name": "cab-0", "data": stale_bytes},
            {"file_idx": 1, "path_id": 10, "file_name": "cab-1", "data": good_bytes},
        ],
        "tmp_fonts": [],
        "tmp_settings": None,
    }
    errs = unity.verify_font_inventory(colliding_inv, [{"action": "replace_font", "file_idx": 0, "path_id": 10, "data": good_bytes}])
    assert len(errs) == 1
    assert "file_idx=0" in errs[0] and "mismatch" in errs[0]
    assert unity.verify_font_inventory(colliding_inv, [{"action": "replace_font", "file_idx": 1, "path_id": 10, "data": good_bytes}]) == []

    # Cross-file tmp_global_fallback checks settings_file_idx and expected 1-based m_FileID
    cross_patch = {
        "action": "tmp_global_fallback",
        "settings_file_idx": 0,
        "settings_path_id": 300,
        "fallback_file_idx": 1,
        "fallback_path_id": 200,
        "font_file_idx": 1,
        "font_path_id": 20,
        "data": good_bytes,
    }
    cross_inv_ok = {
        "fonts": [{"file_idx": 1, "path_id": 20, "file_name": "cab-fb", "data": good_bytes}],
        "tmp_fonts": [{"file_idx": 1, "path_id": 200, "file_name": "cab-fb", "multi_atlas": True, "pop_mode": 1}],
        "tmp_settings": {
            "file_idx": 0,
            "path_id": 300,
            "externals": ["cab-other", "cab-fb"],
            "fallbacks": [{"m_FileID": 2, "m_PathID": 200}],
        },
        "file_names": {0: "cab-main", 1: "cab-fb"},
    }
    assert unity.verify_font_inventory(cross_inv_ok, [cross_patch]) == []

    # Wrong m_FileID (0 instead of 2) fails
    cross_inv_bad_fid = {
        **cross_inv_ok,
        "tmp_settings": {**cross_inv_ok["tmp_settings"], "fallbacks": [{"m_FileID": 0, "m_PathID": 200}]},
    }
    fid_errs = unity.verify_font_inventory(cross_inv_bad_fid, [cross_patch])
    assert any("m_FileID=2" in e for e in fid_errs)

    # Wrong settings_file_idx fails
    cross_inv_bad_st_fidx = {
        **cross_inv_ok,
        "tmp_settings": {**cross_inv_ok["tmp_settings"], "file_idx": 1},
    }
    st_errs = unity.verify_font_inventory(cross_inv_bad_st_fidx, [cross_patch])
    assert any("TMP_Settings 300" in e for e in st_errs)

    # Unknown action returns error string
    unk_errs = unity.verify_font_inventory(cross_inv_ok, [{"action": "invalid_op"}])
    assert len(unk_errs) == 1 and "unknown Unity font patch action" in unk_errs[0]

    # gamefolder._verify_unity_fonts delegates font_inventory() fallback through verify_font_inventory
    class InventoryOnlyArchive:
        def font_inventory(self):
            return cross_inv_bad_fid

    with pytest.raises(RuntimeError, match="m_FileID=2"):
        gamefolder._verify_unity_fonts(InventoryOnlyArchive(), [cross_patch], rel="Game_Data/multi.bundle")


def test_unity_export_verifies_patched_fonts_and_enforces_original_ok(projects, monkeypatch):
    game_dir = projects / "unity_verify_game"
    data_dir = game_dir / "Game_Data"
    data_dir.mkdir(parents=True)
    res_path = data_dir / "resources.assets"
    shared_path = data_dir / "sharedassets0.assets"
    res_path.write_bytes(b"ORIG_RESOURCES")
    shared_path.write_bytes(b"ORIG_SHARED0")

    doc_bytes = json.dumps({
        "unity": 1, "type": "i2", "class": "LanguageSourceAsset",
        "languages": [{"name": "English", "code": "en"}],
        "rows": [{"o": 1, "p": "Menu/Start", "l": "en", "v": "Start"}],
    }).encode("ascii")

    fail_mixed_font = False
    fail_only_font = False

    class VerifiableUnityArchive:
        def __init__(self, path: Path):
            self.path = path
            self.raw = path.read_bytes()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, member: str) -> bytes:
            if self.raw.startswith(b"REBUILT_RES"):
                return unity.dumps({
                    "unity": 1, "type": "i2", "class": "LanguageSourceAsset",
                    "languages": [{"name": "English", "code": "en"}],
                    "rows": [{"o": 1, "p": "Menu/Start", "l": "en", "v": "Έναρξη"}],
                })
            return doc_bytes

        def rebuild(self, out_path, replace, font_patches=None):
            tag = b"REBUILT_RES" if "resources" in self.path.name else b"REBUILT_SHARED"
            Path(out_path).write_bytes(tag)
            return {"replaced": len(replace)}

        def font_inventory(self) -> dict:
            if "resources" in self.path.name:
                if fail_mixed_font:
                    return {"fonts": [], "tmp_fonts": [], "tmp_settings": None}
                return {
                    "fonts": [{"path_id": 672, "data": fontfix.font_bytes("open-sans-regular")}],
                    "tmp_fonts": [],
                    "tmp_settings": None,
                }
            if fail_only_font:
                return {"fonts": [], "tmp_fonts": [{"path_id": 472, "multi_atlas": False, "pop_mode": 0}], "tmp_settings": None}
            return {
                "fonts": [],
                "tmp_fonts": [{"path_id": 472, "multi_atlas": True, "pop_mode": 1, "src_font": {"m_PathID": 0}}],
                "tmp_settings": None,
            }

    monkeypatch.setattr(archives, "open_archive", lambda path, kind=None, **kw: VerifiableUnityArchive(Path(path)))

    resources = [{
        "id": "r01",
        "path": "Game_Data/resources.assets",
        "member": "I2/I2.1.unitytext",
        "container": "unity",
        "format": "unitytext",
        "options": {"language": "en", "languages": ["en"]},
        "language": "en",
        "install": "archive",
        "strings": 1,
        "archive": {"size": len(b"ORIG_RESOURCES"), "sha1": gamefolder._sha1_file(res_path)},
    }]
    res = gamefolder.create_project(
        "UnityVerify", "Greek", "el", str(game_dir), resources, "UnityVerify", {"id": "unity", "name": "Unity"}
    )
    p = Project(projects / "projects" / res["slug"])
    try:
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET target='Έναρξη', status='translated' WHERE uid='r01:1:Menu/Start'")
        saved = fontfix.save_replacements(p, {
            "Game_Data/resources.assets::font:672": {
                "font_id": "open-sans-regular",
                "reason": "UI match",
                "path": "Game_Data/resources.assets",
                "member": "Font/UI (672)",
                "container": "unity",
                "install": "unity-font",
                "action": "replace_font",
                "path_id": 672,
                "name": "UI",
            },
            "Game_Data/sharedassets0.assets::tmp-multi:472": {
                "font_id": fontfix.KEEP_MULTI_ATLAS_ID,
                "reason": "Multi-atlas",
                "path": "Game_Data/sharedassets0.assets",
                "member": "TMP_FontAsset/BergenSans (472)",
                "container": "unity",
                "install": "unity-font",
                "action": "tmp_multi_atlas",
                "path_id": 472,
                "name": "BergenSans",
            },
        })
        assert saved["Game_Data/sharedassets0.assets::tmp-multi:472"]["sha1"] == hashlib.sha1(b"ORIG_SHARED0").hexdigest()

        # 1. Mixed archive font verification failure deletes temp file and leaves live file untouched
        fail_mixed_font = True
        with pytest.raises(RuntimeError, match="patched fonts did not verify"):
            gamefolder.export(p)
        assert res_path.read_bytes() == b"ORIG_RESOURCES"
        assert not res_path.with_name(res_path.name + ".localie-build").exists()

        # 2. Font-only archive verification failure deletes temp file, reports problem, leaves live file untouched
        fail_mixed_font = False
        fail_only_font = True
        exp = gamefolder.export(p)
        assert res_path.read_bytes() == b"REBUILT_RES"
        assert shared_path.read_bytes() == b"ORIG_SHARED0"
        assert not shared_path.with_name(shared_path.name + ".localie-build").exists()
        assert any("sharedassets0.assets" in msg for msg in exp["problems"])

        # 3. External patch to font-only Unity archive is blocked by _original_ok
        fail_only_font = False
        shared_path.write_bytes(b"PATCHED_BY_GAME")
        exp2 = gamefolder.export(p)
        assert shared_path.read_bytes() == b"PATCHED_BY_GAME"
        assert any("sharedassets0.assets" in msg and "not overwritten" in msg for msg in exp2["problems"])
    finally:
        p.close()
