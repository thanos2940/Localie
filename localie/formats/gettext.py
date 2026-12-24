"""gettext catalogs: ``.po`` / ``.pot`` (text) and ``.mo`` (compiled).

The msgid is the source text; translations go into msgstr (msgstr[0]/[n] for plurals: the singular
text is the key itself, the plural text is ``<key>#plural``). Comments (``#.`` notes from the
developers, ``#:`` source references) become context for translators.
"""
from __future__ import annotations

import hashlib
import re
import struct

from .. import lang as lang_mod
from .base import (PH_BRACES, PH_PRINTF, PH_TAGS, BinaryReader, Entry, Format, FormatError, decode, encode,
                   newline_of, require_codec, splice)

_KW = re.compile(r'^(msgctxt|msgid_plural|msgid|msgstr(?:\[\d+\])?)\s+(".*")\s*$')
_CONT = re.compile(r'^\s*(".*")\s*$')
_PO_CHARSET = re.compile(r'(Content-Type:\s*[^"\r\n;]+;\s*charset=)([\w-]+)', re.I)
_PO_LANG = re.compile(r'^Language:\s*([A-Za-z0-9_-]+)', re.I | re.M)
_PO_NPLURALS = re.compile(r'Plural-Forms:\s*[^\r\n]*?nplurals\s*=\s*(\d+)', re.I)
_MSGSTR_IDX = re.compile(r'^msgstr\[(\d+)\]$')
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


def _header_meta(header_text: str) -> tuple[str, int | None]:
    if not header_text:
        return "", None
    m_lang = _PO_LANG.search(header_text)
    po_lang = m_lang.group(1).strip() if m_lang else ""
    m_np = _PO_NPLURALS.search(header_text)
    nplurals = int(m_np.group(1)) if m_np else None
    return po_lang, nplurals


def _resolve_plural_spec(
    opts: dict | None,
    header_text: str = "",
    slot_count: int = 0,
) -> tuple[tuple[str, ...], str | None]:
    """Return ``(categories, plural_forms_header)`` for reading or writing a gettext catalog."""
    opts = opts or {}
    cats: tuple[str, ...] | None = None
    header_expr: str | None = opts.get("plural_forms_header") or None

    raw_cats = opts.get("plural_categories")
    if raw_cats:
        cats = tuple(raw_cats)
    else:
        target_code = (opts.get("target_code") or "").strip()
        if target_code:
            prof = lang_mod.get(target_code)
            cats = prof.plural_categories
            header_expr = header_expr or prof.plural_forms_header
        else:
            po_lang, nplurals = _header_meta(header_text)
            if po_lang:
                norm = po_lang.lower().replace("_", "-")
                base = norm.split("-", 1)[0]
                if norm in lang_mod.PROFILES or norm in lang_mod.ALIASES or base in lang_mod.PROFILES or base in lang_mod.ALIASES:
                    prof = lang_mod.get(po_lang)
                    cats = prof.plural_categories
                    header_expr = header_expr or prof.plural_forms_header
            if cats is None and nplurals is not None and nplurals > 0:
                cats = lang_mod.categories_for_nplurals(nplurals)

    if cats is None:
        cats = lang_mod.DEFAULT_PLURAL_CATEGORIES
    if slot_count > len(cats):
        cats = lang_mod.categories_for_nplurals(slot_count)
    return cats, header_expr


def _update_po_header_raw(
    hdr_raw: str,
    hdr_text: str,
    *,
    force_utf8: bool,
    plural_header: str | None,
    nl: str,
) -> str:
    """Update Content-Type charset and/or Plural-Forms from decoded PO header text."""
    out_text = hdr_text
    if force_utf8:
        out_text = _PO_CHARSET.sub(
            lambda m: m.group(1) + "UTF-8" if m.group(2).lower() != "utf-8" else m.group(0),
            out_text,
            count=1,
        )
    if plural_header:
        if re.search(r"(?im)^Plural-Forms:\s*.*$", out_text):
            out_text = re.sub(
                r"(?im)^(Plural-Forms:\s*).*$",
                lambda m: m.group(1) + plural_header,
                out_text,
                count=1,
            )
        else:
            if out_text and not out_text.endswith("\n"):
                out_text += "\n"
            out_text += f"Plural-Forms: {plural_header}\n"
    if out_text == hdr_text:
        return hdr_raw
    return nl.join(['""', *(_q(line) for line in out_text.splitlines(keepends=True))])


class _PoEntry:
    def __init__(self):
        self.comments: list[str] = []
        self.flag_lines: list[tuple[int, int, str]] = []  # (start, end, stripped line) for '#,' flag lines
        self.fields: dict[str, list] = {}     # keyword -> [value, start, end] (span of all its literal lines)
        self.kw_starts: dict[str, int] = {}   # keyword -> start offset of the keyword line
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
            cur.kw_starts[kw] = start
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


def _po_msgstr_slots(e: _PoEntry) -> list[tuple[int, str, str]]:
    """Return sorted ``[(index, keyword, value), ...]`` for all ``msgstr[n]`` fields on a PO entry."""
    slots: list[tuple[int, str, str]] = []
    for kw, field in e.fields.items():
        m = _MSGSTR_IDX.match(kw)
        if m:
            slots.append((int(m.group(1)), kw, field[0]))
    slots.sort(key=lambda x: x[0])
    return slots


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
        """(key, text, note, entry, plural_source, plural_forms). The 'written' view shows msgstr where filled."""
        keyed = (opts or {}).get("source") == "msgstr"
        written = (opts or {}).get("view") == "written"
        parsed = _parse_po(text)
        hdr = next((e for e in parsed if e.fields["msgid"][0] == "" and "msgstr" in e.fields), None)
        hdr_text = hdr.fields["msgstr"][0] if hdr is not None else ""
        out = []
        for e in parsed:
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
            if plural is not None:
                slots = _po_msgstr_slots(e)
                max_n = (slots[-1][0] + 1) if slots else 0
                cats, _ = _resolve_plural_spec(opts, hdr_text, slot_count=max_n)
                mapped = {cats[idx]: val for idx, _, val in slots if idx < len(cats)}
                forms = mapped if any(mapped.values()) else None
                if keyed:     # the texts to translate are in msgstr[…]
                    filled = [val for _, _, val in slots if val]
                    single = filled[0] if filled else ""
                    plural = filled[-1] if filled else plural
                    forms = forms if written else None
                else:
                    single = msgid
                if written and forms:
                    single = lang_mod.primary_plural_text(forms, cats) or single
                out.append((key, single, note, e, plural, forms))
            else:
                single = e.fields.get("msgstr", [""])[0] if (keyed or written) else ""
                out.append((key, single if keyed else single or msgid, note, e, None, None))
        return out

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        text = decode(data).text
        return [
            Entry(key=k, text=t, note=n, plural=pl, plural_forms=pf)
            for k, t, n, _, pl, pf in self._items(text, opts)
            if t.strip()
        ]

    def write(self, data: bytes, texts: dict[str, str | dict[str, str]], opts: dict | None = None) -> bytes:
        doc = decode(data)
        nl = newline_of(doc.text)
        parsed = _parse_po(doc.text)
        hdr = next((e for e in parsed if e.fields["msgid"][0] == "" and "msgstr" in e.fields), None)
        hdr_text = hdr.fields["msgstr"][0] if hdr is not None else ""
        target_cats, target_plural_hdr = _resolve_plural_spec(opts, hdr_text)
        edits = []
        cleaned_flags: set[int] = set()
        wrote_plural = False
        for key, _, _, e, plural_src, _ in self._items(doc.text, opts):
            plural_legacy_key = f"{key}#plural"
            has_key = key in texts
            has_legacy = plural_src is not None and plural_legacy_key in texts
            if not has_key and not has_legacy:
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
            if plural_src is not None:
                val = texts.get(key)
                slots = _po_msgstr_slots(e)
                if isinstance(val, dict):
                    wrote_plural = True
                    existing_by_idx = {idx: existing_val for idx, _, existing_val in slots}
                    slot_vals = [
                        str(val[cat]) if cat in val else existing_by_idx.get(i, "")
                        for i, cat in enumerate(target_cats)
                    ]
                    replacement = nl.join(f"msgstr[{i}] {_q(v)}" for i, v in enumerate(slot_vals))
                    if slots:
                        span_start = min(e.kw_starts[kw] for _, kw, _ in slots)
                        span_end = max(e.fields[kw][2] for _, kw, _ in slots)
                        if replacement != doc.text[span_start:span_end]:
                            edits.append((span_start, span_end, replacement))
                    else:
                        _, _, pl_end = e.fields["msgid_plural"]
                        edits.append((pl_end, pl_end, nl + replacement))
                else:
                    if has_key and "msgstr[0]" in e.fields:
                        new = _q(str(val))
                        _, s, end = e.fields["msgstr[0]"]
                        if new != doc.text[s:end]:
                            edits.append((s, end, new))
                    if has_legacy and "msgstr[1]" in e.fields:
                        new_pl = _q(str(texts[plural_legacy_key]))
                        _, s, end = e.fields["msgstr[1]"]
                        if new_pl != doc.text[s:end]:
                            edits.append((s, end, new_pl))
            else:
                if "msgstr" in e.fields:
                    new = _q(str(texts[key]))
                    _, s, end = e.fields["msgstr"]
                    if new != doc.text[s:end]:
                        edits.append((s, end, new))
        if not edits and not (wrote_plural and target_plural_hdr):
            return data
        updated = splice(doc.text, edits) if edits else doc.text
        raw, used_enc = encode(doc, updated)
        need_utf8_hdr = used_enc == "utf-8" and (used_enc != doc.encoding or not updated.isascii())
        need_plural_hdr = bool(wrote_plural and target_plural_hdr)
        if hdr is not None and (need_utf8_hdr or need_plural_hdr):
            _, hs, hend = hdr.fields["msgstr"]
            hdr_raw = doc.text[hs:hend]
            new_hdr = _update_po_header_raw(
                hdr_raw,
                hdr_text,
                force_utf8=need_utf8_hdr,
                plural_header=target_plural_hdr if need_plural_hdr else None,
                nl=nl,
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
        hdr_text = ""
        for o, t in pairs:
            if o == b"":
                m = re.search(rb"charset=([\w-]+)", t)
                if m:
                    charset = m.group(1).decode("ascii")
        charset = require_codec(charset, "mo")
        for o, t in pairs:
            if o == b"":
                hdr_text = t.decode(charset, "replace")
                break
        return charset, pairs, hdr_text

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        charset, pairs, hdr_text = self._decoded(data)
        written = (opts or {}).get("view") == "written"
        out = []
        for o, t in pairs:
            if not o:
                continue
            ctx, _, ids = o.decode(charset, "replace").rpartition("\x04")
            parts = ids.split("\x00")
            key = _key(ctx or None, parts[0])
            note = f"context: {ctx}" if ctx else ""
            if len(parts) > 1:
                t_forms = t.decode(charset, "replace").split("\x00")
                cats, _ = _resolve_plural_spec(opts, hdr_text, slot_count=len(t_forms))
                mapped = {cats[i]: v for i, v in enumerate(t_forms) if i < len(cats)}
                forms = mapped if any(v for v in mapped.values()) else None
                if written and forms:
                    primary_cat = "one" if "one" in cats else ("other" if "other" in cats else cats[0])
                    single = forms.get(primary_cat) or parts[0]
                else:
                    single = parts[0]
                out.append(Entry(key=key, text=single, note=note, plural=parts[1], plural_forms=forms))
            else:
                t_str = t.decode(charset, "replace") if written else ""
                out.append(Entry(key=key, text=t_str or parts[0], note=note))
        return out

    def write(self, data: bytes, texts: dict[str, str | dict[str, str]], opts: dict | None = None) -> bytes:
        charset, pairs, hdr_text = self._decoded(data)
        target_cats, target_plural_hdr = _resolve_plural_spec(opts, hdr_text)

        def _has_update(o: bytes) -> bool:
            o_text = o.decode(charset, "replace")
            k = _key(*self._ctx_id(o_text))
            return k in texts or ("\x00" in o_text and f"{k}#plural" in texts)

        if not any(_has_update(o) for o, _ in pairs if o):
            return data

        wrote_plural = any(
            "\x00" in o.decode(charset, "replace")
            and isinstance(texts.get(_key(*self._ctx_id(o.decode(charset, "replace")))), dict)
            for o, _ in pairs if o
        )

        new_pairs = []
        for o, t in pairs:                        # the new catalog is UTF-8 as a whole
            o_text, t_text = o.decode(charset, "replace"), t.decode(charset, "replace")
            if o_text:
                ctx, msgid = self._ctx_id(o_text)
                key = _key(ctx, msgid)
                has_plural = "\x00" in o_text
                plural_key = f"{key}#plural"
                if key in texts or (has_plural and plural_key in texts):
                    if has_plural:
                        val = texts.get(key)
                        if isinstance(val, dict):
                            existing_forms = t_text.split("\x00")
                            t_text = "\x00".join(
                                str(val[cat]) if cat in val else (existing_forms[i] if i < len(existing_forms) else "")
                                for i, cat in enumerate(target_cats)
                            )
                        else:
                            forms = t_text.split("\x00")
                            n_forms = max(2, len(forms))
                            if len(forms) < n_forms:
                                forms = forms + [""] * (n_forms - len(forms))
                            if key in texts:
                                forms[0] = str(val)
                            if plural_key in texts:
                                forms[1] = str(texts[plural_key])
                            t_text = "\x00".join(forms)
                    else:
                        t_text = str(texts[key])
            else:
                t_text = re.sub(r"charset=[\w-]+", "charset=UTF-8", t_text)
                if wrote_plural and target_plural_hdr:
                    if re.search(r"(?im)^Plural-Forms:\s*.*$", t_text):
                        t_text = re.sub(r"(?im)^(Plural-Forms:\s*).*$", rf"\g<1>{target_plural_hdr}", t_text, count=1)
                    else:
                        if t_text and not t_text.endswith("\n"):
                            t_text += "\n"
                        t_text += f"Plural-Forms: {target_plural_hdr}\n"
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
