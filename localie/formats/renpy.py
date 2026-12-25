"""Ren'Py scripts (``game/*.rpy``): dialogue, narration, menu choices, screen texts and ``_()`` strings.

Translated in place (Ren'Py recompiles a changed ``.rpy`` when the game starts; a loose file also
overrides the copy inside an ``.rpa`` archive). Lines are grouped by label, so a scene is translated
as one conversation; speakers come from ``define x = Character("Name")``.
"""
from __future__ import annotations

import re

from .base import PH_PRINTF_NAMED, Entry, Format, FormatError, decode, encode, splice, validate_printf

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
_UNESC = {"n": "\n", '"': '"', "'": "'", " ": " ", "t": "\t"}
_QUOTE_RE = {
    '"': re.compile(r'\\(?:[\\\[\]{}%]|u[0-9A-Fa-f]{4})|\\|\n|"'),
    "'": re.compile(r"\\(?:[\\\[\]{}%]|u[0-9A-Fa-f]{4})|\\|\n|'"),
}
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_POST_QUOTE_KEYWORDS = frozenset({"and", "else", "for", "if", "in", "is", "not", "or"})


def _unquote(lit: str) -> str:
    return re.sub(r"\\(.)", lambda m: _UNESC.get(m.group(1), "\\" + m.group(1)), lit[1:-1])


def _quote(text: str, q: str) -> str:
    body = text.replace("\r\n", "\n").replace("\r", "\n")

    def _repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        if tok == "\n":
            return "\\n"
        if tok == "\\":
            return "\\\\"
        if tok == q:
            return "\\" + q
        return tok

    return q + _QUOTE_RE[q].sub(_repl, body) + q


def _strip_comment(line: str) -> str:
    """Return the prefix of ``line`` before the first ``#`` outside single/double quotes."""
    quote = ""
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        else:
            if ch == "#":
                return line[:i]
            if ch in ('"', "'"):
                quote = ch
        i += 1
    return line


def _indent(s: str) -> int:
    return len(s.expandtabs(4)) - len(s.expandtabs(4).lstrip())


class RenpyFormat(Format):
    id = "renpy"
    name = "Ren'Py script (.rpy)"
    extensions = (".rpy",)
    placeholders = (r"\\(?:[\[\]{}%]|u[0-9A-Fa-f]{4})", r"\[[A-Za-z_][\w.!:\[\]'\"]*\]",
                    r"\{/?[A-Za-z]+(?:=[^}]*)?\}", PH_PRINTF_NAMED, r"\[\[|\{\{")
    markup_help = ("Keep Ren'Py codes exactly as written: interpolations in square brackets like [player_name] or "
                   "[name!t], text tags like {i} … {/i}, {b}, {color=#f00} … {/color}, {w}, {p}, {nw}, {fast}, "
                   "doubled [[ or {{, and backslash escapes like \\[, \\], \\{, \\}, \\%, and \\uXXXX.")

    def validate_markup(self, source: str, target: str) -> tuple[list[dict], set[str]]:
        idx = self.placeholders.index(PH_PRINTF_NAMED)
        mask = self.placeholders[:idx] or None
        return validate_printf(source, target, named_only=True, mask=mask)

    def sniff(self, name: str, head: bytes) -> float:
        return 0.9 if name.lower().endswith(".rpy") else 0.0

    @staticmethod
    def speakers(data: bytes) -> dict[str, str]:
        """Character variables defined in a script: {'e': 'Eileen'} (to share across a game's files)."""
        text = decode(data).text
        return {m.group(1): _unquote(m.group(2)) for m in (_DEFINE_CHAR.match(_strip_comment(l)) for l in text.splitlines()) if m}

    def _items(self, text: str, known: dict | None = None):
        """(key, start, end, value, quote char, note, kind, group, order, speaker)."""
        speakers = dict(known or {})
        speakers.update({m.group(1): _unquote(m.group(2)) for m in (_DEFINE_CHAR.match(_strip_comment(l)) for l in text.splitlines()) if m})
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
            code = _strip_comment(line)
            if not code.strip():
                continue
            ind = _indent(code)
            if skip_until is not None:
                if ind > skip_until:
                    for m in _UNDERSCORE.finditer(code):    # _("...") inside python blocks is UI text
                        out.append(self._item(counts, label, start, m, "", "name", ln, ""))
                    continue
                skip_until = None
            if screen_until is not None and ind <= screen_until:
                screen_until = None
            if menu_until is not None and ind <= menu_until:
                menu_until = None
            mb = _BLOCK.match(code)
            if mb:
                if mb.group(2) == "screen":
                    screen_until = ind
                else:
                    skip_until = ind
                continue
            ml = _LABEL.match(code)
            if ml:
                label = ml.group(1)
                continue
            if _MENU.match(code):
                menu_until = ind
                continue
            if screen_until is not None:
                m = _SCREEN_TEXT.match(code)
                if m:
                    out.append(self._item(counts, label, start, m, "screen", "name", ln, ""))
                    continue
                for m in _UNDERSCORE.finditer(code):
                    out.append(self._item(counts, label, start, m, "screen", "name", ln, ""))
                continue
            if menu_until is not None:
                m = _CHOICE.match(code)
                if m:
                    out.append(self._item(counts, label, start, m, "player choice", "dialogue", ln, "Player"))
                    continue
            m = _SAY.match(code)
            if m and (m.group("who") or "") not in KEYWORDS and not (m.group("who") or "").startswith("$"):
                who = m.group("who") or ""
                speaker = speakers.get(who, who if who else "Narrator")
                out.append(self._item(counts, label, start, m, "", "dialogue", ln, speaker))
                continue
            for m in _UNDERSCORE.finditer(code):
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

    def validate(self, data: bytes, opts: dict | None = None) -> None:
        text = decode(data).text
        triple: str | None = None
        triple_raw = False
        for ln, raw in enumerate(text.split("\n"), 1):
            line = raw[:-1] if raw.endswith("\r") else raw
            i = 0
            n = len(line)
            while i < n:
                if triple is not None:
                    ch = line[i]
                    if ch == "\r":
                        raise FormatError(f"renpy line {ln}: raw carriage return in string literal")
                    if ch == "\\" and not triple_raw:
                        if i + 1 >= n:
                            i += 1
                            continue
                        if line[i + 1] == "u":
                            hx = line[i + 2:i + 6]
                            if len(hx) < 4 or any(c not in _HEX_DIGITS for c in hx):
                                raise FormatError(f"renpy line {ln}: incomplete \\u escape")
                            i += 6
                            continue
                        i += 2
                        continue
                    if line[i:i + 3] == triple:
                        triple = None
                        triple_raw = False
                        i += 3
                        continue
                    i += 1
                    continue

                ch = line[i]
                if ch == "#":
                    break
                if ch == "\r":
                    raise FormatError(f"renpy line {ln}: raw carriage return")
                if ch in ('"', "'"):
                    j = i - 1
                    while j >= 0 and line[j] in "rRbBfFuU":
                        j -= 1
                    prefix = line[j + 1:i].lower()
                    is_raw = "r" in prefix and (j < 0 or not (line[j].isalnum() or line[j] == "_"))
                    if line[i:i + 3] == ch * 3:
                        triple = ch * 3
                        triple_raw = is_raw
                        i += 3
                        continue
                    q = ch
                    i += 1
                    closed = False
                    while i < n:
                        c = line[i]
                        if c == "\r":
                            raise FormatError(f"renpy line {ln}: raw carriage return in string literal")
                        if c == "\\":
                            if i + 1 >= n:
                                raise FormatError(f"renpy line {ln}: trailing backslash before end of line")
                            if not is_raw and line[i + 1] == "u":
                                hx = line[i + 2:i + 6]
                                if len(hx) < 4 or any(h not in _HEX_DIGITS for h in hx):
                                    raise FormatError(f"renpy line {ln}: incomplete \\u escape")
                                i += 6
                                continue
                            i += 2
                            continue
                        if c == q:
                            closed = True
                            i += 1
                            break
                        i += 1
                    if not closed:
                        raise FormatError(f"renpy line {ln}: unbalanced {q} quote in string literal")
                    if i < n and (line[i].isalnum() or line[i] == "_"):
                        end_word = i
                        while end_word < n and (line[end_word].isalnum() or line[end_word] == "_"):
                            end_word += 1
                        if line[i:end_word] not in _POST_QUOTE_KEYWORDS:
                            raise FormatError(f"renpy line {ln}: unescaped {q} quote in string literal")
                    continue
                i += 1
        if triple is not None:
            raise FormatError("renpy: unterminated triple-quoted string literal")
