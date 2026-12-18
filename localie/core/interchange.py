"""Unified string and glossary interchange (CSV, XLIFF 1.2/2.0, PO, TSV, TBX)."""
from __future__ import annotations

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr as xml_quoteattr

from .. import formats
from ..formats import csvtable, gettext as po_fmt, xmlspan
from ..formats.base import FormatError, decode
from . import db, glossary, langs, markup, tm
from .project import TRANSLATED, Project, clear_caches, slugify

STRING_EXPORT_FORMATS = ("csv", "xliff", "po", "tmx")
STRING_EXPORT_SCOPES = ("active", "untranslated", "translated", "flagged")
CONFLICT_MODES = ("fill_empty", "overwrite_unapproved", "overwrite_all")
GLOSSARY_FORMATS = ("csv", "tsv", "tbx")
GLOSSARY_IMPORT_STATUSES = ("proposed", "approved")

_XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_UID_HEADERS = {"uid", "id", "key", "string_id", "stringid", "handle", "contentuid"}
_SOURCE_HEADERS = {"source", "original", "english", "en", "msgid"}
_TARGET_HEADERS = {"target", "translation", "translated", "msgstr"}
_NOTE_HEADERS = {"note", "notes", "comment", "comments"}


def _xml_clean(text: str | None) -> str:
    return _XML_ILLEGAL.sub("", text or "")


def _xml_text(text: str | None) -> str:
    return xml_escape(_xml_clean(text))


def _xml_attr(text: str | None) -> str:
    return xml_quoteattr(_xml_clean(text))


def _source_lang_code(project: Project) -> str:
    src = (project.config.get("source_lang") or "en").strip().lower()
    if len(src) <= 5 and re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]+)?", src):
        return src
    return "en"


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


# ---------------------------------------------------------------------------
# String Export (CSV, XLIFF 1.2, PO)
# ---------------------------------------------------------------------------

def _query_units_for_export(project: Project, scope: str) -> list[dict]:
    if scope not in STRING_EXPORT_SCOPES:
        raise ValueError(f"unsupported export scope: {scope!r} (expected one of {', '.join(STRING_EXPORT_SCOPES)})")
    if scope == "active":
        where = "status NOT IN ('skip', 'obsolete')"
    elif scope == "untranslated":
        where = "status IN ('new', 'claimed')"
    elif scope == "translated":
        where = "status IN ('translated', 'checked', 'reviewed')"
    else:  # flagged
        where = "status != 'obsolete' AND flags IS NOT NULL AND flags != '[]'"
    rows = project.conn.execute(
        f"SELECT id, uid, source, target, status, note, context FROM units WHERE {where} ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def _export_strings_csv(rows: list[dict]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["uid", "source", "target", "status", "note"])
    for r in rows:
        writer.writerow([
            r["uid"],
            r["source"] or "",
            r["target"] or "",
            r["status"] or "",
            r["note"] or "",
        ])
    return buf.getvalue().encode("utf-8")


def _xliff_state(status: str, target: str) -> str:
    if not (target or "").strip():
        return "new"
    if status == "reviewed":
        return "final"
    if status == "checked":
        return "signed-off"
    return "translated"


def _export_strings_xliff(project: Project, rows: list[dict]) -> bytes:
    src_lang = _source_lang_code(project)
    tgt_lang = project.config.get("target_code") or "el"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">',
        f'  <file original={_xml_attr(project.slug)} source-language={_xml_attr(src_lang)} '
        f'target-language={_xml_attr(tgt_lang)} datatype="plaintext">',
        "    <body>",
    ]
    for r in rows:
        uid = r["uid"]
        source = r["source"] or ""
        target = r["target"] or ""
        status = r["status"] or "new"
        note = r["note"] or ""
        approved = "yes" if status == "reviewed" else "no"
        state = _xliff_state(status, target)
        lines.append(f'      <trans-unit id={_xml_attr(uid)} approved="{approved}">')
        lines.append(f"        <source>{_xml_text(source)}</source>")
        lines.append(f'        <target state="{state}">{_xml_text(target)}</target>')
        lines.append(f'        <note from="status">{_xml_text(status)}</note>')
        if note:
            lines.append(f'        <note from="localie">{_xml_text(note)}</note>')
        lines.append("      </trans-unit>")
    lines.extend([
        "    </body>",
        "  </file>",
        "</xliff>",
        "",
    ])
    return "\n".join(lines).encode("utf-8")


def _export_strings_po(project: Project, rows: list[dict]) -> bytes:
    tgt_lang = project.config.get("target_code") or "el"
    header = (
        f"Project-Id-Version: {project.name}\\n"
        f"Language: {tgt_lang}\\n"
        "MIME-Version: 1.0\\n"
        "Content-Type: text/plain; charset=UTF-8\\n"
        "Content-Transfer-Encoding: 8bit\\n"
    )
    chunks = [f'msgid ""\nmsgstr "{header}"\n']
    for r in rows:
        uid = r["uid"]
        source = r["source"] or ""
        target = r["target"] or ""
        status = r["status"] or "new"
        note = r["note"] or ""
        entry_lines = [f"#. status: {status}"]
        if note:
            for nline in note.replace("\r\n", "\n").splitlines():
                entry_lines.append(f"#. note: {nline}")
        entry_lines.append(f"#: {uid}")
        entry_lines.append(f"msgctxt {po_fmt._q(uid)}")
        entry_lines.append(f"msgid {po_fmt._q(source)}")
        entry_lines.append(f"msgstr {po_fmt._q(target)}")
        chunks.append("\n".join(entry_lines) + "\n")
    return "\n".join(chunks).encode("utf-8")


def _tmx_timestamp(iso: str | None) -> str:
    if not iso:
        return ""
    digits = re.sub(r"[^0-9]", "", iso)
    if len(digits) >= 14:
        return f"{digits[:8]}T{digits[8:14]}Z"
    return ""


def build_tmx(entries: list[dict], source_lang: str, target_code: str) -> bytes:
    """Serialize translation entries into a standards-compliant TMX 1.4b document."""
    src_code = tm.normalize_source_lang(source_lang)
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


def _export_strings_tmx(project: Project, rows: list[dict]) -> bytes:
    src_lang = _source_lang_code(project)
    tgt_lang = project.config.get("target_code") or "el"
    enriched = [{**r, "project_slug": project.slug} for r in rows]
    return build_tmx(enriched, src_lang, tgt_lang)


def export_strings(project: Project, fmt: str = "csv", scope: str = "active") -> tuple[bytes, str, str, int]:
    """Export project strings in CSV, XLIFF 1.2, PO, or TMX 1.4b format.

    Returns ``(data_bytes, filename, media_type, row_count)``.
    """
    norm_fmt = (fmt or "csv").strip().lower()
    if norm_fmt in ("xlf", "xliff12", "xliff-1.2"):
        norm_fmt = "xliff"
    if norm_fmt in ("tmx14", "tmx-1.4"):
        norm_fmt = "tmx"
    if norm_fmt not in STRING_EXPORT_FORMATS:
        raise ValueError(f"unsupported export format: {fmt!r} (expected csv, xliff, po, or tmx)")
    norm_scope = (scope or "active").strip().lower()
    rows = _query_units_for_export(project, norm_scope)
    suffix = f"-{norm_scope}" if norm_scope != "active" else ""
    if norm_fmt == "csv":
        return _export_strings_csv(rows), f"{project.slug}{suffix}.csv", "text/csv; charset=utf-8", len(rows)
    if norm_fmt == "xliff":
        return (
            _export_strings_xliff(project, rows),
            f"{project.slug}{suffix}.xliff",
            "application/xliff+xml; charset=utf-8",
            len(rows),
        )
    if norm_fmt == "tmx":
        return (
            _export_strings_tmx(project, rows),
            f"{project.slug}{suffix}.tmx",
            "application/x-tmx+xml; charset=utf-8",
            len(rows),
        )
    return _export_strings_po(project, rows), f"{project.slug}{suffix}.po", "text/x-gettext-translation; charset=utf-8", len(rows)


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
    note_col = next((i for i, h in enumerate(low) if h in _NOTE_HEADERS), None)
    if uid_col is None:
        raise ValueError("CSV must contain a 'uid' (or 'id'/'key') column")
    if tgt_col is None:
        raise ValueError("CSV must contain a 'target' (or 'translation') column")
    records = []
    for row in rows[1:]:
        uid = row[uid_col].value.strip() if uid_col < len(row) else ""
        if not uid:
            continue
        target = row[tgt_col].value.replace("\r\n", "\n") if tgt_col < len(row) else ""
        source = row[src_col].value.replace("\r\n", "\n") if src_col is not None and src_col < len(row) else ""
        note = row[note_col].value.strip() if note_col is not None and note_col < len(row) else ""
        records.append({"uid": uid, "target": target, "source": source, "note": note})
    return records


def _parse_xliff_import(data: bytes) -> list[dict]:
    xml_format = formats.get("xml_table")
    try:
        doc, root = xml_format._parse(data)
    except Exception as exc:
        raise ValueError(f"invalid XLIFF XML: {exc}") from None
    top = root.children[0] if root.children else None
    if top is None or top.local != "xliff":
        raise ValueError("not a valid XLIFF document (missing <xliff> root element)")
    # Also verify strict XML well-formedness via ElementTree
    try:
        ET.fromstring(doc.text)
    except ET.ParseError as exc:
        raise ValueError(f"malformed XLIFF XML: {exc}") from None

    items = xml_format._items(doc.text, root, {"layout": "xliff"})
    records = []
    for key, _, seg, _, _ in items:
        src_node = seg.child("source")
        tgt_node = seg.child("target")
        source = ""
        if src_node is not None:
            raw_s = xmlspan.inner(doc.text, src_node)
            source = (raw_s if src_node.children else xmlspan.unescape(raw_s)).replace("\r\n", "\n")
        target = ""
        if tgt_node is not None:
            raw_t = xmlspan.inner(doc.text, tgt_node)
            target = (raw_t if tgt_node.children else xmlspan.unescape(raw_t)).replace("\r\n", "\n")
        note_parts = []
        for n in seg.find_all("note"):
            if n.attr("from") == "status":
                continue
            val = xmlspan.unescape(xmlspan.inner(doc.text, n)).strip()
            if val:
                note_parts.append(val)
        records.append({"uid": key, "target": target, "source": source, "note": "; ".join(note_parts)})
    return records


def _parse_po_import(data: bytes) -> list[dict]:
    doc = decode(data)
    entries = po_fmt._parse_po(doc.text)
    if not entries:
        raise ValueError("no entries found in PO file")
    records = []
    for e in entries:
        msgid = e.fields["msgid"][0]
        if not msgid:
            continue  # PO header
        ctx = (e.fields.get("msgctxt", [""])[0] or "").strip()
        refs = [c[2:].strip() for c in e.comments if c.startswith("#:") and c[2:].strip()]
        uid = ctx or (refs[0].split()[0] if refs else "")
        target = (e.fields.get("msgstr", [""])[0] or "").replace("\r\n", "\n")
        note_lines = []
        for c in e.comments:
            if c.startswith("#."):
                body = c[2:].strip()
                if body.lower().startswith("status:"):
                    continue
                if body.lower().startswith("note:"):
                    body = body[5:].strip()
                if body:
                    note_lines.append(body)
        records.append({"uid": uid, "target": target, "source": msgid.replace("\r\n", "\n"), "note": "\n".join(note_lines)})
    return records


def _tuv_lang_code(el: ET.Element) -> str:
    for k, v in el.attrib.items():
        if k == "lang" or k.endswith("}lang"):
            return v.strip().lower().replace("_", "-")
    return ""


def _lang_matches(code: str, wanted: str) -> int:
    """Return 2 for exact match, 1 for base-language match, 0 for no match."""
    if not code or not wanted:
        return 0
    if code == wanted:
        return 2
    if code.split("-")[0] == wanted.split("-")[0]:
        return 1
    return 0


def parse_tmx(data: bytes, source_code: str, target_code: str, *, include_invalid: bool = False) -> list[dict]:
    """Parse a TMX 1.4b document into normalized segment dicts."""
    doc = decode(data)
    try:
        root = ET.fromstring(doc.text)
    except ET.ParseError as exc:
        raise ValueError(f"malformed TMX XML: {exc}") from None
    if _local_tag(root.tag).lower() != "tmx":
        raise ValueError("not a valid TMX document (missing <tmx> root element)")

    src_wanted = tm.normalize_source_lang(source_code)
    tgt_wanted = tm.normalize_target_code(target_code)
    header_srclang = ""
    for child in root:
        if _local_tag(child.tag).lower() == "header":
            raw_srclang = (child.attrib.get("srclang") or "").strip().lower()
            if raw_srclang and raw_srclang != "*all*":
                header_srclang = tm.normalize_source_lang(raw_srclang)
            break
    if not src_wanted and header_srclang:
        src_wanted = header_srclang

    records: list[dict] = []
    for tu in root.iter():
        if _local_tag(tu.tag).lower() != "tu":
            continue
        tuid = (tu.attrib.get("tuid") or "").strip()
        origin = (tu.attrib.get("creationid") or "").strip()
        changedate = (tu.attrib.get("changedate") or "").strip()
        note_parts: list[str] = []
        src_best = (0, "")
        tgt_best = (0, "")

        for child in tu:
            cname = _local_tag(child.tag).lower()
            if cname == "note":
                val = "".join(child.itertext()).strip()
                if val:
                    note_parts.append(val)
            elif cname == "tuv":
                lang = _tuv_lang_code(child)
                seg_el = next((c for c in child if _local_tag(c.tag).lower() == "seg"), None)
                seg_text = "".join(seg_el.itertext()).replace("\r\n", "\n") if seg_el is not None else ""
                s_score = _lang_matches(lang, src_wanted)
                t_score = _lang_matches(lang, tgt_wanted)
                if s_score > src_best[0] and (s_score > t_score or src_wanted == tgt_wanted):
                    src_best = (s_score, seg_text)
                elif t_score > tgt_best[0]:
                    tgt_best = (t_score, seg_text)

        source = src_best[1]
        target = tgt_best[1]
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
    return records


def parse_string_import(project: Project, data: bytes, filename: str = "", fmt: str | None = None) -> tuple[str, list[dict]]:
    """Parse an uploaded CSV, XLIFF 1.2/2.0, PO, or TMX 1.4b file into normalized string records."""
    if not data or not data.strip():
        raise ValueError("uploaded file is empty")
    detected = _detect_string_import_format(filename, data, fmt)
    if detected == "csv":
        return detected, _parse_csv_import(data, filename, project.config["target_code"], project.config["target_lang"])
    if detected == "xliff":
        return detected, _parse_xliff_import(data)
    if detected == "tmx":
        return detected, parse_tmx(data, _source_lang_code(project), project.config["target_code"])
    return detected, _parse_po_import(data)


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
    src_code, tgt_code = tm.project_lang_pair(project)
    segments = parse_tmx(data, src_code, tgt_code, include_invalid=True)
    stem = slugify(filename.rsplit(".", 1)[0]) if filename else "import"
    source_slug = f"tmx:{stem}"
    return tm.import_entries(
        project,
        segments,
        source_slug=source_slug,
        dry_run=dry_run,
        preview_limit=preview_limit,
    )


def _validate_candidate(project: Project, uid: str, source: str, target: str, kind: str,
                        keep_original: set[str], vocab: set[str]) -> list[dict]:
    free = getattr(project.adapter, "free_line_breaks", None)
    issues = markup.validate(
        source,
        target,
        project.adapter,
        project.lang,
        kind,
        allow_latin=keep_original,
        vocab=vocab,
        strict_breaks=not (free and free(uid)),
    )
    stored_as = getattr(project.adapter, "stored_as", None)
    if stored_as and target.strip() and target.strip() != source.strip():
        issues += [markup.format_issue(stored) for stored in stored_as({uid: target}).values()]
    return issues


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
    rows = conn.execute(
        "SELECT id, uid, source, target, status, kind, task_id, note FROM units WHERE status != 'obsolete'"
    ).fetchall()
    by_uid = {r["uid"]: r for r in rows}
    by_source: dict[str, list] = {}
    for r in rows:
        by_source.setdefault(r["source"], []).append(r)

    keep_original = {g["term"] for g in glossary.usable_rows(conn) if g["keep_original"]}
    vocab = project.vocab()

    matched = 0
    updated = 0
    skipped = 0
    unchanged = 0
    unknown_uids = 0
    invalid = 0
    preview: list[dict] = []
    errors: list[dict] = []
    to_apply: list[tuple] = []  # (unit_row, target, note, warns)
    seen_uids: set[str] = set()

    for rec in records:
        uid = rec["uid"]
        unit = by_uid.get(uid) if uid else None
        matched_units: list = []
        if unit is not None:
            matched_units = [unit]
        elif rec.get("source"):
            cands = by_source.get(rec["source"], [])
            if detected_fmt == "tmx" and cands:
                matched_units = cands
            elif not uid and len(cands) == 1:
                matched_units = [cands[0]]
        if not matched_units:
            unknown_uids += 1
            if len(preview) < preview_limit:
                preview.append({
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

            new_target = (rec.get("target") or "").replace("\r\n", "\n")
            if not new_target.strip():
                skipped += 1
                continue

            old_target = (unit["target"] or "").replace("\r\n", "\n")
            if new_target == old_target:
                unchanged += 1
                skipped += 1
                continue

            if unit["task_id"]:
                skipped += 1
                if len(preview) < preview_limit:
                    preview.append({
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
                    skipped += 1
                    if len(preview) < preview_limit:
                        preview.append({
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
                    skipped += 1
                    if len(preview) < preview_limit:
                        preview.append({
                            "uid": uid,
                            "source": unit["source"],
                            "old_target": old_target,
                            "new_target": new_target,
                            "action": "skipped",
                            "reason": "Approved translation protected",
                        })
                    continue

            issues = _validate_candidate(project, uid, unit["source"], new_target, unit["kind"], keep_original, vocab)
            err_msgs = [i["msg"] for i in issues if i["level"] == markup.ERROR]
            if err_msgs:
                invalid += 1
                skipped += 1
                err_entry = {"uid": uid, "errors": err_msgs}
                if len(errors) < preview_limit:
                    errors.append(err_entry)
                if len(preview) < preview_limit:
                    preview.append({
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
            to_apply.append((unit, new_target, new_note, warns))
            updated += 1
            if len(preview) < preview_limit:
                preview.append({
                    "uid": uid,
                    "source": unit["source"],
                    "old_target": old_target,
                    "new_target": new_target,
                    "action": "update",
                    "reason": "Fill empty" if not old_target.strip() else "Overwrite",
                })

    if not dry_run and to_apply:
        stamp = db.now()
        origin = f"import:{detected_fmt}"
        with db.Tx(conn):
            for unit, new_target, new_note, warns in to_apply:
                flags_json = json.dumps(warns, ensure_ascii=False) if warns else None
                conn.execute(
                    "UPDATE units SET target=?, status='translated', origin=?, flags=?, note=?, "
                    "updated_at=?, attempts=0, risk=0 WHERE id=?",
                    (new_target, origin, flags_json, new_note, stamp, unit["id"]),
                )
                conn.execute(
                    "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                    (unit["id"], new_target, origin, stamp),
                )
        clear_caches(project.folder)

    return {
        "dry_run": dry_run,
        "format": detected_fmt,
        "conflict_mode": conflict_mode,
        "total": len(records),
        "matched": matched,
        "updated": updated,
        "skipped": skipped,
        "unchanged": unchanged,
        "unknown_uids": unknown_uids,
        "invalid": invalid,
        "errors": errors,
        "preview": preview,
    }


# ---------------------------------------------------------------------------
# Glossary Export (CSV, TSV, TBX)
# ---------------------------------------------------------------------------

def _query_glossary_for_export(project: Project, status: str = "") -> list[dict]:
    if status:
        rows = project.conn.execute(
            "SELECT * FROM glossary WHERE status=? ORDER BY freq DESC, term COLLATE NOCASE", (status,)
        ).fetchall()
    else:
        rows = project.conn.execute(
            "SELECT * FROM glossary ORDER BY freq DESC, term COLLATE NOCASE"
        ).fetchall()
    return [dict(r) for r in rows]


def _export_glossary_delimited(rows: list[dict], delim: str) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=delim, lineterminator="\n")
    writer.writerow(["term", "translation", "type", "gender", "status", "sense", "note", "keep_original", "case_sensitive"])
    for r in rows:
        writer.writerow([
            r["term"] or "",
            r["translation"] or "",
            r["type"] or "",
            r["gender"] or "",
            r["status"] or "",
            r["sense"] or "",
            r["note"] or "",
            "1" if r["keep_original"] else "0",
            "1" if r["case_sensitive"] else "0",
        ])
    return buf.getvalue().encode("utf-8")


def _export_glossary_tbx(project: Project, rows: list[dict]) -> bytes:
    src_lang = _source_lang_code(project)
    tgt_lang = project.config.get("target_code") or "el"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<martif type="TBX" xml:lang={_xml_attr(src_lang)}>',
        "  <martifHeader>",
        "    <fileDesc>",
        f"      <titleStmt><title>{_xml_text(project.name)} Glossary</title></titleStmt>",
        "    </fileDesc>",
        "  </martifHeader>",
        "  <text>",
        "    <body>",
    ]
    for r in rows:
        lines.append(f'      <termEntry id="g-{r["id"]}">')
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
        if r.get("status"):
            lines.append(f'            <termNote type="administrativeStatus">{_xml_text(r["status"])}</termNote>')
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


def export_glossary(project: Project, fmt: str = "csv", status: str = "") -> tuple[bytes, str, str, int]:
    """Export project glossary in CSV, TSV, or TBX format."""
    norm_fmt = (fmt or "csv").strip().lower()
    if norm_fmt not in GLOSSARY_FORMATS:
        raise ValueError(f"unsupported glossary format: {fmt!r} (expected csv, tsv, or tbx)")
    rows = _query_glossary_for_export(project, (status or "").strip().lower())
    suffix = f"-{status}" if status else ""
    if norm_fmt == "csv":
        return _export_glossary_delimited(rows, ","), f"{project.slug}-glossary{suffix}.csv", "text/csv; charset=utf-8", len(rows)
    if norm_fmt == "tsv":
        return _export_glossary_delimited(rows, "\t"), f"{project.slug}-glossary{suffix}.tsv", "text/tab-separated-values; charset=utf-8", len(rows)
    return _export_glossary_tbx(project, rows), f"{project.slug}-glossary{suffix}.tbx", "application/x-tbx+xml; charset=utf-8", len(rows)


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
    if head.startswith("<") and ("<martif" in head or "<tbx" in head or "<termEntry" in head or "<conceptEntry" in head):
        return "tbx"
    return "tsv" if "\t" in head.splitlines()[0] else "csv"


def _parse_bool(val: str) -> bool:
    return (val or "").strip().lower() in ("1", "true", "yes", "y", "on")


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
        return r[idx].strip() if idx is not None and idx < len(r) else ""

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
            "keep_original": _parse_bool(_get(r, keep_col)) if keep_col is not None else False,
            "case_sensitive": _parse_bool(_get(r, cs_col)) if cs_col is not None else None,
        })
    return items


def _xml_lang_of(el: ET.Element) -> str:
    for k, v in el.attrib.items():
        if k == "lang" or k.endswith("}lang"):
            return v.strip().lower().split("-")[0]
    return ""


def _parse_glossary_tbx(data: bytes, source_code: str, target_code: str) -> list[dict]:
    doc = decode(data)
    try:
        root = ET.fromstring(doc.text)
    except ET.ParseError as exc:
        raise ValueError(f"malformed TBX XML: {exc}") from None
    top = _local_tag(root.tag).lower()
    if top not in ("martif", "tbx"):
        raise ValueError("not a valid TBX document (expected <martif> or <tbx> root)")

    src_base = source_code.lower().split("-")[0]
    tgt_base = target_code.lower().split("-")[0]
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

        src_term = ""
        tgt_term = ""
        gender = ""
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
            if lang == src_base or (not src_term and lang != tgt_base):
                src_term = term_val
            elif lang == tgt_base or (src_term and not tgt_term):
                tgt_term = term_val
                if ls_gender:
                    gender = ls_gender

        if not src_term:
            continue
        items.append({
            "term": src_term,
            "translation": tgt_term,
            "type": ctype,
            "gender": gender,
            "sense": sense,
            "note": "; ".join(note_parts),
            "keep_original": False,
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
) -> dict:
    """Bulk import glossary terms from CSV, TSV, or TBX, upserting by source term."""
    if not data or not data.strip():
        raise ValueError("uploaded glossary file is empty")
    status = (target_status or "proposed").strip().lower()
    if status not in GLOSSARY_IMPORT_STATUSES:
        raise ValueError(f"invalid target_status: {target_status!r} (expected proposed or approved)")

    detected = _detect_glossary_format(filename, data, fmt)
    if detected == "tbx":
        items = _parse_glossary_tbx(data, _source_lang_code(project), project.config["target_code"])
    else:
        delim = "\t" if detected == "tsv" else ","
        items = _parse_glossary_delimited(data, delim, project.config["target_code"], project.config["target_lang"])

    conn = project.conn
    stamp = db.now()
    created = 0
    updated = 0
    skipped = 0

    with db.Tx(conn):
        for it in items:
            term = (it.get("term") or "").strip()
            if not term:
                skipped += 1
                continue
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

            row = conn.execute("SELECT * FROM glossary WHERE lower(term)=lower(?)", (term,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO glossary(term, translation, type, gender, note, sense, status, "
                    "case_sensitive, keep_original, origin, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (term, tr, ctype, gender, note, sense, status, cs, keep_original, f"import:{detected}", stamp),
                )
                created += 1
            else:
                new_tr = tr if tr else (row["translation"] or "")
                new_type = ctype if ctype else (row["type"] or "")
                new_gender = gender if gender else (row["gender"] or "")
                new_note = note if note else (row["note"] or "")
                new_sense = sense if sense else (row["sense"] or "")
                new_keep = keep_original if it.get("keep_original") else row["keep_original"]
                conn.execute(
                    "UPDATE glossary SET translation=?, type=?, gender=?, note=?, sense=?, status=?, "
                    "keep_original=?, origin=?, updated_at=? WHERE id=?",
                    (new_tr, new_type, new_gender, new_note, new_sense, status, new_keep,
                     f"import:{detected}", stamp, row["id"]),
                )
                updated += 1

    clear_caches(project.folder)
    return {
        "format": detected,
        "target_status": status,
        "total": len(items),
        "created": created,
        "updated": updated,
        "skipped": skipped,
    }
