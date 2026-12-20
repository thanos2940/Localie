"""gettext catalogs: ``.po`` / ``.pot`` (text) and ``.mo`` (compiled).

The msgid is the source text; translations go into msgstr (msgstr[0]/[n] for plurals: the singular
text is the key itself, the plural text is ``<key>#plural``). Comments (``#.`` notes from the
developers, ``#:`` source references) become context for translators.
"""
from __future__ import annotations

import hashlib
import re
import struct

from .base import (PH_BRACES, PH_PRINTF, PH_TAGS, BinaryReader, Entry, Format, FormatError, decode, encode,
                   require_codec, splice)

_KW = re.compile(r'^(msgctxt|msgid_plural|msgid|msgstr(?:\[\d+\])?)\s+(".*")\s*$')
_CONT = re.compile(r'^\s*(".*")\s*$')
_PO_CHARSET = re.compile(r'(Content-Type:\s*[^"\r\n;]+;\s*charset=)([\w-]+)', re.I)
_ESC = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}


def _unq(lit: str) -> str:
    body = lit[1:-1]
    return re.sub(r'\\(.)', lambda m: _ESC.get(m.group(1), m.group(1)), body)


def _q(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\t", "\\t").replace("\r", "").replace("\n", "\\n") + '"'


def _key(ctx: str | None, msgid: str) -> str:
    """Short stable key: readable when the msgid is short, else a hash."""
    base = (ctx + "|" if ctx else "") + msgid
    if len(base) <= 60 and "\n" not in base:
        return base
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:16]


class _PoEntry:
    def __init__(self):
        self.comments: list[str] = []
        self.flag_lines: list[tuple[int, int, str]] = []  # (start, end, stripped line) for '#,' flag lines
        self.fields: dict[str, list] = {}   # keyword -> [value, start, end] (span of all its literal lines)
        self.obsolete = False


def _parse_po(text: str) -> list[_PoEntry]:
    entries, cur, last = [], _PoEntry(), None
    pos = 0
    for line in text.splitlines(keepends=True):
        start, pos = pos, pos + len(line)
        s = line.rstrip("\r\n")
        if not s.strip():
            if cur.fields:
                entries.append(cur)
            cur, last = _PoEntry(), None
            continue
        if s.startswith("#~"):
            if cur.fields:
                entries.append(cur)
            cur, last = _PoEntry(), None
            continue
        if s.startswith("#"):
            if cur.fields:            # comments start a new entry
                entries.append(cur)
                cur, last = _PoEntry(), None
            cur.comments.append(s)
            if s.startswith("#,"):
                cur.flag_lines.append((start, pos, s))
            continue
        m = _KW.match(s)
        if m:
            kw, lit = m.group(1), m.group(2)
            vstart = start + m.start(2)
            cur.fields[kw] = [_unq(lit), vstart, start + m.end(2)]
            last = kw
            continue
        m = _CONT.match(s)
        if m and last:
            f = cur.fields[last]
            f[0] += _unq(m.group(1))
            f[2] = start + m.end(1)
    if cur.fields:
        entries.append(cur)
    return [e for e in entries if not e.obsolete and "msgid" in e.fields]


class PoFormat(Format):
    id = "po"
    name = "gettext catalog (.po)"
    extensions = (".po", ".pot")
    placeholders = (PH_PRINTF, PH_BRACES, PH_TAGS)
    markup_help = "Keep placeholders exactly as written: %s, %d, %1$s, {0}, {name}, and tags such as <b>."

    def sniff(self, name: str, head: bytes) -> float:
        if not name.lower().endswith((".po", ".pot")):
            return 0.0
        return 0.95 if b"msgid" in head else 0.2

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        text = decode(data).text
        m = re.search(r'"Language:\s*([A-Za-z_-]+)', text[:3000])
        opts = {"po_language": m.group(1) if m else ""}
        # Godot-style catalogs: msgid is a key (MENU_START), the source text is in msgstr
        entries = [e for e in _parse_po(text) if e.fields["msgid"][0]]
        keyed = [
            e for e in entries
            if re.fullmatch(r"[A-Za-z0-9_.:-]+", e.fields["msgid"][0])
            and (e.fields["msgstr"][0] if "msgstr" in e.fields else e.fields.get("msgstr[0]", [""])[0]).strip()
        ]
        if entries and len(keyed) >= 0.6 * len(entries):
            opts["source"] = "msgstr"
        return opts

    def _items(self, text: str, opts: dict | None = None):
        """(key, text, note, entry, is_plural). The "written" view shows msgstr where it is filled in."""
        keyed = (opts or {}).get("source") == "msgstr"
        written = (opts or {}).get("view") == "written"
        out = []
        for e in _parse_po(text):
            msgid = e.fields["msgid"][0]
            if not msgid:
                continue  # the header
            ctx = e.fields.get("msgctxt", [None])[0]
            notes = [c[2:].strip() for c in e.comments if c.startswith("#.")]
            refs = [c[2:].strip() for c in e.comments if c.startswith("#:")]
            note = "; ".join(notes + ([f"used in {' '.join(refs)[:120]}"] if refs else []))
            if ctx:
                note = f"context: {ctx}" + (f"; {note}" if note else "")
            if keyed:
                note = f"key: {msgid}" + (f"; {note}" if note else "")
            key = _key(ctx, msgid)
            plural = e.fields.get("msgid_plural", [None])[0]
            if keyed:
                single = e.fields.get("msgstr[0]" if plural is not None else "msgstr", [""])[0]
                out.append((key, single, note, e, False))
                if plural is not None:
                    out.append((key + "#plural", e.fields.get("msgstr[1]", [""])[0], note, e, True))
            else:
                single = msgid
                if written:
                    single = (e.fields.get("msgstr[0]" if plural is not None else "msgstr", [""])[0]) or msgid
                out.append((key, single, note, e, False))
                if plural is not None:
                    out.append((key + "#plural", (e.fields.get("msgstr[1]", [""])[0] if written else "") or plural, note, e, True))
        return out

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        text = decode(data).text
        return [Entry(key=k, text=t, note=n) for k, t, n, _, _ in self._items(text, opts) if t.strip()]

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        doc = decode(data)
        edits = []
        cleaned_flags: set[int] = set()
        for key, _, _, e, plural in self._items(doc.text, opts):
            if key not in texts:
                continue
            if id(e) not in cleaned_flags:
                cleaned_flags.add(id(e))
                for fstart, fend, fline in e.flag_lines:
                    flags = [tok.strip() for tok in fline[2:].split(",") if tok.strip()]
                    if "fuzzy" in flags:
                        remaining = [tok for tok in flags if tok != "fuzzy"]
                        if remaining:
                            eol = doc.text[fstart + len(fline):fend]
                            edits.append((fstart, fend, "#, " + ", ".join(remaining) + eol))
                        else:
                            edits.append((fstart, fend, ""))
            new = _q(texts[key])
            if "msgid_plural" in e.fields:
                targets = [k for k in e.fields if k.startswith("msgstr[")]
                targets = [k for k in targets if (k != "msgstr[0]") == plural]
            else:
                targets = ["msgstr"] if "msgstr" in e.fields else []
            for t in targets:
                _, s, end = e.fields[t]
                if new != doc.text[s:end]:
                    edits.append((s, end, new))
        if not edits:
            return data
        updated = splice(doc.text, edits)
        raw, used_enc = encode(doc, updated)
        if used_enc == "utf-8" and (used_enc != doc.encoding or not updated.isascii()):
            hdr = next((e for e in _parse_po(doc.text) if e.fields["msgid"][0] == "" and "msgstr" in e.fields), None)
            if hdr is not None:
                _, hs, hend = hdr.fields["msgstr"]
                hdr_raw = doc.text[hs:hend]
                new_hdr = _PO_CHARSET.sub(
                    lambda m: m.group(1) + "UTF-8" if m.group(2).lower() != "utf-8" else m.group(0),
                    hdr_raw,
                    count=1,
                )
                if new_hdr != hdr_raw:
                    edits.append((hs, hend, new_hdr))
                    raw = encode(doc, splice(doc.text, edits))[0]
        return raw


class MoFormat(Format):
    id = "mo"
    name = "gettext compiled catalog (.mo)"
    extensions = (".mo",)
    placeholders = PoFormat.placeholders
    markup_help = PoFormat.markup_help

    def sniff(self, name: str, head: bytes) -> float:
        return 0.95 if head[:4] in (b"\xde\x12\x04\x95", b"\x95\x04\x12\xde") else 0.0

    @staticmethod
    def _table(data: bytes):
        r = BinaryReader(data, "mo")
        if r.size < 28:
            r.fail("too short for a .mo file", offset=0)
        magic = r.read_bytes(4, "magic")
        endian = "<" if magic == b"\xde\x12\x04\x95" else ">" if magic == b"\x95\x04\x12\xde" else None
        if not endian:
            raise FormatError("not a .mo file")
        _, n, orig_off, trans_off = r.unpack(endian + "4I", "header")
        r.check_range(orig_off, 8 * n, "original string table")
        r.check_range(trans_off, 8 * n, "translation string table")
        pairs = []
        for i in range(n):
            ol, oo = r.unpack_at(endian + "2I", orig_off + 8 * i, "original string descriptor")
            tl, to = r.unpack_at(endian + "2I", trans_off + 8 * i, "translation string descriptor")
            pairs.append((
                r.slice_at(oo, ol, "original string"),
                r.slice_at(to, tl, "translation string"),
            ))
        return endian, pairs

    @staticmethod
    def _ctx_id(original: str) -> tuple[str | None, str]:
        """'ctx\\x04msgid\\x00plural' -> (ctx or None, msgid)."""
        ctx, _, ids = original.rpartition("\x04")
        return (ctx or None), ids.split("\x00")[0]

    def _decoded(self, data: bytes):
        _, pairs = self._table(data)
        charset = "utf-8"
        for o, t in pairs:
            if o == b"":
                m = re.search(rb"charset=([\w-]+)", t)
                if m:
                    charset = m.group(1).decode("ascii")
        charset = require_codec(charset, "mo")
        return charset, pairs

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        charset, pairs = self._decoded(data)
        written = (opts or {}).get("view") == "written"
        out = []
        for o, t in pairs:
            if not o:
                continue
            ctx, _, ids = o.decode(charset, "replace").rpartition("\x04")
            parts = ids.split("\x00")
            if written:   # the translations, where there are any
                forms = t.decode(charset, "replace").split("\x00")
                parts = [f or p for f, p in zip(forms + [""] * len(parts), parts)]
            key = _key(ctx or None, ids.split("\x00")[0])
            out.append(Entry(key=key, text=parts[0], note=f"context: {ctx}" if ctx else ""))
            if len(parts) > 1:
                out.append(Entry(key=key + "#plural", text=parts[1]))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        charset, pairs = self._decoded(data)

        def _has_update(o: bytes) -> bool:
            o_text = o.decode(charset, "replace")
            k = _key(*self._ctx_id(o_text))
            return k in texts or ("\x00" in o_text and f"{k}#plural" in texts)

        if not any(_has_update(o) for o, _ in pairs if o):
            return data
        new_pairs = []
        for o, t in pairs:                        # the new catalog is UTF-8 as a whole
            o_text, t_text = o.decode(charset, "replace"), t.decode(charset, "replace")
            if o_text:
                ctx, msgid = self._ctx_id(o_text)
                key = _key(ctx, msgid)
                has_plural = "\x00" in o_text
                plural_key = f"{key}#plural"
                if key in texts or (has_plural and plural_key in texts):
                    forms = t_text.split("\x00")
                    single = texts[key] if key in texts else forms[0]
                    if has_plural:
                        n_forms = max(2, len(forms))
                        if plural_key in texts:
                            t_text = "\x00".join([single] + [texts[plural_key]] * (n_forms - 1))
                        elif len(forms) > 1 and any(forms[1:]):
                            t_text = "\x00".join([single] + forms[1:])
                        else:
                            t_text = "\x00".join([single] + [single] * (n_forms - 1))
                    else:
                        t_text = single
            else:
                t_text = re.sub(r"charset=[\w-]+", "charset=UTF-8", t_text)
            new_pairs.append((o_text.encode("utf-8"), t_text.encode("utf-8")))
        new_pairs.sort(key=lambda p: p[0])
        n = len(new_pairs)
        orig_off, trans_off = 28, 28 + 8 * n
        data_off = trans_off + 8 * n
        heads, trans_heads, blob = [], [], bytearray()
        for o, _ in new_pairs:
            heads.append((len(o), data_off + len(blob)))
            blob += o + b"\x00"
        for _, t in new_pairs:
            trans_heads.append((len(t), data_off + len(blob)))
            blob += t + b"\x00"
        out = bytearray(struct.pack("<7I", 0x950412DE, 0, n, orig_off, trans_off, 0, data_off))
        for l, off in heads:
            out += struct.pack("<2I", l, off)
        for l, off in trans_heads:
            out += struct.pack("<2I", l, off)
        out += blob
        return bytes(out)
