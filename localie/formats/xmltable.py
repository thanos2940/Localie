"""XML string tables, in the layouts games use:

- ``rows``: CryEngine / Kingdom Come ``<Table><Row><Cell>key</Cell><Cell>original</Cell><Cell>text</Cell></Row>``
  and Excel-2003 XML ``<Row><Cell><Data>…</Data></Cell>`` (key in the first cell);
- ``android``: ``<resources><string name="x">…</string>`` (+ string-array items and plurals);
- ``resx``: .NET ``<data name="x"><value>…</value><comment>…</comment></data>``;
- ``xliff``: XLIFF 1.2 ``<trans-unit id><source>`` and 2.0 ``<unit id><segment><source>`` (written to ``<target>``);
- ``elements``: any repeated element with an id attribute and a text, as content (``<text id="x">…</text>``)
  or as an attribute (``<String Key="x" Value="…"/>``).
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import Counter

from .. import lang as lang_mod
from . import language, xmlspan
from .base import (PH_BRACES, PH_ESCAPES, PH_PRINTF, PH_TAGS, Entry, Format, FormatError, decode, encode,
                   informative_key, newline_of, splice, unique_keys, with_newlines)
from .jsonfile import texty

ID_ATTRS = ("id", "key", "name", "Id", "ID", "Key", "Name", "uid", "tag", "stringId", "StringId", "string_id",
            "textId", "TextId", "code", "resname")
TEXT_ATTRS = ("text", "Text", "value", "Value", "string", "String", "content", "Content", "translation",
              "Translation", "label", "Label", "message", "Message")


class XmlTableFormat(Format):
    id = "xml_table"
    name = "XML string table"
    extensions = (".xml", ".resx", ".xlf", ".xliff", ".tmx")
    placeholders = (r"\{\$[^{}\n]{0,160}\}", r"\$[A-Za-z_][\w~.]*;", PH_BRACES, PH_PRINTF, PH_TAGS, PH_ESCAPES)
    markup_help = ("Keep placeholders and tags exactly as written: {0}, {name}, %s, %d, key bindings such as $action; or "
                   "{$attack_mouse;|$attack;}, tags such as <b> </b>, <paragraph>, <font color='…'>, <br/>, and escape "
                   "sequences such as \\n. Translate the text between tags.")

    def sniff(self, name: str, head: bytes) -> float:
        low = name.lower()
        if not low.endswith(self.extensions):
            return 0.0
        text = decode(head, lenient=True).text[:8000]
        if low.endswith(".resx") or "<xliff" in text:
            return 0.9
        if re.search(r"<Row\b", text) and re.search(r"<Cell\b", text):
            return 0.85
        if re.search(r"<resources\b", text) and re.search(r"<string\s+name=", text):
            return 0.85
        if re.search(r"<[A-Za-z_][\w.:-]*\s+(?:%s)\s*=" % "|".join(ID_ATTRS), text):
            return 0.5
        return 0.15

    # ---- layout ------------------------------------------------------------------------------
    def _parse(self, data: bytes, opts: dict | None = None):
        """Parsed once per file: detect() and read() of the same bytes share the tree."""
        enc = (opts or {}).get("encoding")
        cached = getattr(self, "_last", None)
        if cached and cached[0] is data and cached[1] == enc:
            return cached[2]
        doc = decode(data, enc)
        result = (doc, xmlspan.parse(doc.text))
        self._last = (data, enc, result)
        return result

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        doc, root = self._parse(data)
        top = root.children[0] if root.children else None
        if top is None:
            raise FormatError("empty XML")
        if top.local == "xliff":
            src = top.attr("srcLang", "source-language") or ""
            return {"layout": "xliff", "language": language.from_token(src.split("-")[0], True) if src else None}
        if top.local == "root" and any(c.local == "data" for c in top.children) or name.lower().endswith(".resx"):
            return {"layout": "resx"}
        if top.local == "resources":
            return {"layout": "android"}
        rows = list(top.find_all("Row"))
        if top.local in ("Table", "Workbook") or rows:
            cells = [self._cells(r) for r in rows[:200]]
            widths = Counter(len(c) for c in cells if c)
            width = widths.most_common(1)[0][0] if widths else 2
            header = [xmlspan.unescape(xmlspan.inner(doc.text, c)).strip() for c in cells[0]] if cells and cells[0] else []
            langs = {i: language.from_token(h.lower(), True) for i, h in enumerate(header)}
            langs = {i: c for i, c in langs.items() if c}
            if langs:   # a header row with language names
                by_lang = {c: i for i, c in sorted(langs.items(), reverse=True)}
                col = by_lang.get(source_lang, min(langs))
                return {"layout": "rows", "header": True, "key_cell": 0, "text_cell": col, "write_cell": col,
                        "languages": sorted(by_lang), "language": langs[col]}
            # Kingdom Come: key, original, translation -> the game shows the last cell
            text_cell = width - 1 if width >= 2 else 0
            return {"layout": "rows", "header": False, "key_cell": 0 if width >= 2 else None,
                    "text_cell": text_cell, "write_cell": text_cell,
                    "note": "original text in cell 2, the text the game shows in the last cell" if width >= 3 else ""}
        return self._detect_elements(doc.text, root)

    def _detect_elements(self, text: str, root) -> dict:
        tags: Counter = Counter()
        how: dict = {}
        for node in _iter(root):
            id_attr = next((a for a in ID_ATTRS if a in node.attrs), None)
            if not id_attr:
                continue
            text_attr = next((a for a in TEXT_ATTRS if a in node.attrs and a != id_attr), None)
            if text_attr:
                tags[node.tag] += 1
                how[node.tag] = (id_attr, text_attr)
            elif not node.children and xmlspan.unescape(xmlspan.inner(text, node)).strip():
                tags[node.tag] += 1
                how[node.tag] = (id_attr, None)
        if not tags:
            raise FormatError("no string table found in this XML")
        tag = tags.most_common(1)[0][0]
        id_attr, text_attr = how[tag]
        return {"layout": "elements", "tag": tag, "id_attr": id_attr, "text_attr": text_attr}

    @staticmethod
    def _cells(row):
        cells = [c for c in row.children if c.local == "Cell"]
        return [c.child("Data") or c for c in cells]

    # ---- items --------------------------------------------------------------------------------
    # Each item is (key, kind, node, source, note):
    #   row    node = the cell written to, source = the text of the cell read from
    #   node   the element's content is the text
    #   attr   source = the attribute holding the text
    #   xliff  node = the trans-unit / segment (text in <source>, written to <target>)
    def _items(self, text: str, root, opts: dict):
        layout = opts.get("layout") or "elements"
        out = []
        if layout == "rows":
            kc, tc = opts.get("key_cell"), opts.get("text_cell", 1)
            wc = opts.get("write_cell", tc)
            if opts.get("view") == "written":
                tc = wc
            rows = [r for r in _iter(root) if r.local == "Row"]
            if opts.get("header"):
                rows = rows[1:]
            for idx, row in enumerate(rows):
                cells = self._cells(row)
                if tc >= len(cells) or wc >= len(cells):
                    continue
                src = xmlspan.unescape(xmlspan.inner(text, cells[tc]))
                if not src.strip():
                    continue
                key = xmlspan.unescape(xmlspan.inner(text, cells[kc])).strip() if kc is not None and kc < len(cells) else f"row{idx + 1}"
                out.append((key, "row", cells[wc], src, ""))
        elif layout == "android":
            for node in _iter(root):
                if node.local == "string" and node.attr("name") and node.attr("translatable") != "false":
                    out.append((node.attr("name"), "node", node, None, ""))
                elif node.local == "string-array" and node.attr("name"):
                    for i, item in enumerate(c for c in node.children if c.local == "item"):
                        sub = item.attr("quantity") or str(i)
                        out.append((f"{node.attr('name')}[{sub}]", "node", item, None, ""))
                elif node.local == "plurals" and node.attr("name") and node.attr("translatable") != "false":
                    out.append((node.attr("name"), "android_plural", node, None, ""))
        elif layout == "resx":
            for node in _iter(root):
                if node.local == "data" and node.attr("name") and not node.attr("type", "mimetype"):
                    value, comment = node.child("value"), node.child("comment")
                    if value is not None:
                        note = xmlspan.unescape(xmlspan.inner(text, comment)).strip() if comment is not None else ""
                        out.append((node.attr("name"), "node", value, None, note))
        elif layout == "xliff":
            for node in _iter(root):
                if node.local in ("trans-unit", "unit") and node.attr("id"):
                    segs = [node] if node.local == "trans-unit" else [s for s in node.children if s.local == "segment"] or [node]
                    note_node = next(node.find_all("note"), None)
                    note = xmlspan.unescape(xmlspan.inner(text, note_node)).strip() if note_node is not None else ""
                    for i, seg in enumerate(segs):
                        if seg.child("source") is None:
                            continue
                        key = node.attr("id") + (f"#{i}" if len(segs) > 1 else "")
                        out.append((key, "xliff", seg, None, note))
        else:
            tag, id_attr, text_attr = opts.get("tag"), opts.get("id_attr"), opts.get("text_attr")
            for node in _iter(root):
                if node.tag != tag or id_attr not in node.attrs:
                    continue
                if text_attr:
                    if text_attr in node.attrs:
                        out.append((node.attrs[id_attr], "attr", node, text_attr, ""))
                else:
                    out.append((node.attrs[id_attr], "node", node, None, ""))
        return out

    @staticmethod
    def _text_of(text: str, item, written: bool = False) -> tuple[str, int, int, bool]:
        """(text, start, end, raw) of an item: raw=True when the content holds inline tags (kept verbatim).
        ``written``: XLIFF reads its <target> (where translations go) when it has one."""
        _, kind, node, source, _ = item
        if kind == "row":
            return source, node.cstart, node.cend, bool(node.children)
        if kind == "xliff":
            tgt = node.child("target")
            if written and tgt is not None and xmlspan.inner(text, tgt).strip():
                raw = xmlspan.inner(text, tgt)
                return (raw if tgt.children else xmlspan.unescape(raw)), -1, -1, bool(tgt.children)
            src = node.child("source")
            raw = xmlspan.inner(text, src)
            return (raw if src.children else xmlspan.unescape(raw)), -1, -1, bool(src.children)
        if kind == "attr":
            s, e = node.attr_spans[source]
            return node.attrs[source], s, e, False
        raw = xmlspan.inner(text, node)
        if node.children:
            return raw, node.cstart, node.cend, True
        return xmlspan.unescape(raw), node.cstart, node.cend, False

    @staticmethod
    def _android_plural_map(text: str, node: xmlspan.Node) -> dict[str, str]:
        forms: dict[str, str] = {}
        for item in node.children:
            if item.local != "item":
                continue
            qty = (item.attr("quantity") or "").strip()
            if not qty:
                continue
            raw = xmlspan.inner(text, item)
            val = (raw if item.children else xmlspan.unescape(raw)).replace("\r\n", "\n")
            if val.strip():
                forms[qty] = val
        return forms

    @staticmethod
    def _android_plural_edit(
        text: str,
        node: xmlspan.Node,
        forms: dict[str, str],
        opts: dict,
        newline: str,
    ) -> tuple[int, int, str] | None:
        target_code = (opts.get("target_code") or "").strip()
        if target_code:
            ordered_cats = list(lang_mod.get(target_code).plural_categories)
        else:
            ordered_cats = [c for c in lang_mod.CLDR_PLURAL_ORDER if c in forms]
        for cat in forms:
            if cat not in ordered_cats:
                ordered_cats.append(cat)
        entries = [(cat, str(forms[cat])) for cat in ordered_cats if str(forms.get(cat, "")).strip()]
        if not entries:
            return None

        # Inspect existing <item> children for inline XML tags and CDATA style.
        existing_items: dict[str, xmlspan.Node] = {}
        has_inline_xml = False
        cdata_sample = ""
        for child in node.children:
            if child.local != "item":
                continue
            qty = (child.attr("quantity") or "").strip()
            if qty:
                existing_items[qty] = child
            if child.children:
                has_inline_xml = True
            elif not cdata_sample:
                child_raw = xmlspan.inner(text, child)
                if child_raw.lstrip().startswith("<![CDATA["):
                    cdata_sample = child_raw

        def _format_item(cat: str, val: str) -> str:
            old_raw = xmlspan.inner(text, existing_items[cat]) if cat in existing_items else cdata_sample
            body = _format_element_body(val, newline, raw=has_inline_xml, old_raw=old_raw)
            return f'<item quantity="{xmlspan.escape(cat, quote=True)}">{body}</item>'

        # Preserve indentation from existing <item> children or parent <plurals> line.
        first_item = next((c for c in node.children if c.local == "item"), None)
        line_start = text.rfind("\n", 0, node.start) + 1
        parent_indent = re.match(r"[ \t]*", text[line_start:node.start]).group(0)
        if first_item is not None:
            item_ls = text.rfind("\n", 0, first_item.start) + 1
            item_indent = re.match(r"[ \t]*", text[item_ls:first_item.start]).group(0)
            if not item_indent and "\n" not in text[node.cstart:node.cend]:
                # Inline <plurals><item ...>...</item></plurals>
                inner = "".join(_format_item(cat, val) for cat, val in entries)
                return _content_edit(text, node, inner)
        else:
            item_indent = parent_indent + "    "

        lines = [f"{item_indent}{_format_item(cat, val)}" for cat, val in entries]
        body = newline + newline.join(lines) + newline + parent_indent
        return _content_edit(text, node, body)

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        opts = opts or {}
        doc, root = self._parse(data, opts)
        items = self._items(doc.text, root, opts)
        keys = unique_keys([i[0] for i in items])
        written = opts.get("view") == "written"
        out = []
        for key, item in zip(keys, items):
            if item[1] == "android_plural":
                qty_map = self._android_plural_map(doc.text, item[2])
                if not qty_map:
                    continue
                vals = list(qty_map.values())
                singular = qty_map.get("one") or vals[0]
                plural = qty_map.get("other") or vals[-1]
                if singular.startswith("@"):
                    continue
                out.append(Entry(
                    key=key,
                    text=singular,
                    note=item[4] or informative_key(key),
                    plural=plural,
                    plural_forms=qty_map if written else None,
                ))
                continue
            value = self._text_of(doc.text, item, written)[0].replace("\r\n", "\n")
            if not value.strip() or (opts.get("layout") == "elements" and not texty(value)):
                continue
            if opts.get("layout") == "android" and value.startswith("@"):
                continue  # a reference to another resource
            out.append(Entry(key=key, text=value, note=item[4] or informative_key(key)))
        return out

    def write(self, data: bytes, texts: dict[str, str | dict[str, str]], opts: dict | None = None) -> bytes:
        opts = {k: v for k, v in (opts or {}).items() if k != "view"}
        doc, root = self._parse(data, opts)
        items = self._items(doc.text, root, opts)
        keys = unique_keys([i[0] for i in items])
        newline = newline_of(doc.text[:20000])
        edits = []
        for key, item in zip(keys, items):
            if key not in texts:
                continue
            kind, node = item[1], item[2]
            if kind == "android_plural":
                val = texts[key]
                if isinstance(val, dict):
                    edit = self._android_plural_edit(doc.text, node, val, opts, newline)
                    if edit is not None:
                        edits.append(edit)
                else:
                    # Single-string fallback: update the 'one' (or first) item in place
                    target_item = next((c for c in node.children if c.local == "item" and c.attr("quantity") == "one"), None)
                    if target_item is None:
                        target_item = next((c for c in node.children if c.local == "item"), None)
                    if target_item is not None:
                        body = _format_element_body(
                            str(val),
                            newline,
                            raw=bool(target_item.children),
                            old_raw=xmlspan.inner(doc.text, target_item),
                        )
                        edits.append(_content_edit(doc.text, target_item, body))
                continue
            value, start, end, raw = self._text_of(doc.text, item)
            new = str(texts[key])
            if kind != "row" and new == value.replace("\r\n", "\n"):
                continue
            if kind == "xliff":
                edits.append(self._xliff_target(doc.text, node, new, raw, newline))
                continue
            if kind == "attr":
                escaped_attr = xmlspan.escape(new.replace("\r\n", "\n"), quote=True).replace("\n", "&#10;")
                edits.append((start, end, escaped_attr))
                continue
            old_raw = doc.text[start:end]
            body = _format_element_body(new, newline, raw=raw, old_raw=old_raw)
            if body != old_raw:
                edits.append(_content_edit(doc.text, node, body))
        return encode(doc, splice(doc.text, edits))[0]

    def validate(self, data: bytes, opts: dict | None = None) -> None:
        doc = decode(data, (opts or {}).get("encoding"))
        try:
            ET.fromstring(doc.text)
        except ET.ParseError as exc:
            raise FormatError(f"invalid XML: {exc}") from exc

    @staticmethod
    def _xliff_target(text: str, seg, new: str, raw: bool, newline: str):
        body = _escape_raw_xml(with_newlines(new, newline)) if raw else xmlspan.escape(with_newlines(new, newline))
        target = seg.child("target")
        if target is not None:
            return _content_edit(text, target, body)
        src = seg.child("source")
        prefix = re.match(r"([A-Za-z_][\w.-]*:)?", src.tag).group(0) or ""
        return (src.end, src.end, f"<{prefix}target>{body}</{prefix}target>")


_BARE_AMP = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")


def _format_element_body(new: str, newline: str, *, raw: bool, old_raw: str = "") -> str:
    """Format an XML element's inner text, preserving inline tags or CDATA when appropriate."""
    text = with_newlines(new, newline)
    if raw:
        return _escape_raw_xml(text)
    if old_raw.lstrip().startswith("<![CDATA[") and "]]>" not in new:
        return f"<![CDATA[{text}]]>"
    return xmlspan.escape(text)


def _content_edit(text: str, node: xmlspan.Node, body: str) -> tuple[int, int, str]:
    """Build a splice edit replacing an element's content, expanding self-closing tags in place."""
    if node.self_closing:
        open_tag = text[node.start:node.end][:-2].rstrip() + ">"
        return (node.start, node.end, f"{open_tag}{body}</{node.tag}>")
    return (node.cstart, node.cend, body)


def _escape_raw_text(segment: str) -> str:
    return _BARE_AMP.sub("&amp;", segment).replace("<", "&lt;")


def _escape_raw_xml(raw: str) -> str:
    """Escape bare ampersands and '<' in text segments while preserving inline XML tags, comments, CDATA, and valid entities."""
    out: list[str] = []
    pos = 0
    for m in xmlspan._TOKEN.finditer(raw):
        if m.start() > pos:
            out.append(_escape_raw_text(raw[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    if pos < len(raw):
        out.append(_escape_raw_text(raw[pos:]))
    return "".join(out)


def _iter(node):
    for c in node.children:
        yield c
        yield from _iter(c)
