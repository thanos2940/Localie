"""Which strings of a file belong together, read from their keys.

Most game files keep lines that follow each other under keys that differ only by a counter
(``Intro_Line_012``, ``scene3.12``, ``lines[4].text``) or sit under one parent (``Dialogue/Tavern/Greeting``).
Strings of such a run are given one group and their place in it, so they are translated together and in
order, with the already translated lines around them shown for context — as conversations are for games
whose scene data Localie reads directly."""
from __future__ import annotations

import re
from collections import defaultdict

MIN_LINES = 3            # fewer lines than this are not a passage
MIN_PROSE = 0.5          # share of a group's lines that must read as sentences (menus and item lists stay apart)
MAX_LINES = 300          # a larger group is a whole table, not a passage: only its runs of sentences are kept
GAP = 1                  # labels allowed inside a run of sentences before the run ends

_LAST_NUMBER = re.compile(r"\d+(?=\D*$)")
_PARENT = re.compile(r"^(.*)[./\\:|][^./\\:|]+$")
_EDGE = re.compile(r"^[\W_]+|[\W_]+$")
_SENTENCE_END = re.compile(r"[.!?…:;,»”\"')\]]$")


def scene_of(key: str) -> tuple[str, int | None]:
    """``(scene, counter)``: the part of a key that lines of one passage share, and the line's number in it.

    ``Intro_Line_012`` -> ``("Intro_Line", 12)``; ``lines[4].text`` -> ``("lines[].text", 4)``;
    ``Dialogue/Tavern/Greeting`` -> ``("Dialogue/Tavern", None)``; ``ITEM_SWORD`` -> ``("", None)``."""
    k = key.split("#")[0]
    m = _LAST_NUMBER.search(k)
    if m:
        scene = k[:m.start()] + k[m.end():]
        return _EDGE.sub("", scene) or "lines", int(m.group()) if len(m.group()) <= 15 else None
    m = _PARENT.match(k)
    return (_EDGE.sub("", m.group(1)) if m else ""), None


def is_prose(text: str) -> bool:
    """A sentence or a spoken line, not a label."""
    t = (text or "").strip()
    words = t.split()
    return len(words) >= 4 or (len(words) >= 2 and bool(_SENTENCE_END.search(t)))


def _runs(members: list[int], prose: dict[int, bool]) -> list[list[int]]:
    """Runs of sentences inside a large table (``members`` in reading order); a run ends after more than
    ``GAP`` labels in a row, and never starts or ends with one."""
    runs, cur, gap = [], [], 0
    for i in members:
        if prose[i]:
            cur.append(i)
            gap = 0
        elif cur:
            gap += 1
            if gap > GAP:
                runs.append(cur)
                cur, gap = [], 0
            else:
                cur.append(i)
    if cur:
        runs.append(cur)
    for run in runs:
        while run and not prose[run[-1]]:
            run.pop()
    return [r for r in runs if len(r) >= MIN_LINES]


def assign(entries: list) -> list[tuple[str, int | None]]:
    """``(group, order)`` for every entry of one file, in the same order. Entries that already have a group
    (the format knows the scene) keep it; the others get one when their keys form a passage; the rest stay
    ungrouped (``("", None)``). Inside a group the order follows the keys' counters (files are not always
    written in reading order), then the place in the file."""
    by_scene: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for i, e in enumerate(entries):
        if not e.group and e.kind != "dev":
            scene, number = scene_of(e.key)
            if scene:
                by_scene[scene].append((number if number is not None else i, i))
    prose = {i: is_prose(e.text) for i, e in enumerate(entries)}
    placed: dict[int, tuple[str, int]] = {}
    for scene, numbered in by_scene.items():
        members = [i for _, i in sorted(numbered)]
        if len(members) < MIN_LINES:
            continue
        if len(members) <= MAX_LINES:
            groups = [members] if sum(prose[i] for i in members) >= MIN_PROSE * len(members) else []
            names = [scene]
        else:
            groups = [run[k:k + MAX_LINES] for run in _runs(members, prose) for k in range(0, len(run), MAX_LINES)]
            names = [f"{scene} · part {n}" for n in range(1, len(groups) + 1)]
        for name, group in zip(names, groups):
            for rank, i in enumerate(group):
                placed[i] = (name, rank)
    return [(e.group, e.order) if e.group else placed.get(i, ("", e.order)) for i, e in enumerate(entries)]
