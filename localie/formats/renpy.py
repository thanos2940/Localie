"""Ren'Py scripts (``game/*.rpy``): dialogue, narration, menu choices, screen texts and ``_()`` strings.

Translated in place (Ren'Py recompiles a changed ``.rpy`` when the game starts; a loose file also
overrides the copy inside an ``.rpa`` archive). Lines are grouped by label, so a scene is translated
as one conversation; speakers come from ``define x = Character("Name")``.
"""
from __future__ import annotations

import re

from .base import PH_PRINTF_NAMED, Entry, Format, decode, encode, splice, validate_printf

_STR = r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\''
_SAY = re.compile(rf"^(?P<indent>[ \t]*)(?:(?P<who>[A-Za-z_][\w.]*)(?:[ \t]+(?P<attrs>[A-Za-z_@-][\w@ \t-]*?))?[ \t]+)?(?P<what>{_STR})(?P<rest>[ \t]+(?:with|id|nointeract)\b.*|[ \t]*\(.*\))?[ \t]*(?:#.*)?$")
_CHOICE = re.compile(rf"^(?P<indent>[ \t]*)(?P<what>{_STR})(?:[ \t]*\(.*?\))?(?:[ \t]+if[ \t]+.+?)?[ \t]*:[ \t]*(?:#.*)?$")
_UNDERSCORE = re.compile(rf"(?<![\w.])__?\(\s*(?P<what>{_STR})\s*\)")
_SCREEN_TEXT = re.compile(rf"^(?P<indent>[ \t]*)(?P<kw>text|textbutton|label|tooltip)[ \t]+(?P<what>{_STR})")
_LABEL = re.compile(r"^[ \t]*label[ \t]+([A-Za-z_][\w.]*)")
_DEFINE_CHAR = re.compile(rf"^[ \t]*define[ \t]+([A-Za-z_][\w.]*)[ \t]*=[ \t]*(?:Character|DynamicCharacter|NVLCharacter)\(\s*(?:_\()?\s*({_STR})")
_BLOCK = re.compile(r"^([ \t]*)(?:init(?:[ \t]+[-\d]+)?[ \t]+)?(python|screen|style|transform|image|translate|testcase)\b[^:]*:[ \t]*(?:#.*)?$")
_MENU = re.compile(r"^([ \t]*)menu\b[^:]*:[ \t]*(?:#.*)?$")
KEYWORDS = {"label", "menu", "jump", "call", "return", "pass", "if", "elif", "else", "while", "for", "python", "init",
            "define", "default", "image", "show", "hide", "scene", "with", "play", "stop", "queue", "voice", "window",
            "nvl", "pause", "transform", "screen", "style", "translate", "at", "camera", "renpy", "use", "add",
            "imagebutton", "key", "timer", "on", "action", "hotspot", "vbox", "hbox", "frame", "grid", "fixed",
            "viewport", "side", "showif", "zorder", "behind", "onlayer", "expression", "rpy", "layeredimage",
            "attribute", "group", "always", "text", "textbutton", "tooltip", "bar", "vbar", "input", "button"}
_UNESC = {"n": "\n", '"': '"', "'": "'", "\\": "\\", " ": " ", "t": "\t"}


def _unquote(lit: str) -> str:
    return re.sub(r"\\(.)", lambda m: _UNESC.get(m.group(1), "\\" + m.group(1)), lit[1:-1])


def _quote(text: str, q: str) -> str:
    body = text.replace("\r\n", "\n").replace("\r", "\n").replace("\\", "\\\\").replace("\n", "\\n")
    return q + body.replace(q, "\\" + q) + q


def _indent(s: str) -> int:
    return len(s.expandtabs(4)) - len(s.expandtabs(4).lstrip())


class RenpyFormat(Format):
    id = "renpy"
    name = "Ren'Py script (.rpy)"
    extensions = (".rpy",)
    placeholders = (r"\[[A-Za-z_][\w.!:\[\]'\"]*\]", r"\{/?[A-Za-z]+(?:=[^}]*)?\}", PH_PRINTF_NAMED,
                    r"\[\[|\{\{")
    markup_help = ("Keep Ren'Py codes exactly as written: interpolations in square brackets like [player_name] or "
                   "[name!t], text tags like {i} … {/i}, {b}, {color=#f00} … {/color}, {w}, {p}, {nw}, {fast}, and "
                   "doubled [[ or {{.")

    def validate_markup(self, source: str, target: str) -> tuple[list[dict], set[str]]:
        return validate_printf(source, target, named_only=True)

    def sniff(self, name: str, head: bytes) -> float:
        return 0.9 if name.lower().endswith(".rpy") else 0.0

    @staticmethod
    def speakers(data: bytes) -> dict[str, str]:
        """Character variables defined in a script: {'e': 'Eileen'} (to share across a game's files)."""
        text = decode(data).text
        return {m.group(1): _unquote(m.group(2)) for m in map(_DEFINE_CHAR.match, text.splitlines()) if m}

    def _items(self, text: str, known: dict | None = None):
        """(key, start, end, value, quote char, note, kind, group, order, speaker)."""
        speakers = dict(known or {})
        speakers.update({m.group(1): _unquote(m.group(2)) for m in map(_DEFINE_CHAR.match, text.splitlines()) if m})
        speakers.update({"narrator": "Narrator", "centered": "Narrator", "extend": ""})
        out = []
        label = "start"
        skip_until = None      # indent of a python/style/... block being skipped
        screen_until = None    # indent of the screen block we are in
        menu_until = None
        pos = 0
        counts: dict = {}
        for ln, raw in enumerate(text.splitlines(keepends=True), 1):
            line = raw.rstrip("\r\n")
            start, pos = pos, pos + len(raw)
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            ind = _indent(line)
            if skip_until is not None:
                if ind > skip_until:
                    for m in _UNDERSCORE.finditer(line):    # _("...") inside python blocks is UI text
                        out.append(self._item(counts, label, start, m, "", "name", ln, ""))
                    continue
                skip_until = None
            if screen_until is not None and ind <= screen_until:
                screen_until = None
            if menu_until is not None and ind <= menu_until:
                menu_until = None
            mb = _BLOCK.match(line)
            if mb:
                if mb.group(2) == "screen":
                    screen_until = ind
                else:
                    skip_until = ind
                continue
            ml = _LABEL.match(line)
            if ml:
                label = ml.group(1)
                continue
            if _MENU.match(line):
                menu_until = ind
                continue
            if screen_until is not None:
                m = _SCREEN_TEXT.match(line)
                if m:
                    out.append(self._item(counts, label, start, m, "screen", "name", ln, ""))
                    continue
                for m in _UNDERSCORE.finditer(line):
                    out.append(self._item(counts, label, start, m, "screen", "name", ln, ""))
                continue
            if menu_until is not None:
                m = _CHOICE.match(line)
                if m:
                    out.append(self._item(counts, label, start, m, "player choice", "dialogue", ln, "Player"))
                    continue
            m = _SAY.match(line)
            if m and (m.group("who") or "") not in KEYWORDS and not (m.group("who") or "").startswith("$"):
                who = m.group("who") or ""
                speaker = speakers.get(who, who if who else "Narrator")
                out.append(self._item(counts, label, start, m, "", "dialogue", ln, speaker))
                continue
            for m in _UNDERSCORE.finditer(line):
                out.append(self._item(counts, label, start, m, "", "name", ln, ""))
        return out

    @staticmethod
    def _item(counts, label, line_start, m, note, kind, ln, speaker):
        """Keys count the strings of each label in order (not their text: a translated script must
        read back under the same keys)."""
        lit = m.group("what")
        value = _unquote(lit)
        counts[label] = counts.get(label, 0) + 1
        key = f"{label}:{counts[label]}"
        return (key, line_start + m.start("what"), line_start + m.end("what"), value, lit[0], note, kind, label, ln, speaker)

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        text = decode(data).text
        out = []
        for key, _, _, value, _, note, kind, group, order, speaker in self._items(text, (opts or {}).get("speakers")):
            if not re.search(r"[^\W\d_]", re.sub(r"\[[^\]]*\]|\{[^}]*\}", "", value)):
                continue
            out.append(Entry(key=key, text=value, note=note, kind=kind, group=group if kind == "dialogue" else "",
                             order=order, speaker=speaker))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        doc = decode(data)
        edits = []
        for key, start, end, value, q, *_ in self._items(doc.text):
            if key in texts and texts[key] != value:
                edits.append((start, end, _quote(texts[key], q)))
        return encode(doc, splice(doc.text, edits))[0]
