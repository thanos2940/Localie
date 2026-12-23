"""RPG Maker MV / MZ data files (``www/data/*.json`` or ``data/*.json``).

- Event commands (maps, common events, troops): Show Text (101 + 401 lines) and Scrolling Text
  (105 + 405 lines) become one string per message (lines joined by line breaks; the translation keeps
  the same number of lines); Show Choices (102) gives one string per choice and updates the matching
  "When ..." branches (402); Change Name / Nickname / Profile (320/324/325). MZ speaker names (101).
- Database: names, nicknames, profiles, descriptions and battle messages; System terms.
Each event page is one conversation, in command order.
"""
from __future__ import annotations

import json
import re

from . import jsonspan
from .base import Entry, Format, FormatError, decode, encode, splice

DATABASE = {
    "Actors.json": {"name": "name", "nickname": "name", "profile": "description"},
    "Classes.json": {"name": "name"},
    "Skills.json": {"name": "name", "description": "description", "message1": "rules", "message2": "rules"},
    "Items.json": {"name": "name", "description": "description"},
    "Weapons.json": {"name": "name", "description": "description"},
    "Armors.json": {"name": "name", "description": "description"},
    "Enemies.json": {"name": "name"},
    "States.json": {"name": "name", "message1": "rules", "message2": "rules", "message3": "rules", "message4": "rules"},
}
EVENT_FILES = re.compile(r"^(Map\d+|CommonEvents|Troops)\.json$", re.I)
SYSTEM_LISTS = ("elements", "skillTypes", "weaponTypes", "armorTypes", "equipTypes")


class _Item:
    __slots__ = ("key", "text", "kind", "group", "order", "speaker", "nodes", "lines", "note",
                 "cmd_nodes", "header_node", "line_code", "indent")

    def __init__(self, key, text, kind, nodes, group="", order=None, speaker="", lines=False, note="",
                 cmd_nodes=None, header_node=None, line_code=None, indent=0):
        self.key, self.text, self.kind, self.nodes = key, text, kind, nodes
        self.group, self.order, self.speaker, self.lines, self.note = group, order, speaker, lines, note
        self.cmd_nodes, self.header_node, self.line_code, self.indent = cmd_nodes, header_node, line_code, indent


class RpgMakerFormat(Format):
    id = "rpgmaker_mv"
    name = "RPG Maker MV/MZ data (.json)"
    extensions = (".json",)
    placeholders = (r"\\[A-Za-z]+\[[^\]]*\]", r"\\[A-Za-z]+<[^>]*>", r"\\[.|!><^{}$\\G]", r"%\d")
    markup_help = ("Keep RPG Maker codes exactly as written: \\V[1], \\N[2], \\P[1], \\C[3] … \\C[0], \\I[64], \\G, "
                   "\\{ \\}, \\. \\| \\! \\> \\<, \\\\, and %1/%2 placeholders. Keep the same number of lines in each "
                   "message (the message box shows one line per line of the original).")

    def sniff(self, name: str, head: bytes) -> float:
        base = re.split(r"[\\/]", name)[-1]
        if base in DATABASE or base == "System.json" or EVENT_FILES.match(base):
            start = head.lstrip(b"\xef\xbb\xbf \r\n")[:1]
            return 0.97 if start in (b"[", b"{") else 0.0
        return 0.0

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        return {"rpg_file": re.split(r"[\\/]", name)[-1]}

    # ---- collecting ---------------------------------------------------------------------------
    def _collect(self, root, file: str) -> list[_Item]:
        items: list[_Item] = []
        if file in DATABASE:
            fields = DATABASE[file]
            for rec in root.items if root.kind == "array" else []:
                if rec.kind != "object":
                    continue
                rid = rec.get("id")
                rid = rid.value if rid is not None else "?"
                for f, kind in fields.items():
                    v = rec.get(f)
                    if v is not None and v.kind == "string" and v.value.strip():
                        items.append(_Item(f"{file[:-5]}{rid}.{f}", v.value, kind, [v]))
        elif file == "System.json":
            self._system(root, items)
        elif EVENT_FILES.match(file):
            stem = file[:-5]
            if root.kind == "object":                       # a map
                dn = root.get("displayName")
                if dn is not None and dn.kind == "string" and dn.value.strip():
                    items.append(_Item(f"{stem}.displayName", dn.value, "name", [dn]))
                events = root.get("events")
                for ev in (events.items if events is not None and events.kind == "array" else []):
                    if ev.kind != "object":
                        continue
                    eid = ev.get("id").value if ev.get("id") is not None else "?"
                    pages = ev.get("pages")
                    for pi, page in enumerate(pages.items if pages is not None and pages.kind == "array" else []):
                        lst = page.get("list") if page.kind == "object" else None
                        if lst is not None:
                            self._commands(lst, f"{stem}.ev{eid}p{pi + 1}", items)
            elif root.kind == "array":                      # common events / troops
                for rec in root.items:
                    if rec.kind != "object":
                        continue
                    rid = rec.get("id").value if rec.get("id") is not None else "?"
                    if rec.get("list") is not None:
                        self._commands(rec.get("list"), f"{stem}{rid}", items)
                    pages = rec.get("pages")
                    for pi, page in enumerate(pages.items if pages is not None and pages.kind == "array" else []):
                        if page.kind == "object" and page.get("list") is not None:
                            self._commands(page.get("list"), f"{stem}{rid}p{pi + 1}", items)
        return items

    def _system(self, root, items):
        if root.kind != "object":
            return
        for f in ("gameTitle", "currencyUnit"):
            v = root.get(f)
            if v is not None and v.kind == "string" and v.value.strip():
                items.append(_Item(f"System.{f}", v.value, "name", [v]))
        for lst in SYSTEM_LISTS:
            arr = root.get(lst)
            for i, v in enumerate(arr.items if arr is not None and arr.kind == "array" else []):
                if v.kind == "string" and v.value.strip():
                    items.append(_Item(f"System.{lst}[{i}]", v.value, "name", [v]))
        terms = root.get("terms")
        if terms is None or terms.kind != "object":
            return
        for k, _, v in terms.items:
            if v.kind == "array":
                for i, s in enumerate(v.items):
                    if s.kind == "string" and s.value.strip():
                        items.append(_Item(f"System.terms.{k}[{i}]", s.value, "name", [s]))
            elif v.kind == "object":
                for mk, _, s in v.items:
                    if s.kind == "string" and s.value.strip():
                        items.append(_Item(f"System.terms.{k}.{mk}", s.value, "rules", [s], note=f"battle/menu message '{mk}'"))

    def _commands(self, lst, group: str, items: list[_Item]):
        # keys use a logical command counter (skipping 401/405 continuations), never the text:
        # a translated file reads back under the same keys even when line counts change
        cmds = [c for c in (lst.items if lst.kind == "array" else []) if c.kind == "object"]
        i = 0
        cmd_pos = 0
        speaker = ""
        # stack of (indent | None, [(choice_idx, _Item), ...]) for nested 102/402/404 blocks
        choices_stack: list[tuple[int | None, list[tuple[int, _Item]]]] = []
        while i < len(cmds):
            c = cmds[i]
            code = c.get("code").value if c.get("code") is not None else None
            indent_node = c.get("indent")
            cmd_indent = indent_node.value if indent_node is not None and indent_node.kind == "number" else None
            params = c.get("parameters")
            plist = params.items if params is not None and params.kind == "array" else []
            if code in (101, 105):
                speaker = ""
                if code == 101 and len(plist) > 4 and plist[4].kind == "string" and plist[4].value.strip():
                    speaker = plist[4].value
                    items.append(_Item(f"{group}:{cmd_pos}.speaker", speaker, "name", [plist[4]], group, cmd_pos,
                                       note="speaker name"))
                line_code = 401 if code == 101 else 405
                nodes = []
                cmd_nodes = []
                j = i + 1
                while j < len(cmds):
                    cj = cmds[j]
                    if cj.get("code") is None or cj.get("code").value != line_code:
                        break
                    pj = cj.get("parameters")
                    if pj is not None and pj.kind == "array" and pj.items and pj.items[0].kind == "string":
                        nodes.append(pj.items[0])
                        cmd_nodes.append(cj)
                    j += 1
                text = "\n".join(n.value for n in nodes)
                if text.strip():
                    line_indent_node = cmd_nodes[0].get("indent") if cmd_nodes else None
                    if line_indent_node is not None and line_indent_node.kind == "number":
                        line_indent = line_indent_node.value
                    elif cmd_indent is not None:
                        line_indent = cmd_indent
                    else:
                        line_indent = 0
                    items.append(_Item(f"{group}:{cmd_pos}", text, "book" if code == 105 else "dialogue", nodes,
                                       group, cmd_pos, speaker, lines=True, cmd_nodes=cmd_nodes, header_node=c,
                                       line_code=line_code, indent=line_indent))
                i = j
                cmd_pos += 1
                continue
            if code == 102 and plist and plist[0].kind == "array":
                if cmd_indent is not None:
                    while choices_stack and choices_stack[-1][0] is not None and choices_stack[-1][0] >= cmd_indent:
                        choices_stack.pop()
                frame_choices: list[tuple[int, _Item]] = []
                for ci, ch in enumerate(plist[0].items):
                    if ch.kind == "string" and ch.value.strip():
                        it = _Item(f"{group}:{cmd_pos}.c{ci}", ch.value, "dialogue", [ch], group, cmd_pos, "Player",
                                   note="player choice")
                        items.append(it)
                        frame_choices.append((ci, it))
                choices_stack.append((cmd_indent, frame_choices))
            elif code == 402 and len(plist) > 1 and plist[1].kind == "string":
                target = None
                if cmd_indent is not None:
                    while choices_stack and choices_stack[-1][0] is not None and choices_stack[-1][0] > cmd_indent:
                        choices_stack.pop()
                    if choices_stack and (choices_stack[-1][0] == cmd_indent or choices_stack[-1][0] is None):
                        target = choices_stack[-1][1]
                elif choices_stack:
                    target = choices_stack[-1][1]
                if target is not None:
                    idx = plist[0].value if plist[0].kind == "number" else None
                    for ci, it in target:
                        if ci == idx and plist[1].value == it.text:
                            it.nodes.append(plist[1])
            elif code == 404:
                if cmd_indent is not None:
                    while choices_stack and choices_stack[-1][0] is not None and choices_stack[-1][0] > cmd_indent:
                        choices_stack.pop()
                    if choices_stack and (choices_stack[-1][0] == cmd_indent or choices_stack[-1][0] is None):
                        choices_stack.pop()
                elif choices_stack:
                    choices_stack.pop()
            elif code in (320, 324, 325) and len(plist) > 1 and plist[1].kind == "string" and plist[1].value.strip():
                items.append(_Item(f"{group}:{cmd_pos}", plist[1].value, "description" if code == 325 else "name",
                                   [plist[1]], group, cmd_pos))
            if code not in (401, 405):
                cmd_pos += 1
            i += 1

    # ---- read / write -------------------------------------------------------------------------
    def _parse(self, data: bytes, opts: dict):
        doc = decode(data)
        file = (opts or {}).get("rpg_file")
        if not file:
            raise FormatError("rpg_file option missing (which data file this is)")
        return doc, self._collect(jsonspan.parse(doc.text), file)

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        _, items = self._parse(data, opts or {})
        return [Entry(key=it.key, text=it.text, kind=it.kind, group=it.group, order=it.order, speaker=it.speaker,
                      note=it.note) for it in items]

    @staticmethod
    def _cmd_sep(text: str, cmd_nodes: list, header_node) -> str:
        if len(cmd_nodes) >= 2:
            between = text[cmd_nodes[0].end:cmd_nodes[1].start]
        elif header_node is not None and cmd_nodes:
            between = text[header_node.end:cmd_nodes[0].start]
        else:
            between = ""
        if "," in between and "//" not in between and "/*" not in between:
            return between
        return ","

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        doc, items = self._parse(data, opts or {})
        edits = []
        for it in items:
            if it.key not in texts or texts[it.key] == it.text:
                continue
            new = texts[it.key]
            if it.lines:
                lines = new.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                if len(lines) == len(it.nodes):
                    for node, line in zip(it.nodes, lines):
                        if line != node.value:
                            edits.append((node.start, node.end, jsonspan.quote(line)))
                else:
                    sep = self._cmd_sep(doc.text, it.cmd_nodes, it.header_node)
                    rebuilt = sep.join(
                        json.dumps({"code": it.line_code, "indent": it.indent, "parameters": [line]},
                                   ensure_ascii=False, separators=(",", ":"))
                        for line in lines
                    )
                    edits.append((it.cmd_nodes[0].start, it.cmd_nodes[-1].end, rebuilt))
            else:
                for node in it.nodes:
                    edits.append((node.start, node.end, jsonspan.quote(new)))
        return encode(doc, splice(doc.text, edits))[0]
