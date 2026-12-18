r"""Subtitle files: SubRip (.srt), WebVTT (.vtt), and Advanced SubStation Alpha (.ass, .ssa).

    1
    00:00:01,000 --> 00:00:04,000
    Hello world!

    [Events]
    Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
    Dialogue: 0,0:00:01.00,0:00:04.00,Default,,0,0,0,,Hello world!\NSecond line.

SRT and WebVTT cues use keys c0001, c0002... based on cue position in the file. ASS and SSA
dialogue lines use keys d0001, d0002... based on dialogue position in the [Events] section.
Only text lines change when translating; timing, headers, index lines and formatting stay byte-identical.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import language
from .base import (PH_BRACES, PH_TAGS, Entry, Format, decode, encode, newline_of, splice,
                    unique_keys, with_newlines)

_TIMING_RE = re.compile(
    r"^\s*(?:(?:\d+:)?\d+:\d+[.,]\d+|\d+:\d+:\d+)\s*-->\s*(?:(?:\d+:)?\d+:\d+[.,]\d+|\d+:\d+:\d+)"
)


@dataclass
class _LineInfo:
    raw: str
    stripped: str
    start: int
    end: int


@dataclass
class _SubItem:
    key: str
    text: str
    note: str
    start: int
    end: int
    group: str = "subs"
    order: int = 1
    kind: str = "dialogue"


def _is_ass(data: bytes, text: str, opts: dict | None = None, name: str = "") -> bool:
    if opts and opts.get("sub_format") in ("ass", "ssa"):
        return True
    if opts and opts.get("sub_format") in ("srt", "vtt"):
        return False
    if name.lower().endswith((".ass", ".ssa")):
        return True
    low = text.lower()
    return "[events]" in low or "[script info]" in low or "[v4+ styles]" in low or "[v4 styles]" in low


def _parse_srt_vtt(doc_text: str) -> list[_SubItem]:
    lines: list[_LineInfo] = []
    pos = 0
    for raw in doc_text.splitlines(keepends=True):
        stripped = raw.rstrip("\r\n")
        lines.append(_LineInfo(raw, stripped, pos, pos + len(raw)))
        pos += len(raw)

    blocks: list[list[_LineInfo]] = []
    cur: list[_LineInfo] = []
    for li in lines:
        if not li.stripped.strip():
            if cur:
                blocks.append(cur)
                cur = []
        else:
            cur.append(li)
    if cur:
        blocks.append(cur)

    if not blocks:
        return []

    is_vtt = "webvtt" in doc_text[:200].lower()
    start_block_idx = 0
    if is_vtt and blocks and "webvtt" in blocks[0][0].stripped.lower():
        start_block_idx = 1

    items: list[_SubItem] = []
    cue_idx = 0

    for b_idx in range(start_block_idx, len(blocks)):
        block = blocks[b_idx]
        first_line_clean = block[0].stripped.strip()
        first_word = first_line_clean.split()[0].upper() if first_line_clean else ""
        if is_vtt and first_word in ("NOTE", "STYLE", "REGION"):
            continue

        timing_idx = -1
        for i, li in enumerate(block):
            if _TIMING_RE.match(li.stripped):
                timing_idx = i
                break
        if timing_idx == -1:
            continue

        text_lines = block[timing_idx + 1:]
        if not text_lines:
            continue

        cue_idx += 1
        key = f"c{cue_idx:04d}"
        timing_line = block[timing_idx].stripped.strip()
        text = "\n".join(li.stripped for li in text_lines)
        start_pos = text_lines[0].start
        last_line = text_lines[-1]
        end_pos = last_line.start + len(last_line.stripped)

        items.append(_SubItem(
            key=key,
            text=text,
            note=timing_line,
            start=start_pos,
            end=end_pos,
            group="subs",
            order=cue_idx,
            kind="dialogue",
        ))

    return items


def _parse_ass(doc_text: str) -> list[_SubItem]:
    lines = doc_text.splitlines(keepends=True)
    in_events = False
    items: list[_SubItem] = []
    d_idx = 0
    pos = 0

    for raw in lines:
        line_start = pos
        pos += len(raw)
        stripped = raw.rstrip("\r\n")
        line_strip = stripped.strip()

        if line_strip.startswith("[") and "]" in line_strip:
            sec = line_strip[1:line_strip.index("]")].strip().lower()
            in_events = (sec == "events")
            continue

        if not in_events:
            continue

        if not re.match(r"^[ \t]*dialogue:\s*", stripped, re.I):
            continue

        commas = [i for i, ch in enumerate(stripped) if ch == ","]
        if len(commas) < 9:
            continue

        c9 = commas[8]
        start_pos = line_start + c9 + 1
        end_pos = line_start + len(stripped)
        raw_text = stripped[c9 + 1:]

        text = raw_text.replace(r"\N", "\n").replace(r"\n", "\n")

        start_time = stripped[commas[0] + 1:commas[1]].strip() if len(commas) >= 2 else ""
        end_time = stripped[commas[1] + 1:commas[2]].strip() if len(commas) >= 3 else ""
        note = f"{start_time} --> {end_time}" if start_time and end_time else ""

        d_idx += 1
        key = f"d{d_idx:04d}"

        items.append(_SubItem(
            key=key,
            text=text,
            note=note,
            start=start_pos,
            end=end_pos,
            group="subs",
            order=d_idx,
            kind="dialogue",
        ))

    return items


class SubtitleFormat(Format):
    id = "subtitles"
    name = "Subtitles (SRT / WebVTT / ASS)"
    extensions = (".srt", ".vtt", ".ass", ".ssa")
    free_line_breaks = True
    placeholders = (
        PH_TAGS,
        r"\{\\[^}]*\}",
        PH_BRACES,
    )
    markup_help = (
        "Keep subtitle formatting tags (<b>, <i>), ASS override tags like {\\an8} or "
        "{\\pos(x,y)}, and placeholders like {name} exactly as written."
    )

    def sniff(self, name: str, head: bytes) -> float:
        if not head:
            return 0.0
        try:
            text = decode(head, lenient=True).text
        except Exception:
            return 0.0

        low_name = name.lower()
        ext = low_name.rsplit(".", 1)[-1] if "." in low_name else ""

        has_timing = bool(re.search(r"(?:\d+:)?\d+:\d+[.,]\d+\s*-->\s*(?:\d+:)?\d+:\d+[.,]\d+", text))
        has_ass = "[script info]" in text.lower() or "[events]" in text.lower()

        if ext in ("srt", "vtt"):
            if has_timing or (ext == "vtt" and "webvtt" in text.lower()):
                return 0.9
            return 0.7
        if ext in ("ass", "ssa"):
            if has_ass or re.search(r"^[ \t]*dialogue:\s*", text, re.I | re.M):
                return 0.9
            return 0.7
        if ext == "txt" and has_timing:
            return 0.5
        return 0.0

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        text = decode(data).text
        low_name = name.lower()
        ext = low_name.rsplit(".", 1)[-1] if "." in low_name else ""
        opts: dict = {}
        if ext in ("ass", "ssa") or "[events]" in text.lower() or "[script info]" in text.lower():
            opts["sub_format"] = "ass"
        elif ext == "vtt" or "webvtt" in text[:200].lower():
            opts["sub_format"] = "vtt"
        else:
            opts["sub_format"] = "srt"
        code = language.from_path(name)
        if code:
            opts["language"] = code
            opts["languages"] = [code]
        return opts

    def _items(self, text: str, opts: dict | None = None, name: str = "") -> list[_SubItem]:
        if _is_ass(b"", text, opts, name):
            return _parse_ass(text)
        return _parse_srt_vtt(text)

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        opts = opts or {}
        text = decode(data, opts.get("encoding")).text
        items = self._items(text, opts, opts.get("name", ""))
        keys = unique_keys([it.key for it in items])
        out: list[Entry] = []
        for key, it in zip(keys, items):
            out.append(Entry(
                key=key,
                text=it.text,
                note=it.note,
                group=it.group,
                order=it.order,
                kind=it.kind,
            ))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        opts = opts or {}
        doc = decode(data, opts.get("encoding"))
        is_ass_format = _is_ass(data, doc.text, opts, opts.get("name", ""))
        items = _parse_ass(doc.text) if is_ass_format else _parse_srt_vtt(doc.text)
        keys = unique_keys([it.key for it in items])

        nl = newline_of(doc.text)
        edits: list[tuple[int, int, str]] = []

        for key, it in zip(keys, items):
            if key not in texts or texts[key] == it.text:
                continue
            new_text = texts[key]
            if is_ass_format:
                formatted = new_text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", r"\N")
                edits.append((it.start, it.end, formatted))
            else:
                non_empty = [line for line in new_text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if line.strip()]
                if not non_empty:
                    continue
                cleaned = "\n".join(non_empty)
                if cleaned == it.text:
                    continue
                formatted = with_newlines(cleaned, nl)
                edits.append((it.start, it.end, formatted))

        if not edits:
            return data
        return encode(doc, splice(doc.text, edits))[0]
