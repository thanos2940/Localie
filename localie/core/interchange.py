"""Unified string and glossary interchange (CSV, XLIFF 1.2/2.0, PO, TSV, TBX)."""
from __future__ import annotations

from collections.abc import Iterator
import csv
import io
import json
import re
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr as xml_quoteattr

from .. import formats
from ..formats import csvtable, gettext as po_fmt
from ..formats.base import FormatError, decode
from . import db, glossary, langs, markup
from .project import TRANSLATED, Project, clear_caches, text_hash

STRING_EXPORT_FORMATS = ("csv", "xliff", "po")
STRING_EXPORT_SCOPES = ("active", "untranslated", "translated", "flagged")
CONFLICT_MODES = ("fill_empty", "overwrite_unapproved", "overwrite_all")
GLOSSARY_FORMATS = ("csv", "tsv", "tbx")
GLOSSARY_IMPORT_STATUSES = ("proposed", "approved")
PAGE_SIZE = 2000
WRITE_CHUNK = 500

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


_XML_NS = "{http://www.w3.org/XML/1998/namespace}"


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _xml_attr_name(name: str) -> str:
    if name.startswith(_XML_NS):
        return "xml:" + name[len(_XML_NS):]
    return _local_tag(name)


def _counting_pages(pages: Iterator[list], counter: list[int]) -> Iterator[list]:
    for page in pages:
        counter[0] += len(page)
        yield page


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
        f"SELECT id, uid, source, target, status, note, context "
        f"FROM units WHERE id > ? AND ({where}) ORDER BY id LIMIT ?"
    )
    last_id = 0
    while True:
        page = project.conn.execute(sql, (last_id, page_size)).fetchall()
        if not page:
            break
        yield page
        last_id = page[-1]["id"]


def _stream_strings_csv(pages: Iterator[list]) -> Iterator[bytes]:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["uid", "source", "target", "status", "note"])
    yield buf.getvalue().encode("utf-8")
    for page in pages:
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\n")
        for r in page:
            writer.writerow([
                r["uid"],
                r["source"] or "",
                r["target"] or "",
                r["status"] or "",
                r["note"] or "",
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
        for r in page:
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
        if lines:
            yield ("\n".join(lines) + "\n").encode("utf-8")
    yield b"    </body>\n  </file>\n</xliff>\n"


def _stream_strings_po(project: Project, pages: Iterator[list]) -> Iterator[bytes]:
    tgt_lang = project.config.get("target_code") or "el"
    header = (
        f"Project-Id-Version: {project.name}\\n"
        f"Language: {tgt_lang}\\n"
        "MIME-Version: 1.0\\n"
        "Content-Type: text/plain; charset=UTF-8\\n"
        "Content-Transfer-Encoding: 8bit\\n"
    )
    yield f'msgid ""\nmsgstr "{header}"\n'.encode("utf-8")
    for page in pages:
        chunks: list[str] = []
        for r in page:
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
            chunks.append("\n" + "\n".join(entry_lines) + "\n")
        if chunks:
            yield "".join(chunks).encode("utf-8")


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
    if norm_fmt not in STRING_EXPORT_FORMATS:
        raise ValueError(f"unsupported export format: {fmt!r} (expected csv, xliff, or po)")
    norm_scope = (scope or "active").strip().lower()
    _export_units_where(norm_scope)  # validate eagerly before returning stream
    counter = [0]
    pages = _counting_pages(_iter_units_for_export(project, norm_scope, page_size=page_size), counter)
    suffix = f"-{norm_scope}" if norm_scope != "active" else ""
    if norm_fmt == "csv":
        return _stream_strings_csv(pages), f"{project.slug}{suffix}.csv", "text/csv; charset=utf-8", counter
    if norm_fmt == "xliff":
        return (
            _stream_strings_xliff(project, pages),
            f"{project.slug}{suffix}.xliff",
            "application/xliff+xml; charset=utf-8",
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
    """Stream project strings in CSV, XLIFF 1.2, or PO format.

    Returns ``(chunk_iterator, filename, media_type)``.
    """
    chunks, filename, media_type, _ = _prepare_string_stream(project, fmt, scope, page_size=page_size)
    return chunks, filename, media_type


def export_strings(project: Project, fmt: str = "csv", scope: str = "active") -> tuple[bytes, str, str, int]:
    """Export project strings in CSV, XLIFF 1.2, or PO format.

    Returns ``(data_bytes, filename, media_type, row_count)``.
    """
    chunks, filename, media_type, counter = _prepare_string_stream(project, fmt, scope)
    return b"".join(chunks), filename, media_type, counter[0]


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
        raise ValueError(f"unsupported import format: {fmt_hint!r}")
    low = (filename or "").lower()
    if low.endswith((".xlf", ".xliff")):
        return "xliff"
    if low.endswith((".po", ".pot")):
        return "po"
    if low.endswith((".csv", ".tsv", ".tab")):
        return "csv"
    head = decode(data[:4096]).text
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


def _xliff_inner_xml(el: ET.Element) -> str:
    parts: list[str] = []
    if el.text:
        parts.append(xml_escape(el.text))
    for child in el:
        tag = _local_tag(child.tag)
        attrs = "".join(f" {_xml_attr_name(k)}={xml_quoteattr(v)}" for k, v in child.attrib.items())
        if len(child) == 0 and not child.text:
            parts.append(f"<{tag}{attrs}/>")
        else:
            parts.append(f"<{tag}{attrs}>{_xliff_inner_xml(child)}</{tag}>")
        if child.tail:
            parts.append(xml_escape(child.tail))
    return "".join(parts)


def _xliff_inner_text(el: ET.Element) -> str:
    if len(el) == 0:
        return (el.text or "").replace("\r\n", "\n")
    return _xliff_inner_xml(el).replace("\r\n", "\n")


def _xliff_attr(el: ET.Element, name: str) -> str | None:
    val = el.attrib.get(name)
    if val is not None:
        return val
    suffix = f"}}{name}"
    for k, v in el.attrib.items():
        if k.endswith(suffix):
            return v
    return None


def _parse_xliff_import(data: bytes) -> list[dict]:
    doc = decode(data)
    try:
        root = ET.fromstring(doc.text)
    except ET.ParseError as exc:
        raise ValueError(f"malformed XLIFF XML: {exc}") from None
    if _local_tag(root.tag) != "xliff":
        raise ValueError("not a valid XLIFF document (missing <xliff> root element)")

    records = []
    for node in root.iter():
        tag = _local_tag(node.tag)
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
            source = _xliff_inner_text(src_el)
            target = _xliff_inner_text(tgt_el) if tgt_el is not None else ""
            note_parts = []
            for n in seg.iter():
                if n is not seg and _local_tag(n.tag) == "note":
                    if _xliff_attr(n, "from") == "status":
                        continue
                    val = "".join(n.itertext()).strip()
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


def parse_string_import(project: Project, data: bytes, filename: str = "", fmt: str | None = None) -> tuple[str, list[dict]]:
    """Parse an uploaded CSV, XLIFF 1.2/2.0, or PO file into normalized string records."""
    if not data or not data.strip():
        raise ValueError("uploaded file is empty")
    detected = _detect_string_import_format(filename, data, fmt)
    if detected == "csv":
        return detected, _parse_csv_import(data, filename, project.config["target_code"], project.config["target_lang"])
    if detected == "xliff":
        return detected, _parse_xliff_import(data)
    return detected, _parse_po_import(data)


def _validate_candidate(
    project: Project,
    uid: str,
    source: str,
    target: str,
    kind: str,
    keep_original: set[str] | None = None,
    vocab: set[str] | None = None,
    *,
    ctx: markup.ValidationContext | None = None,
) -> list[dict]:
    free = getattr(project.adapter, "free_line_breaks", None)
    issues = markup.validate(
        source,
        target,
        project.adapter,
        project.lang,
        kind,
        allow_latin=keep_original if ctx is None else None,
        vocab=vocab if ctx is None else None,
        strict_breaks=not (free and free(uid)),
        ctx=ctx,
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
    by_uid: dict[str, object] = {}
    uids = list(dict.fromkeys(rec["uid"] for rec in records if rec.get("uid")))
    for i in range(0, len(uids), WRITE_CHUNK):
        chunk = uids[i : i + WRITE_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"SELECT id, uid, source, target, status, kind, task_id, note "
            f"FROM units WHERE status != 'obsolete' AND uid IN ({placeholders})",
            chunk,
        ):
            by_uid[r["uid"]] = r

    by_source: dict[str, list] = {}
    missing_uid_sources = list(
        dict.fromkeys(rec["source"] for rec in records if not rec.get("uid") and rec.get("source"))
    )
    if missing_uid_sources:
        needed_sources = set(missing_uid_sources)
        hashes = list(dict.fromkeys(text_hash(s) for s in missing_uid_sources))
        for i in range(0, len(hashes), WRITE_CHUNK):
            chunk = hashes[i : i + WRITE_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT id, uid, source, target, status, kind, task_id, note "
                f"FROM units WHERE status != 'obsolete' AND source_hash IN ({placeholders})",
                chunk,
            ):
                if r["source"] in needed_sources:
                    by_source.setdefault(r["source"], []).append(r)

    keep_original = {g["term"] for g in glossary.usable_rows(conn) if g["keep_original"]}
    vocab = project.vocab()
    val_ctx = markup.context(project.adapter, project.lang, allow_latin=keep_original, vocab=vocab)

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
        if unit is None and not uid and rec.get("source"):
            cands = by_source.get(rec["source"], [])
            if len(cands) == 1:
                unit = cands[0]
                uid = unit["uid"]
        if unit is None:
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

        issues = _validate_candidate(project, uid, unit["source"], new_target, unit["kind"], ctx=val_ctx)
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
        for i in range(0, len(to_apply), WRITE_CHUNK):
            chunk = to_apply[i : i + WRITE_CHUNK]
            with db.Tx(conn):
                for unit, new_target, new_note, warns in chunk:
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
        yield buf.getvalue().encode("utf-8")


def _stream_glossary_tbx(project: Project, pages: Iterator[list]) -> Iterator[bytes]:
    src_lang = _source_lang_code(project)
    tgt_lang = project.config.get("target_code") or "el"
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
    counter = [0]
    pages = _counting_pages(_iter_glossary_for_export(project, norm_status, page_size=page_size), counter)
    suffix = f"-{status}" if status else ""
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

    for i in range(0, len(items), WRITE_CHUNK):
        chunk = items[i : i + WRITE_CHUNK]
        with db.Tx(conn):
            for it in chunk:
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

                row = conn.execute("SELECT * FROM glossary WHERE term = ? COLLATE NOCASE", (term,)).fetchone()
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
