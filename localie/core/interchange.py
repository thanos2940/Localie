"""Unified string and glossary interchange (CSV, XLIFF 1.2/2.0, PO, TSV, TBX)."""
from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
import csv
import io
import json
from pathlib import Path
import re
import sqlite3
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr as xml_quoteattr

from .. import formats
from ..formats import csvtable, gettext as po_fmt, language
from ..formats.base import decode
from . import db, glossary, langs, markup, plurals, qa, risk, tm
from .project import Project, clear_caches, slugify, unit_hash

STRING_EXPORT_FORMATS = ("csv", "xliff", "po", "tmx")
STRING_EXPORT_SCOPES = ("active", "untranslated", "translated", "flagged")
CONFLICT_MODES = ("fill_empty", "overwrite_unapproved", "overwrite_all")
GLOSSARY_FORMATS = ("csv", "tsv", "tbx")
GLOSSARY_STATUSES = ("candidate", "proposed", "approved", "rejected")
GLOSSARY_IMPORT_STATUSES = ("proposed", "approved")
PAGE_SIZE = 2000
WRITE_CHUNK = 500
REF_IMPORT_CHUNK = 2000
WAL_CHECKPOINT_ROWS = 10000
GLOSSARY_CONFLICT_MODES = ("preserve_approved", "add_only", "overwrite_all")

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_XLIFF_READONLY_NOTE_SOURCES = frozenset({"status", "speaker", "context", "qa"})
_PO_READONLY_COMMENT_PREFIXES = ("status:", "speaker:", "context:", "qa:")
_XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_UID_HEADERS = {"uid", "id", "key", "string_id", "stringid", "handle", "contentuid"}
_SOURCE_HEADERS = {"source", "original", "english", "en", "msgid"}
_TARGET_HEADERS = {"target", "translation", "translated", "msgstr"}
_NOTE_HEADERS = {"note", "notes", "comment", "comments"}
_TAG_HEADERS = {"tags", "tag", "labels", "label"}


def _xml_clean(text: str | None) -> str:
    return _XML_ILLEGAL.sub("", text or "")


def _xml_text(text: str | None) -> str:
    return xml_escape(_xml_clean(text))


def _xml_attr(text: str | None) -> str:
    return xml_quoteattr(_xml_clean(text))


_BCP47_RE = re.compile(r"[a-z]{2,3}(?:-[a-z0-9]{1,8})*")
_XML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_LANG_NAME_TO_CODE = {name.strip().lower(): code for code, name in language.NAMES.items()}
_SOURCE_PLURAL_HEADERS = {"source_plural", "msgid_plural", "plural_source"}
_PLURAL_TARGET_HEADERS = {f"target_{cat}": cat for cat in langs.CLDR_PLURAL_ORDER}


def _normalize_lang_tag(tag: str | None) -> str:
    norm = (tag or "").strip().replace("_", "-").lower()
    if norm and _BCP47_RE.fullmatch(norm):
        return norm
    return ""


def _resolve_lang_tag(value: str | None) -> str:
    """Resolve a BCP-47 tag, full language name, or known alias to a normalized BCP-47 tag."""
    raw = (value or "").strip()
    if not raw:
        return ""
    direct = _normalize_lang_tag(raw)
    if direct:
        return direct
    by_name = _LANG_NAME_TO_CODE.get(raw.lower())
    if by_name:
        return _normalize_lang_tag(by_name)
    from_tm = _normalize_lang_tag(tm.source_lang_tag(raw))
    if from_tm:
        return from_tm
    tok = language.from_token(raw, short_ok=True)
    if tok:
        return _normalize_lang_tag(tok)
    return ""


def _source_lang_code(project: Project) -> str:
    return _resolve_lang_tag(project.config.get("source_lang")) or "en"


def _plural_categories_for_code(code: str | None) -> tuple[str, ...]:
    if not code:
        return langs.CLDR_PLURAL_ORDER
    try:
        return langs.get(code).plural_categories
    except Exception:
        return langs.CLDR_PLURAL_ORDER


_XML_NS = "{http://www.w3.org/XML/1998/namespace}"


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _counting_pages(pages: Iterator[list], counter: list[int]) -> Iterator[list]:
    for page in pages:
        counter[0] += len(page)
        yield page


def _needs_csv_guard(text: str) -> bool:
    stripped = text.lstrip("'")
    return bool(stripped) and stripped[0] in _FORMULA_PREFIXES


def _csv_safe(value: str | None) -> str:
    text = value or ""
    if text and _needs_csv_guard(text):
        return "'" + text
    return text


def _csv_unescape(value: str | None) -> str:
    text = value or ""
    if text.startswith("'") and _needs_csv_guard(text[1:]):
        return text[1:]
    return text


def _parse_export_flags(raw_flags: str | None) -> list[dict]:
    if not raw_flags:
        return []
    try:
        parsed = json.loads(raw_flags)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [f for f in parsed if isinstance(f, dict)]


def _format_flag_item(flag: dict) -> str:
    level = str(flag.get("level") or "").strip().lower()
    code = str(flag.get("code") or "").strip()
    msg = str(flag.get("msg") or "").strip()
    prefix = f"[{level}:{code}]" if level and code else (f"[{code}]" if code else (f"[{level}]" if level else ""))
    if prefix and msg:
        return f"{prefix} {msg}"
    return msg or prefix


def _format_flags(raw_flags: str | None) -> str:
    parts = [s for s in (_format_flag_item(f) for f in _parse_export_flags(raw_flags)) if s]
    return "; ".join(parts)


def _reject_dtd(*_args, **_kwargs) -> None:
    raise ValueError("XML DTD and entity declarations are not allowed")


def _safe_xml_fromstring(text: str) -> ET.Element:
    """Parse XML with stdlib Expat while rejecting all DTD and entity declarations."""
    tb = ET.TreeBuilder()
    parser = expat.ParserCreate(namespace_separator="}")
    parser.buffer_text = True
    parser.StartDoctypeDeclHandler = _reject_dtd
    parser.EntityDeclHandler = _reject_dtd
    parser.UnparsedEntityDeclHandler = _reject_dtd
    parser.ExternalEntityRefHandler = _reject_dtd

    def _start(tag: str, attrib: dict[str, str]) -> None:
        if "}" in tag:
            uri, local = tag.rsplit("}", 1)
            tag = "{" + uri + "}" + local
        if attrib:
            normalized: dict[str, str] = {}
            for k, v in attrib.items():
                if "}" in k:
                    uri, local = k.rsplit("}", 1)
                    k = "{" + uri + "}" + local
                normalized[k] = v
            attrib = normalized
        tb.start(tag, attrib)

    def _end(tag: str) -> None:
        if "}" in tag:
            uri, local = tag.rsplit("}", 1)
            tag = "{" + uri + "}" + local
        tb.end(tag)

    parser.StartElementHandler = _start
    parser.EndElementHandler = _end
    parser.CharacterDataHandler = tb.data
    try:
        parser.Parse(text, True)
    except expat.ExpatError as exc:
        raise ET.ParseError(str(exc)) from None
    return tb.close()


# ---------------------------------------------------------------------------
# String Export (CSV, XLIFF 1.2, PO)
# ---------------------------------------------------------------------------

def _export_units_where(scope: str) -> str:
    if scope not in STRING_EXPORT_SCOPES:
        raise ValueError(f"unsupported export scope: {scope!r} (expected one of {', '.join(STRING_EXPORT_SCOPES)})")
    if scope == "active":
        return "status NOT IN ('skip', 'obsolete')"
    if scope == "untranslated":
        return "status IN ('new', 'claimed')"
    if scope == "translated":
        return "status IN ('translated', 'checked', 'reviewed')"
    # flagged
    return "status != 'obsolete' AND flags IS NOT NULL AND flags != '[]'"


def _iter_units_for_export(project: Project, scope: str, page_size: int = PAGE_SIZE) -> Iterator[list]:
    where = _export_units_where(scope)
    sql = (
        f"SELECT id, uid, source, source_plural, target, plural_forms, status, note, speaker, context, flags "
        f"FROM units WHERE id > ? AND ({where}) ORDER BY id LIMIT ?"
    )
    last_id = 0
    while True:
        page = project.conn.execute(sql, (last_id, page_size)).fetchall()
        if not page:
            break
        yield page
        last_id = page[-1]["id"]


def _stream_strings_csv(
    conn,
    pages: Iterator[list],
    *,
    plural_categories: tuple[str, ...] = (),
    primary_plural_category: str = "other",
) -> Iterator[bytes]:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    if plural_categories:
        writer.writerow([
            "uid", "source", "source_plural", "target",
            *[f"target_{cat}" for cat in plural_categories],
            "status", "note", "tags", "speaker", "context", "flags",
        ])
    else:
        writer.writerow(["uid", "source", "target", "status", "note", "tags", "speaker", "context", "flags"])
    yield buf.getvalue().encode("utf-8")
    for page in pages:
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\n")
        labels_by_id = db.load_unit_labels(conn, [r["id"] for r in page])
        for r in page:
            if plural_categories:
                src_plural = r["source_plural"] or ""
                if src_plural:
                    forms = plurals.parse(r["plural_forms"]) or (
                        {primary_plural_category: r["target"]} if r["target"] else {}
                    )
                    plural_cells = [_csv_safe(forms.get(cat, "")) for cat in plural_categories]
                else:
                    plural_cells = [""] * len(plural_categories)
                writer.writerow([
                    _csv_safe(r["uid"]),
                    _csv_safe(r["source"]),
                    _csv_safe(src_plural),
                    _csv_safe(r["target"]),
                    *plural_cells,
                    _csv_safe(r["status"]),
                    _csv_safe(r["note"]),
                    _csv_safe(", ".join(labels_by_id.get(r["id"], ()))),
                    _csv_safe(r["speaker"]),
                    _csv_safe(r["context"]),
                    _csv_safe(_format_flags(r["flags"])),
                ])
            else:
                writer.writerow([
                    _csv_safe(r["uid"]),
                    _csv_safe(r["source"]),
                    _csv_safe(r["target"]),
                    _csv_safe(r["status"]),
                    _csv_safe(r["note"]),
                    _csv_safe(", ".join(labels_by_id.get(r["id"], ()))),
                    _csv_safe(r["speaker"]),
                    _csv_safe(r["context"]),
                    _csv_safe(_format_flags(r["flags"])),
                ])
        yield buf.getvalue().encode("utf-8")


def _xliff_state(status: str, target: str) -> str:
    if not (target or "").strip():
        return "new"
    if status == "reviewed":
        return "final"
    if status == "checked":
        return "signed-off"
    return "translated"


def _stream_strings_xliff(project: Project, pages: Iterator[list]) -> Iterator[bytes]:
    src_lang = _source_lang_code(project)
    tgt_lang = project.config.get("target_code") or "el"
    header = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">\n'
        f'  <file original={_xml_attr(project.slug)} source-language={_xml_attr(src_lang)} '
        f'target-language={_xml_attr(tgt_lang)} datatype="plaintext">\n'
        "    <body>\n"
    )
    yield header.encode("utf-8")
    for page in pages:
        lines: list[str] = []
        cats = project.lang.plural_categories
        has_one = "one" in cats
        for r in page:
            uid = r["uid"]
            source = r["source"] or ""
            source_plural = r["source_plural"] or ""
            target = r["target"] or ""
            status = r["status"] or "new"
            note = r["note"] or ""
            speaker = r["speaker"] or ""
            context = r["context"] or ""
            flags_text = _format_flags(r["flags"])
            approved = "yes" if status == "reviewed" else "no"
            if source_plural:
                forms = plurals.parse(r["plural_forms"]) or (
                    {project.lang.primary_plural_category: target} if target else {}
                )
                lines.append(f'      <group id={_xml_attr(uid)} restype="x-gettext-plurals">')
                lines.append(f'        <note from="status">{_xml_text(status)}</note>')
                if not has_one:
                    lines.append(f'        <note from="source-plural">{_xml_text(source_plural)}</note>')
                if speaker:
                    lines.append(f'        <note from="speaker">{_xml_text(speaker)}</note>')
                if context:
                    lines.append(f'        <note from="context">{_xml_text(context)}</note>')
                if flags_text:
                    lines.append(f'        <note from="qa">{_xml_text(flags_text)}</note>')
                if note:
                    lines.append(f'        <note from="localie">{_xml_text(note)}</note>')
                for idx, cat in enumerate(cats):
                    cat_src = source if (cat == "one" or (not has_one and idx == 0)) else source_plural
                    cat_tgt = forms.get(cat, "")
                    cat_state = _xliff_state(status, cat_tgt)
                    lines.append(
                        f'        <trans-unit id={_xml_attr(f"{uid}[{cat}]")} resname={_xml_attr(cat)} approved="{approved}">'
                    )
                    lines.append(f"          <source>{_xml_text(cat_src)}</source>")
                    lines.append(f'          <target state="{cat_state}">{_xml_text(cat_tgt)}</target>')
                    lines.append("        </trans-unit>")
                lines.append("      </group>")
            else:
                state = _xliff_state(status, target)
                lines.append(f'      <trans-unit id={_xml_attr(uid)} approved="{approved}">')
                lines.append(f"        <source>{_xml_text(source)}</source>")
                lines.append(f'        <target state="{state}">{_xml_text(target)}</target>')
                lines.append(f'        <note from="status">{_xml_text(status)}</note>')
                if speaker:
                    lines.append(f'        <note from="speaker">{_xml_text(speaker)}</note>')
                if context:
                    lines.append(f'        <note from="context">{_xml_text(context)}</note>')
                if flags_text:
                    lines.append(f'        <note from="qa">{_xml_text(flags_text)}</note>')
                if note:
                    lines.append(f'        <note from="localie">{_xml_text(note)}</note>')
                lines.append("      </trans-unit>")
        if lines:
            yield ("\n".join(lines) + "\n").encode("utf-8")
    yield b"    </body>\n  </file>\n</xliff>\n"


def _stream_strings_po(project: Project, pages: Iterator[list]) -> Iterator[bytes]:
    proj_name = (project.name or "").replace("\r\n", "\n").replace("\r", "\n")
    tgt_lang = (project.config.get("target_code") or "el").replace("\r\n", "\n").replace("\r", "\n")
    header_lines = [
        f"Project-Id-Version: {proj_name}\n",
        f"Language: {tgt_lang}\n",
        "MIME-Version: 1.0\n",
        "Content-Type: text/plain; charset=UTF-8\n",
        "Content-Transfer-Encoding: 8bit\n",
        f"Plural-Forms: {project.lang.plural_forms_header}\n",
    ]
    header_block = 'msgid ""\nmsgstr ""\n' + "\n".join(po_fmt._q(line) for line in header_lines) + "\n"
    yield header_block.encode("utf-8")
    for page in pages:
        chunks: list[str] = []
        for r in page:
            uid = r["uid"]
            source = r["source"] or ""
            target = r["target"] or ""
            status = r["status"] or "new"
            note = r["note"] or ""
            speaker = r["speaker"] or ""
            context = r["context"] or ""
            flag_items = [s for s in (_format_flag_item(f) for f in _parse_export_flags(r["flags"])) if s]
            entry_lines = [f"#. status: {status}"]
            if speaker:
                for sline in speaker.replace("\r\n", "\n").replace("\r", "\n").splitlines():
                    entry_lines.append(f"#. speaker: {sline}")
            if context:
                for cline in context.replace("\r\n", "\n").replace("\r", "\n").splitlines():
                    entry_lines.append(f"#. context: {cline}")
            for fitem in flag_items:
                for fline in fitem.replace("\r\n", "\n").replace("\r", "\n").splitlines():
                    entry_lines.append(f"#. qa: {fline}")
            if note:
                for nline in note.replace("\r\n", "\n").replace("\r", "\n").splitlines():
                    entry_lines.append(f"#. note: {nline}")
            entry_lines.append(f"#: {uid}")
            entry_lines.append(f"msgctxt {po_fmt._q(uid)}")
            entry_lines.append(f"msgid {po_fmt._q(source)}")
            if r["source_plural"]:
                entry_lines.append(f"msgid_plural {po_fmt._q(r['source_plural'])}")
                forms = plurals.parse(r["plural_forms"]) or ({project.lang.primary_plural_category: target} if target else {})
                for idx, cat in enumerate(project.lang.plural_categories):
                    entry_lines.append(f"msgstr[{idx}] {po_fmt._q(forms.get(cat, ''))}")
            else:
                entry_lines.append(f"msgstr {po_fmt._q(target)}")
            chunks.append("\n" + "\n".join(entry_lines) + "\n")
        if chunks:
            yield "".join(chunks).encode("utf-8")


def _tmx_timestamp(iso: str | None) -> str:
    if not iso:
        return ""
    digits = re.sub(r"[^0-9]", "", iso)
    if len(digits) >= 14:
        return f"{digits[:8]}T{digits[8:14]}Z"
    return ""


def build_tmx(entries: list[dict], source_lang: str, target_code: str) -> bytes:
    """Serialize translation entries into a standards-compliant TMX 1.4b document."""
    src_code = _resolve_lang_tag(source_lang) or tm.source_lang_tag(source_lang)
    tgt_code = tm.normalize_target_code(target_code)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<tmx version="1.4">',
        f'  <header creationtool="Localie" creationtoolversion="1.0" datatype="plaintext" '
        f'segtype="sentence" adminlang="en" srclang={_xml_attr(src_code)} o-tmf="Localie"/>',
        "  <body>",
    ]
    for r in entries:
        source = r.get("source") or ""
        target = r.get("target") or ""
        if not source.strip():
            continue
        attrs = []
        tuid = r.get("uid") or r.get("tuid") or ""
        if tuid:
            attrs.append(f"tuid={_xml_attr(str(tuid))}")
        cdate = _tmx_timestamp(r.get("updated_at"))
        if cdate:
            attrs.append(f"changedate={_xml_attr(cdate)}")
        origin = r.get("origin") or ""
        if origin:
            attrs.append(f"creationid={_xml_attr(origin)}")
        attr_str = (" " + " ".join(attrs)) if attrs else ""
        lines.append(f"    <tu{attr_str}>")
        if r.get("project_slug"):
            lines.append(f'      <prop type="x-project">{_xml_text(r["project_slug"])}</prop>')
        if r.get("status"):
            lines.append(f'      <prop type="x-status">{_xml_text(r["status"])}</prop>')
        if r.get("note"):
            lines.append(f"      <note>{_xml_text(r['note'])}</note>")
        lines.append(f"      <tuv xml:lang={_xml_attr(src_code)}>")
        lines.append(f"        <seg>{_xml_text(source)}</seg>")
        lines.append("      </tuv>")
        lines.append(f"      <tuv xml:lang={_xml_attr(tgt_code)}>")
        lines.append(f"        <seg>{_xml_text(target)}</seg>")
        lines.append("      </tuv>")
        lines.append("    </tu>")
    lines.extend([
        "  </body>",
        "</tmx>",
        "",
    ])
    return "\n".join(lines).encode("utf-8")


def _stream_strings_tmx(project: Project, pages: Iterator[list]) -> Iterator[bytes]:
    src_code = _source_lang_code(project)
    tgt_code = tm.normalize_target_code(project.config.get("target_code") or "el")
    header = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<tmx version="1.4">\n'
        f'  <header creationtool="Localie" creationtoolversion="1.0" datatype="plaintext" '
        f'segtype="sentence" adminlang="en" srclang={_xml_attr(src_code)} o-tmf="Localie"/>\n'
        "  <body>\n"
    )
    yield header.encode("utf-8")
    slug = project.slug
    cats = project.lang.plural_categories
    for page in pages:
        lines: list[str] = []
        for r in page:
            source = r["source"] or ""
            source_plural = r["source_plural"] or ""
            target = r["target"] or ""
            if not source.strip():
                continue
            attrs = []
            tuid = r["uid"] or ""
            if tuid:
                attrs.append(f"tuid={_xml_attr(str(tuid))}")
            attr_str = (" " + " ".join(attrs)) if attrs else ""
            flags_text = _format_flags(r["flags"])
            if source_plural:
                forms = plurals.parse(r["plural_forms"]) or (
                    {project.lang.primary_plural_category: target} if target else {}
                )
                for cat in cats:
                    lines.append(f"    <tu{attr_str}>")
                    if slug:
                        lines.append(f'      <prop type="x-project">{_xml_text(slug)}</prop>')
                    if r["status"]:
                        lines.append(f'      <prop type="x-status">{_xml_text(r["status"])}</prop>')
                    lines.append(f'      <prop type="x-plural-category">{_xml_text(cat)}</prop>')
                    lines.append(f'      <prop type="x-source-plural">{_xml_text(source_plural)}</prop>')
                    if r["speaker"]:
                        lines.append(f'      <prop type="x-speaker">{_xml_text(r["speaker"])}</prop>')
                    if r["context"]:
                        lines.append(f'      <prop type="x-context">{_xml_text(r["context"])}</prop>')
                    if flags_text:
                        lines.append(f'      <prop type="x-qa">{_xml_text(flags_text)}</prop>')
                    if r["note"]:
                        lines.append(f"      <note>{_xml_text(r['note'])}</note>")
                    lines.append(f"      <tuv xml:lang={_xml_attr(src_code)}>")
                    lines.append(f"        <seg>{_xml_text(source)}</seg>")
                    lines.append("      </tuv>")
                    lines.append(f"      <tuv xml:lang={_xml_attr(tgt_code)}>")
                    lines.append(f"        <seg>{_xml_text(forms.get(cat, ''))}</seg>")
                    lines.append("      </tuv>")
                    lines.append("    </tu>")
            else:
                lines.append(f"    <tu{attr_str}>")
                if slug:
                    lines.append(f'      <prop type="x-project">{_xml_text(slug)}</prop>')
                if r["status"]:
                    lines.append(f'      <prop type="x-status">{_xml_text(r["status"])}</prop>')
                if r["speaker"]:
                    lines.append(f'      <prop type="x-speaker">{_xml_text(r["speaker"])}</prop>')
                if r["context"]:
                    lines.append(f'      <prop type="x-context">{_xml_text(r["context"])}</prop>')
                if flags_text:
                    lines.append(f'      <prop type="x-qa">{_xml_text(flags_text)}</prop>')
                if r["note"]:
                    lines.append(f"      <note>{_xml_text(r['note'])}</note>")
                lines.append(f"      <tuv xml:lang={_xml_attr(src_code)}>")
                lines.append(f"        <seg>{_xml_text(source)}</seg>")
                lines.append("      </tuv>")
                lines.append(f"      <tuv xml:lang={_xml_attr(tgt_code)}>")
                lines.append(f"        <seg>{_xml_text(target)}</seg>")
                lines.append("      </tuv>")
                lines.append("    </tu>")
        if lines:
            yield ("\n".join(lines) + "\n").encode("utf-8")
    yield b"  </body>\n</tmx>\n"


def _prepare_string_stream(
    project: Project,
    fmt: str = "csv",
    scope: str = "active",
    *,
    page_size: int = PAGE_SIZE,
) -> tuple[Iterator[bytes], str, str, list[int]]:
    norm_fmt = (fmt or "csv").strip().lower()
    if norm_fmt in ("xlf", "xliff12", "xliff-1.2"):
        norm_fmt = "xliff"
    if norm_fmt in ("tmx14", "tmx-1.4"):
        norm_fmt = "tmx"
    if norm_fmt not in STRING_EXPORT_FORMATS:
        raise ValueError(f"unsupported export format: {fmt!r} (expected csv, xliff, po, or tmx)")
    norm_scope = (scope or "active").strip().lower()
    where = _export_units_where(norm_scope)  # validate eagerly before returning stream
    counter = [0]
    pages = _counting_pages(_iter_units_for_export(project, norm_scope, page_size=page_size), counter)
    suffix = f"-{norm_scope}" if norm_scope != "active" else ""
    if norm_fmt == "csv":
        has_plurals = project.conn.execute(
            f"SELECT 1 FROM units WHERE ({where}) AND source_plural IS NOT NULL AND source_plural != '' LIMIT 1"
        ).fetchone() is not None
        plural_cats = project.lang.plural_categories if has_plurals else ()
        return (
            _stream_strings_csv(
                project.conn,
                pages,
                plural_categories=plural_cats,
                primary_plural_category=project.lang.primary_plural_category,
            ),
            f"{project.slug}{suffix}.csv",
            "text/csv; charset=utf-8",
            counter,
        )
    if norm_fmt == "xliff":
        return (
            _stream_strings_xliff(project, pages),
            f"{project.slug}{suffix}.xliff",
            "application/xliff+xml; charset=utf-8",
            counter,
        )
    if norm_fmt == "tmx":
        return (
            _stream_strings_tmx(project, pages),
            f"{project.slug}{suffix}.tmx",
            "application/x-tmx+xml; charset=utf-8",
            counter,
        )
    return (
        _stream_strings_po(project, pages),
        f"{project.slug}{suffix}.po",
        "text/x-gettext-translation; charset=utf-8",
        counter,
    )


def stream_strings(
    project: Project,
    fmt: str = "csv",
    scope: str = "active",
    *,
    page_size: int = PAGE_SIZE,
) -> tuple[Iterator[bytes], str, str]:
    """Stream project strings in CSV, XLIFF 1.2, PO, or TMX 1.4b format.

    Returns ``(chunk_iterator, filename, media_type)``.
    """
    chunks, filename, media_type, _ = _prepare_string_stream(project, fmt, scope, page_size=page_size)
    return chunks, filename, media_type


def export_strings(project: Project, fmt: str = "csv", scope: str = "active") -> tuple[bytes, str, str, int]:
    """Export project strings in CSV, XLIFF 1.2, PO, or TMX 1.4b format.

    Returns ``(data_bytes, filename, media_type, row_count)``.
    """
    chunks, filename, media_type, counter = _prepare_string_stream(project, fmt, scope)
    return b"".join(chunks), filename, media_type, counter[0]


def _stream_workspace_tm_tmx_pages(
    pages: Iterator[list[dict]],
    source_lang: str,
    target_code: str,
) -> Iterator[bytes]:
    src_code = tm.source_lang_tag(source_lang)
    tgt_code = tm.normalize_target_code(target_code)
    header = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<tmx version="1.4">\n'
        f'  <header creationtool="Localie" creationtoolversion="1.0" datatype="plaintext" '
        f'segtype="sentence" adminlang="en" srclang={_xml_attr(src_code)} o-tmf="Localie"/>\n'
        "  <body>\n"
    )
    try:
        yield header.encode("utf-8")
        for page in pages:
            lines: list[str] = []
            for r in page:
                source = r.get("source") or ""
                target = r.get("target") or ""
                if not source.strip():
                    continue
                attrs = []
                tuid = r.get("uid") or r.get("tuid") or ""
                if tuid:
                    attrs.append(f"tuid={_xml_attr(str(tuid))}")
                cdate = _tmx_timestamp(r.get("updated_at"))
                if cdate:
                    attrs.append(f"changedate={_xml_attr(cdate)}")
                origin = r.get("origin") or ""
                if origin:
                    attrs.append(f"creationid={_xml_attr(origin)}")
                attr_str = (" " + " ".join(attrs)) if attrs else ""
                lines.append(f"    <tu{attr_str}>")
                if r.get("project_slug"):
                    lines.append(f'      <prop type="x-project">{_xml_text(r["project_slug"])}</prop>')
                if r.get("status"):
                    lines.append(f'      <prop type="x-status">{_xml_text(r["status"])}</prop>')
                if r.get("note"):
                    lines.append(f"      <note>{_xml_text(r['note'])}</note>")
                lines.append(f"      <tuv xml:lang={_xml_attr(src_code)}>")
                lines.append(f"        <seg>{_xml_text(source)}</seg>")
                lines.append("      </tuv>")
                lines.append(f"      <tuv xml:lang={_xml_attr(tgt_code)}>")
                lines.append(f"        <seg>{_xml_text(target)}</seg>")
                lines.append("      </tuv>")
                lines.append("    </tu>")
            if lines:
                yield ("\n".join(lines) + "\n").encode("utf-8")
        yield b"  </body>\n</tmx>\n"
    finally:
        close = getattr(pages, "close", None)
        if callable(close):
            close()


def stream_workspace_tm_tmx(
    project: Project,
    *,
    page_size: int = tm.TM_PAGE_SIZE,
) -> tuple[Iterator[bytes], str, str]:
    """Stream the workspace shared TM for the project's language pair as TMX 1.4b.

    Returns ``(chunk_iterator, filename, media_type)``.
    """
    src_code, tgt_code = tm.project_lang_pair(project)
    pages = tm.iter_workspace_entries(project, page_size=page_size)
    chunks = _stream_workspace_tm_tmx_pages(pages, src_code, tgt_code)
    filename = f"workspace-tm-{src_code}-{tgt_code}.tmx"
    return chunks, filename, "application/x-tmx+xml; charset=utf-8"


def export_workspace_tm_tmx(project: Project) -> tuple[bytes, str, str, int]:
    """Export the workspace shared TM for the project's language pair as TMX 1.4b."""
    src_code, tgt_code = tm.project_lang_pair(project)
    entries = tm.list_workspace_entries(project)
    data = build_tmx(entries, src_code, tgt_code)
    filename = f"workspace-tm-{src_code}-{tgt_code}.tmx"
    return data, filename, "application/x-tmx+xml; charset=utf-8", len(entries)


# ---------------------------------------------------------------------------
# String Import (CSV/TSV, XLIFF 1.2/2.0, PO)
# ---------------------------------------------------------------------------

def _detect_string_import_format(filename: str, data: bytes, fmt_hint: str | None = None) -> str:
    if fmt_hint:
        h = fmt_hint.strip().lower()
        if h in ("xlf", "xliff", "xliff12", "xliff20"):
            return "xliff"
        if h in ("csv", "tsv"):
            return "csv"
        if h in ("po", "pot"):
            return "po"
        if h in ("tmx", "tmx14", "tmx-1.4"):
            return "tmx"
        raise ValueError(f"unsupported import format: {fmt_hint!r}")
    low = (filename or "").lower()
    if low.endswith((".xlf", ".xliff")):
        return "xliff"
    if low.endswith(".tmx"):
        return "tmx"
    if low.endswith((".po", ".pot")):
        return "po"
    if low.endswith((".csv", ".tsv", ".tab")):
        return "csv"
    head = decode(data[:4096]).text
    if "<tmx" in head:
        return "tmx"
    if "<xliff" in head:
        return "xliff"
    if "msgid " in head and "msgstr" in head:
        return "po"
    return "csv"


def _parse_csv_import(data: bytes, filename: str, target_code: str, target_lang: str) -> list[dict]:
    csv_format = formats.get("csv")
    doc = decode(data)
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    delim = csvtable.sniff_delimiter(doc.text[:20000], ext)
    quoting = csv_format._quoting(doc.text[:200000], delim)
    rows = csvtable.parse(doc.text, delim, quoting)
    if not rows:
        raise ValueError("uploaded CSV file is empty")
    header = [c.value.strip() for c in rows[0]]
    low = [h.lower() for h in header]
    uid_col = next((i for i, h in enumerate(low) if h in _UID_HEADERS), None)
    tgt_aliases = set(_TARGET_HEADERS) | {target_code.lower(), target_lang.lower()}
    tgt_col = next((i for i, h in enumerate(low) if h in tgt_aliases), None)
    src_col = next((i for i, h in enumerate(low) if h in _SOURCE_HEADERS), None)
    src_plural_col = next((i for i, h in enumerate(low) if h in _SOURCE_PLURAL_HEADERS), None)
    plural_cols = [(cat, i) for i, h in enumerate(low) if (cat := _PLURAL_TARGET_HEADERS.get(h))]
    note_col = next((i for i, h in enumerate(low) if h in _NOTE_HEADERS), None)
    tags_col = next((i for i, h in enumerate(low) if h in _TAG_HEADERS), None)
    if uid_col is None:
        raise ValueError("CSV must contain a 'uid' (or 'id'/'key') column")
    if tgt_col is None and not plural_cols:
        raise ValueError("CSV must contain a 'target' (or 'translation') column")
    target_cats = _plural_categories_for_code(target_code)
    records = []
    for row in rows[1:]:
        uid = _csv_unescape(row[uid_col].value).strip() if uid_col < len(row) else ""
        if not uid:
            continue
        target = _csv_unescape(row[tgt_col].value.replace("\r\n", "\n")) if tgt_col is not None and tgt_col < len(row) else ""
        source = _csv_unescape(row[src_col].value.replace("\r\n", "\n")) if src_col is not None and src_col < len(row) else ""
        source_plural = (
            _csv_unescape(row[src_plural_col].value.replace("\r\n", "\n"))
            if src_plural_col is not None and src_plural_col < len(row)
            else ""
        )
        note = _csv_unescape(row[note_col].value).strip() if note_col is not None and note_col < len(row) else ""
        raw_tags = _csv_unescape(row[tags_col].value).strip() if tags_col is not None and tags_col < len(row) else ""
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()] if raw_tags else []
        plural_forms: dict[str, str] = {}
        for cat, col_idx in plural_cols:
            if col_idx < len(row):
                val = _csv_unescape(row[col_idx].value.replace("\r\n", "\n"))
                if val.strip():
                    plural_forms[cat] = val
        if plural_forms and not target.strip():
            target = langs.primary_plural_text(plural_forms, target_cats)
        rec: dict = {"uid": uid, "target": target, "source": source, "note": note}
        if source_plural:
            rec["source_plural"] = source_plural
        if plural_forms:
            rec["plural_forms"] = plural_forms
        if tags:
            rec["tags"] = tags
        records.append(rec)
    return records


def _xliff_attr(el: ET.Element, name: str) -> str | None:
    val = el.attrib.get(name)
    if val is not None:
        return val
    suffix = f"}}{name}"
    for k, v in el.attrib.items():
        if k.endswith(suffix):
            return v
    return None


_XLIFF_PLURAL_SUFFIX_RE = re.compile(r"\[([^\]]+)\]$")


def _parse_xliff_import(data: bytes, target_code: str = "") -> list[dict]:
    doc = decode(data)
    try:
        root = _safe_xml_fromstring(doc.text)
    except ET.ParseError as exc:
        raise ValueError(f"malformed XLIFF XML: {exc}") from None
    if _local_tag(root.tag) != "xliff":
        raise ValueError("not a valid XLIFF document (missing <xliff> root element)")

    target_cats = _plural_categories_for_code(target_code)
    consumed: set[ET.Element] = set()
    records = []
    for node in root.iter():
        if node in consumed:
            continue
        tag = _local_tag(node.tag)
        if tag == "group" and (_xliff_attr(node, "restype") or "").strip().lower() == "x-gettext-plurals":
            child_units = [c for c in node.iter() if c is not node and _local_tag(c.tag) == "trans-unit"]
            consumed.update(child_units)
            if not child_units:
                continue
            group_uid = (_xliff_attr(node, "id") or "").strip()
            if not group_uid:
                first_id = (_xliff_attr(child_units[0], "id") or "").strip()
                group_uid = _XLIFF_PLURAL_SUFFIX_RE.sub("", first_id)
            if not group_uid:
                continue

            group_note_parts: list[str] = []
            source_plural_note = ""
            for n in node.iter():
                if n is not node and _local_tag(n.tag) == "note":
                    nfrom = (_xliff_attr(n, "from") or "").strip().lower()
                    val = "".join(n.itertext()).strip()
                    if nfrom == "source-plural" and val:
                        source_plural_note = val.replace("\r\n", "\n")
                        continue
                    if nfrom in ("status", "plural-category"):
                        continue
                    if val and val not in group_note_parts:
                        group_note_parts.append(val)

            fallback_cats = (
                target_cats
                if target_code and len(target_cats) >= len(child_units)
                else langs.categories_for_nplurals(len(child_units))
            )
            plural_forms: dict[str, str] = {}
            source = ""
            source_plural = source_plural_note
            for idx, tu in enumerate(child_units):
                resname = (_xliff_attr(tu, "resname") or "").strip().lower()
                tu_id = (_xliff_attr(tu, "id") or "").strip()
                cat = ""
                if resname in langs.CLDR_PLURAL_ORDER:
                    cat = resname
                else:
                    m = _XLIFF_PLURAL_SUFFIX_RE.search(tu_id)
                    if m:
                        suf = m.group(1).strip().lower()
                        if suf in langs.CLDR_PLURAL_ORDER:
                            cat = suf
                        elif suf.isdigit() and int(suf) < len(fallback_cats):
                            cat = fallback_cats[int(suf)]
                if not cat and idx < len(fallback_cats):
                    cat = fallback_cats[idx]
                if not cat:
                    continue
                src_el = next((c for c in tu if _local_tag(c.tag) == "source"), None)
                tgt_el = next((c for c in tu if _local_tag(c.tag) == "target"), None)
                src_text = "".join(src_el.itertext()).replace("\r\n", "\n") if src_el is not None else ""
                tgt_text = "".join(tgt_el.itertext()).replace("\r\n", "\n") if tgt_el is not None else ""
                if cat == "one" or (not source and idx == 0):
                    if src_text:
                        source = src_text
                elif src_text and not source_plural:
                    source_plural = src_text
                if tgt_text.strip():
                    plural_forms[cat] = tgt_text

            primary_target = langs.primary_plural_text(plural_forms, target_cats) if plural_forms else ""
            rec: dict = {
                "uid": group_uid,
                "target": primary_target,
                "source": source,
                "note": "; ".join(group_note_parts),
            }
            if source_plural:
                rec["source_plural"] = source_plural
            if plural_forms:
                rec["plural_forms"] = plural_forms
            records.append(rec)
            continue

        if tag not in ("trans-unit", "unit"):
            continue
        unit_id = _xliff_attr(node, "id")
        if not unit_id:
            continue
        if tag == "trans-unit":
            segs = [node]
        else:
            segs = [c for c in node if _local_tag(c.tag) == "segment"] or [node]
        multi = len(segs) > 1
        unit_note_parts = []
        for n in node.iter():
            if n is not node and _local_tag(n.tag) == "note":
                note_from = (_xliff_attr(n, "from") or "").strip().lower()
                if note_from in _XLIFF_READONLY_NOTE_SOURCES:
                    continue
                val = "".join(n.itertext()).strip()
                if val:
                    unit_note_parts.append(val)
        unit_note = "; ".join(unit_note_parts)
        for i, seg in enumerate(segs):
            src_el = None
            tgt_el = None
            for child in seg:
                cname = _local_tag(child.tag)
                if cname == "source" and src_el is None:
                    src_el = child
                elif cname == "target" and tgt_el is None:
                    tgt_el = child
            if src_el is None:
                continue
            key = f"{unit_id}#{i}" if multi else unit_id
            source = "".join(src_el.itertext()).replace("\r\n", "\n")
            target = "".join(tgt_el.itertext()).replace("\r\n", "\n") if tgt_el is not None else ""
            records.append({"uid": key, "target": target, "source": source, "note": unit_note})
    return records


def _parse_po_import(data: bytes, target_code: str = "") -> list[dict]:
    doc = decode(data)
    entries = po_fmt._parse_po(doc.text)
    if not entries:
        raise ValueError("no entries found in PO file")
    hdr = next((e for e in entries if e.fields["msgid"][0] == "" and "msgstr" in e.fields), None)
    hdr_text = hdr.fields["msgstr"][0] if hdr is not None else ""
    opts = {"target_code": target_code} if target_code else None
    records = []
    for e in entries:
        msgid = e.fields["msgid"][0]
        if not msgid:
            continue  # PO header
        ctx = (e.fields.get("msgctxt", [""])[0] or "").strip()
        refs = [c[2:].strip() for c in e.comments if c.startswith("#:") and c[2:].strip()]
        uid = ctx or (refs[0].split()[0] if refs else "")
        slots = po_fmt._po_msgstr_slots(e)
        plural_forms: dict[str, str] | None = None
        source_plural: str | None = None
        if "msgid_plural" in e.fields or ("msgstr" not in e.fields and slots):
            if "msgid_plural" in e.fields:
                source_plural = (e.fields["msgid_plural"][0] or "").replace("\r\n", "\n") or None
            max_n = (slots[-1][0] + 1) if slots else 0
            cats, _ = po_fmt._resolve_plural_spec(opts, hdr_text, slot_count=max_n)
            mapped: dict[str, str] = {}
            for idx, _, val in slots:
                if idx < len(cats):
                    cleaned = (val or "").replace("\r\n", "\n")
                    if cleaned:
                        mapped[cats[idx]] = cleaned
            if mapped:
                plural_forms = mapped
                target = langs.primary_plural_text(mapped, cats)
            else:
                target = (e.fields.get("msgstr[0]", [""])[0] or "").replace("\r\n", "\n")
        else:
            target = (e.fields.get("msgstr", [""])[0] or "").replace("\r\n", "\n")
        note_lines = []
        for c in e.comments:
            if c.startswith("#."):
                body = c[2:].strip()
                low_body = body.lower()
                if any(low_body.startswith(p) for p in _PO_READONLY_COMMENT_PREFIXES):
                    continue
                if low_body.startswith("note:"):
                    body = body[5:].strip()
                if body:
                    note_lines.append(body)
        rec = {
            "uid": uid,
            "target": target,
            "source": msgid.replace("\r\n", "\n"),
            "note": "\n".join(note_lines),
        }
        if source_plural is not None:
            rec["source_plural"] = source_plural
        if plural_forms is not None:
            rec["plural_forms"] = plural_forms
        records.append(rec)
    return records


def _tuv_lang_code(el: ET.Element) -> str:
    for k, v in el.attrib.items():
        if k == "lang" or k.endswith("}lang"):
            return v.strip().lower().replace("_", "-")
    return ""


def _lang_matches(code: str, wanted: str, allow_base_fallback: bool = True) -> int:
    """Return 2 for exact match, 1 for base-language match, 0 for no match."""
    if not code or not wanted:
        return 0
    if code == wanted:
        return 2
    if allow_base_fallback and code.split("-")[0] == wanted.split("-")[0]:
        return 1
    return 0


def parse_tmx(data: bytes, source_code: str, target_code: str, *, include_invalid: bool = False) -> list[dict]:
    """Parse a TMX 1.4b document into normalized segment dicts."""
    doc = decode(data)
    try:
        root = _safe_xml_fromstring(doc.text)
    except ET.ParseError as exc:
        raise ValueError(f"malformed TMX XML: {exc}") from None
    if _local_tag(root.tag).lower() != "tmx":
        raise ValueError("not a valid TMX document (missing <tmx> root element)")

    src_wanted = _resolve_lang_tag(source_code) or tm.source_lang_tag(source_code)
    tgt_wanted = tm.normalize_target_code(target_code)
    header_srclang = ""
    for child in root:
        if _local_tag(child.tag).lower() == "header":
            raw_srclang = (child.attrib.get("srclang") or "").strip().lower()
            if raw_srclang and raw_srclang != "*all*":
                header_srclang = _resolve_lang_tag(raw_srclang) or tm.source_lang_tag(raw_srclang)
            break
    if not src_wanted and header_srclang:
        src_wanted = header_srclang

    allow_base_fallback = src_wanted.split("-")[0] != tgt_wanted.split("-")[0]
    target_cats = _plural_categories_for_code(tgt_wanted)

    records: list[dict] = []
    plural_groups: dict[tuple, dict] = {}
    for tu in root.iter():
        if _local_tag(tu.tag).lower() != "tu":
            continue
        tuid = (tu.attrib.get("tuid") or "").strip()
        origin = (tu.attrib.get("creationid") or "").strip()
        changedate = (tu.attrib.get("changedate") or "").strip()
        note_parts: list[str] = []
        plural_cat = ""
        source_plural = ""
        src_best = (0, "")
        tgt_best = (0, "")

        for child in tu:
            cname = _local_tag(child.tag).lower()
            if cname == "note":
                val = "".join(child.itertext()).strip()
                if val:
                    note_parts.append(val)
            elif cname == "prop":
                ptype = (child.attrib.get("type") or "").strip().lower()
                if ptype == "x-plural-category":
                    plural_cat = "".join(child.itertext()).strip().lower()
                elif ptype == "x-source-plural":
                    source_plural = "".join(child.itertext()).replace("\r\n", "\n")
            elif cname == "tuv":
                lang = _tuv_lang_code(child)
                seg_el = next((c for c in child if _local_tag(c.tag).lower() == "seg"), None)
                seg_text = "".join(seg_el.itertext()).replace("\r\n", "\n") if seg_el is not None else ""
                s_score = _lang_matches(lang, src_wanted, allow_base_fallback=allow_base_fallback)
                t_score = _lang_matches(lang, tgt_wanted, allow_base_fallback=allow_base_fallback)
                if s_score > src_best[0] and (s_score > t_score or src_wanted == tgt_wanted):
                    src_best = (s_score, seg_text)
                elif t_score > tgt_best[0]:
                    tgt_best = (t_score, seg_text)

        source = src_best[1]
        target = tgt_best[1]

        if plural_cat and plural_cat in langs.CLDR_PLURAL_ORDER:
            if not source.strip():
                if include_invalid:
                    records.append({
                        "uid": tuid,
                        "source": source,
                        "target": target,
                        "note": "; ".join(note_parts),
                        "origin": origin or "tmx:import",
                        "updated_at": changedate,
                        "error": f"Missing source segment ({src_wanted})",
                    })
                continue
            gkey = ("uid", tuid) if tuid else ("src", source, source_plural)
            grp = plural_groups.get(gkey)
            if grp is None:
                grp = {
                    "uid": tuid,
                    "source": source,
                    "target": "",
                    "note": "; ".join(note_parts),
                    "origin": origin or "tmx:import",
                    "updated_at": changedate,
                    "plural_forms": {},
                }
                if source_plural:
                    grp["source_plural"] = source_plural
                plural_groups[gkey] = grp
                records.append(grp)
            else:
                if source_plural and not grp.get("source_plural"):
                    grp["source_plural"] = source_plural
                if note_parts and not grp.get("note"):
                    grp["note"] = "; ".join(note_parts)
                if changedate and not grp.get("updated_at"):
                    grp["updated_at"] = changedate
            if target.strip():
                grp["plural_forms"][plural_cat] = target
            continue

        error = ""
        if not source.strip():
            error = f"Missing source segment ({src_wanted})"
        elif not target.strip():
            error = f"Missing target segment ({tgt_wanted})"

        if error and not include_invalid:
            continue
        rec = {
            "uid": tuid,
            "source": source,
            "target": target,
            "note": "; ".join(note_parts),
            "origin": origin or "tmx:import",
            "updated_at": changedate,
        }
        if error:
            rec["error"] = error
        records.append(rec)

    if plural_groups:
        finalized: list[dict] = []
        for rec in records:
            pf = rec.get("plural_forms")
            if isinstance(pf, dict):
                if pf:
                    rec["target"] = langs.primary_plural_text(pf, target_cats)
                    finalized.append(rec)
                elif include_invalid:
                    rec["error"] = f"Missing target segment ({tgt_wanted})"
                    finalized.append(rec)
            else:
                finalized.append(rec)
        return finalized
    return records


def parse_string_import(project: Project, data: bytes, filename: str = "", fmt: str | None = None) -> tuple[str, list[dict]]:
    """Parse an uploaded CSV, XLIFF 1.2/2.0, PO, or TMX 1.4b file into normalized string records."""
    if not data or not data.strip():
        raise ValueError("uploaded file is empty")
    detected = _detect_string_import_format(filename, data, fmt)
    if detected == "csv":
        return detected, _parse_csv_import(data, filename, project.config["target_code"], project.config["target_lang"])
    if detected == "xliff":
        return detected, _parse_xliff_import(data, target_code=project.config.get("target_code") or "")
    if detected == "tmx":
        return detected, parse_tmx(data, _source_lang_code(project), project.config["target_code"])
    return detected, _parse_po_import(data, target_code=project.config.get("target_code") or "")


class BulkImportValidator:
    """Reusable per-batch markup, format, and glossary validator for bulk string/reference imports."""

    def __init__(self, project: Project):
        self.project = project
        usable = glossary.usable_rows(project.conn, project=project)
        keep_original = {g["term"] for g in usable if g["keep_original"]}
        vocab = project.vocab()
        self.val_ctx = markup.context(project.adapter, project.lang, allow_latin=keep_original, vocab=vocab,
                                      source_lang=project.source_lang)
        self.matcher = glossary.Matcher(usable, vocab)
        self.free = getattr(project.adapter, "free_line_breaks", None)
        self.stored_as = getattr(project.adapter, "stored_as", None)
        self._asked: dict[str, str | dict[str, str]] = {}
        self._stored: dict[str, str | None] = {}

    def look_up(self, texts: dict[str, str | dict[str, str]]) -> None:
        """Ask the file formats about many ``{uid: translation}`` at once: each call opens the files again."""
        if self.stored_as and texts:
            self._asked.update(texts)
            self._stored.update(self.stored_as(texts))

    def _format_issues(self, uid: str, payload: str | dict[str, str]) -> list[dict]:
        if not self.stored_as:
            return []
        if self._asked.get(uid) == payload:
            return [markup.format_issue(self._stored[uid])] if uid in self._stored else []
        return [markup.format_issue(stored) for stored in self.stored_as({uid: payload}).values()]

    def format_issues(self, uid: str, target: str | dict[str, str]) -> list[dict]:
        """Check whether ``target`` (a string or completed plural dict) can be stored cleanly."""
        return self._format_issues(uid, target)

    def validate(self, uid: str, source: str, target: str, kind: str, stored: bool = True) -> list[dict]:
        unit_dict = {"uid": uid, "source": source, "kind": kind}
        issues = qa.validate_unit(
            unit_dict,
            self.project,
            target=target,
            val_ctx=self.val_ctx,
            matcher=self.matcher,
            free=self.free,
            include_glossary=True,
            include_kept=True,
            check_stored=False,
        )
        tgt_stripped = target.strip()
        if stored and tgt_stripped and tgt_stripped != source.strip():
            issues += self._format_issues(uid, target)
        return issues

    def validate_unit(
        self,
        unit,
        target: str,
        *,
        plural_forms: dict[str, str] | str | None = None,
        target_f: str | None = None,
        stored: bool = True,
    ) -> list[dict]:
        pf_arg = plural_forms if plural_forms is not None else (unit["plural_forms"] if "plural_forms" in unit.keys() else None)
        tf_arg = target_f if target_f is not None else (unit["target_f"] if "target_f" in unit.keys() else None)
        issues = qa.validate_unit(
            unit,
            self.project,
            target=target,
            plural_forms=pf_arg,
            target_f=tf_arg,
            val_ctx=self.val_ctx,
            matcher=self.matcher,
            free=self.free,
            include_glossary=True,
            include_kept=True,
            check_stored=False,
        )
        if stored:
            payload = qa.stored_payload(unit, self.project.lang, target=target, plural_forms=pf_arg)
            if payload is not None:
                issues += self._format_issues(unit["uid"], payload)
            if isinstance(tf_arg, str) and tf_arg.strip() and tf_arg.strip() != (unit["source"] or "").strip():
                for fi in self._format_issues(unit["uid"], tf_arg):
                    issues.append(dict(fi, msg=f"feminine: {fi['msg']}"))
        return issues


def apply_imported_units(
    conn,
    updates: list[tuple],
    *,
    origin: str,
    stamp: str,
    with_note: bool = False,
    expansion: float = 1.0,
    with_plural_forms: bool = False,
) -> list[int]:
    """Persist validated bulk-imported translations, history rows, and recomputed risk scores.

    Caller must own the SQLite transaction (``with db.Tx(conn):``).
    Each entry in ``updates`` is:
    - ``(unit_id, target, flags_json, note, plural_forms_json)`` when ``with_note=True`` and ``with_plural_forms=True``
    - ``(unit_id, target, flags_json, note)`` when ``with_note=True``
    - ``(unit_id, target, flags_json)`` when ``with_note=False``
    """
    if not updates:
        return []
    if with_note and with_plural_forms:
        conn.executemany(
            "UPDATE units SET target=?, plural_forms=?, status='translated', origin=?, flags=?, note=?, "
            "updated_at=?, attempts=0 WHERE id=?",
            [(target, pf_json, origin, flags_json, note, stamp, uid_id) for uid_id, target, flags_json, note, pf_json in updates],
        )
        hist_rows = [(uid_id, target, pf_json, origin, stamp) for uid_id, target, _, _, pf_json in updates]
        updated_ids = [uid_id for uid_id, _, _, _, _ in updates]
        conn.executemany(
            "INSERT INTO history(unit_id, target, plural_forms, origin, at) VALUES (?,?,?,?,?)",
            hist_rows,
        )
        risk.rescore(conn, ids=updated_ids, expansion=expansion)
        return updated_ids
    if with_note:
        conn.executemany(
            "UPDATE units SET target=?, status='translated', origin=?, flags=?, note=?, "
            "updated_at=?, attempts=0 WHERE id=?",
            [(target, origin, flags_json, note, stamp, uid_id) for uid_id, target, flags_json, note in updates],
        )
        hist_rows = [(uid_id, target, origin, stamp) for uid_id, target, _, _ in updates]
        updated_ids = [uid_id for uid_id, _, _, _ in updates]
    else:
        conn.executemany(
            "UPDATE units SET target=?, status='translated', origin=?, flags=?, "
            "updated_at=?, attempts=0 WHERE id=?",
            [(target, origin, flags_json, stamp, uid_id) for uid_id, target, flags_json in updates],
        )
        hist_rows = [(uid_id, target, origin, stamp) for uid_id, target, _ in updates]
        updated_ids = [uid_id for uid_id, _, _ in updates]
    conn.executemany(
        "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
        hist_rows,
    )
    risk.rescore(conn, ids=updated_ids, expansion=expansion)
    return updated_ids


def import_workspace_tm_tmx(
    project: Project,
    data: bytes,
    filename: str = "",
    *,
    dry_run: bool = True,
    preview_limit: int = 50,
) -> dict:
    """Validate and (when ``dry_run=False``) import a TMX 1.4b file into workspace tm.db."""
    if not data or not data.strip():
        raise ValueError("uploaded TMX file is empty")
    _, tgt_code = tm.project_lang_pair(project)
    segments = parse_tmx(data, _source_lang_code(project), tgt_code, include_invalid=True)
    stem = slugify(filename.rsplit(".", 1)[0]) if filename else "import"
    source_slug = f"tmx:{stem}"
    return tm.import_entries(
        project,
        segments,
        source_slug=source_slug,
        dry_run=dry_run,
        preview_limit=preview_limit,
    )


_MISSING = object()


def _make_ref_resolver(
    ref_texts: dict[str, str],
    resource_ids: Collection[str] | None = None,
) -> Callable[[str], object]:
    """Resolve ``units.uid`` against ``ref_texts`` without duplicating keys per resource.

    Checks exact ``uid`` first, then strips a valid ``<resource_id>:`` prefix when ``resource_ids``
    is provided (for generic projects importing a standalone reference file).
    """
    res_ids = frozenset(r for r in (resource_ids or ()) if r)
    if not res_ids:
        return lambda uid: ref_texts.get(uid, _MISSING)
    if not any(":" in rid for rid in res_ids):
        def _resolve_fast(uid: str) -> object:
            val = ref_texts.get(uid, _MISSING)
            if val is not _MISSING:
                return val
            rid, sep, key = uid.partition(":")
            if sep and rid in res_ids:
                return ref_texts.get(key, _MISSING)
            return _MISSING
        return _resolve_fast
    prefixes = tuple(f"{rid}:" for rid in res_ids)

    def _resolve_colon(uid: str) -> object:
        val = ref_texts.get(uid, _MISSING)
        if val is not _MISSING:
            return val
        for prefix in prefixes:
            if uid.startswith(prefix):
                hit = ref_texts.get(uid[len(prefix):], _MISSING)
                if hit is not _MISSING:
                    return hit
        return _MISSING

    return _resolve_colon


def _passive_wal_checkpoint(conn: sqlite3.Connection) -> None:
    """Run a non-blocking passive WAL checkpoint between chunk transactions."""
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except sqlite3.Error:
        pass


def apply_editable_reference(
    project: Project,
    ref_texts: dict[str, str],
    rows: dict[str, object] | None = None,
    *,
    as_editable: bool = False,
    resource_ids: Collection[str] | None = None,
    chunk_size: int | None = None,
    checkpoint_every: int | None = None,
    progress: Callable[[str], None] = lambda m: None,
) -> tuple[int, int]:
    """Stream non-obsolete units in bounded chunks, storing ``units.ref`` and optionally
    importing valid reference texts as editable translations in a single ``UPDATE units`` pass."""
    if not ref_texts:
        return 0, 0
    conn = project.conn
    limit = max(1, int(REF_IMPORT_CHUNK if chunk_size is None else chunk_size))
    ckpt_every = max(1, int(WAL_CHECKPOINT_ROWS if checkpoint_every is None else checkpoint_every))
    resolve_ref = _make_ref_resolver(ref_texts, resource_ids)
    validator = BulkImportValidator(project) if as_editable else None
    expansion = project.lang.expansion
    stamp = db.now()

    def _iter_unit_chunks() -> Iterator[list]:
        if rows is None:
            last_id = 0
            while True:
                batch = conn.execute(
                    "SELECT id, uid, source, status, kind, target, ref, origin, flags, risk, attempts "
                    "FROM units WHERE id > ? AND status != 'obsolete' ORDER BY id LIMIT ?",
                    (last_id, limit),
                ).fetchall()
                if not batch:
                    break
                last_id = batch[-1]["id"]
                yield batch
                if len(batch) < limit:
                    break
        else:
            ordered = sorted(rows.values(), key=lambda r: r["id"])
            for i in range(0, len(ordered), limit):
                yield ordered[i : i + limit]

    total_matched = 0
    total_editable = 0
    since_checkpoint = 0

    for chunk_idx, chunk in enumerate(_iter_unit_chunks()):
        matched_chunk: list[tuple[object, str]] = []
        for row in chunk:
            hit = resolve_ref(row["uid"])
            if hit is not _MISSING:
                matched_chunk.append((row, hit))
        if not matched_chunk:
            continue
        total_matched += len(matched_chunk)

        editable_candidates: list[tuple[object, str, str, list[dict], str | None]] = []
        ref_only_updates: list[tuple[str, int]] = []

        if as_editable and validator is not None:
            chunk_candidates: dict[str, str] = {}
            for row, ref_text in matched_chunk:
                if row["status"] in ("skip", "reviewed"):
                    continue
                val = (ref_text or "").replace("\r\n", "\n")
                if val.strip():
                    chunk_candidates[row["uid"]] = val
            if chunk_candidates:
                validator.look_up(chunk_candidates)
            try:
                for row, ref_text in matched_chunk:
                    uid = row["uid"]
                    val = chunk_candidates.get(uid)
                    if val is not None:
                        issues = validator.validate(uid, row["source"], val, row["kind"])
                        if not markup.has_errors(issues):
                            warns = [i for i in issues if i["level"] != markup.ERROR]
                            flags_json = json.dumps(warns, ensure_ascii=False) if warns else None
                            editable_candidates.append((row, ref_text, val, warns, flags_json))
                            continue
                    row_keys = set(row.keys()) if hasattr(row, "keys") else set()
                    if "ref" not in row_keys or row["ref"] != ref_text:
                        ref_only_updates.append((ref_text, row["id"]))
            finally:
                validator._asked.clear()
                validator._stored.clear()
        else:
            for row, ref_text in matched_chunk:
                row_keys = set(row.keys()) if hasattr(row, "keys") else set()
                if "ref" not in row_keys or row["ref"] != ref_text:
                    ref_only_updates.append((ref_text, row["id"]))

        total_editable += len(editable_candidates)
        chunk_written = 0

        if editable_candidates or ref_only_updates:
            with db.Tx(conn):
                if editable_candidates:
                    hist_counts: dict[int, int] = {}
                    ed_ids = [row["id"] for row, *_ in editable_candidates]
                    for i in range(0, len(ed_ids), 500):
                        id_batch = ed_ids[i : i + 500]
                        placeholders = ",".join("?" * len(id_batch))
                        for hr in conn.execute(
                            f"SELECT unit_id, count(*) FROM history WHERE unit_id IN ({placeholders}) GROUP BY unit_id",
                            id_batch,
                        ):
                            hist_counts[hr[0]] = hr[1]

                    editable_sql_rows: list[tuple] = []
                    hist_rows: list[tuple] = []
                    for row, ref_text, val, warns, flags_json in editable_candidates:
                        row_keys = set(row.keys()) if hasattr(row, "keys") else set()
                        existing_target = row["target"] if "target" in row_keys else None
                        existing_origin = row["origin"] if "origin" in row_keys else None
                        same_ref_target = (existing_target == val and existing_origin == "import:reference")
                        new_hist = hist_counts.get(row["id"], 0) + (0 if same_ref_target else 1)
                        new_risk = risk.score(
                            warns,
                            row["source"],
                            val,
                            origin="import:reference",
                            status="translated",
                            attempts=0,
                            history=new_hist,
                            expansion=expansion,
                        )
                        unchanged_row = (
                            "ref" in row_keys
                            and "flags" in row_keys
                            and "risk" in row_keys
                            and "attempts" in row_keys
                            and row["ref"] == ref_text
                            and same_ref_target
                            and row["status"] == "translated"
                            and row["flags"] == flags_json
                            and row["risk"] == new_risk
                            and row["attempts"] == 0
                        )
                        if not unchanged_row:
                            editable_sql_rows.append(
                                (ref_text, val, "import:reference", flags_json, new_risk, stamp, row["id"])
                            )
                        if not same_ref_target:
                            hist_rows.append((row["id"], val, "import:reference", stamp))

                    if editable_sql_rows:
                        conn.executemany(
                            "UPDATE units SET ref=?, target=?, status='translated', origin=?, flags=?, risk=?, "
                            "updated_at=?, attempts=0 WHERE id=?",
                            editable_sql_rows,
                        )
                        chunk_written += len(editable_sql_rows)
                    if hist_rows:
                        conn.executemany(
                            "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                            hist_rows,
                        )
                if ref_only_updates:
                    conn.executemany("UPDATE units SET ref=? WHERE id=?", ref_only_updates)
                    chunk_written += len(ref_only_updates)

            since_checkpoint += chunk_written
            if since_checkpoint >= ckpt_every:
                _passive_wal_checkpoint(conn)
                since_checkpoint = 0

        if chunk_idx > 0 or len(chunk) == limit:
            progress(f"Importing reference… {total_matched:,} matched")

    if total_editable:
        clear_caches(project.folder)
    return total_matched, total_editable


def import_strings(
    project: Project,
    data: bytes,
    filename: str = "",
    *,
    fmt: str | None = None,
    conflict_mode: str = "overwrite_unapproved",
    dry_run: bool = True,
    preview_limit: int = 50,
) -> dict:
    """Validate and (when ``dry_run=False``) import translations from CSV, XLIFF 1.2/2.0, or PO.

    Conflict policies:
    - ``fill_empty``: update only when ``units.target`` is currently empty and not reviewed.
    - ``overwrite_unapproved`` (default): update when ``units.status != 'reviewed'``.
    - ``overwrite_all``: update any matched non-obsolete unit.
    """
    if conflict_mode not in CONFLICT_MODES:
        raise ValueError(f"invalid conflict_mode: {conflict_mode!r} (expected {', '.join(CONFLICT_MODES)})")
    detected_fmt, records = parse_string_import(project, data, filename, fmt)

    conn = project.conn
    by_uid: dict[str, object] = {}
    uids = list(dict.fromkeys(rec["uid"] for rec in records if rec.get("uid")))
    for i in range(0, len(uids), WRITE_CHUNK):
        chunk = uids[i : i + WRITE_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"SELECT id, uid, source, source_plural, target, target_f, plural_forms, status, kind, task_id, note "
            f"FROM units WHERE status != 'obsolete' AND uid IN ({placeholders})",
            chunk,
        ):
            by_uid[r["uid"]] = r

    by_source: dict[str, list] = {}
    need_sources = list(
        dict.fromkeys(
            rec["source"]
            for rec in records
            if rec.get("source") and (detected_fmt == "tmx" or not rec.get("uid"))
        )
    )
    if need_sources:
        needed_sources = set(need_sources)
        plural_of = {rec["source"]: rec["source_plural"] for rec in records if rec.get("source") and rec.get("source_plural")}
        hashes = list(dict.fromkeys(h for s in need_sources
                                    for h in {unit_hash(s), unit_hash(s, plural_of.get(s))}))
        for i in range(0, len(hashes), WRITE_CHUNK):
            chunk = hashes[i : i + WRITE_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT id, uid, source, source_plural, target, target_f, plural_forms, status, kind, task_id, note "
                f"FROM units WHERE status != 'obsolete' AND source_hash IN ({placeholders})",
                chunk,
            ):
                if r["source"] in needed_sources:
                    by_source.setdefault(r["source"], []).append(r)

    validator = BulkImportValidator(project)

    matched = 0
    updated = 0
    skipped = 0
    unchanged = 0
    unknown_uids = 0
    invalid = 0
    preview_total = 0
    preview: list[dict] = []
    errors: list[dict] = []
    to_apply: list[tuple] = []  # (unit_row, target, note, warns)
    labels_to_apply: list[tuple[int, list[str]]] = []
    seen_uids: set[str] = set()

    def _add_preview(entry: dict) -> None:
        nonlocal preview_total
        preview_total += 1
        if len(preview) < preview_limit:
            preview.append(entry)

    def _incoming(rec: dict) -> str:
        return (rec.get("target") or "").replace("\r\n", "\n")

    new_texts: dict[str, str | dict[str, str]] = {}
    for rec in records:
        unit = by_uid.get(rec["uid"]) if rec["uid"] else None
        for u in [unit] if unit is not None else by_source.get(rec.get("source") or "", []):
            raw_pf = rec.get("plural_forms")
            if isinstance(raw_pf, dict) and u["source_plural"]:
                cleaned = {str(k): str(v).replace("\r\n", "\n") for k, v in raw_pf.items() if str(v).strip()}
                if cleaned:
                    payload = qa.stored_payload(u, project.lang, plural_forms=cleaned)
                    if payload is not None:
                        new_texts.setdefault(u["uid"], payload)
                    continue
            text = _incoming(rec)
            if text.strip() and text.strip() != u["source"].strip() and text != (u["target"] or ""):
                new_texts.setdefault(u["uid"], text)
    validator.look_up(new_texts)

    for rec in records:
        uid = rec["uid"]
        unit = by_uid.get(uid) if uid else None
        matched_units: list = []
        if unit is not None:
            matched_units = [unit]
        elif rec.get("source"):
            cands = by_source.get(rec["source"], [])
            if rec.get("source_plural"):
                plural_cands = [c for c in cands if c["source_plural"] == rec["source_plural"]]
                if plural_cands:
                    cands = plural_cands
            elif cands and any(not c["source_plural"] for c in cands):
                cands = [c for c in cands if not c["source_plural"]]
            if detected_fmt == "tmx" and cands:
                matched_units = cands
            elif not uid and len(cands) == 1:
                matched_units = [cands[0]]
        if not matched_units:
            unknown_uids += 1
            _add_preview({
                "uid": uid or "(missing)",
                "source": rec.get("source", ""),
                "old_target": "",
                "new_target": rec.get("target", ""),
                "action": "unknown",
                "reason": "UID not found in project",
            })
            continue

        for unit in matched_units:
            uid = unit["uid"]
            if uid in seen_uids:
                skipped += 1
                continue
            seen_uids.add(uid)
            matched += 1

            raw_tags = rec.get("tags") or []
            norm_tags: list[str] = []
            if raw_tags:
                try:
                    norm_tags = db.normalize_labels(raw_tags)
                except ValueError as exc:
                    invalid += 1
                    skipped += 1
                    err_entry = {"uid": uid, "errors": [str(exc)]}
                    if len(errors) < preview_limit:
                        errors.append(err_entry)
                    _add_preview({
                        "uid": uid,
                        "source": unit["source"],
                        "old_target": (unit["target"] or "").replace("\r\n", "\n"),
                        "new_target": (rec.get("target") or "").replace("\r\n", "\n"),
                        "action": "invalid",
                        "reason": str(exc),
                    })
                    continue

            new_pf = rec.get("plural_forms")
            if isinstance(new_pf, dict) and unit["source_plural"]:
                cleaned_pf = {str(k): str(v).replace("\r\n", "\n") for k, v in new_pf.items() if str(v).strip()}
                new_pf_json = json.dumps(cleaned_pf, ensure_ascii=False) if cleaned_pf else None
                new_target = langs.primary_plural_text(cleaned_pf, project.lang.plural_categories) or _incoming(rec)
            else:
                cleaned_pf = {}
                new_pf_json = None
                new_target = _incoming(rec)
            if not new_target.strip():
                if norm_tags:
                    labels_to_apply.append((unit["id"], norm_tags))
                skipped += 1
                continue

            old_target = (unit["target"] or "").replace("\r\n", "\n")
            if unit["source_plural"] and not cleaned_pf:
                cats_str = ", ".join(project.lang.plural_categories)
                err_msg = (
                    f"Plural unit requires plural forms ({cats_str}); "
                    f"re-export or include plural columns/groups instead of a flat target-only import."
                )
                invalid += 1
                skipped += 1
                err_entry = {"uid": uid, "errors": [err_msg]}
                if len(errors) < preview_limit:
                    errors.append(err_entry)
                _add_preview({
                    "uid": uid,
                    "source": unit["source"],
                    "old_target": old_target,
                    "new_target": new_target,
                    "action": "invalid",
                    "reason": err_msg,
                })
                continue

            pf_unchanged = (
                cleaned_pf == plurals.parse(unit["plural_forms"])
                if unit["source_plural"]
                else new_pf_json == unit["plural_forms"]
            )
            if new_target == old_target and pf_unchanged:
                if norm_tags:
                    labels_to_apply.append((unit["id"], norm_tags))
                unchanged += 1
                skipped += 1
                continue

            if unit["task_id"]:
                if norm_tags:
                    labels_to_apply.append((unit["id"], norm_tags))
                skipped += 1
                _add_preview({
                    "uid": uid,
                    "source": unit["source"],
                    "old_target": old_target,
                    "new_target": new_target,
                    "action": "skipped",
                    "reason": f"Locked by open task {unit['task_id']}",
                })
                continue

            status = unit["status"]
            if conflict_mode == "fill_empty":
                if old_target.strip() or status == "reviewed":
                    if norm_tags:
                        labels_to_apply.append((unit["id"], norm_tags))
                    skipped += 1
                    _add_preview({
                        "uid": uid,
                        "source": unit["source"],
                        "old_target": old_target,
                        "new_target": new_target,
                        "action": "skipped",
                        "reason": "Already has a translation (fill empty only)",
                    })
                    continue
            elif conflict_mode == "overwrite_unapproved":
                if status == "reviewed":
                    if norm_tags:
                        labels_to_apply.append((unit["id"], norm_tags))
                    skipped += 1
                    _add_preview({
                        "uid": uid,
                        "source": unit["source"],
                        "old_target": old_target,
                        "new_target": new_target,
                        "action": "skipped",
                        "reason": "Approved translation protected",
                    })
                    continue

            issues = validator.validate_unit(
                unit,
                new_target,
                plural_forms=cleaned_pf if cleaned_pf else new_pf_json,
                stored=True,
            )
            err_msgs = [i["msg"] for i in issues if i["level"] == markup.ERROR]
            if err_msgs:
                invalid += 1
                skipped += 1
                err_entry = {"uid": uid, "errors": err_msgs}
                if len(errors) < preview_limit:
                    errors.append(err_entry)
                _add_preview({
                    "uid": uid,
                    "source": unit["source"],
                    "old_target": old_target,
                    "new_target": new_target,
                    "action": "invalid",
                    "reason": "; ".join(err_msgs),
                })
                continue

            warns = [i for i in issues if i["level"] != markup.ERROR] or None
            new_note = unit["note"]
            if rec.get("note") and not (unit["note"] or "").strip():
                new_note = rec["note"]
            to_apply.append((unit, new_target, new_note, warns, new_pf_json))
            if norm_tags:
                labels_to_apply.append((unit["id"], norm_tags))
            updated += 1
            _add_preview({
                "uid": uid,
                "source": unit["source"],
                "old_target": old_target,
                "new_target": new_target,
                "action": "update",
                "reason": "Fill empty" if not old_target.strip() else "Overwrite",
                **({"warnings": [w["msg"] for w in warns]} if warns else {}),
            })

    labels_added = 0
    if not dry_run and (to_apply or labels_to_apply):
        stamp = db.now()
        origin = f"import:{detected_fmt}"
        updates = [
            (
                unit["id"],
                new_target,
                json.dumps(warns, ensure_ascii=False) if warns else None,
                new_note,
                new_pf_json,
            )
            for unit, new_target, new_note, warns, new_pf_json in to_apply
        ]
        for i in range(0, len(updates), WRITE_CHUNK):
            chunk = updates[i : i + WRITE_CHUNK]
            with db.Tx(conn):
                apply_imported_units(
                    conn, chunk, origin=origin, stamp=stamp,
                    with_note=True, with_plural_forms=True, expansion=project.lang.expansion,
                )
        for i in range(0, len(labels_to_apply), WRITE_CHUNK):
            with db.Tx(conn):
                for unit_id, norm_tags in labels_to_apply[i : i + WRITE_CHUNK]:
                    labels_added += db.add_unit_labels(conn, [unit_id], norm_tags, stamp=stamp)[1]
        clear_caches(project.folder)

    return {
        "dry_run": dry_run,
        "format": detected_fmt,
        "conflict_mode": conflict_mode,
        "total": len(records),
        "matched": matched,
        "updated": updated,
        "labels_added": labels_added,
        "skipped": skipped,
        "unchanged": unchanged,
        "unknown_uids": unknown_uids,
        "invalid": invalid,
        "errors": errors,
        "errors_truncated": invalid > len(errors),
        "preview": preview,
        "preview_total": preview_total,
        "preview_truncated": preview_total > len(preview),
    }


# ---------------------------------------------------------------------------
# Glossary Export (CSV, TSV, TBX)
# ---------------------------------------------------------------------------

def _iter_glossary_for_export(project: Project, status: str = "", page_size: int = PAGE_SIZE) -> Iterator[list]:
    last_freq: int | None = None
    last_term: str | None = None
    last_id: int | None = None
    while True:
        if last_id is None:
            if status:
                page = project.conn.execute(
                    "SELECT * FROM glossary WHERE status=? "
                    "ORDER BY freq DESC, term COLLATE NOCASE, id LIMIT ?",
                    (status, page_size),
                ).fetchall()
            else:
                page = project.conn.execute(
                    "SELECT * FROM glossary "
                    "ORDER BY freq DESC, term COLLATE NOCASE, id LIMIT ?",
                    (page_size,),
                ).fetchall()
        else:
            keyset = (
                "(freq < ? OR (freq = ? AND (term COLLATE NOCASE > ? "
                "OR (term COLLATE NOCASE = ? AND id > ?))))"
            )
            if status:
                page = project.conn.execute(
                    f"SELECT * FROM glossary WHERE status=? AND {keyset} "
                    "ORDER BY freq DESC, term COLLATE NOCASE, id LIMIT ?",
                    (status, last_freq, last_freq, last_term, last_term, last_id, page_size),
                ).fetchall()
            else:
                page = project.conn.execute(
                    f"SELECT * FROM glossary WHERE {keyset} "
                    "ORDER BY freq DESC, term COLLATE NOCASE, id LIMIT ?",
                    (last_freq, last_freq, last_term, last_term, last_id, page_size),
                ).fetchall()
        if not page:
            break
        yield page
        tail = page[-1]
        last_freq = tail["freq"]
        last_term = tail["term"]
        last_id = tail["id"]


def _stream_glossary_delimited(pages: Iterator[list], delim: str) -> Iterator[bytes]:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=delim, lineterminator="\n")
    writer.writerow(["term", "translation", "type", "gender", "status", "sense", "note", "keep_original", "case_sensitive"])
    yield buf.getvalue().encode("utf-8")
    for page in pages:
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, delimiter=delim, lineterminator="\n")
        for r in page:
            writer.writerow([
                _csv_safe(r["term"]),
                _csv_safe(r["translation"]),
                _csv_safe(r["type"]),
                _csv_safe(r["gender"]),
                _csv_safe(r["status"]),
                _csv_safe(r["sense"]),
                _csv_safe(r["note"]),
                "1" if r["keep_original"] else "0",
                "1" if r["case_sensitive"] else "0",
            ])
        yield buf.getvalue().encode("utf-8")


def _stream_glossary_tbx(project: Project, pages: Iterator[list]) -> Iterator[bytes]:
    src_lang = _source_lang_code(project)
    raw_tgt = project.config.get("target_code") or "el"
    tgt_lang = _normalize_lang_tag(raw_tgt) or raw_tgt.strip().replace("_", "-").lower()
    header = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<martif type="TBX" xml:lang={_xml_attr(src_lang)}>\n'
        "  <martifHeader>\n"
        "    <fileDesc>\n"
        f"      <titleStmt><title>{_xml_text(project.name)} Glossary</title></titleStmt>\n"
        "    </fileDesc>\n"
        "  </martifHeader>\n"
        "  <text>\n"
        "    <body>\n"
    )
    yield header.encode("utf-8")
    for page in pages:
        lines: list[str] = []
        for r in page:
            lines.append(f'      <termEntry id="g-{r["id"]}">')
            if r["type"]:
                lines.append(f'        <descrip type="subjectField">{_xml_text(r["type"])}</descrip>')
            if r["sense"]:
                lines.append(f'        <descrip type="definition">{_xml_text(r["sense"])}</descrip>')
            if r["note"]:
                lines.append(f'        <note>{_xml_text(r["note"])}</note>')
            lines.append(f'        <langSet xml:lang={_xml_attr(src_lang)}>')
            lines.append(f'          <tig><term>{_xml_text(r["term"])}</term></tig>')
            lines.append("        </langSet>")
            tgt_text = r["term"] if r["keep_original"] else (r["translation"] or "")
            lines.append(f'        <langSet xml:lang={_xml_attr(tgt_lang)}>')
            lines.append("          <tig>")
            lines.append(f"            <term>{_xml_text(tgt_text)}</term>")
            if r["gender"]:
                lines.append(f'            <termNote type="grammaticalGender">{_xml_text(r["gender"])}</termNote>')
            if r["status"]:
                lines.append(f'            <termNote type="administrativeStatus">{_xml_text(r["status"])}</termNote>')
            lines.append("          </tig>")
            lines.append("        </langSet>")
            lines.append("      </termEntry>")
        if lines:
            yield ("\n".join(lines) + "\n").encode("utf-8")
    yield b"    </body>\n  </text>\n</martif>\n"


def _prepare_glossary_stream(
    project: Project,
    fmt: str = "csv",
    status: str = "",
    *,
    page_size: int = PAGE_SIZE,
) -> tuple[Iterator[bytes], str, str, list[int]]:
    norm_fmt = (fmt or "csv").strip().lower()
    if norm_fmt not in GLOSSARY_FORMATS:
        raise ValueError(f"unsupported glossary format: {fmt!r} (expected csv, tsv, or tbx)")
    norm_status = (status or "").strip().lower()
    if norm_status and norm_status not in GLOSSARY_STATUSES:
        raise ValueError(
            f"unsupported glossary status: {status!r} (expected one of {', '.join(GLOSSARY_STATUSES)})"
        )
    counter = [0]
    pages = _counting_pages(_iter_glossary_for_export(project, norm_status, page_size=page_size), counter)
    suffix = f"-{norm_status}" if norm_status else ""
    if norm_fmt == "csv":
        return _stream_glossary_delimited(pages, ","), f"{project.slug}-glossary{suffix}.csv", "text/csv; charset=utf-8", counter
    if norm_fmt == "tsv":
        return (
            _stream_glossary_delimited(pages, "\t"),
            f"{project.slug}-glossary{suffix}.tsv",
            "text/tab-separated-values; charset=utf-8",
            counter,
        )
    return (
        _stream_glossary_tbx(project, pages),
        f"{project.slug}-glossary{suffix}.tbx",
        "application/x-tbx+xml; charset=utf-8",
        counter,
    )


def stream_glossary(
    project: Project,
    fmt: str = "csv",
    status: str = "",
    *,
    page_size: int = PAGE_SIZE,
) -> tuple[Iterator[bytes], str, str]:
    """Stream project glossary in CSV, TSV, or TBX format.

    Returns ``(chunk_iterator, filename, media_type)``.
    """
    chunks, filename, media_type, _ = _prepare_glossary_stream(project, fmt, status, page_size=page_size)
    return chunks, filename, media_type


def export_glossary(project: Project, fmt: str = "csv", status: str = "") -> tuple[bytes, str, str, int]:
    """Export project glossary in CSV, TSV, or TBX format."""
    chunks, filename, media_type, counter = _prepare_glossary_stream(project, fmt, status)
    return b"".join(chunks), filename, media_type, counter[0]


def _export_workspace_glossary_tbx(source_lang: str, target_code: str, rows: list[dict]) -> bytes:
    src_lang = _resolve_lang_tag(source_lang) or source_lang or "en"
    tgt_lang = _normalize_lang_tag(target_code) or target_code or "el"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<martif type="TBX" xml:lang={_xml_attr(src_lang)}>',
        "  <martifHeader>",
        "    <fileDesc>",
        f"      <titleStmt><title>Localie Workspace Glossary ({_xml_text(src_lang)} → {_xml_text(tgt_lang)})</title></titleStmt>",
        "    </fileDesc>",
        "  </martifHeader>",
        "  <text>",
        "    <body>",
    ]
    for r in rows:
        lines.append(f'      <termEntry id="wg-{r["id"]}">')
        if r.get("type"):
            lines.append(f'        <descrip type="subjectField">{_xml_text(r["type"])}</descrip>')
        if r.get("sense"):
            lines.append(f'        <descrip type="definition">{_xml_text(r["sense"])}</descrip>')
        if r.get("note"):
            lines.append(f'        <note>{_xml_text(r["note"])}</note>')
        lines.append(f'        <langSet xml:lang={_xml_attr(src_lang)}>')
        lines.append(f'          <tig><term>{_xml_text(r["term"])}</term></tig>')
        lines.append("        </langSet>")
        tgt_text = r["term"] if r.get("keep_original") else (r.get("translation") or "")
        lines.append(f'        <langSet xml:lang={_xml_attr(tgt_lang)}>')
        lines.append("          <tig>")
        lines.append(f"            <term>{_xml_text(tgt_text)}</term>")
        if r.get("gender"):
            lines.append(f'            <termNote type="grammaticalGender">{_xml_text(r["gender"])}</termNote>')
        lines.append('            <termNote type="administrativeStatus">approved</termNote>')
        lines.append("          </tig>")
        lines.append("        </langSet>")
        lines.append("      </termEntry>")
    lines.extend([
        "    </body>",
        "  </text>",
        "</martif>",
        "",
    ])
    return "\n".join(lines).encode("utf-8")


def export_workspace_glossary(
    source_lang: str,
    target_code: str,
    fmt: str = "csv",
    projects_dir: Path | None = None,
) -> tuple[bytes, str, str, int]:
    """Export shared workspace glossary entries for a language pair in CSV, TSV, or TBX format."""
    from . import workspace_glossary

    norm_fmt = (fmt or "csv").strip().lower()
    if norm_fmt not in GLOSSARY_FORMATS:
        raise ValueError(f"unsupported glossary format: {fmt!r} (expected csv, tsv, or tbx)")
    src = tm.normalize_source_lang(source_lang) if source_lang else ""
    tgt = tm.normalize_target_code(target_code) if target_code else ""
    rows: list[dict] = []
    while True:      # a page holds 500 terms at most
        page = workspace_glossary.list_workspace_terms(
            projects_dir=projects_dir, source_lang=src, target_code=tgt, sort="term", offset=len(rows), limit=500,
        )["rows"]
        rows += [{**r, "status": "approved"} for r in page]
        if len(page) < 500:
            break
    pair_suffix = f"-{src or 'all'}-{tgt or 'all'}"
    if norm_fmt == "csv":
        return b"".join(_stream_glossary_delimited(iter([rows]), ",")), f"workspace-glossary{pair_suffix}.csv", "text/csv; charset=utf-8", len(rows)
    if norm_fmt == "tsv":
        return b"".join(_stream_glossary_delimited(iter([rows]), "\t")), f"workspace-glossary{pair_suffix}.tsv", "text/tab-separated-values; charset=utf-8", len(rows)
    return _export_workspace_glossary_tbx(src or "en", tgt or "el", rows), f"workspace-glossary{pair_suffix}.tbx", "application/x-tbx+xml; charset=utf-8", len(rows)


# ---------------------------------------------------------------------------
# Glossary Import (CSV, TSV, TBX)
# ---------------------------------------------------------------------------

def _detect_glossary_format(filename: str, data: bytes, fmt_hint: str | None = None) -> str:
    if fmt_hint:
        h = fmt_hint.strip().lower()
        if h in GLOSSARY_FORMATS:
            return h
        raise ValueError(f"unsupported glossary format: {fmt_hint!r}")
    low = (filename or "").lower()
    if low.endswith((".tbx", ".xml")):
        return "tbx"
    if low.endswith(".tsv"):
        return "tsv"
    if low.endswith(".csv"):
        return "csv"
    head = decode(data[:2048]).text.lstrip()
    if not head:
        head = decode(data).text.lstrip()[:2048]
    if head.startswith("<") and ("<martif" in head or "<tbx" in head or "<termEntry" in head or "<conceptEntry" in head):
        return "tbx"
    lines = head.splitlines()
    if not lines:
        return "csv"
    return "tsv" if "\t" in lines[0] else "csv"


def _parse_optional_bool(val: str) -> bool | None:
    v = (val or "").strip().lower()
    if not v:
        return None
    if v in ("1", "true", "yes", "y", "on"):
        return True
    if v in ("0", "false", "no", "n", "off"):
        return False
    raise ValueError(f"invalid boolean value in glossary: {val!r} (expected 0/1 or true/false)")


def _parse_glossary_delimited(data: bytes, delim: str, target_code: str, target_lang: str) -> list[dict]:
    doc = decode(data)
    text = doc.text.lstrip("\ufeff")
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    rows = [r for r in reader if any(c.strip() for c in r)]
    if not rows:
        raise ValueError("uploaded glossary file is empty")
    header = [c.strip().lower() for c in rows[0]]
    term_aliases = {"term", "source", "source_term", "english", "en"}
    trans_aliases = {"translation", "target", "target_term", target_code.lower(), target_lang.lower()}

    has_header = any(h in term_aliases or h in trans_aliases for h in header)
    if has_header:
        term_col = next((i for i, h in enumerate(header) if h in term_aliases), None)
        trans_col = next((i for i, h in enumerate(header) if h in trans_aliases), None)
        if term_col is None:
            raise ValueError("glossary file must contain a 'term' (or 'source') column")
        type_col = next((i for i, h in enumerate(header) if h in ("type", "category", "subject", "subjectfield")), None)
        gender_col = next((i for i, h in enumerate(header) if h in ("gender", "grammaticalgender")), None)
        sense_col = next((i for i, h in enumerate(header) if h in ("sense", "used_as", "definition", "context")), None)
        note_col = next((i for i, h in enumerate(header) if h in ("note", "notes", "comment", "comments")), None)
        keep_col = next((i for i, h in enumerate(header) if h in ("keep_original", "keep", "do_not_translate")), None)
        cs_col = next((i for i, h in enumerate(header) if h in ("case_sensitive", "case")), None)
        data_rows = rows[1:]
    else:
        term_col, trans_col = 0, 1
        type_col = gender_col = sense_col = note_col = keep_col = cs_col = None
        data_rows = rows

    def _get(r, idx):
        return _csv_unescape(r[idx]).strip() if idx is not None and idx < len(r) else ""

    items = []
    for r in data_rows:
        term = _get(r, term_col)
        if not term:
            continue
        items.append({
            "term": term,
            "translation": _get(r, trans_col),
            "type": _get(r, type_col).lower(),
            "gender": _get(r, gender_col).lower(),
            "sense": _get(r, sense_col),
            "note": _get(r, note_col),
            "keep_original": _parse_optional_bool(_get(r, keep_col)) if keep_col is not None else None,
            "case_sensitive": _parse_optional_bool(_get(r, cs_col)) if cs_col is not None else None,
        })
    return items


def _xml_lang_of(el: ET.Element) -> str:
    for k, v in el.attrib.items():
        if k == "lang" or k.endswith("}lang"):
            raw = v.strip().replace("_", "-").lower()
            return _normalize_lang_tag(raw) or raw
    return ""


def _parse_glossary_tbx(data: bytes, source_code: str, target_code: str) -> list[dict]:
    doc = decode(data)
    try:
        root = _safe_xml_fromstring(doc.text)
    except ET.ParseError as exc:
        raise ValueError(f"malformed TBX XML: {exc}") from None
    top = _local_tag(root.tag).lower()
    if top not in ("martif", "tbx"):
        raise ValueError("not a valid TBX document (expected <martif> or <tbx> root)")

    src_tag = _resolve_lang_tag(source_code) or (source_code or "en").strip().replace("_", "-").lower()
    tgt_tag = _normalize_lang_tag(target_code) or (target_code or "el").strip().replace("_", "-").lower()
    src_base = src_tag.split("-")[0]
    tgt_base = tgt_tag.split("-")[0]
    allow_base_fallback = src_base != tgt_base
    items = []

    for entry in root.iter():
        if _local_tag(entry.tag) not in ("termEntry", "conceptEntry"):
            continue
        ctype = ""
        sense = ""
        note_parts = []
        lang_sets = []
        for child in entry:
            cname = _local_tag(child.tag)
            if cname == "descrip":
                dtype = (child.attrib.get("type") or "").lower()
                val = "".join(child.itertext()).strip()
                if dtype in ("subjectfield", "type", "category") and val:
                    ctype = val.lower()
                elif dtype in ("definition", "sense") and val:
                    sense = val
            elif cname == "note":
                val = "".join(child.itertext()).strip()
                if val:
                    note_parts.append(val)
            elif cname in ("langSet", "langSec"):
                lang_sets.append(child)

        parsed_sets: list[tuple[str, str, str]] = []
        for ls in lang_sets:
            lang = _xml_lang_of(ls)
            term_val = ""
            ls_gender = ""
            for el in ls.iter():
                ename = _local_tag(el.tag)
                if ename == "term" and not term_val:
                    term_val = "".join(el.itertext()).strip()
                elif ename == "termNote" and (el.attrib.get("type") or "").lower() == "grammaticalgender":
                    ls_gender = "".join(el.itertext()).strip().lower()
            parsed_sets.append((lang, term_val, ls_gender))

        src_idx: int | None = None
        tgt_idx: int | None = None

        # Pass 1: exact normalized BCP-47 tag match
        for idx, (lang, _, _) in enumerate(parsed_sets):
            if src_idx is None and lang == src_tag:
                src_idx = idx
            elif tgt_idx is None and lang == tgt_tag and idx != src_idx:
                tgt_idx = idx

        # Pass 2: primary language subtag fallback only when source and target primary subtags differ
        if allow_base_fallback:
            for idx, (lang, _, _) in enumerate(parsed_sets):
                if idx in (src_idx, tgt_idx) or not lang:
                    continue
                base = lang.split("-")[0]
                if src_idx is None and base == src_base:
                    src_idx = idx
                elif tgt_idx is None and base == tgt_base:
                    tgt_idx = idx

        # Pass 3: untagged langSet fallback when xml:lang is absent
        for idx, (lang, _, _) in enumerate(parsed_sets):
            if idx in (src_idx, tgt_idx) or lang:
                continue
            if src_idx is None:
                src_idx = idx
            elif tgt_idx is None:
                tgt_idx = idx

        src_term = parsed_sets[src_idx][1] if src_idx is not None else ""
        tgt_term = parsed_sets[tgt_idx][1] if tgt_idx is not None else ""
        gender = parsed_sets[tgt_idx][2] if tgt_idx is not None else ""

        if not src_term:
            continue
        items.append({
            "term": src_term,
            "translation": tgt_term,
            "type": ctype,
            "gender": gender,
            "sense": sense,
            "note": "; ".join(note_parts),
            "keep_original": None,
            "case_sensitive": None,
        })
    return items


def import_glossary(
    project: Project,
    data: bytes,
    filename: str = "",
    *,
    fmt: str | None = None,
    target_status: str = "proposed",
    conflict_mode: str = "preserve_approved",
    dry_run: bool = True,
    preview_limit: int = 50,
    propagate: bool = True,
) -> dict:
    """Validate and (when ``dry_run=False``) import glossary terms from CSV, TSV, or TBX.

    Conflict policies:
    - ``preserve_approved`` (default): update matching terms' fields while preserving ``approved`` status.
    - ``add_only``: insert only new terms and skip any term that already exists.
    - ``overwrite_all``: update matching terms and apply ``target_status`` even if currently ``approved``.
    """
    if not data or not data.strip():
        raise ValueError("uploaded glossary file is empty")
    status = (target_status or "proposed").strip().lower()
    if status not in GLOSSARY_IMPORT_STATUSES:
        raise ValueError(f"invalid target_status: {target_status!r} (expected proposed or approved)")
    mode = (conflict_mode or "preserve_approved").strip().lower()
    if mode not in GLOSSARY_CONFLICT_MODES:
        raise ValueError(
            f"invalid conflict_mode: {conflict_mode!r} (expected {', '.join(GLOSSARY_CONFLICT_MODES)})"
        )

    detected = _detect_glossary_format(filename, data, fmt)
    if detected == "tbx":
        items = _parse_glossary_tbx(data, _source_lang_code(project), project.config["target_code"])
    else:
        delim = "\t" if detected == "tsv" else ","
        items = _parse_glossary_delimited(data, delim, project.config["target_code"], project.config["target_lang"])

    conn = project.conn
    created = 0
    updated = 0
    skipped = 0
    preview_total = 0
    preview: list[dict] = []
    to_insert: list[tuple] = []
    to_update: list[tuple] = []
    affected_terms: list[str] = []
    seen_terms: set[str] = set()

    def _add_preview(entry: dict) -> None:
        nonlocal preview_total
        preview_total += 1
        if len(preview) < preview_limit:
            preview.append(entry)

    for it in items:
        term = (it.get("term") or "").strip()
        if not term:
            skipped += 1
            continue
        term_key = term.lower()
        if term_key in seen_terms:
            skipped += 1
            continue
        seen_terms.add(term_key)

        tr = (it.get("translation") or "").strip()
        ctype = it.get("type") or ""
        if ctype and ctype not in glossary.TYPES:
            ctype = ""
        gender = it.get("gender") or ""
        if gender and gender not in glossary.GENDERS:
            gender = ""
        sense = (it.get("sense") or "").strip()
        note = (it.get("note") or "").strip()
        keep_original = int(bool(it.get("keep_original")))
        cs = int(it["case_sensitive"]) if it.get("case_sensitive") is not None else int(ctype in glossary.CASE_SENSITIVE_TYPES)

        row = conn.execute("SELECT * FROM glossary WHERE term = ? COLLATE NOCASE", (term,)).fetchone()
        if row is None:
            to_insert.append((term, tr, ctype, gender, note, sense, status, cs, keep_original))
            created += 1
            if status in glossary.USABLE and (tr or keep_original):
                affected_terms.append(term)
            _add_preview({
                "action": "create",
                "term": term,
                "old_translation": "",
                "new_translation": tr,
                "old_status": "",
                "new_status": status,
                "reason": "New term",
            })
            continue

        old_tr = row["translation"] or ""
        old_status = row["status"] or ""
        old_type = row["type"] or ""
        old_gender = row["gender"] or ""
        old_note = row["note"] or ""
        old_sense = row["sense"] or ""
        old_keep = int(row["keep_original"] or 0)
        old_cs = int(row["case_sensitive"] or 0)

        new_tr = tr if tr else old_tr
        new_type = ctype if ctype else old_type
        new_gender = gender if gender else old_gender
        new_note = note if note else old_note
        new_sense = sense if sense else old_sense
        new_keep = keep_original if it.get("keep_original") is not None else old_keep
        new_cs = int(it["case_sensitive"]) if it.get("case_sensitive") is not None else old_cs

        if mode == "add_only":
            skipped += 1
            _add_preview({
                "action": "skipped",
                "term": row["term"],
                "old_translation": old_tr,
                "new_translation": new_tr,
                "old_status": old_status,
                "new_status": old_status,
                "reason": "Existing term skipped (add new only)",
            })
            continue

        if mode == "preserve_approved" and old_status == "approved":
            new_status = "approved"
        else:
            new_status = status

        if old_status == "approved" and new_status == "approved" and status != "approved":
            reason = "Approved status preserved"
        elif old_status == "approved" and new_status != "approved":
            reason = f"Status downgraded ({old_status} → {new_status})"
        elif new_status != old_status:
            reason = f"Status {old_status} → {new_status}"
        else:
            reason = "Updated"

        to_update.append((new_tr, new_type, new_gender, new_note, new_sense, new_status, new_cs, new_keep, row["id"]))
        updated += 1

        changed_for_prop = (
            new_tr != old_tr
            or new_status != old_status
            or new_keep != old_keep
            or new_sense != old_sense
        )
        if changed_for_prop and (
            (new_status in glossary.USABLE and (new_tr or new_keep))
            or (old_status in glossary.USABLE and (old_tr or old_keep))
        ):
            affected_terms.append(row["term"])

        _add_preview({
            "action": "update",
            "term": row["term"],
            "old_translation": old_tr,
            "new_translation": new_tr,
            "old_status": old_status,
            "new_status": new_status,
            "reason": reason,
        })

    if not dry_run and (to_insert or to_update):
        stamp = db.now()
        origin = f"import:{detected}"
        ops: list[tuple[str, tuple]] = []
        for term, tr, ctype, gender, note, sense, st, cs, keep_original in to_insert:
            ops.append((
                "INSERT INTO glossary(term, translation, type, gender, note, sense, status, "
                "case_sensitive, keep_original, origin, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (term, tr, ctype, gender, note, sense, st, cs, keep_original, origin, stamp),
            ))
        for new_tr, new_type, new_gender, new_note, new_sense, new_status, new_cs, new_keep, gid in to_update:
            ops.append((
                "UPDATE glossary SET translation=?, type=?, gender=?, note=?, sense=?, status=?, "
                "case_sensitive=?, keep_original=?, origin=?, updated_at=? WHERE id=?",
                (new_tr, new_type, new_gender, new_note, new_sense, new_status, new_cs, new_keep, origin, stamp, gid),
            ))
        for i in range(0, len(ops), WRITE_CHUNK):
            chunk = ops[i : i + WRITE_CHUNK]
            with db.Tx(conn):
                for sql, params in chunk:
                    conn.execute(sql, params)
        clear_caches(project.folder)

    propagation = None
    if propagate and not dry_run and affected_terms:
        propagation = glossary.propagate(conn, project.lang, ordinary=project.vocab(), terms=affected_terms, project=project)

    out = {
        "dry_run": dry_run,
        "format": detected,
        "target_status": status,
        "conflict_mode": mode,
        "total": len(items),
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "preview": preview,
        "preview_total": preview_total,
        "preview_truncated": preview_total > len(preview),
        "affected_terms": affected_terms,
    }
    if propagation is not None:
        out["propagation"] = propagation
    return out
