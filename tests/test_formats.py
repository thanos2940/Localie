"""File formats: read -> write translations -> read back, and nothing else in the file changes."""
from __future__ import annotations

import codecs
import json
import struct
import xml.etree.ElementTree as ET

import pytest

from localie import formats
from localie.formats import language
from localie.formats.locres import MAGIC


def tr(text: str) -> str:
    """A stand-in translation: Greek letters in front, line breaks kept."""
    return "\n".join("Ελ " + line if line.strip() else line for line in text.split("\n"))


def roundtrip(fid: str, name: str, data: bytes, opts: dict | None = None, only: set | None = None):
    fmt = formats.get(fid)
    opts = {**fmt.detect(data, name), **(opts or {})}
    entries = fmt.read(data, opts)
    assert entries, "nothing read"
    assert fmt.write(data, {}, opts) == data, "writing no changes must give the same bytes"
    texts = {e.key: tr(e.text) for e in entries if only is None or e.key in only}
    out = fmt.write(data, texts, opts)
    back = {e.key: e.text for e in fmt.read(out, {**opts, "view": "written"})}
    for k, t in texts.items():
        assert back[k] == t, (k, back.get(k), t)
    return entries, out, opts


# ---- CSV ---------------------------------------------------------------------------------------
SEVEN_DAYS = (
    'Key,File,Type,UsedInMainMenu,NoTranslate,english,Context / Alternate English,german\r\n'
    'ui_start,UI,Button,x,,Start Game,,Spiel starten\r\n'
    'item_desc,items,Item,,,"A sword, sharp ""and"" old\r\nsecond line",Worn by guards,Ein Schwert\r\n'
    'dev_key,UI,Label,,TRUE,devText_01,,devText_01\r\n'
).encode("utf-8")


def test_csv_language_table():
    entries, out, opts = roundtrip("csv", "Localization.txt", SEVEN_DAYS)
    assert opts["text_col"] == 5 and opts["key_col"] == 0 and opts["languages"] == ["de", "en"]
    by = {e.key: e for e in entries}
    assert by["item_desc"].text == 'A sword, sharp "and" old\nsecond line'
    assert "Worn by guards" in by["item_desc"].note and "File: items" in by["item_desc"].note
    assert by["dev_key"].kind == "dev"
    text = out.decode("utf-8")
    assert "Spiel starten" in text and "Ein Schwert" in text           # other languages untouched
    assert '"Ελ A sword, sharp ""and"" old\r\nΕλ second line"' in text  # quoting and CRLF kept


def test_csv_write_into_another_column():
    fmt = formats.get("csv")
    opts = {**fmt.detect(SEVEN_DAYS, "Localization.txt"), "write_col": 7}
    out = fmt.write(SEVEN_DAYS, {"ui_start": "Έναρξη"}, opts).decode("utf-8")
    assert "ui_start,UI,Button,x,,Start Game,,Έναρξη" in out


def test_csv_pipe_without_header_and_tsv_quotes():
    entries, _, opts = roundtrip("csv", "quick_strings.csv", b"qstr_hello|Hello there\nqstr_bye|Good bye\n")
    assert opts["delimiter"] == "|" and [e.key for e in entries] == ["qstr_hello", "qstr_bye"]
    tsv = 'id\ttext\nl1\t"Hello," he said.\nl2\tFine\n'.encode("utf-8")
    entries, _, opts = roundtrip("csv", "dialog.tsv", tsv)
    assert opts["quoting"] is False and entries[0].text == '"Hello," he said.'


# ---- JSON --------------------------------------------------------------------------------------
def test_json_nested_keeps_layout():
    src = '{\n  "menu": {\n    "start": "Start {0}",\n    "icon": "ui/start.png"\n  },\n  "count": 3,\n  "bye": "Bye!"\n}\n'
    entries, out, _ = roundtrip("json", "en.json", src.encode())
    assert [e.key for e in entries] == ["menu.start", "bye"]          # the path and number are not text
    assert out.decode().startswith('{\n  "menu": {\n    "start": "Ελ Start {0}",\n    "icon": "ui/start.png"')


def test_json_language_fields_and_records():
    multi = json.dumps({"start": {"en": "Start", "de": "Starten"}, "quit": {"en": "Quit", "de": "Beenden"}}).encode()
    entries, out, opts = roundtrip("json", "texts.json", multi)
    assert opts["mode"] == "langfield" and [e.key for e in entries] == ["start", "quit"]
    assert json.loads(out)["start"]["de"] == "Starten"
    records = json.dumps([{"id": "greet", "text": "Hello there", "comment": "first line"},
                          {"id": "farewell", "text": "Goodbye"}], indent=1).encode()
    entries, _, opts = roundtrip("json", "strings.json", records)
    assert opts["mode"] == "records"
    assert entries[0].key == "[greet].text" and entries[0].note == "first line"


def test_json_yes_no_is_not_norwegian():
    opts = formats.get("json").detect(b'{"yes": "Yes", "no": "No"}', "dialog.json")
    assert opts.get("mode") != "langfield"


def test_jsonspan_duplicate_keys_first_wins():
    from localie.formats import jsonspan

    src = '{"dup": "first", "other": "keep", "dup": "second"}'
    root = jsonspan.parse(src)
    # First occurrence wins in Value.get (matching prior linear scan) across repeated lookups
    first = root.get("dup")
    assert first is not None and first.value == "first"
    assert root.get("dup") is first
    assert root.get("other").value == "keep"
    assert root.get("missing", "fallback") == "fallback"
    assert first.get("anything", "fallback") == "fallback"
    # items preserves exact order, duplicates, and spans; py() stays unchanged
    assert [k for k, _, _ in root.items] == ["dup", "other", "dup"]
    assert [v.value for _, _, v in root.items] == ["first", "keep", "second"]
    assert src[root.items[0][2].start:root.items[0][2].end] == '"first"'
    assert src[root.items[2][2].start:root.items[2][2].end] == '"second"'
    assert root.py() == {"dup": "second", "other": "keep"}


def test_json_note_fields_precedence_modes_and_byte_preservation():
    fmt = formats.get("json")

    # Whitespace-only description falls back to comment (precedence over note) on message wrappers,
    # non-text sibling strings (paths, colors) do not disable wrapper detection, and non-string note keys fall back.
    src = (
        '{\n'
        '  // keep this comment and formatting\n'
        '  "card": {\n'
        '    "description": "   \\t  ",\n'
        '    "comment": "  Card tooltip  ",\n'
        '    "note": "Lower priority note",\n'
        '    "icon": "ui/fireball.png",\n'
        '    "color": "#ff6600",\n'
        '    "text": "Fireball",\n'
        '  },\n'
        '  "typed": {\n'
        '    "description": 42,\n'
        '    "context": "From context",\n'
        '    "label": "Confirm",\n'
        '  },\n'
        '}\n'
    ).encode("utf-8")
    opts = fmt.detect(src, "cards.jsonc")
    entries = fmt.read(src, opts)
    assert [(e.key, e.text, e.note) for e in entries] == [
        ("card.text", "Fireball", "Card tooltip"),
        ("typed.label", "Confirm", "From context"),
    ]
    assert fmt.write(src, {}, opts) == src
    out = fmt.write(src, {"card.text": "Πύρινη σφαίρα"}, opts)
    expected = src.replace(b'"Fireball"', '"Πύρινη σφαίρα"'.encode("utf-8"))
    assert out == expected

    # records mode with blank-note fallback on single-message wrappers
    records = (
        '[\n'
        '  {"id": "q1", "description": "  ", "note": "Quest header", "icon": "ui/ring.png", "text": "Lost Ring"},\n'
        '  {"id": "q2", "text": "Open Gate"}\n'
        ']\n'
    ).encode("utf-8")
    entries, out, opts = roundtrip("json", "quests.json", records)
    assert opts["mode"] == "records"
    by = {e.key: e for e in entries}
    assert by["[q1].text"].note == "Quest header"
    assert "[q1].note" not in by and "[q1].description" not in by

    # langfield mode preserves sibling languages and note fields untouched
    multi = (
        '{\n'
        '  "greet": {"en": "Hello", "de": "Hallo", "description": "   ", "comment": "Greeting"}\n'
        '}\n'
    ).encode("utf-8")
    entries, out, opts = roundtrip("json", "multi.json", multi)
    assert opts["mode"] == "langfield"
    assert [(e.key, e.text, e.note) for e in entries] == [("greet", "Hello", "Greeting")]
    parsed = json.loads(out)
    assert parsed["greet"]["de"] == "Hallo"
    assert parsed["greet"]["comment"] == "Greeting"


def test_json_extracts_player_facing_description_and_notes_fields():
    # Nested game objects with player-facing description/notes/context
    nested = json.dumps({
        "fireball": {
            "title": "Fireball",
            "description": "Hurls a blazing sphere.",
            "notes": "Ignites flammable surfaces.",
            "context": "Evocation spell",
        },
        "button": {
            "text": "Fireball",
            "label": "Cast",
            "description": "Click to cast.",
        },
        "mixed": {
            "title": "Spellbook",
            "text": "Open spellbook",
            "description": "Shows learned spells.",
        },
        "priced": {
            "id": "sword_01",
            "value": "100",
            "description": "A sharp iron blade.",
        },
    }, indent=2).encode("utf-8")
    entries, out, _ = roundtrip("json", "spells.json", nested)
    keys = [e.key for e in entries]
    assert keys == [
        "fireball.title",
        "fireball.description",
        "fireball.notes",
        "fireball.context",
        "button.text",
        "button.label",
        "button.description",
        "mixed.title",
        "mixed.text",
        "mixed.description",
        "priced.description",
    ]
    parsed = json.loads(out)
    assert parsed["fireball"]["description"] == "Ελ Hurls a blazing sphere."
    assert parsed["fireball"]["notes"] == "Ελ Ignites flammable surfaces."
    assert parsed["button"]["description"] == "Ελ Click to cast."
    assert parsed["priced"]["value"] == "100"
    assert parsed["priced"]["description"] == "Ελ A sharp iron blade."

    # records arrays with multiple player-facing fields
    records = json.dumps([
        {
            "id": "q1",
            "title": "Lost Ring",
            "description": "Find the ring in the ruins.",
            "notes": "Optional side quest",
            "context": "Act I",
        },
        {
            "id": "q2",
            "title": "Open Gate",
            "description": "Pull the rusty lever.",
        },
    ], indent=2).encode("utf-8")
    entries, out, opts = roundtrip("json", "quests.json", records)
    assert opts["mode"] == "records"
    assert [e.key for e in entries] == [
        "[q1].title",
        "[q1].description",
        "[q1].notes",
        "[q1].context",
        "[q2].title",
        "[q2].description",
    ]
    parsed = json.loads(out)
    assert parsed[0]["description"] == "Ελ Find the ring in the ruins."
    assert parsed[0]["notes"] == "Ελ Optional side quest"

    # Flat UI catalog with keys named description/note/notes/context
    flat = json.dumps({
        "title": "Settings",
        "description": "Adjust audio and video.",
        "note": "Restart required",
        "notes": "Saved automatically",
        "context": "Main menu",
    }, indent=2).encode("utf-8")
    entries, out, _ = roundtrip("json", "ui.json", flat)
    assert [e.key for e in entries] == ["title", "description", "note", "notes", "context"]
    parsed = json.loads(out)
    assert parsed["description"] == "Ελ Adjust audio and video."
    assert parsed["note"] == "Ελ Restart required"

    # Description-only objects
    desc_only = json.dumps({
        "rusty_key": {"description": "A rusty iron key."},
        "quest_note": {"id": "qn1", "description": "Defeat the goblin king."},
    }, indent=2).encode("utf-8")
    entries, out, _ = roundtrip("json", "items.json", desc_only)
    assert [e.key for e in entries] == ["rusty_key.description", "quest_note.description"]
    parsed = json.loads(out)
    assert parsed["rusty_key"]["description"] == "Ελ A rusty iron key."
    assert parsed["quest_note"]["description"] == "Ελ Defeat the goblin king."

    # Chrome / WebExtension message + description wrapper keeps description as translator note
    webext = json.dumps({
        "greet": {
            "message": "Welcome, $USER$!",
            "description": "Greeting on the home screen",
            "placeholders": {"user": {"content": "$1"}},
        },
    }, indent=2).encode("utf-8")
    entries, out, _ = roundtrip("json", "messages.json", webext)
    assert [(e.key, e.text, e.note) for e in entries] == [
        ("greet.message", "Welcome, $USER$!", "Greeting on the home screen"),
    ]
    parsed = json.loads(out)
    assert parsed["greet"]["message"] == "Ελ Welcome, $USER$!"
    assert parsed["greet"]["description"] == "Greeting on the home screen"


def test_json_flat_catalog_linear_scaling():
    import time

    fmt = formats.get("json")
    n = 4000
    data = json.dumps({f"k{i}": f"Hello world {i}" for i in range(n)}, indent=2).encode("utf-8")

    t0 = time.perf_counter()
    entries = fmt.read(data)
    read_s = time.perf_counter() - t0
    assert len(entries) == n
    assert entries[0].key == "k0" and entries[-1].key == f"k{n - 1}"
    assert read_s < 1.0, f"JsonFormat.read took {read_s:.3f}s on {n} flat keys (expected linear < 1.0s)"

    assert fmt.write(data, {}) == data

    updates = {"k0": "Γεια 0", f"k{n // 2}": "Γεια mid", f"k{n - 1}": "Γεια last"}
    t0 = time.perf_counter()
    out = fmt.write(data, updates)
    write_s = time.perf_counter() - t0
    assert write_s < 1.0, f"JsonFormat.write took {write_s:.3f}s on {n} flat keys (expected linear < 1.0s)"

    back = {e.key: e.text for e in fmt.read(out)}
    for k, v in updates.items():
        assert back[k] == v
    assert back["k1"] == "Hello world 1"


# ---- Paradox -------------------------------------------------------------------------------------
def test_paradox_yml():
    src = ('﻿l_english:\n # comment\n GAME_TITLE:0 "Hearts of Iron IV"\n tooltip_key: "§YYellow§! and $VAR$ [Root.GetName]"\n'
           ' quoted:1 "He said "no""\n').encode("utf-8")
    entries, out, opts = roundtrip("paradox_yml", "foo_l_english.yml", src)
    assert opts["language"] == "en" and out.startswith(codecs.BOM_UTF8)
    assert [e.text for e in entries][2] == 'He said "no"'
    pattern = formats.protected_pattern(["paradox_yml"])
    assert pattern.findall(entries[1].text) == ["§Y", "§!", "$VAR$", "[Root.GetName]"]


# ---- INI -----------------------------------------------------------------------------------------
def test_ue3_int_utf16_with_structs():
    src = '[Menu]\r\nStart=Start game\r\nTitle="Main Menu"\r\nTips=(Text="Press X to jump",Icon=3)\r\nScale=1.5\r\n'
    data = codecs.BOM_UTF16_LE + src.encode("utf-16-le")
    entries, out, _ = roundtrip("ini", "Core.int", data)
    assert [e.key for e in entries] == ["Menu/Start", "Menu/Title", "Menu/Tips.Text"]
    assert out.startswith(codecs.BOM_UTF16_LE)
    assert 'Tips=(Text="Ελ Press X to jump",Icon=3)' in out[2:].decode("utf-16-le")


def test_properties_escapes():
    src = b"greeting=Hello \\u00e9l\\u00e8ve\nmulti=First \\\n    second\nkey\\=x=Value\n"
    fmt = formats.get("ini")
    opts = fmt.detect(src, "messages.properties")
    entries = fmt.read(src, opts)
    assert entries[0].text == "Hello élève" and entries[1].text == "First second"
    out = fmt.write(src, {"greeting": "Γεια"}, opts)
    assert out.startswith(b"greeting=\\u0393\\u03b5\\u03b9\\u03b1\n")   # stays ASCII with \u escapes


def test_plain_ini_skips_settings():
    src = b"[Video]\nWidth=1920\nFullscreen=true\n[Text]\nWelcome=Welcome, traveller!\n"
    entries = formats.get("ini").read(src, formats.get("ini").detect(src, "game.ini"))
    assert [e.key for e in entries] == ["Text/Welcome"]


# ---- XML -----------------------------------------------------------------------------------------
KCD = ('<Table>\n<Row><Cell>abli_hello_rHzD</Cell><Cell>Henry!</Cell><Cell>Henry!</Cell></Row>\n'
       '<Row><Cell>ui_save</Cell><Cell>Save &amp; quit</Cell><Cell>Save &amp; quit</Cell></Row>\n</Table>').encode()


def test_kcd_rows_write_the_shown_cell():
    entries, out, opts = roundtrip("xml_table", "text_ui_dialog.xml", KCD)
    assert opts["layout"] == "rows" and opts["text_cell"] == 2
    assert entries[1].text == "Save & quit"
    assert "<Cell>Save &amp; quit</Cell><Cell>Ελ Save &amp; quit</Cell>" in out.decode()  # the original cell stays
    tokens = formats.protected_pattern(["xml_table"]).findall(
        "<head>Attacking</head><body>Press {$attack_primary_mouse;|$attack_primary;} or $block; to defend, 50% faster</body>")
    assert tokens == ["<head>", "</head>", "<body>", "{$attack_primary_mouse;|$attack_primary;}", "$block;", "</body>"]


def test_android_resx_xliff_and_attributes():
    android = b'<resources>\n <string name="app">Game</string>\n <string name="ref">@string/app</string>\n' \
              b' <string-array name="days"><item>Monday</item><item>Tuesday</item></string-array>\n</resources>'
    entries, _, _ = roundtrip("xml_table", "strings.xml", android)
    assert [e.key for e in entries] == ["app", "days[0]", "days[1]"]
    resx = b'<?xml version="1.0"?><root><data name="Hello" xml:space="preserve"><value>Hello!</value>' \
           b'<comment>greeting</comment></data><data name="Img" type="System.Drawing.Bitmap"><value>AAA</value></data></root>'
    entries, _, _ = roundtrip("xml_table", "Strings.resx", resx)
    assert [(e.key, e.note) for e in entries] == [("Hello", "greeting")]
    xliff = b'<xliff version="1.2"><file source-language="en"><body>' \
            b'<trans-unit id="a"><source>Open the door</source></trans-unit>' \
            b'<trans-unit id="b"><source>Close it</source><target>old</target></trans-unit></body></file></xliff>'
    fmt = formats.get("xml_table")
    opts = fmt.detect(xliff, "game.xlf")
    out = fmt.write(xliff, {"a": "Άνοιξε", "b": "Κλείσ' το"}, opts).decode()
    assert "<source>Open the door</source><target>Άνοιξε</target>" in out and "<target>Κλείσ' το</target>" in out
    attrs = b'<Strings>\n  <String Key="menu_start" Value="Start game"/>\n  <String Key="menu_quit" Value="Quit &amp; leave"/>\n</Strings>'
    entries, out, opts = roundtrip("xml_table", "loc.xml", attrs)
    assert opts["layout"] == "elements" and entries[1].text == "Quit & leave"
    assert b'Value="\xce\x95\xce\xbb Quit &amp; leave"' in out


def test_xml_escaping_apostrophes_newlines_and_raw_ampersands():
    fmt = formats.get("xml_table")

    # 1. Single-quoted attribute with apostrophes and double quotes
    single_attr = b"<Strings>\n  <String Key='k1' Value='Hello'/>\n</Strings>"
    opts = fmt.detect(single_attr, "loc.xml")
    wanted = "It's 'ready' & \"good\""
    out = fmt.write(single_attr, {"k1": wanted}, opts)
    assert b"&apos;" in out
    root = ET.fromstring(out)
    assert root.find("String").attrib["Value"] == wanted
    assert {e.key: e.text for e in fmt.read(out, opts)}["k1"] == wanted

    # 2. Attribute newlines must emit &#10; (not &amp;#10;)
    nl_attr = b'<Strings>\n  <String Key="k1" Value="Hello"/>\n  <String Key=\'k2\' Value=\'World\'/>\n</Strings>'
    opts = fmt.detect(nl_attr, "loc.xml")
    t1 = "Line 1\nLine 2 & 'more'"
    t2 = "First\nSecond"
    out = fmt.write(nl_attr, {"k1": t1, "k2": t2}, opts)
    assert b"&#10;" in out
    assert b"&amp;#10;" not in out
    root = ET.fromstring(out)
    nodes = root.findall("String")
    assert nodes[0].attrib["Value"] == t1
    assert nodes[1].attrib["Value"] == t2
    back = {e.key: e.text for e in fmt.read(out, opts)}
    assert back == {"k1": t1, "k2": t2}

    # 3. raw=True inline tags: escape bare ampersands without double-escaping valid entities or CDATA
    inline_xml = (
        b'<resources>\n'
        b'  <string name="msg"><b>Save &amp; quit</b></string>\n'
        b'</resources>'
    )
    opts = fmt.detect(inline_xml, "strings.xml")
    raw_trans = "<b>Save & quit</b> &amp; &#10; &#x0A; &lt;ok&gt; & go <![CDATA[A & B]]>"
    out = fmt.write(inline_xml, {"msg": raw_trans}, opts)
    out_str = out.decode("utf-8")
    assert "&amp;amp;" not in out_str
    assert "&amp;#10;" not in out_str
    assert "&amp;#x0A;" not in out_str
    assert "&amp;lt;" not in out_str
    assert "<b>Save &amp; quit</b>" in out_str
    assert "<![CDATA[A & B]]>" in out_str
    root = ET.fromstring(out)
    msg_el = root.find("string")
    assert "".join(msg_el.itertext()) == "Save & quit & \n \n <ok> & go A & B"

    # 4. XLIFF raw=True <target> with inline tags and bare ampersands
    xliff = (
        b'<xliff version="1.2"><file source-language="en"><body>'
        b'<trans-unit id="u1"><source>Press <b>A &amp; B</b></source></trans-unit>'
        b'</body></file></xliff>'
    )
    opts = fmt.detect(xliff, "game.xlf")
    out = fmt.write(xliff, {"u1": "Πάτα <b>A & B</b> &amp; C & D"}, opts)
    out_str = out.decode("utf-8")
    assert "&amp;amp;" not in out_str
    assert "<target>Πάτα <b>A &amp; B</b> &amp; C &amp; D</target>" in out_str
    root = ET.fromstring(out)
    tgt = root.find(".//target")
    assert "".join(tgt.itertext()) == "Πάτα A & B & C & D"


# ---- gettext -------------------------------------------------------------------------------------
PO = '''msgid ""
msgstr ""
"Language: en\\n"
"Content-Type: text/plain; charset=UTF-8\\n"

#. Main menu button
#: menu.gd:12
msgid "Start"
msgstr ""

msgctxt "verb"
msgid "Open"
msgstr ""

msgid "%d apple"
msgid_plural "%d apples"
msgstr[0] ""
msgstr[1] ""

msgid ""
"A long line that "
"continues"
msgstr ""
'''


def test_po_with_context_plurals_and_continuations():
    entries, out, opts = roundtrip("po", "en.po", PO.encode())
    by = {e.key: e for e in entries}
    assert by["Start"].note.startswith("Main menu button")
    assert "verb|Open" in by and "%d apple" in by and "%d apple#plural" not in by
    assert by["%d apple"].plural == "%d apples"
    assert by["A long line that continues"].text == "A long line that continues"
    fmt = formats.get("po")
    plural_out = fmt.write(
        PO.encode(),
        {"%d apple": {"one": "Ελ %d apple", "other": "Ελ %d apples"}},
        opts,
    ).decode()
    assert 'msgstr[0] "Ελ %d apple"' in plural_out and 'msgstr[1] "Ελ %d apples"' in plural_out


def test_po_keyed_godot_style_and_mo():
    keyed = 'msgid "MENU_START"\nmsgstr "Start the game"\n\nmsgid "MENU_QUIT"\nmsgstr "Quit"\n'.encode()
    entries, _, opts = roundtrip("po", "en.po", keyed)
    assert opts["source"] == "msgstr" and entries[0].key == "MENU_START" and entries[0].text == "Start the game"
    mo = _mo([("", "Content-Type: text/plain; charset=UTF-8\n"), ("Hello", "Hello"), ("Bye", "Bye")])
    entries, _, _ = roundtrip("mo", "en.mo", mo)
    assert [e.key for e in entries] == ["Bye", "Hello"]


def test_po_strips_fuzzy_flags_on_written_entries():
    po = (
        '#, fuzzy\r\n'
        'msgid ""\r\n'
        'msgstr "Content-Type: text/plain; charset=UTF-8\\n"\r\n'
        '\r\n'
        '#, fuzzy\r\n'
        'msgid "Start"\r\n'
        'msgstr "Old Start"\r\n'
        '\r\n'
        '#, fuzzy, c-format\r\n'
        'msgid "Hello %s"\r\n'
        'msgstr "Old %s"\r\n'
        '\r\n'
        '#, fuzzy\r\n'
        'msgid "Confirm"\r\n'
        'msgstr "Existing"\r\n'
        '\r\n'
        '#, fuzzy\r\n'
        'msgid "Untouched"\r\n'
        'msgstr "Keep fuzzy"\r\n'
        '\r\n'
        '#, fuzzy-custom\r\n'
        'msgid "Custom"\r\n'
        'msgstr "Old custom"\r\n'
        '\r\n'
        '#, fuzzy, python-format\r\n'
        'msgid "%d item"\r\n'
        'msgid_plural "%d items"\r\n'
        'msgstr[0] "1 old"\r\n'
        'msgstr[1] "%d old"\r\n'
    ).encode("utf-8")
    fmt = formats.get("po")
    opts = fmt.detect(po, "en.po")
    assert fmt.write(po, {}, opts) == po

    out = fmt.write(po, {
        "Start": "Έναρξη",
        "Hello %s": "Γεια %s",
        "Confirm": "Existing",          # same text as existing msgstr, still clears fuzzy
        "Custom": "Προσαρμοσμένο",
        "%d item": "%d αντικείμενο",
        "%d item#plural": "%d αντικείμενα",
    }, opts).decode("utf-8")

    # Header fuzzy stays intact
    assert out.startswith('#, fuzzy\r\nmsgid ""\r\n')
    # Single-flag #, fuzzy removed for written entries (including unchanged Confirm)
    assert '#, fuzzy\r\nmsgid "Start"' not in out
    assert 'msgid "Start"\r\nmsgstr "Έναρξη"\r\n' in out
    assert '#, fuzzy\r\nmsgid "Confirm"' not in out
    assert 'msgid "Confirm"\r\nmsgstr "Existing"\r\n' in out
    # Multi-flag preserves non-fuzzy flags and original CRLF line endings
    assert '#, c-format\r\nmsgid "Hello %s"\r\nmsgstr "Γεια %s"\r\n' in out
    assert '#, python-format\r\nmsgid "%d item"\r\n' in out
    assert 'msgstr[0] "%d αντικείμενο"\r\nmsgstr[1] "%d αντικείμενα"\r\n' in out
    # Untouched entry keeps #, fuzzy; non-exact token fuzzy-custom stays intact
    assert '#, fuzzy\r\nmsgid "Untouched"\r\nmsgstr "Keep fuzzy"\r\n' in out
    assert '#, fuzzy-custom\r\nmsgid "Custom"\r\nmsgstr "Προσαρμοσμένο"\r\n' in out


def test_po_obsolete_boundaries_without_blank_lines():
    po = (
        'msgid "Live before"\n'
        'msgstr "Before tr"\n'
        '#~ msgid "Old entry 1"\n'
        '#~ msgstr "Old1 tr"\n'
        'msgid "Live after"\n'
        'msgstr "After tr"\n'
        '\n'
        '#. obsolete note that must not leak\n'
        '#, fuzzy\n'
        '#~ msgid "Old entry 2"\n'
        '#~ msgstr "Old2 tr"\n'
        'msgid "After commented obsolete"\n'
        'msgstr "Clean tr"\n'
    ).encode("utf-8")
    entries, out, opts = roundtrip("po", "en.po", po)
    assert "source" not in opts
    by = {e.key: e for e in entries}
    assert list(by) == ["Live before", "Live after", "After commented obsolete"]
    assert by["After commented obsolete"].note == ""
    text = out.decode("utf-8")
    assert '#~ msgid "Old entry 1"\n#~ msgstr "Old1 tr"\n' in text
    assert 'msgid "Live before"\nmsgstr "Ελ Live before"\n' in text
    assert 'msgid "Live after"\nmsgstr "Ελ Live after"\n' in text
    assert 'msgid "After commented obsolete"\nmsgstr "Ελ After commented obsolete"\n' in text
    assert '#, fuzzy\n#~ msgid "Old entry 2"\n' in text


def test_po_keyed_with_msgctxt_plurals_and_notes():
    keyed = (
        '#. Main action button\n'
        '#: ui/menu.gd:10\n'
        'msgctxt "verb"\n'
        'msgid "PLAY"\n'
        'msgstr "Play"\n'
        '\n'
        'msgctxt "noun"\n'
        'msgid "PLAY"\n'
        'msgstr "A play"\n'
        '\n'
        '#. Inventory counter\n'
        'msgid "ITEM_COUNT"\n'
        'msgid_plural "ITEM_COUNT_PLURAL"\n'
        'msgstr[0] "1 item"\n'
        'msgstr[1] "%d items"\n'
        '\n'
        'msgctxt "shop"\n'
        'msgid "COIN_COUNT"\n'
        'msgid_plural "COIN_COUNT_PLURAL"\n'
        'msgstr[0] "1 coin"\n'
        'msgstr[1] "%d coins"\n'
    ).encode("utf-8")
    entries, out, opts = roundtrip("po", "en.po", keyed)
    assert opts["source"] == "msgstr"
    by = {e.key: e for e in entries}
    assert set(by) == {
        "verb|PLAY",
        "noun|PLAY",
        "ITEM_COUNT",
        "shop|COIN_COUNT",
    }
    assert by["verb|PLAY"].text == "Play"
    assert by["noun|PLAY"].text == "A play"
    assert "key: PLAY" in by["verb|PLAY"].note
    assert "context: verb" in by["verb|PLAY"].note
    assert "Main action button" in by["verb|PLAY"].note
    assert "ui/menu.gd:10" in by["verb|PLAY"].note
    assert by["ITEM_COUNT"].text == "1 item"
    assert by["ITEM_COUNT"].plural == "%d items"
    assert "key: ITEM_COUNT" in by["ITEM_COUNT"].note
    assert "Inventory counter" in by["ITEM_COUNT"].note
    assert by["shop|COIN_COUNT"].text == "1 coin"
    assert by["shop|COIN_COUNT"].plural == "%d coins"

    text = out.decode("utf-8")
    assert 'msgctxt "verb"\nmsgid "PLAY"\nmsgstr "Ελ Play"\n' in text
    assert 'msgctxt "noun"\nmsgid "PLAY"\nmsgstr "Ελ A play"\n' in text
    # a plural entry takes all its forms at once (roundtrip() gives one text per key)
    text = formats.get("po").write(keyed, {
        k: {"one": f"Ελ {by[k].text}", "other": f"Ελ {by[k].plural}"} for k in ("ITEM_COUNT", "shop|COIN_COUNT")
    }, opts).decode("utf-8")
    assert 'msgstr[0] "Ελ 1 item"\nmsgstr[1] "Ελ %d items"\n' in text
    assert 'msgstr[0] "Ελ 1 coin"\nmsgstr[1] "Ελ %d coins"\n' in text


def test_po_keyed_detect_plural_heavy_catalog():
    plural_only = (
        'msgid "ITEM_COUNT"\n'
        'msgid_plural "ITEM_COUNT_PLURAL"\n'
        'msgstr[0] "1 item"\n'
        'msgstr[1] "%d items"\n'
        '\n'
        'msgid "GOLD_COUNT"\n'
        'msgid_plural "GOLD_COUNT_PLURAL"\n'
        'msgstr[0] "1 gold"\n'
        'msgstr[1] "%d gold"\n'
    ).encode("utf-8")
    entries, _, opts = roundtrip("po", "en.po", plural_only)
    assert opts["source"] == "msgstr"
    assert [e.key for e in entries] == [
        "ITEM_COUNT",
        "GOLD_COUNT",
    ]


def _mo(pairs):
    pairs = sorted(pairs)
    n = len(pairs)
    blob, heads, theads = b"", [], []
    off = 28 + 16 * n
    for o, _ in pairs:
        heads.append((len(o.encode()), off + len(blob)))
        blob += o.encode() + b"\0"
    for _, t in pairs:
        theads.append((len(t.encode()), off + len(blob)))
        blob += t.encode() + b"\0"
    out = struct.pack("<7I", 0x950412DE, 0, n, 28, 28 + 8 * n, 0, off)
    return out + b"".join(struct.pack("<2I", *h) for h in heads + theads) + blob


# ---- binary tables -------------------------------------------------------------------------------
def _strings(entries, lengthed):
    body, directory = b"", []
    for sid, text in entries:
        raw = text.encode("cp1252")
        directory.append((sid, len(body)))
        body += (struct.pack("<I", len(raw) + 1) if lengthed else b"") + raw + b"\0"
    return struct.pack("<2I", len(entries), len(body)) + b"".join(struct.pack("<2I", *d) for d in directory) + body


def test_bethesda_strings():
    data = _strings([(1, "Iron Sword"), (2, "Whiterun"), (0x10, "Café")], lengthed=False)
    entries, out, opts = roundtrip("bethesda_strings", "Skyrim_English.STRINGS", data)
    assert opts["encoding"] == "cp1252" and entries[0].key == "00000001" and entries[2].text == "Café"
    dl = _strings([(5, "A long description.\nSecond line.")], lengthed=True)
    entries, _, _ = roundtrip("bethesda_strings", "Skyrim_English.DLSTRINGS", dl)
    assert entries[0].kind == "description"


def _fs(s):
    if not s:
        return struct.pack("<i", 0)
    try:
        b = s.encode("ascii")
        return struct.pack("<i", len(b) + 1) + b + b"\0"
    except UnicodeEncodeError:
        b = s.encode("utf-16-le")
        return struct.pack("<i", -(len(b) // 2 + 1)) + b + b"\0\0"


def _locres(version, namespaces):
    if version == 0:
        out = struct.pack("<I", len(namespaces))
        for ns, keys in namespaces:
            out += _fs(ns) + struct.pack("<I", len(keys))
            for k, t in keys:
                out += _fs(k) + struct.pack("<I", 0xABCD) + _fs(t)
        return out
    strings, idx = [], {}
    body = b""
    count = 0
    for ns, keys in namespaces:
        body += (struct.pack("<I", 0x1111) if version >= 2 else b"") + _fs(ns) + struct.pack("<I", len(keys))
        for k, t in keys:
            if t not in idx:
                idx[t] = len(strings)
                strings.append(t)
            body += (struct.pack("<I", 0x2222) if version >= 2 else b"") + _fs(k) + struct.pack("<I", 0xABCD) + struct.pack("<i", idx[t])
            count += 1
    head = MAGIC + bytes([version])
    pre = struct.pack("<I", count) if version >= 2 else b""
    offset = len(head) + 8 + len(pre) + 4 + len(body)
    table = struct.pack("<i", len(strings)) + b"".join(_fs(s) + (struct.pack("<i", 1) if version >= 2 else b"") for s in strings)
    return head + struct.pack("<q", offset) + pre + struct.pack("<I", len(namespaces)) + body + table


@pytest.mark.parametrize("version", [0, 1, 2, 3])
def test_locres_versions(version):
    data = _locres(version, [("", [("Title", "Silent Hill")]), ("Menu", [("Start", "Start"), ("Again", "Start"), ("Quit", "Quit")])])
    entries, out, _ = roundtrip("locres", "Game.locres", data)
    assert [e.key for e in entries] == ["Title", "Menu::Start", "Menu::Again", "Menu::Quit"]
    fmt = formats.get("locres")
    out = fmt.write(data, {"Menu::Start": "Έναρξη"}, {})                # one shared string, now two different ones
    back = {e.key: e.text for e in fmt.read(out, {})}
    assert back["Menu::Start"] == "Έναρξη" and back["Menu::Again"] == "Start"


def test_total_war_loc():
    def s(t):
        b = t.encode("utf-16-le")
        return struct.pack("<H", len(b) // 2) + b
    rows = [("land_units_onscreen_name_swordsmen", "Swordsmen"), ("ui_text_replacements_localised_text_x", "[[col:yellow]]Gold[[/col]]")]
    data = b"\xff\xfeLOC\x00" + struct.pack("<2I", 1, len(rows)) + b"".join(s(k) + s(t) + b"\x00" for k, t in rows)
    entries, _, _ = roundtrip("tw_loc", "units.loc", data)
    assert entries[0].note == "land_units_onscreen_name_swordsmen"
    assert formats.protected_pattern(["tw_loc"]).findall(entries[1].text) == ["[[col:yellow]]", "[[/col]]"]


# ---- scripts ---------------------------------------------------------------------------------------
RENPY = '''define e = Character("Eileen", color="#c8ffc8")
define config.name = _("My Visual Novel")

label start:
    scene bg room
    play music "theme.ogg"
    "It was a quiet morning."
    e happy "Hello, [player_name]! {i}Finally{/i}."
    e "Say \\"hi\\" for me."
    menu:
        "Go outside":
            jump outside
        "Stay home" if not tired:
            e "Okay."
    return

screen hud():
    text "Day [day]"
    textbutton "Menu" action ShowMenu()

init python:
    def f():
        renpy.notify(_("Saved"))
'''


def test_renpy_dialogue_menus_screens():
    entries, out, _ = roundtrip("renpy", "script.rpy", RENPY.encode())
    texts = [(e.text, e.kind, e.speaker) for e in entries]
    assert ("It was a quiet morning.", "dialogue", "Narrator") in texts
    assert ("Hello, [player_name]! {i}Finally{/i}.", "dialogue", "Eileen") in texts
    assert ('Say "hi" for me.', "dialogue", "Eileen") in texts
    assert ("Go outside", "dialogue", "Player") in texts and ("Stay home", "dialogue", "Player") in texts
    assert ("Day [day]", "name", "") in texts and ("Menu", "name", "") in texts
    assert ("My Visual Novel", "name", "") in texts and ("Saved", "name", "") in texts
    assert not any(t == "theme.ogg" for t, _, _ in texts)
    o = out.decode()
    assert 'e "Ελ Say \\"hi\\" for me."' in o and '"Ελ Stay home" if not tired:' in o
    groups = {e.group for e in entries if e.kind == "dialogue"}
    assert groups == {"start"}


def test_rpgmaker_events_choices_and_database():
    mv_map = {"displayName": "Old Town", "events": [None, {"id": 1, "name": "EV001", "pages": [{"list": [
        {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2, "Harold"]},
        {"code": 401, "indent": 0, "parameters": ["Welcome to \\C[2]Old Town\\C[0]!"]},
        {"code": 401, "indent": 0, "parameters": ["Rest a while."]},
        {"code": 102, "indent": 0, "parameters": [["Yes", "No"], 1, 0, 2, 0]},
        {"code": 402, "indent": 0, "parameters": [0, "Yes"]},
        {"code": 402, "indent": 0, "parameters": [1, "No"]},
        {"code": 0, "indent": 0, "parameters": []}]}]}]}
    data = json.dumps(mv_map, ensure_ascii=False).encode()
    entries, out, _ = roundtrip("rpgmaker_mv", "www/data/Map001.json", data)
    by = {e.text: e for e in entries}
    msg = by["Welcome to \\C[2]Old Town\\C[0]!\nRest a while."]
    assert msg.kind == "dialogue" and msg.speaker == "Harold" and msg.group == "Map001.ev1p1"
    back = json.loads(out)
    cmds = back["events"][1]["pages"][0]["list"]
    assert cmds[1]["parameters"][0] == "Ελ Welcome to \\C[2]Old Town\\C[0]!" and cmds[2]["parameters"][0] == "Ελ Rest a while."
    assert cmds[3]["parameters"][0] == ["Ελ Yes", "Ελ No"] and cmds[4]["parameters"][1] == "Ελ Yes"
    items = json.dumps([None, {"id": 1, "name": "Potion", "description": "Restores 500 HP.", "note": "<tag>"}]).encode()
    entries, _, _ = roundtrip("rpgmaker_mv", "data/Items.json", items)
    assert [(e.key, e.kind) for e in entries] == [("Items1.name", "name"), ("Items1.description", "description")]


@pytest.mark.parametrize("indent", [None, 2])
def test_rpgmaker_multiline_401_and_405_verify_resource(tmp_path, indent):
    from localie.adapters.generic import GenericAdapter

    mv_map = {"displayName": "Port", "events": [None, {"id": 1, "name": "EV001", "pages": [{"list": [
        {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2, "Mira"]},
        {"code": 401, "indent": 0, "parameters": ["First line."]},
        {"code": 401, "indent": 0, "parameters": ["Second line."]},
        {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2, "Mira"]},
        {"code": 401, "indent": 0, "parameters": ["One line."]},
        {"code": 105, "indent": 0, "parameters": [2, False]},
        {"code": 405, "indent": 0, "parameters": ["Scroll one."]},
        {"code": 405, "indent": 0, "parameters": ["Scroll two."]},
        {"code": 105, "indent": 1, "parameters": [2, False]},
        {"code": 405, "indent": 1, "parameters": ["Short scroll."]},
        {"code": 320, "indent": 0, "parameters": [1, "Hero"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]}]}]}
    data = json.dumps(mv_map, ensure_ascii=False, indent=indent).encode("utf-8")
    fmt = formats.get("rpgmaker_mv")
    opts = fmt.detect(data, "www/data/Map002.json")
    entries = fmt.read(data, opts)
    by = {e.text: e for e in entries}

    k_401_shrink = by["First line.\nSecond line."].key
    k_401_grow = by["One line."].key
    k_405_shrink = by["Scroll one.\nScroll two."].key
    k_405_grow = by["Short scroll."].key
    k_after = by["Hero"].key

    own = {
        k_401_shrink: "Μία μόνο γραμμή.",
        k_401_grow: "Πρώτη\r\nΔεύτερη\rΤρίτη",
        k_405_shrink: "Σύντομο κείμενο.",
        k_405_grow: "Κύλιση 1\nΚύλιση 2\nΚύλιση 3",
        k_after: "Ήρωας",
    }

    out = fmt.write(data, own, opts)
    back = {e.key: e.text for e in fmt.read(out, {**opts, "view": "written"})}
    assert back[k_401_shrink] == "Μία μόνο γραμμή."
    assert back[k_401_grow] == "Πρώτη\nΔεύτερη\nΤρίτη"
    assert back[k_405_shrink] == "Σύντομο κείμενο."
    assert back[k_405_grow] == "Κύλιση 1\nΚύλιση 2\nΚύλιση 3"
    assert back[k_after] == "Ήρωας"

    parsed = json.loads(out.decode("utf-8"))
    cmds = parsed["events"][1]["pages"][0]["list"]
    assert [(c["code"], c["indent"], c["parameters"]) for c in cmds] == [
        (101, 0, ["Actor1", 0, 0, 2, "Mira"]),
        (401, 0, ["Μία μόνο γραμμή."]),
        (101, 0, ["Actor1", 0, 0, 2, "Mira"]),
        (401, 0, ["Πρώτη"]),
        (401, 0, ["Δεύτερη"]),
        (401, 0, ["Τρίτη"]),
        (105, 0, [2, False]),
        (405, 0, ["Σύντομο κείμενο."]),
        (105, 1, [2, False]),
        (405, 1, ["Κύλιση 1"]),
        (405, 1, ["Κύλιση 2"]),
        (405, 1, ["Κύλιση 3"]),
        (320, 0, [1, "Ήρωας"]),
        (0, 0, []),
    ]

    orig_rel = "originals/Map002.json"
    (tmp_path / "originals").mkdir(exist_ok=True)
    (tmp_path / orig_rel).write_bytes(data)
    adapter = GenericAdapter({}, tmp_path)
    resource = {"id": "r01", "format": "rpgmaker_mv", "original": orig_rel, "options": opts}
    verified_own = {
        k_401_shrink: "Μία μόνο γραμμή.",
        k_401_grow: "Πρώτη\nΔεύτερη\nΤρίτη",
        k_405_shrink: "Σύντομο κείμενο.",
        k_405_grow: "Κύλιση 1\nΚύλιση 2\nΚύλιση 3",
        k_after: "Ήρωας",
    }
    verified_bytes, kept, lost, _, _ = adapter._verify_resource(resource, tmp_path, verified_own)
    assert lost == {}
    assert kept == verified_own
    assert verified_bytes is not None and verified_bytes != data
    assert json.loads(verified_bytes.decode("utf-8")) == parsed


def test_rpgmaker_nested_choices_and_malformed_events():
    nested_map = {"events": [None, {"id": 1, "pages": [{"list": [
        {"code": 102, "indent": 0, "parameters": [["Ask about town", "Leave"], 1, 0, 2, 0]},
        {"code": 402, "indent": 0, "parameters": [0, "Ask about town"]},
        {"code": 102, "indent": 1, "parameters": [["Inn", "Market"], 1, 0, 2, 0]},
        {"code": 402, "indent": 1, "parameters": [0, "Inn"]},
        {"code": 102, "indent": 2, "parameters": [["Book room", "Back"], 1, 0, 2, 0]},
        {"code": 402, "indent": 2, "parameters": [0, "Book room"]},
        {"code": 402, "indent": 2, "parameters": [1, "Back"]},
        {"code": 404, "indent": 2, "parameters": []},
        {"code": 402, "indent": 1, "parameters": [1, "Market"]},
        {"code": 404, "indent": 1, "parameters": []},
        {"code": 402, "indent": 0, "parameters": [1, "Leave"]},
        {"code": 404, "indent": 0, "parameters": []},
        {"code": 0, "indent": 0, "parameters": []},
    ]}]}]}
    data = json.dumps(nested_map, ensure_ascii=False).encode("utf-8")
    _, out, _ = roundtrip("rpgmaker_mv", "www/data/Map003.json", data)
    cmds = json.loads(out.decode("utf-8"))["events"][1]["pages"][0]["list"]
    assert cmds[0]["parameters"][0] == ["Ελ Ask about town", "Ελ Leave"]
    assert cmds[1]["parameters"] == [0, "Ελ Ask about town"]
    assert cmds[2]["parameters"][0] == ["Ελ Inn", "Ελ Market"]
    assert cmds[3]["parameters"] == [0, "Ελ Inn"]
    assert cmds[4]["parameters"][0] == ["Ελ Book room", "Ελ Back"]
    assert cmds[5]["parameters"] == [0, "Ελ Book room"]
    assert cmds[6]["parameters"] == [1, "Ελ Back"]
    assert cmds[8]["parameters"] == [1, "Ελ Market"]
    assert cmds[10]["parameters"] == [1, "Ελ Leave"]

    # Malformed: inner 102 omits 404 before outer 402 at lower indent
    missing_404 = {"events": [None, {"id": 1, "pages": [{"list": [
        {"code": 102, "indent": 0, "parameters": [["Outer A", "Outer B"], 1, 0, 2, 0]},
        {"code": 402, "indent": 0, "parameters": [0, "Outer A"]},
        {"code": 102, "indent": 1, "parameters": [["Inner A"], 1, 0, 2, 0]},
        {"code": 402, "indent": 1, "parameters": [0, "Inner A"]},
        {"code": 402, "indent": 0, "parameters": [1, "Outer B"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]}]}]}
    _, out2, _ = roundtrip("rpgmaker_mv", "www/data/Map004.json", json.dumps(missing_404).encode("utf-8"))
    cmds2 = json.loads(out2.decode("utf-8"))["events"][1]["pages"][0]["list"]
    assert cmds2[3]["parameters"] == [0, "Ελ Inner A"]
    assert cmds2[4]["parameters"] == [1, "Ελ Outer B"]

    # Malformed: indent omitted on 102/402/404 falls back to stack top
    missing_indent = {"events": [None, {"id": 1, "pages": [{"list": [
        {"code": 102, "parameters": [["Top A", "Top B"], 1, 0, 2, 0]},
        {"code": 402, "parameters": [0, "Top A"]},
        {"code": 102, "parameters": [["Sub A"], 1, 0, 2, 0]},
        {"code": 402, "parameters": [0, "Sub A"]},
        {"code": 404, "parameters": []},
        {"code": 402, "parameters": [1, "Top B"]},
        {"code": 404, "parameters": []},
        {"code": 0, "parameters": []},
    ]}]}]}
    _, out3, _ = roundtrip("rpgmaker_mv", "www/data/Map005.json", json.dumps(missing_indent).encode("utf-8"))
    cmds3 = json.loads(out3.decode("utf-8"))["events"][1]["pages"][0]["list"]
    assert cmds3[3]["parameters"] == [0, "Ελ Sub A"]
    assert cmds3[5]["parameters"] == [1, "Ελ Top B"]


# ---- registry / language -------------------------------------------------------------------------
def test_sniffing_picks_the_specific_format():
    assert formats.best("www/data/System.json", b'{"gameTitle":"x"}').id == "rpgmaker_mv"
    assert formats.best("lang/en.json", b'{"a":"b"}').id == "json"
    assert formats.best("foo_l_english.yml", "﻿l_english:\n".encode()).id == "paradox_yml"
    assert formats.best("Game.locres", MAGIC + b"\x02").id == "locres"
    assert formats.best("text_ui_menu.xml", KCD).id == "xml_table"


def test_language_names():
    assert language.from_path("Localization/English_xml.pak") == "en"
    assert language.from_path("data/local_ge.pack") == "de"
    assert language.from_path("data/item_id.csv") is None
    assert language.tag("Localization/German_xml.pak") == language.tag("Localization/English_xml.pak")
    assert language.detect(["Where were you last night? I was at the station with the others."]) == "en"


# ---- Hardening regressions -----------------------------------------------------------------------
def test_properties_non_bmp_surrogate_pairs_and_bare_cr():
    src = b"greeting=Hello \\u00e9l\\u00e8ve\nneighbor=Untouched value\n"
    fmt = formats.get("ini")
    opts = fmt.detect(src, "messages.properties")
    assert opts["ascii"] is True
    out = fmt.write(src, {"greeting": "Hi 😀!\rLine 2"}, opts)
    text = out.decode("ascii")
    assert r"\ud83d\ude00" in text
    assert r"\u1f600" not in text
    assert "neighbor=Untouched value\n" in text
    back = {e.key: e.text for e in fmt.read(out, opts)}
    assert back["greeting"] == "Hi 😀!\nLine 2"
    assert back["neighbor"] == "Untouched value"


def test_ini_ue3_struct_and_quoted_escapes_and_bare_cr():
    src = (
        '[Menu]\r\n'
        'Title="Main Menu"\r\n'
        'Tips=(Text="Say \\"hi\\" and \\\\ path",Icon=3)\r\n'
        'Neighbor=Keep me untouched\r\n'
    )
    data = codecs.BOM_UTF16_LE + src.encode("utf-16-le")
    fmt = formats.get("ini")
    opts = fmt.detect(data, "Core.int")
    entries = {e.key: e.text for e in fmt.read(data, opts)}
    assert entries["Menu/Tips.Text"] == 'Say "hi" and \\ path'

    out = fmt.write(data, {
        "Menu/Title": "Main\rNext",
        "Menu/Tips.Text": 'Press "X" \\ Go\rNow',
    }, opts)
    decoded = out[2:].decode("utf-16-le")
    assert 'Title="Main\\nNext"' in decoded
    assert 'Tips=(Text="Press \\"X\\" \\ Go\\nNow",Icon=3)' in decoded
    assert "Neighbor=Keep me untouched\r\n" in decoded
    back = {e.key: e.text for e in fmt.read(out, opts)}
    assert back["Menu/Title"] == "Main\\nNext"
    assert back["Menu/Tips.Text"] == 'Press "X" \\ Go\\nNow'
    assert back["Menu/Neighbor"] == "Keep me untouched"


def test_paradox_quoted_comments_and_bare_cr():
    src = (
        "\ufeffl_english:\n"
        ' KEY_A:0 "Hello world" # comment with "quotes" inside\n'
        ' KEY_B:0 "He said "no"" # trailing "note"\n'
        ' NEIGHBOR:0 "Untouched"\n'
    ).encode("utf-8")
    fmt = formats.get("paradox_yml")
    entries = {e.key: e.text for e in fmt.read(src)}
    assert entries["KEY_A"] == "Hello world"
    assert entries["KEY_B"] == 'He said "no"'
    assert entries["NEIGHBOR"] == "Untouched"

    out = fmt.write(src, {"KEY_A": "Line 1\rLine 2"})
    decoded = out.decode("utf-8-sig")
    assert ' KEY_A:0 "Line 1\\nLine 2" # comment with "quotes" inside\n' in decoded
    assert ' KEY_B:0 "He said "no"" # trailing "note"\n' in decoded
    assert ' NEIGHBOR:0 "Untouched"\n' in decoded
    back = {e.key: e.text for e in fmt.read(out)}
    assert back["KEY_A"] == "Line 1\\nLine 2"
    assert back["KEY_B"] == 'He said "no"'
    assert back["NEIGHBOR"] == "Untouched"


def test_paradox_odd_quote_trailing_comments_and_unterminated():
    src = (
        "\ufeffl_english:\r\n"
        ' K_DROP:0 "Hello world" # don\'t forget "this\r\n'
        ' K_ENDQ:0 "Keep me" # note "\r\n'
        ' K_NOSPACE:0 "No space tag comment" #TODO\r\n'
        ' K_UNTERM:0 "Missing closing quote\r\n'
        ' NEIGHBOR:0 "Untouched"\r\n'
    ).encode("utf-8")
    fmt = formats.get("paradox_yml")
    entries = {e.key: e.text for e in fmt.read(src)}
    assert entries == {
        "K_DROP": "Hello world",
        "K_ENDQ": "Keep me",
        "K_NOSPACE": "No space tag comment",
        "NEIGHBOR": "Untouched",
    }

    out = fmt.write(src, {"K_DROP": "Γεια σου κόσμε", "K_ENDQ": "Κράτα με"})
    assert out.startswith(codecs.BOM_UTF8)
    decoded = out.decode("utf-8-sig")
    assert ' K_DROP:0 "Γεια σου κόσμε" # don\'t forget "this\r\n' in decoded
    assert ' K_ENDQ:0 "Κράτα με" # note "\r\n' in decoded
    assert ' K_NOSPACE:0 "No space tag comment" #TODO\r\n' in decoded
    assert ' K_UNTERM:0 "Missing closing quote\r\n' in decoded
    assert ' NEIGHBOR:0 "Untouched"\r\n' in decoded
    back = {e.key: e.text for e in fmt.read(out)}
    assert back == {
        "K_DROP": "Γεια σου κόσμε",
        "K_ENDQ": "Κράτα με",
        "K_NOSPACE": "No space tag comment",
        "NEIGHBOR": "Untouched",
    }


def test_renpy_bare_cr_escaped():
    src = 'label start:\n    e "Hello."\n    e "Untouched neighbor."\n'.encode("utf-8")
    fmt = formats.get("renpy")
    entries = fmt.read(src)
    assert [e.key for e in entries] == ["start:1", "start:2"]
    out = fmt.write(src, {"start:1": "Line 1\rLine 2"})
    assert b"\r" not in out
    back = {e.key: e.text for e in fmt.read(out)}
    assert back["start:1"] == "Line 1\nLine 2"
    assert back["start:2"] == "Untouched neighbor."


def test_renpy_preserves_escapes_and_detects_double_escaping(tmp_path):
    from localie.adapters.generic import GenericAdapter

    src = (
        'define e = Character("Eileen")\n'
        'label start:\n'
        '    e "Press \\[Enter\\] and \\{b\\}bold\\{/b\\} 100\\% \\u2605"\n'
        '    e "Path: C:\\\\Users\\\\Eileen\\\\ and \\\\[var] and \\\\\\"hi\\\\\\""\n'
        "    e 'It\\'s \\[ok\\] 50\\%'\n"
    ).encode("utf-8")
    fmt = formats.get("renpy")
    entries = {e.key: e.text for e in fmt.read(src)}
    assert entries["start:1"] == r"Press \[Enter\] and \{b\}bold\{/b\} 100\% \u2605"
    assert entries["start:2"] == 'Path: C:\\\\Users\\\\Eileen\\\\ and \\\\[var] and \\\\"hi\\\\"'
    assert entries["start:3"] == r"It's \[ok\] 50\%"

    # Placeholders protect Ren'Py backslash escapes
    pat = formats.protected_pattern(["renpy"])
    assert pat.findall(entries["start:1"]) == [r"\[", r"\]", r"\{", r"\}", r"\{", r"\}", r"\%", r"\u2605"]

    translated = {
        "start:1": r"Πάτα \[Enter\] και \{b\}έντονα\{/b\} 100\% \u2605",
        "start:2": 'Διαδρομή: C:\\\\Users\\\\Eileen\\\\ και \\\\[var] και \\\\"γεια\\\\"',
        "start:3": r"Είναι 'οκ' \[ok\] 50\%",
    }
    out = fmt.write(src, translated)
    fmt.validate(out)
    decoded = out.decode("utf-8")
    assert 'e "Πάτα \\[Enter\\] και \\{b\\}έντονα\\{/b\\} 100\\% \\u2605"' in decoded
    assert "\\\\[Enter\\\\]" not in decoded
    assert "\\\\{b\\\\}" not in decoded
    assert "100\\\\%" not in decoded
    assert "\\\\u2605" not in decoded
    assert 'e "Διαδρομή: C:\\\\Users\\\\Eileen\\\\ και \\\\[var] και \\\\\\"γεια\\\\\\""' in decoded
    assert "e 'Είναι \\'οκ\\' \\[ok\\] 50\\%'" in decoded
    assert {e.key: e.text for e in fmt.read(out)} == translated

    # Corrupted double-escaped literal reads back as a distinct value so roundtrip catches corruption
    corrupted = b'label start:\n    e "Press \\\\[Enter\\\\]"\n'
    clean = b'label start:\n    e "Press \\[Enter\\]"\n'
    assert fmt.read(corrupted)[0].text != fmt.read(clean)[0].text

    # GenericAdapter.write_resource() succeeds cleanly on valid escapes and rejects malformed ones
    (tmp_path / "script.rpy").write_bytes(src)
    res = {"id": "script.rpy", "format": "renpy", "original": "script.rpy", "options": {}}
    man = tmp_path / "manifest.json"
    man.write_text(json.dumps({"resources": [res]}), encoding="utf-8")
    adapter = GenericAdapter({"source_path": str(man)}, tmp_path)

    written, lost = adapter.write_resource(res, tmp_path, {f"script.rpy:{k}": v for k, v in translated.items()})
    assert lost == {}
    assert b"\\\\[Enter\\\\]" not in written
    assert 'Πάτα \\[Enter\\] και \\{b\\}έντονα\\{/b\\} 100\\% \\u2605'.encode("utf-8") in written

    # Dangling trailing backslash or truncated \u escape is rejected by roundtrip verification
    _, lost_bad = adapter.write_resource(res, tmp_path, {
        "script.rpy:start:1": "Bad trailing\\",
        "script.rpy:start:2": r"Bad \u12 escape",
        "script.rpy:start:3": r"Valid \[ok\]",
    })
    assert "script.rpy:start:1" in lost_bad
    assert "script.rpy:start:2" in lost_bad
    assert "script.rpy:start:3" not in lost_bad


def test_renpy_strips_inline_comments_and_preserves_quoted_hash():
    src = (
        'define e = Character("Eileen", color="#c8ffc8") # _("ignored_define")\n'
        'label start:\n'
        '    $ x = 1 # _("comment_str")\n'
        '    e "{color=#f00}Stop!{/color}" # note _("ignored_say")\n'
        '    e "Say \\"#not comment\\"" # trailing comment\n'
        '    return\n'
        'screen hud():\n'
        '    text "Day [day]" # _("ignored_screen_text")\n'
        '    action NullAction() # _("ignored_screen_action")\n'
        'init python:\n'
        '    x = 1 # _("ignored_python")\n'
        '    y = _("Real UI")\n'
    ).encode("utf-8")
    fmt = formats.get("renpy")
    entries = fmt.read(src)
    texts = [e.text for e in entries]
    assert texts == [
        "{color=#f00}Stop!{/color}",
        'Say "#not comment"',
        "Day [day]",
        "Real UI",
    ]
    assert all("ignored" not in t and "comment_str" not in t for t in texts)

    out = fmt.write(src, {
        "start:1": "{color=#f00}Στοπ!{/color}",
        "start:2": 'Πες "#όχι σχόλιο"',
        "start:3": "Μέρα [day]",
        "start:4": "Πραγματικό UI",
    })
    fmt.validate(out)
    decoded = out.decode("utf-8")
    assert 'define e = Character("Eileen", color="#c8ffc8") # _("ignored_define")\n' in decoded
    assert '    $ x = 1 # _("comment_str")\n' in decoded
    assert '    e "{color=#f00}Στοπ!{/color}" # note _("ignored_say")\n' in decoded
    assert '    e "Πες \\"#όχι σχόλιο\\"" # trailing comment\n' in decoded
    assert '    text "Μέρα [day]" # _("ignored_screen_text")\n' in decoded
    assert '    action NullAction() # _("ignored_screen_action")\n' in decoded
    assert '    x = 1 # _("ignored_python")\n' in decoded
    assert '    y = _("Πραγματικό UI")\n' in decoded


def test_renpy_validate_rejects_malformed_literals_and_accepts_valid():
    from localie.formats.base import FormatError

    fmt = formats.get("renpy")

    # Valid scripts pass validation
    fmt.validate(RENPY.encode("utf-8"))
    fmt.validate((
        'label start:\r\n'
        '    # don\'t fail on "unbalanced quotes in comments\r\n'
        '    e "Press \\[Enter\\] \\{b\\}ok\\{/b\\} 100\\% \\u2605"\r\n'
        '    e "Escaped backslash before u: \\\\u12"\r\n'
        '    e "Trailing escaped backslash \\\\"\r\n'
        '    e "Say \\"hi\\""\r\n'
        '    e "{color=#f00}Alert{/color}" # note\r\n'
        'init python:\r\n'
        '    doc = """multi-line\r\n    docstring"""\r\n'
        '    pat = r"\\u12"\r\n'
    ).encode("utf-8"))

    bad_cases = [
        b'label start:\n    e "Unclosed quote\n',
        b'label start:\n    e "Say "hi" for me."\n',
        b'label start:\n    e "Odd trailing backslash\\"\n',
        b'label start:\n    e "Three trailing backslashes\\\\\\"\n',
        b'label start:\n    e "Bare\rcarriage return"\n',
        b'label start:\n    e "Raw\nnewline"\n',
        b'label start:\n    e "Truncated \\u26 escape"\n',
        b'label start:\n    e "Invalid hex \\u260g"\n',
        b'label start:\n    e "EOF \\u"\n',
        b'init python:\n    s = """unterminated\n',
    ]
    for bad in bad_cases:
        with pytest.raises(FormatError):
            fmt.validate(bad)


def test_mo_plural_only_and_empty_msgstr_updates():
    mo = _mo([
        ("", "Content-Type: text/plain; charset=UTF-8\n"),
        ("%d apple\x00%d apples", ""),
        ("%d sword\x00%d swords", "%d Schwert\x00%d Schwerter"),
        ("Untouched", "Untouched"),
    ])
    fmt = formats.get("mo")

    # Plural-only update on an already-translated entry keeps its singular form
    out1 = fmt.write(mo, {"%d sword": {"other": "%d σπαθιά"}})
    assert out1 != mo
    back1 = {e.key: e for e in fmt.read(out1, {"view": "written"})}
    assert back1["%d sword"].text == "%d Schwert"
    assert back1["%d sword"].plural == "%d swords"
    assert back1["%d sword"].plural_forms == {"one": "%d Schwert", "other": "%d σπαθιά"}
    assert back1["Untouched"].text == "Untouched"

    # Untranslated empty-msgstr entry keeps both singular and plural translations
    out2 = fmt.write(mo, {"%d apple": {"one": "%d μήλο", "other": "%d μήλα"}})
    back2 = {e.key: e for e in fmt.read(out2, {"view": "written"})}
    assert back2["%d apple"].text == "%d μήλο"
    assert back2["%d apple"].plural_forms == {"one": "%d μήλο", "other": "%d μήλα"}
    assert back2["Untouched"].text == "Untouched"

    # Plural-only update on an untranslated empty-msgstr entry stores the plural
    out3 = fmt.write(mo, {"%d apple": {"other": "%d μήλα"}})
    back3 = {e.key: e for e in fmt.read(out3, {"view": "written"})}
    assert back3["%d apple"].text == "%d apple"
    assert back3["%d apple"].plural_forms == {"one": "", "other": "%d μήλα"}
    assert back3["Untouched"].text == "Untouched"


def test_base_decode_strict_and_utf16_detection():
    from localie.formats.base import FormatError, decode, with_newlines

    # Strict mode raises FormatError on invalid/truncated BOM-tagged bytes
    with pytest.raises(FormatError):
        decode(codecs.BOM_UTF8 + b"\xff\xfe")
    with pytest.raises(FormatError):
        decode(codecs.BOM_UTF16_LE + b"A\x00B")
    with pytest.raises(FormatError):
        decode(codecs.BOM_UTF16_LE + b"\x3d\xd8")

    # Lenient mode tolerates truncated prefixes for sniff(head)
    assert decode(codecs.BOM_UTF16_LE + "Hello".encode("utf-16-le")[:-1], lenient=True).text == "Hell"
    assert "\ufffd" in decode(codecs.BOM_UTF8 + b"Hi\xe2\x82", lenient=True).text
    assert formats.get("ini").sniff("Core.int", codecs.BOM_UTF16_LE + "[Menu]\nKey=Val\n".encode("utf-16-le")[:-1]) > 0.5
    assert formats.get("paradox_yml").sniff("foo_l_english.yml", codecs.BOM_UTF8 + b'l_english:\n A:0 "Hi\xe2\x82') > 0.5

    # BOM-less UTF-16LE and UTF-16BE (ASCII and non-ASCII)
    for enc in ("utf-16-le", "utf-16-be"):
        for sample in ("[Menu]\nKey=Value\n", "Key=Γεια σου κόσμε!\n", "Γεια"):
            doc = decode(sample.encode(enc))
            assert doc.encoding == enc
            assert doc.text == sample

    # Short / ASCII-only / cp1252 streams without BOM must not falsely trigger UTF-16
    assert decode(b"Test").encoding == "utf-8"
    assert decode(b"Hi").encoding == "utf-8"
    assert decode("Café".encode("cp1252")).encoding == "cp1252"

    # with_newlines normalizes bare CR
    assert with_newlines("a\rb\r\nc", "\r\n") == "a\r\nb\r\nc"
    assert with_newlines("a\rb\r\nc", "\n") == "a\nb\nc"


def test_xml_self_closing_cells_and_xliff_targets_and_bare_lt():
    fmt = formats.get("xml_table")

    # 1. Self-closing <Cell/> and <Data ss:Type="String"/> expansion in XML rows
    kcd_empty = (
        '<Table xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">\r\n'
        '<Row><Cell>k1</Cell><Cell>Hello</Cell><Cell/></Row>\r\n'
        '<Row><Cell>k2</Cell><Cell>World</Cell><Cell ss:StyleID="s1" /></Row>\r\n'
        '<Row><Cell>k3</Cell><Cell>Keep</Cell><Cell>Untouched</Cell></Row>\r\n'
        '</Table>\r\n'
    ).encode("utf-8")
    opts = {**fmt.detect(kcd_empty, "text_ui.xml"), "text_cell": 1, "write_cell": 2}
    out = fmt.write(kcd_empty, {"k1": "Bonjour", "k2": "Monde"}, opts)
    fmt.validate(out, opts)
    out_str = out.decode("utf-8")
    assert "<Cell>Bonjour</Cell>" in out_str
    assert '<Cell ss:StyleID="s1">Monde</Cell>' in out_str
    assert "<Cell>Untouched</Cell>" in out_str
    assert out_str.count("\r\n") == out_str.count("\n")
    back = {e.key: e.text for e in fmt.read(out, {**opts, "view": "written"})}
    assert back == {"k1": "Bonjour", "k2": "Monde", "k3": "Untouched"}

    # Excel-2003 XML <Cell><Data ss:Type="String"/></Cell>
    excel_empty = (
        '<Workbook xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet"><Worksheet><Table>'
        '<Row><Cell><Data ss:Type="String">k1</Data></Cell>'
        '<Cell><Data ss:Type="String">Hello</Data></Cell>'
        '<Cell><Data ss:Type="String"/></Cell></Row>'
        '</Table></Worksheet></Workbook>'
    ).encode("utf-8")
    opts_ex = {**fmt.detect(excel_empty, "sheet.xml"), "text_cell": 1, "write_cell": 2}
    out_ex = fmt.write(excel_empty, {"k1": "Bonjour"}, opts_ex)
    fmt.validate(out_ex, opts_ex)
    assert b'<Data ss:Type="String">Bonjour</Data>' in out_ex
    back_ex = {e.key: e.text for e in fmt.read(out_ex, {**opts_ex, "view": "written"})}
    assert back_ex == {"k1": "Bonjour"}

    # 2. Self-closing XLIFF targets keep attributes and namespace prefixes
    xliff_self = (
        '<x:xliff xmlns:x="urn:oasis:names:tc:xliff:document:1.2" version="1.2">'
        '<x:file source-language="en"><x:body>'
        '<x:trans-unit id="u1"><x:source>Hello</x:source>'
        '<target state="needs-translation"/></x:trans-unit>'
        '<x:trans-unit id="u2"><x:source>World</x:source>'
        '<x:target xml:lang="fr" state="new" /></x:trans-unit>'
        '</x:body></x:file></x:xliff>'
    ).encode("utf-8")
    opts_xl = fmt.detect(xliff_self, "game.xlf")
    out_xl = fmt.write(xliff_self, {"u1": "Bonjour", "u2": "Monde"}, opts_xl)
    fmt.validate(out_xl, opts_xl)
    out_xl_str = out_xl.decode("utf-8")
    assert '<target state="needs-translation">Bonjour</target>' in out_xl_str
    assert '<x:target xml:lang="fr" state="new">Monde</x:target>' in out_xl_str
    back_xl = {e.key: e.text for e in fmt.read(out_xl, {**opts_xl, "view": "written"})}
    assert back_xl == {"u1": "Bonjour", "u2": "Monde"}

    # 3. Bare '<' in raw inline-tag XML (Android and XLIFF)
    android_raw = (
        b'<resources>\n'
        b'  <string name="score"><b>Score</b>: 10</string>\n'
        b'  <string name="keep">Untouched</string>\n'
        b'</resources>\n'
    )
    opts_a = fmt.detect(android_raw, "strings.xml")
    out_a = fmt.write(android_raw, {"score": "<b>Score</b> < 10 & <![CDATA[x < y]]>"}, opts_a)
    fmt.validate(out_a, opts_a)
    out_a_str = out_a.decode("utf-8")
    assert "<b>Score</b> &lt; 10 &amp; <![CDATA[x < y]]>" in out_a_str
    assert '<string name="keep">Untouched</string>' in out_a_str
    root_a = ET.fromstring(out_a)
    assert "".join(root_a.find("string").itertext()) == "Score < 10 & x < y"

    xliff_raw = (
        b'<xliff version="1.2"><file source-language="en"><body>'
        b'<trans-unit id="r1"><source><b>HP</b></source><target state="needs-translation"/></trans-unit>'
        b'</body></file></xliff>'
    )
    opts_xr = fmt.detect(xliff_raw, "raw.xlf")
    out_xr = fmt.write(xliff_raw, {"r1": "<b>HP</b> < 50"}, opts_xr)
    fmt.validate(out_xr, opts_xr)
    assert b'<target state="needs-translation"><b>HP</b> &lt; 50</target>' in out_xr
def test_base_decode_utf16_preserves_bom_and_endianness():
    from localie.formats.base import decode, encode

    for bom, expected_enc in ((codecs.BOM_UTF16_BE, "utf-16-be"), (codecs.BOM_UTF16_LE, "utf-16-le")):
        sample = "Hello Γεια!"
        raw = bom + sample.encode(expected_enc)
        doc = decode(raw, encoding="utf-16")
        assert doc.bom == bom
        assert doc.encoding == expected_enc
        assert doc.text == sample
        out, used = encode(doc, "World Κόσμε!")
        assert used == expected_enc
        assert out == bom + "World Κόσμε!".encode(expected_enc)


def test_paradox_inner_quotes_before_hash_formatting_tags():
    src = (
        "\ufeffl_english:\n"
        ' TAG_ONLY:0 "He said "hello" #bold world#!"\n'
        ' TAG_AND_COMMENT:0 "He said "hello" #bold world#!" # trailing comment\n'
        ' TAG_AND_QUOTED_COMMENT:0 "He said "hello" #bold "quoted"#!" # note "ok"\n'
        ' NEIGHBOR:0 "Untouched"\n'
    ).encode("utf-8")
    entries, out, opts = roundtrip("paradox_yml", "tags_l_english.yml", src)
    assert opts["language"] == "en"
    assert out.startswith(codecs.BOM_UTF8)
    by = {e.key: e.text for e in entries}
    assert by["TAG_ONLY"] == 'He said "hello" #bold world#!'
    assert by["TAG_AND_COMMENT"] == 'He said "hello" #bold world#!'
    assert by["TAG_AND_QUOTED_COMMENT"] == 'He said "hello" #bold "quoted"#!'
    assert by["NEIGHBOR"] == "Untouched"
    decoded = out.decode("utf-8-sig")
    assert ' TAG_AND_COMMENT:0 "Ελ He said "hello" #bold world#!" # trailing comment\n' in decoded
    assert ' TAG_AND_QUOTED_COMMENT:0 "Ελ He said "hello" #bold "quoted"#!" # note "ok"\n' in decoded


def test_paradox_inner_quotes_hash_tags_even_and_odd_trailing_quotes():
    src = (
        "\ufeffl_english:\n"
        ' K_FMT_E:0 "He said "hi" #E "again"#!"\n'
        ' K_FMT_BOLD:0 "Say "yes" #bold "now"#! to proceed"\n'
        ' K_CMT_ODD:0 "He said "hi" #bold world#!" # don\'t "break\n'
        ' K_CMT_ODD_ENDQ:0 "He said "hi" #E "again"#!" # note "\n'
        ' NEIGHBOR:0 "Untouched"\n'
    ).encode("utf-8")
    fmt = formats.get("paradox_yml")
    by = {e.key: e.text for e in fmt.read(src)}
    assert by == {
        "K_FMT_E": 'He said "hi" #E "again"#!',
        "K_FMT_BOLD": 'Say "yes" #bold "now"#! to proceed',
        "K_CMT_ODD": 'He said "hi" #bold world#!',
        "K_CMT_ODD_ENDQ": 'He said "hi" #E "again"#!',
        "NEIGHBOR": "Untouched",
    }

    updates = {
        "K_FMT_E": 'Είπε "γεια" #E "ξανά"#!',
        "K_FMT_BOLD": 'Πες "ναι" #bold "τώρα"#! για συνέχεια',
        "K_CMT_ODD": 'Είπε "γεια" #bold κόσμε#!',
        "K_CMT_ODD_ENDQ": 'Είπε "γεια" #E "πάλι"#!',
    }
    out = fmt.write(src, updates)
    assert out.startswith(codecs.BOM_UTF8)
    decoded = out.decode("utf-8-sig")
    expected = (
        "l_english:\n"
        ' K_FMT_E:0 "Είπε "γεια" #E "ξανά"#!"\n'
        ' K_FMT_BOLD:0 "Πες "ναι" #bold "τώρα"#! για συνέχεια"\n'
        ' K_CMT_ODD:0 "Είπε "γεια" #bold κόσμε#!" # don\'t "break\n'
        ' K_CMT_ODD_ENDQ:0 "Είπε "γεια" #E "πάλι"#!" # note "\n'
        ' NEIGHBOR:0 "Untouched"\n'
    )
    assert decoded == expected
    back = {e.key: e.text for e in fmt.read(out)}
    assert back == {**updates, "NEIGHBOR": "Untouched"}


def test_bethesda_utf8_past_offset_200():
    def _utf8_strings(entries, lengthed):
        body, directory = b"", []
        for sid, text in entries:
            raw = text.encode("utf-8")
            directory.append((sid, len(body)))
            body += (struct.pack("<I", len(raw) + 1) if lengthed else b"") + raw + b"\x00"
        return struct.pack("<2I", len(entries), len(body)) + b"".join(struct.pack("<2I", *d) for d in directory) + body

    long_utf8 = ("A" * 250) + " — Café — Ελληνικά"
    for ext, lengthed in (("Skyrim_English.STRINGS", False), ("Skyrim_English.DLSTRINGS", True)):
        data = _utf8_strings([(1, "Short ASCII"), (2, long_utf8)], lengthed=lengthed)
        entries, _, opts = roundtrip("bethesda_strings", ext, data)
        assert opts["encoding"] == "utf-8"
        assert {e.key: e.text for e in entries}["00000002"] == long_utf8


def test_po_write_updates_charset_header_on_utf8_fallback():
    po_src = (
        'msgid ""\n'
        'msgstr ""\n'
        '"Language: fr\\n"\n'
        '"Content-Type: text/plain; charset=ISO-8859-1\\n"\n\n'
        'msgid "Café"\n'
        'msgstr ""\n\n'
        'msgid "Start"\n'
        'msgstr ""\n'
    ).encode("cp1252")
    fmt = formats.get("po")

    # No-op returns exact bytes
    assert fmt.write(po_src, {}) == po_src

    # Legacy-compatible translation stays cp1252 and keeps ISO-8859-1 header
    out_legacy = fmt.write(po_src, {"Start": "Début"})
    assert b"charset=ISO-8859-1" in out_legacy
    assert "Début".encode("cp1252") in out_legacy

    # Translation requiring UTF-8 fallback updates header charset to UTF-8
    out_utf8 = fmt.write(po_src, {"Start": "Έναρξη"})
    decoded = out_utf8.decode("utf-8")
    assert "charset=UTF-8" in decoded
    assert "charset=ISO-8859-1" not in decoded
    back = {e.key: e.text for e in fmt.read(out_utf8, {"view": "written"})}
    assert back["Start"] == "Έναρξη"
    assert back["Café"] == "Café"


def test_ini_roundtrips_quoted_inner_quotes_and_plain_outer_quotes():
    src = (
        "[Menu]\n"
        'Title="Main \\"Menu\\" \\\\ Home"\n'
        "Plain=Start game\n"
        "Neighbor=Keep untouched\n"
    ).encode("utf-8")
    fmt = formats.get("ini")
    opts = fmt.detect(src, "Core.int")
    assert fmt.write(src, {}, opts) == src

    entries = {e.key: e.text for e in fmt.read(src, opts)}
    assert entries["Menu/Title"] == 'Main "Menu" \\ Home'
    assert entries["Menu/Plain"] == "Start game"

    wanted_title = 'Κάτι "πήγε" \\ καλά\\'
    wanted_plain = '"Ελ Start game"'
    out = fmt.write(src, {"Menu/Title": wanted_title, "Menu/Plain": wanted_plain}, opts)
    back = {e.key: e.text for e in fmt.read(out, opts)}
    assert back["Menu/Title"] == wanted_title
    assert back["Menu/Plain"] == wanted_plain
    assert back["Menu/Neighbor"] == "Keep untouched"


def test_csv_unquoted_tsv_rejects_raw_delimiters_and_newlines():
    from localie.formats.base import FormatError

    tsv = 'id\ttext\nl1\t"Hello," he said.\nl2\tFine\n'.encode("utf-8")
    fmt = formats.get("csv")
    opts = fmt.detect(tsv, "dialog.tsv")
    assert opts["quoting"] is False
    assert fmt.write(tsv, {}, opts) == tsv

    # Unquoted dialogue with quotes still round-trips cleanly
    out = fmt.write(tsv, {"l1": '"Γεια," είπε.'}, opts)
    assert {e.key: e.text for e in fmt.read(out, opts)}["l1"] == '"Γεια," είπε.'

    # Raw tab, LF, or CR in unquoted TSV must raise FormatError instead of substituting spaces
    for bad in ("Col1\tCol2", "Line 1\nLine 2", "Line 1\rLine 2"):
        with pytest.raises(FormatError):
            fmt.write(tsv, {"l1": bad}, opts)
def test_csv_sniff_delimiter_quote_aware_and_multiline():
    from localie.formats import csvtable

    # Comma-separated CSV whose quoted cells contain semicolons, commas, escaped quotes, and newlines
    tricky_csv = (
        'uid,source,target,status,note\n'
        'h1,"Hello, world; a; b; c","Γεια, κόσμε; α; β; γ",translated,"Line 1; with ""quotes""\nLine 2; more; semicolons"\n'
        'h2,"Second; row; with; semicolons","Δεύτερη; γραμμή; με; ελληνικά",translated,"Note; 1; 2; 3"\n'
        'h3,"Third; row; a; b","Τρίτη; γραμμή; α; β",translated,"End; note"\n'
    )
    assert csvtable.sniff_delimiter(tricky_csv, "csv") == ","

    # Semicolon-separated CSV whose quoted cells contain commas and newlines
    semi_csv = (
        'ID;English;French\n'
        'k1;"Hello, world, friend\nSecond, line";"Bonjour, monde, ami\nDeuxième, ligne"\n'
        'k2;"One, two, three";"Un, deux, trois"\n'
    )
    assert csvtable.sniff_delimiter(semi_csv, "csv") == ";"

    # Truncated buffer ending inside an unclosed quoted field still detects delimiter from complete rows
    truncated = tricky_csv + 'h4,"Unclosed; quoted; cell\nstill inside'
    assert csvtable.sniff_delimiter(truncated, "csv") == ","

    # Unquoted dialogue starting with a quote in a tab-delimited .txt file still detects tab
    unquoted_tab = 'l1\t"Hello, world\nl2\tGoodbye\n'
    assert csvtable.sniff_delimiter(unquoted_tab, "txt") == "\t"


