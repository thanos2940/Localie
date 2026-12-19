"""CSV / TSV string tables: one row per string, columns for the key, the languages and context.

Typical shapes: ``Key,File,Type,english,german,...`` (7 Days to Die), ``keys,en,fr,de`` (Godot),
``ID;English;French`` (many Unity games), ``qstr_hello|Hello there`` (Mount & Blade, no header).
The source-language column is read; translations go back into it (or into another column, e.g. an
existing column for the target language). Only the cells that change are rewritten.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import language
from .base import (PH_BRACES, PH_ESCAPES, PH_PRINTF, PH_TAGS, Entry, Format, FormatError, decode, encode,
                   informative_key, newline_of, splice, unique_keys, with_newlines)

KEY_HEADERS = {"key", "keys", "id", "ids", "string id", "stringid", "string_id", "keyname", "key name", "tag",
               "identifier", "code", "loc_key", "lockey", "loc key", "textid", "text id", "text_id", "name id",
               "token", "term"}
NOTE_WORDS = ("context", "comment", "note", "description", "desc", "hint", "remark", "explanation", "info")
META_WORDS = ("file", "type", "category", "sheet", "group", "section", "usage", "max", "length", "limit", "char")
SPEAKER_WORDS = ("speaker", "character", "actor", "who")
NO_TRANSLATE = ("notranslate", "no_translate", "donottranslate", "do not translate", "untranslatable")


@dataclass
class Cell:
    start: int
    end: int
    value: str
    quoted: bool


def _count_delimiters(text: str, delim: str, max_rows: int = 40) -> list[int]:
    """Count occurrences of ``delim`` per logical RFC 4180 record, ignoring quoted delimiters and newlines."""
    counts: list[int] = []
    in_quote = False
    at_field_start = True
    count = 0
    has_content = False
    i = 0
    n = len(text)
    while i < n and len(counts) < max_rows:
        ch = text[i]
        if in_quote:
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    i += 2
                    continue
                in_quote = False
            i += 1
            continue
        if ch == '"' and at_field_start:
            in_quote = True
            at_field_start = False
            has_content = True
            i += 1
            continue
        if ch == delim:
            count += 1
            at_field_start = True
            has_content = True
            i += 1
            continue
        if ch == "\r" or ch == "\n":
            if ch == "\r" and i + 1 < n and text[i + 1] == "\n":
                i += 2
            else:
                i += 1
            if has_content:
                counts.append(count)
            count = 0
            at_field_start = True
            has_content = False
            continue
        if not ch.isspace():
            has_content = True
        at_field_start = False
        i += 1
    if len(counts) < max_rows and has_content and not in_quote:
        counts.append(count)
    if not counts and in_quote:
        raw_lines = [l for l in text.splitlines()[:max_rows] if l.strip()]
        return [l.count(delim) for l in raw_lines]
    return counts


def sniff_delimiter(text: str, ext: str = "") -> str:
    if ext == "tsv":
        return "\t"
    if not text or not text.strip():
        return ","
    best, best_score = ",", -1.0
    for d in (",", ";", "\t", "|"):
        counts = _count_delimiters(text, d)
        if not any(counts):
            continue
        common = max(set(counts), key=lambda c: (counts.count(c), c))
        if common == 0:
            continue
        score = counts.count(common) / len(counts) + min(common, 12) / 1000
        if score > best_score:
            best, best_score = d, score
    return best


def parse(text: str, delim: str, quoting: bool = True) -> list[list[Cell]]:
    """Rows of cells with their spans. Quoted cells may contain the delimiter, quotes ("") and line breaks."""
    d = re.escape(delim)
    cell_re = re.compile(rf'"((?:[^"]|"")*)"|([^{d}\r\n]*)', re.S) if quoting else re.compile(rf"()([^{d}\r\n]*)")
    rest_re = re.compile(rf"[^{d}\r\n]*")
    rows: list[list[Cell]] = []
    row: list[Cell] = []
    pos, n = 0, len(text)
    while True:
        m = cell_re.match(text, pos)
        if quoting and m.group(1) is not None:
            cell = Cell(m.start(), m.end(), m.group(1).replace('""', '"'), True)
        else:
            cell = Cell(m.start(), m.end(), m.group(2), False)
        pos = m.end()
        if pos < n and text[pos] not in (delim, "\r", "\n"):
            # a quoted cell with more text after the closing quote: keep the raw text
            r = rest_re.match(text, pos)
            cell = Cell(cell.start, r.end(), text[cell.start:r.end()], False)
            pos = r.end()
        row.append(cell)
        if pos >= n:
            if any(c.value for c in row) or len(row) > 1:
                rows.append(row)
            break
        c = text[pos]
        if c == delim:
            pos += 1
            continue
        pos += 2 if text.startswith("\r\n", pos) else 1
        rows.append(row)
        row = []
        if pos >= n:
            break
    return rows


def _quote(value: str, delim: str, was_quoted: bool, quoting: bool, newline: str) -> str:
    value = with_newlines(value, newline)
    if not quoting:
        if delim in value or "\r" in value or "\n" in value:
            raise FormatError("csv: unquoted cell cannot contain raw delimiter or line break")
        return value
    need = was_quoted or any(ch in value for ch in (delim, '"', "\n", "\r")) or value != value.strip()
    return '"' + value.replace('"', '""') + '"' if need else value


class CsvFormat(Format):
    id = "csv"
    name = "CSV / TSV table"
    extensions = (".csv", ".tsv", ".txt", ".tab")
    placeholders = (PH_BRACES, PH_PRINTF, PH_TAGS, PH_ESCAPES)
    markup_help = ("Keep placeholders exactly as written: {0}, {name}, %s, %d, tags such as <b> </b> <color=...>, "
                   "and escape sequences such as \\n.")

    def sniff(self, name: str, head: bytes) -> float:
        ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
        if ext not in ("csv", "tsv", "txt", "tab"):
            return 0.0
        text = decode(head, lenient=True).text
        lines = [l for l in text.splitlines()[:20] if l.strip()]
        if len(lines) < 2:
            return 0.1
        d = sniff_delimiter(text, ext)
        consistent = sum(1 for l in lines if l.count(d) >= 1) / len(lines)
        header = [c.strip().strip('"') for c in lines[0].split(d)]
        langs = sum(1 for h in header if language.from_token(h, short_ok=True))
        base = 0.55 if ext in ("csv", "tsv") else 0.25
        return min(0.95, base + 0.25 * consistent + (0.2 if langs else 0))

    # ---- columns ------------------------------------------------------------------------------
    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        doc = decode(data)
        ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
        delim = sniff_delimiter(doc.text[:20000], ext)
        quoting = self._quoting(doc.text[:200000], delim)
        rows = parse(doc.text[:400000], delim, quoting)
        if not rows:
            raise FormatError("empty table")
        header = [c.value.strip() for c in rows[0]]
        low = [h.lower() for h in header]
        exact = {i: language.from_token(h, short_ok=True) for i, h in enumerate(low) if h not in KEY_HEADERS}
        exact = {i: c for i, c in exact.items() if c}
        langs = dict(exact)
        if not langs:
            for i, h in enumerate(low):
                if any(w in h for w in NOTE_WORDS + META_WORDS + SPEAKER_WORDS) or h in KEY_HEADERS:
                    continue
                code = language.from_header(h)
                if code:
                    langs[i] = code
        has_header = bool(langs) or any(h in KEY_HEADERS for h in low)
        opts: dict = {"delimiter": delim, "quoting": quoting, "header": has_header}
        if has_header:
            key_col = next((i for i, h in enumerate(low) if h in KEY_HEADERS), None)
            if key_col is None and 0 not in langs:
                key_col = 0
            by_lang = {}
            for i, code in sorted(langs.items()):
                by_lang.setdefault(code, i)
            if source_lang in by_lang:
                text_col = by_lang[source_lang]
            elif by_lang:
                text_col = min(by_lang.values())
            else:
                text_col = next((i for i in range(len(header)) if i != key_col), 1)
            opts.update(key_col=key_col, text_col=text_col, languages=sorted(by_lang),
                        language=langs.get(text_col), columns=header,
                        note_cols=[i for i, h in enumerate(low) if i not in langs and i != key_col and
                                   any(w in h for w in NOTE_WORDS + META_WORDS)],
                        speaker_col=next((i for i, h in enumerate(low) if any(w == h or h.startswith(w) for w in SPEAKER_WORDS)), None),
                        skip_col=next((i for i, h in enumerate(low) if h.replace(" ", "") in [w.replace(" ", "") for w in NO_TRANSLATE]), None))
        else:
            width = max(len(r) for r in rows[:50])
            if width == 1:
                opts.update(key_col=None, text_col=0)
            else:
                ids = sum(1 for r in rows[:200] if r and " " not in r[0].value.strip() and r[0].value.strip())
                key_col = 0 if ids >= 0.8 * min(len(rows), 200) else None
                text_col = 1 if key_col == 0 else 0
                opts.update(key_col=key_col, text_col=text_col)
        return opts

    @staticmethod
    def _quoting(text: str, delim: str) -> bool:
        if delim != "\t":
            return True
        # tab tables rarely quote; a cell starting with a quote is usually dialogue ("Hello," he said.)
        return bool(re.search(r'(?:^|\t)"(?:[^"]|"")*(?:\t|""|\r?\n)(?:[^"]|"")*"(?=\t|\r?\n|$)', text, re.M))

    # ---- read / write ---------------------------------------------------------------------------
    def _rows(self, data: bytes, opts: dict):
        doc = decode(data, opts.get("encoding"))
        delim = opts.get("delimiter") or sniff_delimiter(doc.text[:20000])
        quoting = opts.get("quoting", True)
        rows = parse(doc.text, delim, quoting)
        if opts.get("header"):
            rows = rows[1:]
        key_col, text_col = opts.get("key_col"), opts.get("text_col", 1)
        if opts.get("view") == "written":      # where translations go (another column, maybe)
            text_col = opts.get("write_col", text_col)
        found = []
        for idx, row in enumerate(rows):
            if text_col >= len(row):
                continue
            cell = row[text_col]
            if not cell.value.strip():
                continue
            key = row[key_col].value.strip() if key_col is not None and key_col < len(row) else ""
            if key_col is not None and (not key or key.startswith(("#", "//"))):
                continue  # comment or spacer row
            found.append((key or f"row{idx + 1}", row, cell))
        keys = unique_keys([k for k, _, _ in found])
        return doc, delim, quoting, [(k, row, cell) for k, (_, row, cell) in zip(keys, found)]

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        opts = opts or {}
        _, _, _, items = self._rows(data, opts)
        note_cols = opts.get("note_cols") or []
        names = opts.get("columns") or []
        speaker_col, skip_col = opts.get("speaker_col"), opts.get("skip_col")
        out = []
        for key, row, cell in items:
            notes = []
            for i in note_cols:
                if i < len(row) and row[i].value.strip():
                    label = names[i] if i < len(names) else f"col{i}"
                    notes.append(f"{label}: {row[i].value.strip()}")
            kind = ""
            if skip_col is not None and skip_col < len(row) and row[skip_col].value.strip().lower() in ("true", "1", "yes", "x"):
                kind = "dev"
            note = "; ".join(notes) or informative_key(key)
            speaker = row[speaker_col].value.strip() if speaker_col is not None and speaker_col < len(row) else ""
            out.append(Entry(key=key, text=cell.value.replace("\r\n", "\n"), note=note, kind=kind, speaker=speaker))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        opts = {k: v for k, v in (opts or {}).items() if k != "view"}
        doc, delim, quoting, items = self._rows(data, opts)
        write_col = opts.get("write_col", opts.get("text_col", 1))
        newline = newline_of(doc.text[:20000])
        edits = []
        for key, row, cell in items:
            if key not in texts:
                continue
            target = row[write_col] if write_col < len(row) else None
            if target is None:
                continue
            new = _quote(texts[key], delim, target.quoted, quoting, newline)
            if new != doc.text[target.start:target.end]:
                edits.append((target.start, target.end, new))
        return encode(doc, splice(doc.text, edits))[0]
