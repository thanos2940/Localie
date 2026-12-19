"""A small XML reader that keeps positions: every element knows where its start tag, its content and
its attribute values sit in the text, so a writer can replace one text and leave the rest untouched.
Handles comments, CDATA, processing instructions, DOCTYPE and the standard entities.
"""
from __future__ import annotations

import html
import re

from .base import FormatError

_TOKEN = re.compile(
    r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>|<!DOCTYPE(?:[^\[>]|\[[^\]]*\])*>|"
    r"</\s*([A-Za-z_][\w.:-]*)\s*>|"                                     # end tag
    r"<([A-Za-z_][\w.:-]*)((?:\s+[^\s=/>]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))*)\s*(/?)>",  # start / empty tag
    re.S)
_ATTR = re.compile(r"([^\s=/>]+)\s*=\s*(\"([^\"]*)\"|'([^']*)')")


class Node:
    __slots__ = ("tag", "attrs", "attr_spans", "start", "end", "cstart", "cend", "children", "parent", "self_closing")

    def __init__(self, tag, attrs, attr_spans, start, cstart, parent, self_closing: bool = False):
        self.tag = tag
        self.attrs = attrs              # name -> decoded value
        self.attr_spans = attr_spans    # name -> (start, end) of the raw value (inside the quotes)
        self.start = start              # '<' of the start tag
        self.cstart = cstart            # first character of the content
        self.cend = cstart              # end of the content ('<' of the end tag)
        self.end = cstart               # after the end tag
        self.children: list[Node] = []
        self.parent = parent
        self.self_closing = self_closing

    @property
    def local(self) -> str:
        return self.tag.split(":")[-1]

    def find_all(self, local: str):
        for c in self.children:
            if c.local == local:
                yield c
            yield from c.find_all(local)

    def child(self, local: str):
        return next((c for c in self.children if c.local == local), None)

    def attr(self, *names: str):
        for n in names:
            for k, v in self.attrs.items():
                if k.split(":")[-1] == n:
                    return v
        return None


def unescape(raw: str) -> str:
    """Text content as a reader sees it: CDATA sections opened, entities decoded."""
    parts = re.split(r"(<!\[CDATA\[.*?\]\]>)", raw, flags=re.S)
    return "".join(p[9:-3] if p.startswith("<![CDATA[") else html.unescape(p) for p in parts)


def escape(text: str, quote: bool = False) -> str:
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if quote:
        text = text.replace('"', "&quot;").replace("'", "&apos;")
    return text


def parse(text: str) -> Node:
    root = Node("#document", {}, {}, 0, 0, None)
    stack = [root]
    for m in _TOKEN.finditer(text):
        tok = m.group(0)
        if tok.startswith(("<!--", "<![CDATA[", "<?", "<!DOCTYPE")):
            continue
        if m.group(1):                                   # end tag
            name = m.group(1)
            if len(stack) == 1:
                raise FormatError(f"unexpected </{name}>")
            node = stack.pop()
            if node.tag != name:
                # tolerate a sloppy end tag, but only if it matches something open
                while node.tag != name and len(stack) > 1:
                    node.cend = node.end = m.start()
                    node = stack.pop()
            node.cend = m.start()
            node.end = m.end()
            continue
        name, raw_attrs, empty = m.group(2), m.group(3) or "", m.group(4)
        attrs, spans = {}, {}
        base = m.start(3) if m.group(3) is not None else m.end()
        for a in _ATTR.finditer(raw_attrs):
            g = 3 if a.group(3) is not None else 4
            attrs[a.group(1)] = html.unescape(a.group(g))
            spans[a.group(1)] = (base + a.start(g), base + a.end(g))
        node = Node(name, attrs, spans, m.start(), m.end(), stack[-1], self_closing=bool(empty))
        stack[-1].children.append(node)
        if empty:
            node.cend = node.end = m.end()
        else:
            stack.append(node)
    if len(stack) > 1:
        raise FormatError(f"<{stack[-1].tag}> is never closed")
    root.end = root.cend = len(text)
    return root


def inner(text: str, node: Node) -> str:
    return text[node.cstart:node.cend]


def is_leaf(node: Node) -> bool:
    return not node.children
