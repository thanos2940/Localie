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
    assert by_key["en.intro"].text == "First line.\nSecond line."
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
    assert by_key["en.folded"] == "First line of folded. Second line of folded."

    # Write multi-line translation back into folded block scalar
    trans = {"en.folded": "Greek line 1\nGreek line 2"}
    out = fmt.write(src, trans).decode("utf-8")
    assert "folded: >\n    Greek line 1\n    Greek line 2" in out
    back = {e.key: e.text for e in fmt.read(out.encode("utf-8"))}
    assert back["en.folded"] == "Greek line 1 Greek line 2"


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

