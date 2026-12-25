"""CLDR plural forms: language profiles, DB migration, PO/MO/Android XML, interchange, and API."""
from __future__ import annotations

import json
import re
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

from fastapi.testclient import TestClient

from localie import formats, lang
from localie.core import db, gamefolder, interchange, project as proj_mod
from localie.server import app as server

AUTH = {"X-Localie-Token": server.API_TOKEN}


def _make_mo(pairs: list[tuple[str, str]]) -> bytes:
    pairs = sorted(pairs)
    n = len(pairs)
    blob, heads, theads = b"", [], []
    off = 28 + 16 * n
    for o, _ in pairs:
        raw = o.encode("utf-8")
        heads.append((len(raw), off + len(blob)))
        blob += raw + b"\0"
    for _, t in pairs:
        raw = t.encode("utf-8")
        theads.append((len(raw), off + len(blob)))
        blob += raw + b"\0"
    out = struct.pack("<7I", 0x950412DE, 0, n, 28, 28 + 8 * n, 0, off)
    return out + b"".join(struct.pack("<2I", *h) for h in heads + theads) + blob


# ---- 1. CLDR language profile metadata -----------------------------------------------------------


def test_all_language_profiles_have_consistent_cldr_plural_metadata():
    codes = sorted(p.stem for p in (Path(lang.__file__).parent / "data").glob("*.json"))
    assert len(codes) == 30
    for code in codes:
        profile = lang.get(code)
        cats = profile.plural_categories
        assert cats and "other" in cats, f"{code} missing 'other' category"
        assert profile.plural_forms_header, f"{code} missing plural_forms_header"
        m = re.search(r"nplurals\s*=\s*(\d+)", profile.plural_forms_header)
        assert m, f"{code} invalid header: {profile.plural_forms_header}"
        assert int(m.group(1)) == len(cats), f"{code} nplurals mismatch"
        defs = profile.plural_defs()
        assert [d["category"] for d in defs] == list(cats)
        for cat in cats:
            assert cat in profile.plural_examples

    assert lang.get("pl").plural_categories == ("one", "few", "many", "other")
    assert lang.get("ar").plural_categories == ("zero", "one", "two", "few", "many", "other")
    assert lang.get("ja").plural_categories == ("other",)
    assert lang.get("en").plural_categories == ("one", "other")


# ---- 2. DB schema v17 migration & FTS5 search ----------------------------------------------------


def test_db_migration_v16_to_v17_adds_plural_columns_and_preserves_rows(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = db.connect(db_path)
    conn.executescript(db.SCHEMA)
    before = db.MIGRATIONS.index(db._plural_columns)
    for step in db.MIGRATIONS[:before]:
        step(conn)
    # Simulate a pre-v17 database with meta schema_version=16
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)", (str(before),))
    conn.execute(
        "INSERT INTO units(uid, kind, source, source_hash, target, status) VALUES (?, ?, ?, ?, ?, ?)",
        ("u1", "ui", "Continue", "hash-u1", "Kontynuuj", "translated"),
    )
    conn.commit()
    conn.close()

    migrated = db.connect(db_path)
    try:
        db.init(migrated)
        assert db.schema_version(migrated) == db.SCHEMA_VERSION
        u_cols = {r[1] for r in migrated.execute("PRAGMA table_info(units)")}
        h_cols = {r[1] for r in migrated.execute("PRAGMA table_info(history)")}
        assert {"source_plural", "plural_forms"}.issubset(u_cols)
        assert "plural_forms" in h_cols

        row = migrated.execute("SELECT source, target, source_plural, plural_forms FROM units WHERE uid='u1'").fetchone()
        assert row["source"] == "Continue"
        assert row["target"] == "Kontynuuj"
        assert row["source_plural"] is None
        assert row["plural_forms"] is None

        # FTS5 finds a plural unit by its mirrored primary target
        forms_json = json.dumps({"one": "%d żelazny miecz", "few": "%d żelazne miecze", "many": "%d żelaznych mieczy", "other": "%d żelaznego miecza"}, ensure_ascii=False)
        with db.Tx(migrated):
            migrated.execute(
                "INSERT INTO units(uid, kind, source, source_hash, source_plural, target, plural_forms, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("u2", "ui", "%d iron sword", "hash-u2", "%d iron swords", "%d żelazny miecz", forms_json, "translated"),
            )
        hits = migrated.execute(
            "SELECT u.uid FROM units_fts JOIN units u ON u.id = units_fts.rowid WHERE units_fts MATCH ?",
            ("żelazny",),
        ).fetchall()
        assert [r["uid"] for r in hits] == ["u2"]
    finally:
        migrated.close()


# ---- 3. PO & MO multi-form round-trips -----------------------------------------------------------


def test_po_polish_4_forms_and_arabic_6_forms_roundtrip():
    src_po = (
        'msgid ""\n'
        'msgstr ""\n'
        '"Content-Type: text/plain; charset=UTF-8\\n"\n'
        '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
        'msgid "Continue"\n'
        'msgstr ""\n\n'
        'msgid "%d iron sword"\n'
        'msgid_plural "%d iron swords"\n'
        'msgstr[0] ""\n'
        'msgstr[1] ""\n'
    ).encode("utf-8")

    fmt = formats.get("po")
    entries = fmt.read(src_po)
    by = {e.key: e for e in entries}
    assert "%d iron sword" in by
    assert "%d iron sword#plural" not in by
    assert by["%d iron sword"].plural == "%d iron swords"
    assert by["Continue"].plural is None

    pl_forms = {
        "one": "%d żelazny miecz",
        "few": "%d żelazne miecze",
        "many": "%d żelaznych mieczy",
        "other": "%d żelaznego miecza",
    }
    out_pl = fmt.write(
        src_po,
        {"Continue": "Kontynuuj", "%d iron sword": pl_forms},
        {"target_code": "pl"},
    )
    decoded_pl = out_pl.decode("utf-8")
    assert "nplurals=4;" in decoded_pl
    assert 'msgstr[0] "%d żelazny miecz"' in decoded_pl
    assert 'msgstr[1] "%d żelazne miecze"' in decoded_pl
    assert 'msgstr[2] "%d żelaznych mieczy"' in decoded_pl
    assert 'msgstr[3] "%d żelaznego miecza"' in decoded_pl

    back_pl = {e.key: e for e in fmt.read(out_pl, {"view": "written", "target_code": "pl"})}
    assert back_pl["%d iron sword"].plural_forms == pl_forms
    assert back_pl["Continue"].text == "Kontynuuj"
    assert back_pl["Continue"].plural is None

    # Arabic 6 forms
    ar_forms = {
        "zero": "لا سيوف",
        "one": "سيف واحد",
        "two": "سيفان",
        "few": "%d سيوف",
        "many": "%d سيفًا",
        "other": "%d سيف",
    }
    out_ar = fmt.write(src_po, {"%d iron sword": ar_forms}, {"target_code": "ar"})
    decoded_ar = out_ar.decode("utf-8")
    assert "nplurals=6;" in decoded_ar
    for idx, cat in enumerate(("zero", "one", "two", "few", "many", "other")):
        assert f'msgstr[{idx}] "{ar_forms[cat]}"' in decoded_ar
    back_ar = {e.key: e for e in fmt.read(out_ar, {"view": "written", "target_code": "ar"})}
    assert back_ar["%d iron sword"].plural_forms == ar_forms


def test_po_wrapped_plural_header_and_header_without_trailing_newline():
    # 1. Wrapped multi-line Plural-Forms header (GNU msgmerge/xgettext style)
    wrapped_po = (
        'msgid ""\n'
        'msgstr ""\n'
        '"Content-Type: text/plain; charset=UTF-8\\n"\n'
        '"Plural-Forms: nplurals=4; plural=(n==1 ? 0 : (n%10>=2 && n%10<=4) "\n'
        '"&& (n%100<12 || n%100>14) ? 1 : n!=1 && (n%10>=0 && n%10<=1) || "\n'
        '"(n%10>=5 && n%10<=9) || (n%100>=12 && n%100<=14) ? 2 : 3);\\n"\n\n'
        'msgid "%d item"\n'
        'msgid_plural "%d items"\n'
        'msgstr[0] ""\n'
        'msgstr[1] ""\n'
    ).encode("utf-8")
    fmt = formats.get("po")
    out_en = fmt.write(
        wrapped_po,
        {"%d item": {"one": "%d item", "other": "%d items"}},
        {"target_code": "en"},
    )
    decoded_en = out_en.decode("utf-8")
    assert '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"' in decoded_en
    assert "&& (n%100<12" not in decoded_en
    assert "(n%10>=5" not in decoded_en
    back_en = {e.key: e for e in fmt.read(out_en, {"view": "written"})}
    assert back_en["%d item"].plural_forms == {"one": "%d item", "other": "%d items"}

    # 2. Header without trailing \n before appending Plural-Forms (also test CRLF)
    no_nl_po = (
        'msgid ""\r\n'
        'msgstr ""\r\n'
        '"Content-Type: text/plain; charset=UTF-8"\r\n\r\n'
        'msgid "%d item"\r\n'
        'msgid_plural "%d items"\r\n'
    ).encode("utf-8")
    out_pl = fmt.write(
        no_nl_po,
        {"%d item": {"one": "%d rzecz", "few": "%d rzeczy", "many": "%d rzeczy", "other": "%d rzeczy"}},
        {"target_code": "pl"},
    )
    decoded_pl = out_pl.decode("utf-8")
    assert "charset=UTF-8Plural-Forms:" not in decoded_pl
    assert '"Content-Type: text/plain; charset=UTF-8\\n"\r\n"Plural-Forms: nplurals=4;' in decoded_pl
    assert 'msgstr[0] "%d rzecz"\r\nmsgstr[1] "%d rzeczy"' in decoded_pl
    back_pl = {e.key: e for e in fmt.read(out_pl, {"view": "written", "target_code": "pl"})}
    assert back_pl["%d item"].plural_forms == {
        "one": "%d rzecz",
        "few": "%d rzeczy",
        "many": "%d rzeczy",
        "other": "%d rzeczy",
    }


def test_po_partial_plural_write_preserves_untouched_slots_and_handles_clear_and_shrink():
    src_po = (
        'msgid ""\n'
        'msgstr ""\n'
        '"Content-Type: text/plain; charset=UTF-8\\n"\n'
        '"Plural-Forms: nplurals=4; plural=(n==1 ? 0 : (n%10>=2 && n%10<=4) && (n%100<12 || n%100>14) ? 1 : n!=1 && (n%10>=0 && n%10<=1) || (n%10>=5 && n%10<=9) || (n%100>=12 && n%100<=14) ? 2 : 3);\\n"\n\n'
        'msgid "%d iron sword"\n'
        'msgid_plural "%d iron swords"\n'
        'msgstr[0] "%d żelazny miecz"\n'
        'msgstr[1] "%d żelazne miecze"\n'
        'msgstr[2] "%d żelaznych mieczy"\n'
        'msgstr[3] "%d żelaznego miecza"\n'
    ).encode("utf-8")
    fmt = formats.get("po")

    # Partial update only changes "one", preserving "few", "many", and "other"
    out_partial = fmt.write(
        src_po,
        {"%d iron sword": {"one": "%d stalowy miecz"}},
        {"target_code": "pl"},
    )
    back_partial = {e.key: e for e in fmt.read(out_partial, {"view": "written", "target_code": "pl"})}
    assert back_partial["%d iron sword"].plural_forms == {
        "one": "%d stalowy miecz",
        "few": "%d żelazne miecze",
        "many": "%d żelaznych mieczy",
        "other": "%d żelaznego miecza",
    }

    # Explicit empty string clears only the specified category
    out_clear = fmt.write(
        out_partial,
        {"%d iron sword": {"few": ""}},
        {"target_code": "pl"},
    )
    back_clear = {e.key: e for e in fmt.read(out_clear, {"view": "written", "target_code": "pl"})}
    assert back_clear["%d iron sword"].plural_forms == {
        "one": "%d stalowy miecz",
        "few": "",
        "many": "%d żelaznych mieczy",
        "other": "%d żelaznego miecza",
    }

    # Shrinking to a 1-form language (Japanese) cleanly emits only msgstr[0]
    out_ja = fmt.write(
        src_po,
        {"%d iron sword": {"other": "%d本の鉄の剣"}},
        {"target_code": "ja"},
    )
    decoded_ja = out_ja.decode("utf-8")
    assert "nplurals=1;" in decoded_ja
    assert 'msgstr[0] "%d本の鉄の剣"' in decoded_ja
    assert "msgstr[1]" not in decoded_ja
    back_ja = {e.key: e for e in fmt.read(out_ja, {"view": "written", "target_code": "ja"})}
    assert back_ja["%d iron sword"].plural_forms == {"other": "%d本の鉄の剣"}


def test_mo_polish_4_forms_roundtrip():
    mo = _make_mo([
        ("", "Content-Type: text/plain; charset=UTF-8\nPlural-Forms: nplurals=2; plural=(n != 1);\n"),
        ("%d sword\x00%d swords", ""),
        ("Start", "Start"),
    ])
    fmt = formats.get("mo")
    pl_forms = {
        "one": "%d miecz",
        "few": "%d miecze",
        "many": "%d mieczy",
        "other": "%d miecza",
    }
    out = fmt.write(mo, {"%d sword": pl_forms}, {"target_code": "pl"})
    back = {e.key: e for e in fmt.read(out, {"view": "written", "target_code": "pl"})}
    assert back["%d sword"].plural == "%d swords"
    assert back["%d sword"].plural_forms == pl_forms
    assert back["Start"].text == "Start"


# ---- 4. Android XML <plurals> --------------------------------------------------------------------


def test_android_xml_plurals_read_and_write_inserts_missing_cldr_items():
    xml_src = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<resources>\n'
        '    <string name="app_name">RPG Quest</string>\n'
        '    <plurals name="iron_swords">\n'
        '        <item quantity="one">%d iron sword</item>\n'
        '        <item quantity="other">%d iron swords</item>\n'
        '    </plurals>\n'
        '    <string-array name="difficulties">\n'
        '        <item>Easy</item>\n'
        '        <item>Hard</item>\n'
        '    </string-array>\n'
        '</resources>\n'
    ).encode("utf-8")

    fmt = formats.get("xml_table")
    opts = fmt.detect(xml_src, "res/values/strings.xml")
    assert opts.get("entries") == "android" or opts.get("kind") == "android" or opts

    entries = fmt.read(xml_src, opts)
    by = {e.key: e for e in entries}
    assert "iron_swords" in by
    assert by["iron_swords"].text == "%d iron sword"
    assert by["iron_swords"].plural == "%d iron swords"
    assert by["app_name"].plural is None
    assert "difficulties[0]" in by and "difficulties[1]" in by

    pl_forms = {
        "one": "%d żelazny miecz",
        "few": "%d żelazne miecze",
        "many": "%d żelaznych mieczy",
        "other": "%d żelaznego miecza",
    }
    out = fmt.write(
        xml_src,
        {"app_name": "RPG Misja", "iron_swords": pl_forms, "difficulties[0]": "Łatwy"},
        {**opts, "target_code": "pl"},
    )
    root = ET.fromstring(out.decode("utf-8"))
    pl_el = root.find("plurals[@name='iron_swords']")
    assert pl_el is not None
    items = [(el.get("quantity"), el.text) for el in pl_el.findall("item")]
    assert items == [
        ("one", "%d żelazny miecz"),
        ("few", "%d żelazne miecze"),
        ("many", "%d żelaznych mieczy"),
        ("other", "%d żelaznego miecza"),
    ]
    assert root.find("string[@name='app_name']").text == "RPG Misja"
    arr = [el.text for el in root.find("string-array[@name='difficulties']").findall("item")]
    assert arr == ["Łatwy", "Hard"]

    back = {e.key: e for e in fmt.read(out, {**opts, "view": "written", "target_code": "pl"})}
    assert back["iron_swords"].plural_forms == pl_forms


def test_android_xml_plurals_preserves_inline_xml_and_escapes_bare_chars():
    xliff_ns = "{urn:oasis:names:tc:xliff:document:1.2}"
    xml_src = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<resources xmlns:xliff="urn:oasis:names:tc:xliff:document:1.2">\n'
        '    <plurals name="iron_swords">\n'
        '        <item quantity="one"><b><xliff:g id="count">%d</xliff:g></b> iron sword</item>\n'
        '        <item quantity="other"><b><xliff:g id="count">%d</xliff:g></b> iron swords</item>\n'
        '    </plurals>\n'
        '</resources>\n'
    ).encode("utf-8")

    fmt = formats.get("xml_table")
    opts = fmt.detect(xml_src, "res/values/strings.xml")

    pl_forms = {
        "one": '<b><xliff:g id="count">%d</xliff:g></b> miecz & tarcza',
        "few": '<b><xliff:g id="count">%d</xliff:g></b> miecze (< 5)',
        "many": '<b><xliff:g id="count">%d</xliff:g></b> mieczy &amp; tarcz',
        "other": '<b><xliff:g id="count">%d</xliff:g></b> miecza',
    }
    out = fmt.write(xml_src, {"iron_swords": pl_forms}, {**opts, "target_code": "pl"})
    fmt.validate(out, opts)

    root = ET.fromstring(out.decode("utf-8"))
    pl_el = root.find("plurals[@name='iron_swords']")
    assert pl_el is not None
    items = {el.get("quantity"): el for el in pl_el.findall("item")}
    assert list(items) == ["one", "few", "many", "other"]
    for qty, item in items.items():
        b_el = item.find("b")
        assert b_el is not None, f"{qty} lost <b> child element"
        g_el = b_el.find(f"{xliff_ns}g")
        assert g_el is not None, f"{qty} lost <xliff:g> child element"
        assert g_el.get("id") == "count"
        assert g_el.text == "%d"
    assert items["one"].find("b").tail == " miecz & tarcza"
    assert items["few"].find("b").tail == " miecze (< 5)"
    assert items["many"].find("b").tail == " mieczy & tarcz"

    back = {e.key: e for e in fmt.read(out, {**opts, "view": "written", "target_code": "pl"})}
    assert back["iron_swords"].plural_forms == {
        "one": '<b><xliff:g id="count">%d</xliff:g></b> miecz &amp; tarcza',
        "few": '<b><xliff:g id="count">%d</xliff:g></b> miecze (&lt; 5)',
        "many": '<b><xliff:g id="count">%d</xliff:g></b> mieczy &amp; tarcz',
        "other": '<b><xliff:g id="count">%d</xliff:g></b> miecza',
    }


def test_android_xml_plurals_inline_layout_preserves_inline_xml():
    xliff_ns = "{urn:oasis:names:tc:xliff:document:1.2}"
    xml_src = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<resources xmlns:xliff="urn:oasis:names:tc:xliff:document:1.2">'
        '<plurals name="hits"><item quantity="one"><b><xliff:g id="n">%d</xliff:g></b> hit</item>'
        '<item quantity="other"><b><xliff:g id="n">%d</xliff:g></b> hits</item></plurals>'
        '</resources>\n'
    ).encode("utf-8")

    fmt = formats.get("xml_table")
    opts = fmt.detect(xml_src, "res/values/strings.xml")

    pl_forms = {
        "one": '<b><xliff:g id="n">%d</xliff:g></b> trafienie',
        "few": '<b><xliff:g id="n">%d</xliff:g></b> trafienia & bonus',
        "many": '<b><xliff:g id="n">%d</xliff:g></b> trafień',
        "other": '<b><xliff:g id="n">%d</xliff:g></b> trafienia',
    }
    out = fmt.write(xml_src, {"hits": pl_forms}, {**opts, "target_code": "pl"})
    fmt.validate(out, opts)
    decoded = out.decode("utf-8")
    # Inline layout stays on a single line.
    assert '<plurals name="hits"><item quantity="one"><b>' in decoded

    root = ET.fromstring(decoded)
    items = {el.get("quantity"): el for el in root.find("plurals[@name='hits']").findall("item")}
    assert list(items) == ["one", "few", "many", "other"]
    for qty, item in items.items():
        b_el = item.find("b")
        assert b_el is not None, f"{qty} lost <b> child element"
        g_el = b_el.find(f"{xliff_ns}g")
        assert g_el is not None and g_el.get("id") == "n" and g_el.text == "%d"
    assert items["few"].find("b").tail == " trafienia & bonus"


def test_android_xml_plurals_single_string_fallback_preserves_inline_xml_and_cdata():
    xliff_ns = "{urn:oasis:names:tc:xliff:document:1.2}"
    xml_src = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<resources xmlns:xliff="urn:oasis:names:tc:xliff:document:1.2">\n'
        '    <plurals name="tagged">\n'
        '        <item quantity="one"><b><xliff:g id="count">%d</xliff:g></b> sword</item>\n'
        '        <item quantity="other"><b><xliff:g id="count">%d</xliff:g></b> swords</item>\n'
        '    </plurals>\n'
        '    <plurals name="cdata_keep">\n'
        '        <item quantity="one"><![CDATA[<b>%d</b> sword]]></item>\n'
        '        <item quantity="other"><![CDATA[<b>%d</b> swords]]></item>\n'
        '    </plurals>\n'
        '    <plurals name="cdata_end_seq">\n'
        '        <item quantity="one"><![CDATA[%d sword]]></item>\n'
        '        <item quantity="other"><![CDATA[%d swords]]></item>\n'
        '    </plurals>\n'
        '    <plurals name="plain">\n'
        '        <item quantity="one">%d sword</item>\n'
        '        <item quantity="other">%d swords</item>\n'
        '    </plurals>\n'
        '</resources>\n'
    ).encode("utf-8")

    fmt = formats.get("xml_table")
    opts = fmt.detect(xml_src, "res/values/strings.xml")

    out = fmt.write(
        xml_src,
        {
            "tagged": '<b><xliff:g id="count">%d</xliff:g></b> miecz & < 2',
            "cdata_keep": "<b>%d</b> miecz & tarcza",
            "cdata_end_seq": "%d miecz ]]> koniec",
            "plain": "<b>%d</b> & < 2",
        },
        opts,
    )
    fmt.validate(out, opts)
    decoded = out.decode("utf-8")
    assert "<![CDATA[<b>%d</b> miecz & tarcza]]>" in decoded
    assert "]]&gt;" in decoded

    root = ET.fromstring(decoded)
    tagged_one = root.find("plurals[@name='tagged']/item[@quantity='one']")
    b_el = tagged_one.find("b")
    assert b_el is not None
    g_el = b_el.find(f"{xliff_ns}g")
    assert g_el is not None and g_el.get("id") == "count" and g_el.text == "%d"
    assert b_el.tail == " miecz & < 2"

    cdata_one = root.find("plurals[@name='cdata_keep']/item[@quantity='one']")
    assert list(cdata_one) == []
    assert cdata_one.text == "<b>%d</b> miecz & tarcza"

    cdata_end_one = root.find("plurals[@name='cdata_end_seq']/item[@quantity='one']")
    assert list(cdata_end_one) == []
    assert cdata_end_one.text == "%d miecz ]]> koniec"

    plain_one = root.find("plurals[@name='plain']/item[@quantity='one']")
    assert list(plain_one) == []
    assert plain_one.text == "<b>%d</b> & < 2"


def test_android_xml_plurals_cdata_preservation_inheritance_and_end_marker_fallback():
    xml_src = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<resources>\n'
        '    <plurals name="spells">\n'
        '        <item quantity="one"><![CDATA[<i>%d</i> spell]]></item>\n'
        '        <item quantity="other"><![CDATA[<i>%d</i> spells]]></item>\n'
        '    </plurals>\n'
        '</resources>\n'
    ).encode("utf-8")

    fmt = formats.get("xml_table")
    opts = fmt.detect(xml_src, "res/values/strings.xml")

    pl_forms = {
        "one": "<i>%d</i> zaklęcie",
        "few": "<i>%d</i> zaklęcia & runy",
        "many": "<i>%d</i> zaklęć ]]> bonus",
        "other": "<i>%d</i> zaklęcia",
    }
    out = fmt.write(xml_src, {"spells": pl_forms}, {**opts, "target_code": "pl"})
    fmt.validate(out, opts)
    decoded = out.decode("utf-8")

    assert '<item quantity="one"><![CDATA[<i>%d</i> zaklęcie]]></item>' in decoded
    assert '<item quantity="few"><![CDATA[<i>%d</i> zaklęcia & runy]]></item>' in decoded
    assert '<item quantity="other"><![CDATA[<i>%d</i> zaklęcia]]></item>' in decoded
    # Item containing "]]>" falls back to xmlspan.escape() to keep XML well-formed.
    assert '<item quantity="many">&lt;i&gt;%d&lt;/i&gt; zaklęć ]]&gt; bonus</item>' in decoded

    root = ET.fromstring(decoded)
    items = {el.get("quantity"): el for el in root.find("plurals[@name='spells']").findall("item")}
    assert list(items) == ["one", "few", "many", "other"]
    for qty, item in items.items():
        assert list(item) == []
        assert item.text == pl_forms[qty]

    back = {e.key: e for e in fmt.read(out, {**opts, "view": "written", "target_code": "pl"})}
    assert back["spells"].plural_forms == pl_forms


def test_android_xml_plurals_plain_text_still_escapes_xml_chars():
    xml_src = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<resources>\n'
        '    <plurals name="arrows">\n'
        '        <item quantity="one">%d arrow</item>\n'
        '        <item quantity="other">%d arrows</item>\n'
        '    </plurals>\n'
        '</resources>\n'
    ).encode("utf-8")

    fmt = formats.get("xml_table")
    opts = fmt.detect(xml_src, "res/values/strings.xml")

    pl_forms = {
        "one": "<b>%d</b> strzała & łuk",
        "few": "%d < 5 strzał",
        "many": "%d > 4 strzał",
        "other": "%d strzały",
    }
    out = fmt.write(xml_src, {"arrows": pl_forms}, {**opts, "target_code": "pl"})
    fmt.validate(out, opts)

    root = ET.fromstring(out.decode("utf-8"))
    items = {el.get("quantity"): el for el in root.find("plurals[@name='arrows']").findall("item")}
    assert list(items) == ["one", "few", "many", "other"]
    for qty, item in items.items():
        assert list(item) == [], f"plain-text item {qty} should not produce child elements"
        assert item.text == pl_forms[qty]

    back = {e.key: e for e in fmt.read(out, {**opts, "view": "written", "target_code": "pl"})}
    assert back["arrows"].plural_forms == pl_forms


# ---- 5 & 6. Full Project: PO Interchange + Server API --------------------------------------------


def _seed_polish_po_project(tmp_path: Path, monkeypatch) -> tuple[proj_mod.Project, Path]:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    loc = game_dir / "locale"
    loc.mkdir(parents=True, exist_ok=True)
    po_bytes = (
        'msgid ""\n'
        'msgstr ""\n'
        '"Content-Type: text/plain; charset=UTF-8\\n"\n'
        '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
        'msgid "Continue"\n'
        'msgstr ""\n\n'
        'msgid "%d iron sword"\n'
        'msgid_plural "%d iron swords"\n'
        'msgstr[0] ""\n'
        'msgstr[1] ""\n'
    ).encode("utf-8")
    rel = "locale/en.po"
    (game_dir / rel).write_bytes(po_bytes)
    fmt = formats.get("po")
    opts = fmt.detect(po_bytes, rel, "en")
    resources = [{
        "id": "r00",
        "path": rel,
        "format": "po",
        "options": opts,
        "language": "en",
        "install": "replace",
        "strings": 2,
    }]
    created = gamefolder.create_project(
        "RPG Quest", "Polish", "pl", str(game_dir), resources, "RPG Quest", {"id": "custom"}
    )
    p = proj_mod.Project(projects_dir / created["slug"])
    return p, game_dir


def test_po_interchange_roundtrip_and_api_crud_for_polish_plurals(tmp_path: Path, monkeypatch):
    p, game_dir = _seed_polish_po_project(tmp_path, monkeypatch)
    slug = p.slug
    try:
        rows = p.conn.execute("SELECT id, uid, source, source_plural, plural_forms FROM units ORDER BY id").fetchall()
        by_src = {r["source"]: dict(r) for r in rows}
        assert by_src["Continue"]["source_plural"] is None
        assert by_src["Continue"]["plural_forms"] is None
        assert by_src["%d iron sword"]["source_plural"] == "%d iron swords"
        plural_id = by_src["%d iron sword"]["id"]
        single_id = by_src["Continue"]["id"]
    finally:
        p.close()

    client = TestClient(server.app, base_url="http://localhost")

    # GET plural unit detail includes source_plural and 4 Polish CLDR categories
    r = client.get(f"/api/p/{slug}/units/{plural_id}", headers=AUTH)
    assert r.status_code == 200
    detail = r.json()
    assert detail["source_plural"] == "%d iron swords"
    assert [c["category"] for c in detail["plural_categories"]] == ["one", "few", "many", "other"]
    assert detail["plural_forms"] is None

    # GET non-plural unit keeps source_plural=None, plural_forms=None
    r_single = client.get(f"/api/p/{slug}/units/{single_id}", headers=AUTH)
    assert r_single.status_code == 200
    assert r_single.json()["source_plural"] is None
    assert r_single.json()["plural_forms"] is None

    # Validate plural forms
    pl_forms_v1 = {
        "one": "%d żelazny miecz",
        "few": "%d żelazne miecze",
        "many": "%d żelaznych mieczy",
        "other": "%d żelaznego miecza",
    }
    rv = client.post(
        f"/api/p/{slug}/units/{plural_id}/validate",
        headers=AUTH,
        json={"target": pl_forms_v1["one"], "plural_forms": pl_forms_v1},
    )
    assert rv.status_code == 200
    assert rv.json()["issues"] == []

    # PUT saves all 4 forms and mirrors primary ("one") to target
    rs = client.put(
        f"/api/p/{slug}/units/{plural_id}",
        headers=AUTH,
        json={"target": pl_forms_v1["one"], "plural_forms": pl_forms_v1, "approve": True},
    )
    assert rs.status_code == 200 and rs.json()["ok"] is True

    # GET returns saved plural_forms and target
    detail2 = client.get(f"/api/p/{slug}/units/{plural_id}", headers=AUTH).json()
    assert detail2["target"] == "%d żelazny miecz"
    assert detail2["plural_forms"] == pl_forms_v1
    assert detail2["status"] == "reviewed"

    # Update to v2 and restore v1 via history
    pl_forms_v2 = {**pl_forms_v1, "few": "%d stalowe miecze"}
    rs2 = client.put(
        f"/api/p/{slug}/units/{plural_id}",
        headers=AUTH,
        json={"target": pl_forms_v2["one"], "plural_forms": pl_forms_v2},
    )
    assert rs2.status_code == 200 and rs2.json()["ok"] is True
    hist_id = rs2.json()["history_id"]
    assert hist_id is not None

    rr = client.post(
        f"/api/p/{slug}/units/{plural_id}/history/{hist_id}/restore",
        headers=AUTH,
        json={"revert_batch": False},
    )
    assert rr.status_code == 200 and rr.json()["ok"] is True
    detail3 = client.get(f"/api/p/{slug}/units/{plural_id}", headers=AUTH).json()
    assert detail3["plural_forms"]["few"] == "%d żelazne miecze"

    # PO interchange export emits Plural-Forms, msgid_plural, and msgstr[0..3]
    p2 = proj_mod.Project(tmp_path / "projects" / slug)
    try:
        po_bytes, fname, _ctype, _count = interchange.export_strings(p2, "po")
        assert fname.endswith(".po")
        po_text = po_bytes.decode("utf-8")
        assert "nplurals=4;" in po_text
        assert 'msgid_plural "%d iron swords"' in po_text
        assert 'msgstr[0] "%d żelazny miecz"' in po_text
        assert 'msgstr[1] "%d żelazne miecze"' in po_text
        assert 'msgstr[2] "%d żelaznych mieczy"' in po_text
        assert 'msgstr[3] "%d żelaznego miecza"' in po_text

        # Modify msgstr[2] and re-import via PO interchange — all 4 slots preserved
        edited_po = po_text.replace(
            'msgstr[2] "%d żelaznych mieczy"',
            'msgstr[2] "%d mieczy z żelaza"',
        ).encode("utf-8")
        imp = interchange.import_strings(p2, edited_po, "edited.po", dry_run=False, conflict_mode="overwrite_all")
        assert imp["updated"] >= 1
        row = p2.conn.execute("SELECT target, plural_forms FROM units WHERE id=?", (plural_id,)).fetchone()
        saved = json.loads(row["plural_forms"])
        assert saved == {
            "one": "%d żelazny miecz",
            "few": "%d żelazne miecze",
            "many": "%d mieczy z żelaza",
            "other": "%d żelaznego miecza",
        }
        assert row["target"] == "%d żelazny miecz"

        # Game export writes all 4 Polish plural forms into the target PO file
        exp = gamefolder.export(p2)
        assert not exp["problems"]
        exported_po = (game_dir / "locale" / "en.po").read_text(encoding="utf-8")
        assert "nplurals=4;" in exported_po
        assert 'msgstr[2] "%d mieczy z żelaza"' in exported_po
    finally:
        p2.close()

    # Reset clears both target and plural_forms
    r_reset = client.put(
        f"/api/p/{slug}/units/{plural_id}",
        headers=AUTH,
        json={"action": "reset"},
    )
    assert r_reset.status_code == 200
    detail_reset = client.get(f"/api/p/{slug}/units/{plural_id}", headers=AUTH).json()
    assert not detail_reset["target"]
    assert detail_reset["plural_forms"] is None
