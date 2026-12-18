"""Tests for Valve language files (VDF) and Subtitle files (SRT / WebVTT / ASS)."""
from __future__ import annotations

import codecs
import re

import pytest

from localie import formats
from localie.formats.subtitles import SubtitleFormat
from localie.formats.vdf import VdfFormat

# Register formats for tests if not already present
if "vdf" not in formats.FORMATS:
    formats.FORMATS["vdf"] = VdfFormat()
if "subtitles" not in formats.FORMATS:
    formats.FORMATS["subtitles"] = SubtitleFormat()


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


# ---- VDF ----------------------------------------------------------------------------------------

VDF_SAMPLE = (
    '"lang"\n'
    '{\n'
    '"Language" "English"\n'
    '"Tokens"\n'
    '{\n'
    '"Valve_Listen_MapName"   "Map"          // a comment\n'
    '"GameUI_Quit"            "Quit \\"now\\"\\nreally"   [$WIN32]\n'
    '"[english]GameUI_Quit"   "Quit"\n'
    '}\n'
    '}\n'
)


def test_vdf_utf16_bom():
    data = codecs.BOM_UTF16_LE + VDF_SAMPLE.encode("utf-16-le")
    fmt = formats.get("vdf")

    opts = fmt.detect(data, "closecaption_english.txt")
    assert opts["language"] == "en"

    entries = fmt.read(data, opts)
    assert [e.key for e in entries] == ["Valve_Listen_MapName", "GameUI_Quit"]
    assert entries[0].text == "Map"
    assert entries[0].note == "Valve_Listen_MapName"
    assert entries[1].text == 'Quit "now"\nreally'
    assert entries[1].note == "GameUI_Quit"

    # Writing empty dict gives the exact input bytes
    assert fmt.write(data, {}, opts) == data

    # Translate only Valve_Listen_MapName
    out = fmt.write(data, {"Valve_Listen_MapName": "Χάρτης"}, opts)
    assert out.startswith(codecs.BOM_UTF16_LE)
    decoded = out[len(codecs.BOM_UTF16_LE):].decode("utf-16-le")

    # Untouched parts are byte-identical
    assert '// a comment' in decoded
    assert '[$WIN32]' in decoded
    assert '"[english]GameUI_Quit"   "Quit"' in decoded
    assert '"Valve_Listen_MapName"   "Χάρτης"          // a comment' in decoded

    # Roundtrip with both entries translated
    entries, full_out, _ = roundtrip("vdf", "closecaption_english.txt", data)
    assert full_out.startswith(codecs.BOM_UTF16_LE)


def test_vdf_utf8_and_duplicates():
    sample = (
        '"lang"\n'
        '{\n'
        '"Language" "German"\n'
        '"Tokens"\n'
        '{\n'
        '"Item_Desc" "Schwert"\n'
        '"Item_Desc" "Schild"\n'
        '}\n'
        '}\n'
    )
    data = sample.encode("utf-8")
    entries, out, opts = roundtrip("vdf", "portal2_german.txt", data)
    assert opts["language"] == "de"
    assert [e.key for e in entries] == ["Item_Desc", "Item_Desc#2"]
    assert entries[0].text == "Schwert"
    assert entries[1].text == "Schild"
    assert not out.startswith(codecs.BOM_UTF8)
    assert formats.get("vdf").write(data, {}) == data


def test_vdf_escapes_both_ways():
    sample = (
        '"lang"\n'
        '{\n'
        '"Tokens"\n'
        '{\n'
        '"Test_Key" "Line 1\\tTab\\nLine 2 with \\\\ and \\"quotes\\""\n'
        '}\n'
        '}\n'
    )
    data = sample.encode("utf-8")
    fmt = formats.get("vdf")
    entries = fmt.read(data)
    assert len(entries) == 1
    assert entries[0].text == 'Line 1\tTab\nLine 2 with \\ and "quotes"'

    translated_text = 'Γραμμή 1\tΚαρτέλα\nΓραμμή 2 με \\ και "εισαγωγικά"'
    out = fmt.write(data, {"Test_Key": translated_text})
    decoded = out.decode("utf-8")
    assert r'Γραμμή 1\tΚαρτέλα\nΓραμμή 2 με \\ και \"εισαγωγικά\"' in decoded

    back = fmt.read(out)
    assert back[0].text == translated_text


def test_vdf_no_tokens_block():
    sample = (
        '"AppSettings"\n'
        '{\n'
        '    "Title_Name" "Portal 2"\n'
        '    "SubMenu"\n'
        '    {\n'
        '        "Option_Volume" "Sound Volume"\n'
        '    }\n'
        '}\n'
    )
    data = sample.encode("utf-8")
    entries, out, _ = roundtrip("vdf", "settings.vdf", data)
    assert [e.key for e in entries] == ["Title_Name", "Option_Volume"]
    assert entries[0].text == "Portal 2"
    assert entries[1].text == "Sound Volume"


def test_vdf_sniff_and_placeholders():
    fmt = formats.get("vdf")
    assert fmt.sniff("closecaption_english.txt", VDF_SAMPLE.encode("utf-8")) == 0.9

    custom = b'// comment\n"CustomGame"\n{\n"Key" "Val"\n}\n'
    assert fmt.sniff("portal2_french.txt", custom) == 0.6
    assert fmt.sniff("portal2_koreana.txt", b'"Game"\n{\n}\n') == 0.6
    assert fmt.sniff("random.txt", b'Just some text\n') == 0.0

    pattern = re.compile("|".join(f"(?:{p})" for p in fmt.placeholders))
    test_str = "%s1 %name% <sfx> <clr:255,0,0> <I> <B> <cr> <len:2.5> <delay:1> %s %d"
    matches = pattern.findall(test_str)
    assert "%s1" in matches
    assert "%name%" in matches
    assert "<sfx>" in matches
    assert "<clr:255,0,0>" in matches
    assert "<I>" in matches
    assert "<B>" in matches
    assert "<cr>" in matches
    assert "<len:2.5>" in matches
    assert "<delay:1>" in matches
    assert "%s" in matches
    assert "%d" in matches


def test_vdf_unquoted_unsafe_replacements_preserve_neighbors():
    sample = (
        '"lang"\n'
        '{\n'
        '"Tokens"\n'
        '{\n'
        'Key1 Word1\n'
        'Key2 Word2\n'
        'Key3 Word3\n'
        'Key4 Word4\n'
        'Key5 Word5\n'
        'Neighbor KeepMe\n'
        '}\n'
        '}\n'
    )
    data = sample.encode("utf-8")
    fmt = formats.get("vdf")
    out = fmt.write(data, {
        "Key1": "Two Words",
        "Key2": "",
        "Key3": 'Say "hi" {0}',
        "Key4": "a // b",
        "Key5": "SafeWord",
    })
    decoded = out.decode("utf-8")
    assert 'Key1 "Two Words"\n' in decoded
    assert 'Key2 ""\n' in decoded
    assert 'Key3 "Say \\"hi\\" {0}"\n' in decoded
    assert 'Key4 "a // b"\n' in decoded
    assert 'Key5 SafeWord\n' in decoded
    assert 'Neighbor KeepMe\n' in decoded

    back = {e.key: e.text for e in fmt.read(out)}
    assert back == {
        "Key1": "Two Words",
        "Key2": "",
        "Key3": 'Say "hi" {0}',
        "Key4": "a // b",
        "Key5": "SafeWord",
        "Neighbor": "KeepMe",
    }


# ---- Subtitles: SRT -----------------------------------------------------------------------------

SRT_SAMPLE = (
    "1\r\n"
    "00:00:01,000 --> 00:00:04,000\r\n"
    "Hello world!\r\n"
    "\r\n"
    "2\r\n"
    "00:00:05,000 --> 00:00:08,000\r\n"
    "Second cue line 1\r\n"
    "Second cue line 2\r\n"
    "\r\n"
)


def test_srt_crlf_and_multiline_translation():
    data = SRT_SAMPLE.encode("utf-8")
    fmt = formats.get("subtitles")

    opts = fmt.detect(data, "subs.srt")
    assert opts["sub_format"] == "srt"

    entries = fmt.read(data, opts)
    assert [e.key for e in entries] == ["c0001", "c0002"]
    assert entries[0].text == "Hello world!"
    assert entries[0].note == "00:00:01,000 --> 00:00:04,000"
    assert entries[0].group == "subs" and entries[0].order == 1 and entries[0].kind == "dialogue"
    assert entries[1].text == "Second cue line 1\nSecond cue line 2"
    assert entries[1].order == 2

    assert fmt.write(data, {}, opts) == data

    # Translate c0001 with more lines than the source (3 lines instead of 1)
    more_lines = "Γραμμή 1\nΓραμμή 2\nΓραμμή 3"
    out = fmt.write(data, {"c0001": more_lines}, opts)
    assert b"\r\n" in out

    # Read back gives the new multi-line translation
    back = fmt.read(out, opts)
    assert back[0].text == more_lines
    assert back[1].text == "Second cue line 1\nSecond cue line 2"

    # Index and timing lines remain byte-identical
    assert b"1\r\n00:00:01,000 --> 00:00:04,000\r\n" in out
    assert b"2\r\n00:00:05,000 --> 00:00:08,000\r\n" in out
    assert b"Second cue line 1\r\nSecond cue line 2\r\n" in out


# ---- Subtitles: WebVTT --------------------------------------------------------------------------

VTT_SAMPLE = (
    "WEBVTT - Video Captions\n"
    "\n"
    "NOTE\n"
    "This is a note\n"
    "spanning multiple lines\n"
    "\n"
    "STYLE\n"
    "::cue {\n"
    "  color: yellow;\n"
    "}\n"
    "\n"
    "1\n"
    "00:00:01.000 --> 00:00:04.000\n"
    "Hello WebVTT!\n"
    "\n"
    "00:00:05.500 --> 00:00:08.000 align:start size:50%\n"
    "Second WebVTT\n"
    "line 2\n"
    "\n"
)


def test_vtt_with_header_and_note():
    data = VTT_SAMPLE.encode("utf-8")
    fmt = formats.get("subtitles")

    opts = fmt.detect(data, "movie.vtt")
    assert opts["sub_format"] == "vtt"

    entries = fmt.read(data, opts)
    assert [e.key for e in entries] == ["c0001", "c0002"]
    assert entries[0].text == "Hello WebVTT!"
    assert entries[1].text == "Second WebVTT\nline 2"
    assert entries[1].note == "00:00:05.500 --> 00:00:08.000 align:start size:50%"

    assert fmt.write(data, {}, opts) == data

    out = fmt.write(data, {"c0001": "Γεια WebVTT!"}, opts)
    decoded = out.decode("utf-8")

    # Header, NOTE and STYLE remain byte-identical
    assert "WEBVTT - Video Captions\n\nNOTE\nThis is a note\nspanning multiple lines\n\nSTYLE\n" in decoded
    assert "Γεια WebVTT!" in decoded
    assert "Second WebVTT\nline 2" in decoded

    back = fmt.read(out, opts)
    assert back[0].text == "Γεια WebVTT!"
    assert back[1].text == "Second WebVTT\nline 2"


# ---- Subtitles: ASS -----------------------------------------------------------------------------

ASS_SAMPLE = (
    "[Script Info]\n"
    "Title: Episode 1\n"
    "ScriptType: v4.00+\n"
    "\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:04.00,Default,,0,0,0,,{\\an8}Hello world!\\NSecond line.\n"
    "Comment: 0,0:00:04.50,0:00:05.00,Default,,0,0,0,,Internal editor comment\n"
    "Dialogue: 0,0:00:05.00,0:00:08.00,Default,,0,0,0,,Dialogue with lower\\nbreak\n"
)


def test_ass_with_linebreaks_and_overrides():
    data = ASS_SAMPLE.encode("utf-8")
    fmt = formats.get("subtitles")

    opts = fmt.detect(data, "dialogue.ass")
    assert opts["sub_format"] == "ass"

    entries = fmt.read(data, opts)
    assert [e.key for e in entries] == ["d0001", "d0002"]
    assert entries[0].text == "{\\an8}Hello world!\nSecond line."
    assert entries[0].note == "0:00:01.00 --> 0:00:04.00"
    assert entries[0].group == "subs" and entries[0].order == 1
    assert entries[1].text == "Dialogue with lower\nbreak"
    assert entries[1].note == "0:00:05.00 --> 0:00:08.00"
    assert entries[1].order == 2

    assert fmt.write(data, {}, opts) == data

    # Translate d0001
    translated = "{\\an8}Γεια σου κόσμε!\nΔεύτερη γραμμή."
    out = fmt.write(data, {"d0001": translated}, opts)
    decoded = out.decode("utf-8")

    # Line break written back as \N
    assert "Dialogue: 0,0:00:01.00,0:00:04.00,Default,,0,0,0,,{\\an8}Γεια σου κόσμε!\\NΔεύτερη γραμμή." in decoded

    # Comment and other sections stay byte-identical
    assert "Comment: 0,0:00:04.50,0:00:05.00,Default,,0,0,0,,Internal editor comment" in decoded
    assert "[Script Info]\nTitle: Episode 1" in decoded
    assert "Dialogue: 0,0:00:05.00,0:00:08.00,Default,,0,0,0,,Dialogue with lower\\nbreak" in decoded

    back = fmt.read(out, opts)
    assert back[0].text == translated
    assert back[1].text == "Dialogue with lower\nbreak"


def test_subtitles_sniff_and_placeholders():
    fmt = formats.get("subtitles")
    assert fmt.sniff("sub.srt", b"1\n00:00:01,000 --> 00:00:04,000\nHi\n") == 0.9
    assert fmt.sniff("sub.vtt", b"WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nHi\n") == 0.9
    assert fmt.sniff("sub.ass", b"[Script Info]\nTitle: Test\n") == 0.9
    assert fmt.sniff("sub.ssa", b"[Script Info]\nTitle: Test\n") == 0.9
    assert fmt.sniff("captions.txt", b"1\n00:00:01,000 --> 00:00:04,000\nHi\n") == 0.5
    assert fmt.sniff("plain.txt", b"Just some normal text\n") == 0.0

    pattern = re.compile("|".join(f"(?:{p})" for p in fmt.placeholders))
    test_str = "<b>Bold</b> <i>Italic</i> <font color='red'>Color</font> {\\an8} {\\pos(100,200)} {0} {player_name}"
    matches = pattern.findall(test_str)
    assert "<b>" in matches
    assert "</b>" in matches
    assert "<i>" in matches
    assert "</i>" in matches
    assert "{\\an8}" in matches
    assert "{\\pos(100,200)}" in matches
    assert "{0}" in matches
    assert "{player_name}" in matches


def test_srt_vtt_blank_lines_empty_cue_and_ass_bare_cr():
    fmt = formats.get("subtitles")

    # SRT: blank lines collapsed, empty replacement skipped, neighbor c0002 preserved
    srt_data = SRT_SAMPLE.encode("utf-8")
    srt_opts = fmt.detect(srt_data, "subs.srt")
    out_srt = fmt.write(srt_data, {"c0001": "Line 1\n\n   \nLine 2\rLine 3"}, srt_opts)
    back_srt = {e.key: e.text for e in fmt.read(out_srt, srt_opts)}
    assert back_srt["c0001"] == "Line 1\nLine 2\nLine 3"
    assert back_srt["c0002"] == "Second cue line 1\nSecond cue line 2"
    assert fmt.write(srt_data, {"c0001": ""}, srt_opts) == srt_data
    assert fmt.write(srt_data, {"c0001": "   \n  "}, srt_opts) == srt_data

    # VTT: blank lines collapsed, empty replacement skipped, neighbor c0002 preserved
    vtt_data = VTT_SAMPLE.encode("utf-8")
    vtt_opts = fmt.detect(vtt_data, "movie.vtt")
    out_vtt = fmt.write(vtt_data, {"c0001": "Top\n\nBottom"}, vtt_opts)
    back_vtt = {e.key: e.text for e in fmt.read(out_vtt, vtt_opts)}
    assert back_vtt["c0001"] == "Top\nBottom"
    assert back_vtt["c0002"] == "Second WebVTT\nline 2"
    assert fmt.write(vtt_data, {"c0001": ""}, vtt_opts) == vtt_data

    # ASS: bare CR normalized to \N without splitting dialogue line, neighbor d0002 preserved
    ass_data = ASS_SAMPLE.encode("utf-8")
    ass_opts = fmt.detect(ass_data, "dialogue.ass")
    out_ass = fmt.write(ass_data, {"d0001": "Part 1\rPart 2"}, ass_opts)
    assert b"\r" not in out_ass
    assert b"Part 1\\NPart 2" in out_ass
    back_ass = {e.key: e.text for e in fmt.read(out_ass, ass_opts)}
    assert back_ass["d0001"] == "Part 1\nPart 2"
    assert back_ass["d0002"] == "Dialogue with lower\nbreak"

