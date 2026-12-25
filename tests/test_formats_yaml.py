"""Tests for generic YAML localization format."""
from __future__ import annotations

import pytest

from localie.formats.base import FormatError
from localie.formats.yamlfile import YamlFormat

SAMPLE_YAML = """# main menu
en:
  menu:
    start: Start game
    quit: "Quit to \\"desktop\\""
    hint: 'It''s dangerous'
  intro: |
    First line.
    Second line.
  tips:
    - Press {key} to jump
    - "Hold %s to run"
  count: 3
  enabled: true
"""


def tr(text: str) -> str:
    """A stand-in translation: Greek letters in front, line breaks kept."""
    return "\n".join("Ελ " + line if line.strip() else line for line in text.split("\n"))


def test_yaml_read_sample():
    fmt = YamlFormat()
    data = SAMPLE_YAML.encode("utf-8")
    entries = fmt.read(data)

    keys = [e.key for e in entries]
    assert keys == [
        "en.menu.start",
        "en.menu.quit",
        "en.menu.hint",
        "en.intro",
        "en.tips.0",
        "en.tips.1",
    ]

    by_key = {e.key: e for e in entries}
    assert by_key["en.menu.start"].text == "Start game"
    assert by_key["en.menu.quit"].text == 'Quit to "desktop"'
    assert by_key["en.menu.hint"].text == "It's dangerous"
    assert by_key["en.intro"].text == "First line.\nSecond line.\n"
    assert by_key["en.tips.0"].text == "Press {key} to jump"
    assert by_key["en.tips.1"].text == "Hold %s to run"

    assert by_key["en.menu.start"].note == "en.menu.start"


def test_yaml_roundtrip_all():
    fmt = YamlFormat()
    data = SAMPLE_YAML.encode("utf-8")
    entries = fmt.read(data)

    assert fmt.write(data, {}) == data

    texts = {e.key: tr(e.text) for e in entries}
    out = fmt.write(data, texts)

    # Verify comments and non-text entries are unchanged
    out_text = out.decode("utf-8")
    assert "# main menu" in out_text
    assert "count: 3" in out_text
    assert "enabled: true" in out_text

    back_entries = fmt.read(out)
    back = {e.key: e.text for e in back_entries}
    for k, t in texts.items():
        assert back[k] == t, (k, back.get(k), t)


def test_yaml_style_decisions():
    fmt = YamlFormat()
    data = SAMPLE_YAML.encode("utf-8")

    # 1. plain -> needs quotes because of ': '
    out = fmt.write(data, {"en.menu.start": "Start: Now"}).decode("utf-8")
    assert 'start: "Start: Now"' in out
    read_back = {e.key: e.text for e in fmt.read(out.encode("utf-8"))}
    assert read_back["en.menu.start"] == "Start: Now"

    # 2. single-quoted with an apostrophe
    out = fmt.write(data, {"en.menu.hint": "It's really safe"}).decode("utf-8")
    assert "hint: 'It''s really safe'" in out
    read_back = {e.key: e.text for e in fmt.read(out.encode("utf-8"))}
    assert read_back["en.menu.hint"] == "It's really safe"

    # 3. multi-line translation into a plain scalar
    out = fmt.write(data, {"en.menu.start": "First line\nSecond line"}).decode("utf-8")
    assert 'start: "First line\\nSecond line"' in out
    read_back = {e.key: e.text for e in fmt.read(out.encode("utf-8"))}
    assert read_back["en.menu.start"] == "First line\nSecond line"

    # 4. one-line translation into a block scalar
    out = fmt.write(data, {"en.intro": "A single line intro."}).decode("utf-8")
    assert 'intro: "A single line intro."' in out
    read_back = {e.key: e.text for e in fmt.read(out.encode("utf-8"))}
    assert read_back["en.intro"] == "A single line intro."

    # 5. Greek text in a UTF-8 file (plain stays plain)
    out = fmt.write(data, {"en.menu.start": "Έναρξη"}).decode("utf-8")
    assert "start: Έναρξη" in out
    read_back = {e.key: e.text for e in fmt.read(out.encode("utf-8"))}
    assert read_back["en.menu.start"] == "Έναρξη"


def test_yaml_crlf_preservation():
    fmt = YamlFormat()
    crlf_yaml = SAMPLE_YAML.replace("\n", "\r\n").encode("utf-8")
    assert b"\r\n" in crlf_yaml

    entries = fmt.read(crlf_yaml)
    texts = {e.key: tr(e.text) for e in entries}
    out = fmt.write(crlf_yaml, texts)

    assert b"\r\n" in out
    # Ensure no bare \n without \r
    assert out.count(b"\n") == out.count(b"\r\n")

    back = {e.key: e.text for e in fmt.read(out)}
    for k, t in texts.items():
        assert back[k] == t


def test_yaml_empty_dict_returns_input_bytes():
    fmt = YamlFormat()
    data = SAMPLE_YAML.encode("utf-8")
    assert fmt.write(data, {}) == data

    crlf_data = SAMPLE_YAML.replace("\n", "\r\n").encode("utf-8")
    assert fmt.write(crlf_data, {}) == crlf_data


def test_yaml_folded_block_scalar():
    yaml = pytest.importorskip("yaml")
    fmt = YamlFormat()
    src = (
        "en:\n"
        "  folded: >\n"
        "    First line of folded.\n"
        "    Second line of folded.\n"
        "  plain: hello\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    by_key = {e.key: e.text for e in entries}
    assert by_key["en.folded"] == "First line of folded. Second line of folded.\n"
    assert by_key["en.folded"] == yaml.safe_load(src)["en"]["folded"]

    # Write multi-paragraph translation back into folded block scalar
    trans = {"en.folded": "Greek line 1\nGreek line 2\n"}
    out = fmt.write(src, trans).decode("utf-8")
    assert "folded: >\n    Greek line 1\n\n    Greek line 2" in out
    assert yaml.safe_load(out)["en"]["folded"] == "Greek line 1\nGreek line 2\n"
    back = {e.key: e.text for e in fmt.read(out.encode("utf-8"))}
    assert back["en.folded"] == "Greek line 1\nGreek line 2\n"


def test_yaml_sniff():
    fmt = YamlFormat()

    # Paradox file sniffs 0
    paradox_sample = b'l_english:\n GAME_TITLE:0 "Hearts of Iron IV"\n'
    assert fmt.sniff("localisation/hoi4_l_english.yml", paradox_sample) == 0.0

    paradox_line = b'KEY:0 "Some Paradox text"\n'
    assert fmt.sniff("test.yaml", paradox_line) == 0.0

    # Non-yaml extension sniffs 0
    assert fmt.sniff("strings.json", SAMPLE_YAML.encode("utf-8")) == 0.0
    assert fmt.sniff("strings.txt", SAMPLE_YAML.encode("utf-8")) == 0.0

    # Standard YAML with >= 3 letter lines sniffs 0.5
    assert fmt.sniff("strings.yml", SAMPLE_YAML.encode("utf-8")) == 0.5
    assert fmt.sniff("strings.yaml", SAMPLE_YAML.encode("utf-8")) == 0.5

    # Short YAML with < 3 letter lines sniffs 0.2
    short_yaml = b"count: 3\nenabled: true\n"
    assert fmt.sniff("test.yml", short_yaml) == 0.2


def test_yaml_detect():
    fmt = YamlFormat()

    # Single top-level key matching a language
    data_en = SAMPLE_YAML.encode("utf-8")
    assert fmt.detect(data_en, "sample.yml") == {"language": "en"}

    data_en_us = b"en-US:\n  title: Title\n"
    assert fmt.detect(data_en_us, "sample.yml") == {"language": "en"}

    data_english = b"english:\n  title: Title\n"
    assert fmt.detect(data_english, "sample.yml") == {"language": "en"}

    # Single top-level key that is NOT a language
    data_menu = b"menu:\n  start: Start\n"
    assert fmt.detect(data_menu, "sample.yml") == {}

    # Multiple top-level keys
    data_multi = b"en:\n  start: Start\nfr:\n  start: Debut\n"
    assert fmt.detect(data_multi, "sample.yml") == {}


def test_yaml_tabs_raise_format_error():
    fmt = YamlFormat()
    bad_yaml = "en:\n\tmenu:\n\t\tstart: Start\n".encode("utf-8")
    with pytest.raises(FormatError):
        fmt.read(bad_yaml)


def test_yaml_sequence_with_mappings():
    fmt = YamlFormat()
    src = (
        "items:\n"
        "  - id: 1\n"
        "    name: Sword\n"
        "    desc: \"A sharp blade\"\n"
        "  - id: 2\n"
        "    name: Shield\n"
        "    desc: 'A sturdy shield'\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    keys = [e.key for e in entries]
    assert keys == ["items.0.name", "items.0.desc", "items.1.name", "items.1.desc"]

    texts = {
        "items.0.name": "Σπαθί",
        "items.0.desc": "Μια κοφτερή λεπίδα",
        "items.1.name": "Ασπίδα",
        "items.1.desc": "Μια στιβαρή ασπίδα",
    }
    out = fmt.write(src, texts)
    back = {e.key: e.text for e in fmt.read(out)}
    assert back == texts


def test_yaml_keys_with_dots_and_uniqueness():
    fmt = YamlFormat()
    src = (
        "en:\n"
        "  ui.start: Start\n"
        "  ui.start: Start again\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    assert [e.key for e in entries] == ["en.ui.start", "en.ui.start#2"]


def test_yaml_placeholders_and_markup():
    fmt = YamlFormat()
    assert len(fmt.placeholders) == 4
    assert r"%\{[A-Za-z0-9_]+\}" in fmt.placeholders
    assert fmt.markup_help


def test_yaml_plain_scalar_trailing_colon_and_tabs():
    yaml = pytest.importorskip("yaml")
    fmt = YamlFormat()
    src = (
        "en:\n"
        "  warn: Warning\n"
        "  cols: Column one\n"
    ).encode("utf-8")

    trans = {
        "en.warn": "Warning:",
        "en.cols": "Col1\tCol2",
    }
    out = fmt.write(src, trans)
    out_text = out.decode("utf-8")
    assert 'warn: "Warning:"' in out_text
    assert 'cols: "Col1\\tCol2"' in out_text

    parsed = yaml.safe_load(out)
    assert parsed == {"en": {"warn": "Warning:", "cols": "Col1\tCol2"}}
    back = {e.key: e.text for e in fmt.read(out)}
    assert back == trans


def test_yaml_bare_dash_or_plus_not_block_indicator():
    yaml = pytest.importorskip("yaml")
    fmt = YamlFormat()
    src = (
        "en:\n"
        "  plus: +\n"
        "  next: Hello\n"
    ).encode("utf-8")

    parsed = yaml.safe_load(src)
    entries = {e.key: e.text for e in fmt.read(src)}
    assert entries["en.plus"] == parsed["en"]["plus"] == "+"
    assert entries["en.next"] == parsed["en"]["next"] == "Hello"

    # Bare '-' followed by newline is invalid YAML (sequence indicator not allowed after mapping key)
    dash_src = (
        "en:\n"
        "  dash: -\n"
        "    not_a_block\n"
    ).encode("utf-8")
    with pytest.raises(FormatError):
        fmt.read(dash_src)


def test_yaml_block_chomping_indentation_and_fallbacks():
    yaml = pytest.importorskip("yaml")
    fmt = YamlFormat()
    src = (
        "en:\n"
        "  lit_clip: |\n"
        "    Line 1\n"
        "    Line 2\n"
        "  lit_strip: |-\n"
        "    Line 1\n"
        "    Line 2\n"
        "  lit_keep: |+\n"
        "    Line 1\n"
        "    Line 2\n"
        "\n"
        "  fold_clip: >\n"
        "    Para 1\n"
        "\n"
        "    Para 2\n"
        "  fold_strip: >-\n"
        "    Para 1\n"
        "\n"
        "    Para 2\n"
        "  fold_keep: >+\n"
        "    Para 1\n"
        "\n"
        "    Para 2\n"
        "\n"
        "  after: Done\n"
    ).encode("utf-8")

    # Reading must match PyYAML across all chomping modes
    parsed_src = yaml.safe_load(src)["en"]
    read_src = {e.key.split(".", 1)[1]: e.text for e in fmt.read(src)}
    assert read_src == parsed_src

    # Rewrite with leading spaces in literal blocks, paragraph breaks in folded blocks, and chomping preserved
    trans = {
        "en.lit_clip": "  Indented first\nNormal second\n",
        "en.lit_strip": "  Indented strip\nSecond line",
        "en.lit_keep": "Keep 1\nKeep 2\n\n",
        "en.fold_clip": "New para 1\nNew para 2\n\nNew para 3\n",
        "en.fold_strip": "Strip para 1\nStrip para 2",
        "en.fold_keep": "Keep para 1\nKeep para 2\n\n",
    }
    out = fmt.write(src, trans)
    out_text = out.decode("utf-8")
    assert "lit_clip: |2\n      Indented first\n    Normal second" in out_text
    assert "lit_strip: |-2\n      Indented strip\n    Second line" in out_text
    assert "fold_clip: >\n    New para 1\n\n    New para 2\n\n\n    New para 3" in out_text
    assert "fold_strip: >-\n    Strip para 1\n\n    Strip para 2" in out_text

    parsed_out = yaml.safe_load(out)["en"]
    read_out = {e.key.split(".", 1)[1]: e.text for e in fmt.read(out)}
    assert parsed_out == read_out
    for full_key, expected in trans.items():
        short_key = full_key.split(".", 1)[1]
        assert parsed_out[short_key] == expected
    assert parsed_out["after"] == "Done"

    # Fallbacks to double-quoted when trailing-newline pattern or control chars cannot be represented
    fallback_trans = {
        "en.lit_clip": "No trailing newline\nLine 2",
        "en.lit_strip": "Has trailing newline\n",
        "en.lit_keep": "Control \x07 char\nLine 2\n",
        "en.fold_clip": "  More indented\nSecond\n",
    }
    out_fb = fmt.write(src, fallback_trans)
    parsed_fb = yaml.safe_load(out_fb)["en"]
    read_fb = {e.key.split(".", 1)[1]: e.text for e in fmt.read(out_fb)}
    assert parsed_fb == read_fb
    for full_key, expected in fallback_trans.items():
        short_key = full_key.split(".", 1)[1]
        assert parsed_fb[short_key] == expected


def test_yaml_control_chars_in_single_and_plain_scalars():
    fmt = YamlFormat()
    src = (
        "en:\n"
        "  plain_key: Hello\n"
        "  single_key: 'World'\n"
        "  keep: Untouched\n"
    ).encode("utf-8")

    trans = {
        "en.plain_key": "Bell \x07 here",
        "en.single_key": "Bell \x07 and NEL \x85",
    }
    out = fmt.write(src, trans)
    fmt.validate(out)
    out_text = out.decode("utf-8")
    assert 'plain_key: "Bell \\x07 here"' in out_text
    assert 'single_key: "Bell \\x07 and NEL \\x85"' in out_text
    assert "keep: Untouched\n" in out_text

    back = {e.key: e.text for e in fmt.read(out)}
    assert back == {**trans, "en.keep": "Untouched"}

    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml is not None:
        parsed = yaml.safe_load(out)
        assert parsed == {"en": {"plain_key": trans["en.plain_key"], "single_key": trans["en.single_key"], "keep": "Untouched"}}


def test_yaml_11_implicit_non_string_scalars_quoted():
    fmt = YamlFormat()
    src = (
        "en:\n"
        "  d1: placeholder\n"
        "  d2: placeholder\n"
        "  sexag: placeholder\n"
        "  b_y: placeholder\n"
        "  b_n: placeholder\n"
        "  octal: placeholder\n"
        "  under: placeholder\n"
        "  normal: placeholder\n"
    ).encode("utf-8")

    trans = {
        "en.d1": "2026-01-01",
        "en.d2": "2026-01-01T12:34:56Z",
        "en.sexag": "12:34",
        "en.b_y": "y",
        "en.b_n": "N",
        "en.octal": "0123",
        "en.under": "1_000",
        "en.normal": "Plain text",
    }
    out = fmt.write(src, trans)
    fmt.validate(out)
    out_text = out.decode("utf-8")
    assert 'd1: "2026-01-01"' in out_text
    assert 'd2: "2026-01-01T12:34:56Z"' in out_text
    assert 'sexag: "12:34"' in out_text
    assert 'b_y: "y"' in out_text
    assert 'b_n: "N"' in out_text
    assert 'octal: "0123"' in out_text
    assert 'under: "1_000"' in out_text
    assert "normal: Plain text\n" in out_text

    back = {e.key: e.text for e in fmt.read(out)}
    assert back == trans

    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml is not None:
        parsed = yaml.safe_load(out)["en"]
        for short_key, expected in (
            ("d1", "2026-01-01"),
            ("d2", "2026-01-01T12:34:56Z"),
            ("sexag", "12:34"),
            ("b_y", "y"),
            ("b_n", "N"),
            ("octal", "0123"),
            ("under", "1_000"),
            ("normal", "Plain text"),
        ):
            assert isinstance(parsed[short_key], str)
            assert parsed[short_key] == expected


def test_yaml_sequence_item_nested_mapping_keys():
    fmt = YamlFormat()
    src = (
        "items:\n"
        "  - a:\n"
        "      x: First\n"
        "      y: Second\n"
        "    b:\n"
        "      x: Sibling\n"
        "  - nested_seq:\n"
        "    - One\n"
        "    - Two\n"
        "    after: Three\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    by_key = {e.key: e.text for e in entries}
    assert by_key == {
        "items.0.a.x": "First",
        "items.0.a.y": "Second",
        "items.0.b.x": "Sibling",
        "items.1.nested_seq.0": "One",
        "items.1.nested_seq.1": "Two",
        "items.1.after": "Three",
    }

    trans = {
        "items.0.a.x": "Πρώτο",
        "items.0.b.x": "Αδελφό",
        "items.1.nested_seq.0": "Ένα",
        "items.1.after": "Τρία",
    }
    out = fmt.write(src, trans)
    fmt.validate(out)
    back = {e.key: e.text for e in fmt.read(out)}
    assert back == {
        "items.0.a.x": "Πρώτο",
        "items.0.a.y": "Second",
        "items.0.b.x": "Αδελφό",
        "items.1.nested_seq.0": "Ένα",
        "items.1.nested_seq.1": "Two",
        "items.1.after": "Τρία",
    }

    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml is not None:
        parsed = yaml.safe_load(out)
        assert parsed == {
            "items": [
                {"a": {"x": "Πρώτο", "y": "Second"}, "b": {"x": "Αδελφό"}},
                {"nested_seq": ["Ένα", "Two"], "after": "Τρία"},
            ]
        }


def test_yaml_multiline_plain_scalars():
    try:
        import yaml
    except ImportError:
        yaml = None
    fmt = YamlFormat()
    src = (
        "# header comment\n"
        "en:\n"
        "  desc: First line of description\n"
        "    second line of description\n"
        "\n"
        "    second paragraph here\n"
        "  # keep this comment\n"
        "  short: One line\n"
        "    continued with comment # trailing note\n"
        "  tips:\n"
        "    - Press space to jump\n"
        "      over obstacles\n"
        "    - Keep moving\n"
        "  after: Untouched\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    by_key = {e.key: e.text for e in entries}

    assert by_key["en.desc"] == (
        "First line of description second line of description\nsecond paragraph here"
    )
    assert by_key["en.short"] == "One line continued with comment"
    assert by_key["en.tips.0"] == "Press space to jump over obstacles"
    assert by_key["en.tips.1"] == "Keep moving"
    assert by_key["en.after"] == "Untouched"
    if yaml is not None:
        parsed_src = yaml.safe_load(src)
        assert by_key["en.desc"] == parsed_src["en"]["desc"]
        assert by_key["en.short"] == parsed_src["en"]["short"]
        assert by_key["en.tips.0"] == parsed_src["en"]["tips"][0]
        assert by_key["en.tips.1"] == parsed_src["en"]["tips"][1]

    # Write both plain and colon-containing translations; no orphaned source lines may remain
    trans = {
        "en.desc": "Περιγραφή: νέα έκδοση",
        "en.short": "Σύντομο κείμενο",
        "en.tips.0": "Πάτα space: άλμα",
    }
    out = fmt.write(src, trans)
    fmt.validate(out)
    out_text = out.decode("utf-8")

    assert "second line of description" not in out_text
    assert "second paragraph here" not in out_text
    assert "continued with comment" not in out_text
    assert "over obstacles" not in out_text
    assert "# header comment" in out_text
    assert "# keep this comment" in out_text
    assert "# trailing note" in out_text

    if yaml is not None:
        parsed_out = yaml.safe_load(out)
        assert parsed_out["en"]["desc"] == trans["en.desc"]
        assert parsed_out["en"]["short"] == trans["en.short"]
        assert parsed_out["en"]["tips"] == [trans["en.tips.0"], "Keep moving"]
        assert parsed_out["en"]["after"] == "Untouched"

    back = {e.key: e.text for e in fmt.read(out)}
    assert back["en.desc"] == trans["en.desc"]
    assert back["en.short"] == trans["en.short"]
    assert back["en.tips.0"] == trans["en.tips.0"]
    assert back["en.after"] == "Untouched"


def test_yaml_multiline_quoted_scalars():
    try:
        import yaml
    except ImportError:
        yaml = None
    fmt = YamlFormat()
    src = (
        "en:\n"
        '  dq_fold: "Hello\n'
        '    world\n'
        '\n'
        '    next paragraph" # keep comment\n'
        '  dq_cont: "Joined \\\n'
        '    seamlessly"\n'
        "  sq_fold: 'It''s a\n"
        "    multiline\n"
        "\n"
        "    single-quoted ''value'''\n"
        "  after: Keep me\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    by_key = {e.key: e.text for e in entries}

    assert list(by_key.keys()) == ["en.dq_fold", "en.dq_cont", "en.sq_fold", "en.after"]
    assert by_key["en.dq_fold"] == "Hello world\nnext paragraph"
    assert by_key["en.dq_cont"] == "Joined seamlessly"
    assert by_key["en.sq_fold"] == "It's a multiline\nsingle-quoted 'value'"
    assert by_key["en.after"] == "Keep me"
    if yaml is not None:
        parsed_src = yaml.safe_load(src)["en"]
        assert by_key["en.dq_fold"] == parsed_src["dq_fold"]
        assert by_key["en.dq_cont"] == parsed_src["dq_cont"]
        assert by_key["en.sq_fold"] == parsed_src["sq_fold"]

    trans = {
        "en.dq_fold": 'Γεια "κόσμε"\nνέα παράγραφος',
        "en.dq_cont": "Ενωμένο κείμενο",
        "en.sq_fold": "Είναι 'εντάξει'",
    }
    out = fmt.write(src, trans)
    fmt.validate(out)
    out_text = out.decode("utf-8")
    assert "# keep comment" in out_text
    assert "next paragraph" not in out_text
    assert "seamlessly" not in out_text
    assert "single-quoted" not in out_text

    back = {e.key: e.text for e in fmt.read(out)}
    for full_key, expected in trans.items():
        assert back[full_key] == expected
    assert back["en.after"] == "Keep me"
    if yaml is not None:
        parsed_out = yaml.safe_load(out)["en"]
        for full_key, expected in trans.items():
            short_key = full_key.split(".", 1)[1]
            assert parsed_out[short_key] == expected
        assert parsed_out["after"] == "Keep me"


def test_yaml_flow_collections_inline_and_multiline():
    try:
        import yaml
    except ImportError:
        yaml = None
    fmt = YamlFormat()
    src = (
        "en:\n"
        '  tags: ["Fire", Ice, 42, true]\n'
        '  meta: {title: Sword, desc: "A sharp blade", count: 3}\n'
        "  nested: [\n"
        "    {\n"
        "      name: Potion, # inline comment\n"
        "      labels: ['Heal', Restore],\n"
        "    },\n"
        "    [One, \"Two\"],\n"
        "  ]\n"
        "  empty_seq: []\n"
        "  empty_map: {}\n"
        "  after: Done\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    by_key = {e.key: e.text for e in entries}
    assert by_key == {
        "en.tags.0": "Fire",
        "en.tags.1": "Ice",
        "en.meta.title": "Sword",
        "en.meta.desc": "A sharp blade",
        "en.nested.0.name": "Potion",
        "en.nested.0.labels.0": "Heal",
        "en.nested.0.labels.1": "Restore",
        "en.nested.1.0": "One",
        "en.nested.1.1": "Two",
        "en.after": "Done",
    }

    # Translations containing flow delimiters (, [ ] { }) must be quoted so YAML stays valid
    trans = {
        "en.tags.0": "Φωτιά, καυτή",
        "en.tags.1": "Πάγος, [ψυχρός]",
        "en.meta.title": "Σπαθί {βασιλικό}",
        "en.meta.desc": "Κοφτερή, λεπίδα",
        "en.nested.0.name": "Φίλτρο [HP]",
        "en.nested.0.labels.1": "Ανάκτηση, +10",
        "en.nested.1.0": "Ένα}Δύο",
    }
    out = fmt.write(src, trans)
    fmt.validate(out)
    out_text = out.decode("utf-8")
    assert "# inline comment" in out_text
    assert 'Ice' not in out_text
    assert '"Πάγος, [ψυχρός]"' in out_text
    assert '"Σπαθί {βασιλικό}"' in out_text

    if yaml is not None:
        parsed_out = yaml.safe_load(out)["en"]
        assert parsed_out["tags"] == ["Φωτιά, καυτή", "Πάγος, [ψυχρός]", 42, True]
        assert parsed_out["meta"] == {"title": "Σπαθί {βασιλικό}", "desc": "Κοφτερή, λεπίδα", "count": 3}
        assert parsed_out["nested"] == [
            {"name": "Φίλτρο [HP]", "labels": ["Heal", "Ανάκτηση, +10"]},
            ["Ένα}Δύο", "Two"],
        ]
        assert parsed_out["empty_seq"] == []
        assert parsed_out["empty_map"] == {}
        assert parsed_out["after"] == "Done"

    back = {e.key: e.text for e in fmt.read(out)}
    for k, expected in trans.items():
        assert back[k] == expected
    assert back["en.nested.0.labels.0"] == "Heal"
    assert back["en.nested.1.1"] == "Two"


def test_yaml_crlf_preservation_multiline_and_flow():
    try:
        import yaml
    except ImportError:
        yaml = None
    fmt = YamlFormat()
    src_lf = (
        "en:\n"
        "  plain_multi: First line\n"
        "    second line\n"
        '  dq_multi: "Quote line 1\n'
        '    quote line 2"\n'
        "  flow_multi: [\n"
        "    Alpha,\n"
        "    Beta,\n"
        "  ]\n"
        "  keep: Untouched\n"
    )
    src_crlf = src_lf.replace("\n", "\r\n").encode("utf-8")

    trans = {
        "en.plain_multi": "Νέο: κείμενο",
        "en.dq_multi": "Μετάφραση",
        "en.flow_multi.0": "Άλφα, 1",
    }
    out = fmt.write(src_crlf, trans)
    fmt.validate(out)

    assert b"\r\n" in out
    assert out.count(b"\n") == out.count(b"\r\n")

    if yaml is not None:
        parsed = yaml.safe_load(out)["en"]
        assert parsed == {
            "plain_multi": "Νέο: κείμενο",
            "dq_multi": "Μετάφραση",
            "flow_multi": ["Άλφα, 1", "Beta"],
            "keep": "Untouched",
        }
    back = {e.key: e.text for e in fmt.read(out)}
    assert back["en.plain_multi"] == "Νέο: κείμενο"
    assert back["en.dq_multi"] == "Μετάφραση"
    assert back["en.flow_multi.0"] == "Άλφα, 1"
    assert back["en.flow_multi.1"] == "Beta"
    assert back["en.keep"] == "Untouched"


def test_yaml_explicit_encoding_cp1253_roundtrip():
    fmt = YamlFormat()
    src_text = (
        "el:\n"
        "  greeting: Καλημέρα\n"
        "  untouched: Αμετάβλητο κείμενο\n"
    )
    src_bytes = src_text.encode("cp1253")
    opts = {"encoding": "cp1253"}

    entries = fmt.read(src_bytes, opts=opts)
    by_key = {e.key: e.text for e in entries}
    assert by_key == {
        "el.greeting": "Καλημέρα",
        "el.untouched": "Αμετάβλητο κείμενο",
    }

    out = fmt.write(src_bytes, {"el.greeting": "Καλησπέρα"}, opts=opts)
    fmt.validate(out, opts=opts)

    decoded = out.decode("cp1253")
    assert "greeting: Καλησπέρα\n" in decoded
    assert "untouched: Αμετάβλητο κείμενο\n" in decoded

    back = {e.key: e.text for e in fmt.read(out, opts=opts)}
    assert back == {
        "el.greeting": "Καλησπέρα",
        "el.untouched": "Αμετάβλητο κείμενο",
    }


def _flatten_yaml_strings(obj, prefix: str = "") -> dict[str, str]:
    """Recursively flatten parsed YAML into dot-separated string leaf entries."""
    out: dict[str, str] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            out.update(_flatten_yaml_strings(v, key))
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            key = f"{prefix}.{idx}" if prefix else str(idx)
            out.update(_flatten_yaml_strings(v, key))
    elif isinstance(obj, str):
        if prefix:
            out[prefix] = obj
    return out


def test_yaml_next_line_scalars():
    import yaml

    fmt = YamlFormat()
    src = (
        "en:\n"
        "  plain_next:\n"
        "    Next line plain text\n"
        "  dq_next:\n"
        '    "Next line double quoted"\n'
        "  sq_next:\n"
        "    'Next line single quoted'\n"
        "  block_next:\n"
        "    |\n"
        "      Next line block 1\n"
        "      Next line block 2\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    by_key = {e.key: e.text for e in entries}
    assert by_key == _flatten_yaml_strings(yaml.safe_load(src))

    trans = {
        "en.plain_next": "Επόμενη γραμμή: απλό",
        "en.dq_next": "Επόμενη γραμμή διπλά",
        "en.sq_next": "Επόμενη 'μονά'",
        "en.block_next": "Μπλοκ 1\nΜπλοκ 2\n",
    }
    out = fmt.write(src, trans)
    fmt.validate(out)
    assert {e.key: e.text for e in fmt.read(out)} == trans
    assert _flatten_yaml_strings(yaml.safe_load(out)) == trans


def test_yaml_plain_keys_with_colons():
    import yaml

    fmt = YamlFormat()
    src = (
        "en:\n"
        "  ui:button:ok: Confirm\n"
        "  ui:button:cancel: Cancel\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    by_key = {e.key: e.text for e in entries}
    assert by_key == {
        "en.ui:button:ok": "Confirm",
        "en.ui:button:cancel": "Cancel",
    }
    assert by_key == _flatten_yaml_strings(yaml.safe_load(src))

    trans = {
        "en.ui:button:ok": "Επιβεβαίωση",
        "en.ui:button:cancel": "Ακύρωση",
    }
    out = fmt.write(src, trans)
    fmt.validate(out)
    assert {e.key: e.text for e in fmt.read(out)} == trans
    assert yaml.safe_load(out) == {
        "en": {"ui:button:ok": "Επιβεβαίωση", "ui:button:cancel": "Ακύρωση"}
    }


def test_yaml_nested_block_sequences():
    import yaml

    fmt = YamlFormat()
    src = (
        "en:\n"
        "  grid:\n"
        "    - - Top Left\n"
        "      - Top Right\n"
        "    - - Bottom Left\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    assert [e.key for e in entries] == ["en.grid.0.0", "en.grid.0.1", "en.grid.1.0"]
    assert {e.key: e.text for e in entries} == _flatten_yaml_strings(yaml.safe_load(src))

    trans = {
        "en.grid.0.0": "Πάνω Αριστερά",
        "en.grid.1.0": "Κάτω: Αριστερά",
    }
    out = fmt.write(src, trans)
    fmt.validate(out)
    parsed = yaml.safe_load(out)
    assert parsed == {
        "en": {
            "grid": [
                ["Πάνω Αριστερά", "Top Right"],
                ["Κάτω: Αριστερά"],
            ]
        }
    }
    assert {e.key: e.text for e in fmt.read(out)} == _flatten_yaml_strings(parsed)


def test_yaml_double_quoted_unicode_U_escapes():
    import yaml

    fmt = YamlFormat()
    src = (
        "en:\n"
        '  emoji: "Victory \\U0001F3C6!"\n'
        '  rocket: "Launch \\U0001F680"\n'
    ).encode("utf-8")

    entries = fmt.read(src)
    by_key = {e.key: e.text for e in entries}
    assert by_key == {
        "en.emoji": "Victory \U0001F3C6!",
        "en.rocket": "Launch \U0001F680",
    }
    assert by_key == _flatten_yaml_strings(yaml.safe_load(src))

    trans = {"en.emoji": "Νίκη \U0001F3C6!"}
    out = fmt.write(src, trans)
    fmt.validate(out)
    parsed = yaml.safe_load(out)
    assert parsed == {"en": {"emoji": "Νίκη \U0001F3C6!", "rocket": "Launch \U0001F680"}}
    assert {e.key: e.text for e in fmt.read(out)} == _flatten_yaml_strings(parsed)


def test_yaml_anchors_aliases_and_tags():
    import yaml

    fmt = YamlFormat()
    src = (
        "defaults: &def\n"
        "  title: Default Title\n"
        '  greeting: &greet "Hello"\n'
        "  tagged: !!str &tstr 'Tagged'\n"
        "en:\n"
        "  <<: *def\n"
        "  copy: *greet\n"
        "  subtitle: Welcome\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    keys = [e.key for e in entries]
    # Aliases (*def, *greet) must be skipped so they do not duplicate or corrupt spans
    assert keys == [
        "defaults.title",
        "defaults.greeting",
        "defaults.tagged",
        "en.subtitle",
    ]

    trans = {
        "defaults.title": "Προεπιλεγμένος Τίτλος",
        "defaults.greeting": "Γεια",
        "defaults.tagged": "Με ετικέτα",
        "en.subtitle": "Καλώς ήρθατε",
    }
    out = fmt.write(src, trans)
    fmt.validate(out)
    out_text = out.decode("utf-8")

    # Anchors, tags, and aliases must be preserved verbatim
    assert "defaults: &def" in out_text
    assert 'greeting: &greet "Γεια"' in out_text
    assert "tagged: !!str &tstr 'Με ετικέτα'" in out_text
    assert "<<: *def" in out_text
    assert "copy: *greet" in out_text

    parsed = yaml.safe_load(out)
    assert parsed["defaults"]["title"] == "Προεπιλεγμένος Τίτλος"
    assert parsed["defaults"]["greeting"] == "Γεια"
    assert parsed["defaults"]["tagged"] == "Με ετικέτα"
    assert parsed["en"]["copy"] == "Γεια"
    assert parsed["en"]["subtitle"] == "Καλώς ήρθατε"

    back = {e.key: e.text for e in fmt.read(out)}
    assert back == trans


def test_yaml_tabs_inside_block_scalars():
    import yaml

    fmt = YamlFormat()
    src = (
        "en:\n"
        "  code: |\n"
        "    line one\n"
        "    \tindented with tab\n"
        "  after: Done\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    by_key = {e.key: e.text for e in entries}
    assert by_key == {
        "en.code": "line one\n\tindented with tab\n",
        "en.after": "Done",
    }
    assert by_key == _flatten_yaml_strings(yaml.safe_load(src))

    trans = {"en.code": "γραμμή ένα\n\tμε tab\n"}
    out = fmt.write(src, trans)
    fmt.validate(out)
    parsed = yaml.safe_load(out)
    assert parsed == {"en": {"code": "γραμμή ένα\n\tμε tab\n", "after": "Done"}}
    assert {e.key: e.text for e in fmt.read(out)} == _flatten_yaml_strings(parsed)


def test_yaml_block_header_comments_preserved():
    import yaml

    fmt = YamlFormat()
    src = (
        "en:\n"
        "  intro: | # keep block comment\n"
        "    Line 1\n"
        "    Line 2\n"
        "  note: |- # keep strip comment\n"
        "    Alpha\n"
        "    Beta\n"
        "  after: End\n"
    ).encode("utf-8")

    trans = {
        "en.intro": "Γραμμή 1\nΓραμμή 2\n",
        "en.note": "Μία μόνο γραμμή",  # falls back to double-quoted
    }
    out = fmt.write(src, trans)
    fmt.validate(out)
    out_text = out.decode("utf-8")
    assert "| # keep block comment" in out_text
    assert '# keep strip comment' in out_text
    assert yaml.safe_load(out) == {
        "en": {
            "intro": "Γραμμή 1\nΓραμμή 2\n",
            "note": "Μία μόνο γραμμή",
            "after": "End",
        }
    }
    assert {e.key: e.text for e in fmt.read(out)} == {
        "en.intro": "Γραμμή 1\nΓραμμή 2\n",
        "en.note": "Μία μόνο γραμμή",
        "en.after": "End",
    }


def test_yaml_malformed_raises_format_error_with_location():
    fmt = YamlFormat()
    bad_inputs = [
        b"en:\n\tmenu:\n\t\tstart: Start\n",
        b'en:\n  broken: "unterminated\n',
        b"en:\n  a: [1, 2\n",
    ]
    for bad in bad_inputs:
        with pytest.raises(FormatError) as exc_info:
            fmt.read(bad)
        msg = str(exc_info.value)
        assert "line" in msg.lower()
        assert "column" in msg.lower()


def test_yaml_differential_roundtrip_all_six_cases():
    import yaml

    fmt = YamlFormat()
    src = (
        "# complex localization file\n"
        "defaults: &def\n"
        "  next_plain:\n"
        "    Next line value\n"
        "  ui:button:ok: Confirm\n"
        "  grid:\n"
        "    - - Cell A\n"
        "      - Cell B\n"
        "    - - Cell C\n"
        '  emoji: "Hi \\U0001F600"\n'
        "  tabbed: |\n"
        "    row1\n"
        "    \trow2\n"
        "  count: 10\n"
        "  flag: false\n"
    ).encode("utf-8")

    entries = fmt.read(src)
    by_key = {e.key: e.text for e in entries}
    assert by_key == _flatten_yaml_strings(yaml.safe_load(src))

    trans = {k: tr(v) for k, v in by_key.items()}
    out = fmt.write(src, trans)
    fmt.validate(out)
    assert "# complex localization file" in out.decode("utf-8")
    assert "defaults: &def" in out.decode("utf-8")
    assert {e.key: e.text for e in fmt.read(out)} == trans
    assert _flatten_yaml_strings(yaml.safe_load(out)) == trans



