"""The parts a project's text comes from (a data table, a widget, a file), and switching a part off.

A game's files also hold text no player ever sees: the setting names of a plugin, lists of presets, labels
the developers used in the editor. Translating them costs model quota and changes nothing in the game. This
module lists a project's sections with a sample of each, suggests the ones that look like such labels, and
marks a section's untranslated strings as skipped (or brings them back)."""
from __future__ import annotations

import re
from collections import defaultdict

from . import db
from .project import SKIP_KINDS, Project

MIN_SHOWN = 5             # smaller sections are not listed (they are not worth a decision)
MAX_LISTED = 400
SUGGEST_MIN = 30          # a section must be this large before Localie switches it off by itself
_SENTENCE_END = re.compile(r"[.!?…:;»”\"')\]]$")
# names of things a player sees: such a section is never switched off automatically
_SHOWN_NAME = re.compile(r"UMG|WBP|W_|UI|HUD|GUI|Menu|Widget|Subtitle|Dialog|Quest|Item|Note|Story|Credit|Tutorial|"
                         r"Objective|Hint|Cutscene|Message|Mail|Letter|Journal|Achievement", re.I)
_SHOWN_LABEL = re.compile(
    r"^(New Game|Load Game|Save Game|Continue|Options|Settings|Controls|Brightness|Audio|Video|"
    r"Graphics|Subtitles|Language|Quit|Exit|Resume|Pause|Main Menu|Credits)$",
    re.I,
)


def _is_sentence(text: str) -> bool:
    t = (text or "").strip()
    words = t.split()
    return len(words) >= 4 or (len(words) >= 2 and bool(_SENTENCE_END.search(t)))


def _section_of(row) -> str:
    """A string's section: its group, or (for loose strings) the file it came from."""
    return row["grp"] or "file:" + row["uid"].split(":", 1)[0]


def _title(project: Project, section: str) -> str:
    adapter = project.adapter
    if section.startswith("file:"):
        rid = section[5:]
        for r in getattr(adapter, "manifest", {}).get("resources", []):
            if r["id"] == rid:
                return (r.get("member") or r["path"]).rsplit("/", 1)[-1] + " (lines outside any section)"
        return rid
    title = getattr(adapter, "group_title", None)
    return title(section) if title else section


def _asset_text_files(project: Project) -> set[str]:
    """Resources read from a game's assets: only there does Localie judge a section by itself."""
    return {r["id"] for r in getattr(project.adapter, "manifest", {}).get("resources", []) if r.get("format") == "uetext"}


def listing(project: Project) -> list[dict]:
    """Sections with at least ``MIN_SHOWN`` strings, largest first: counts, a sample and a suggestion."""
    if project.config.get("game") != "generic":
        return []
    by: dict[str, list] = defaultdict(list)
    for row in project.conn.execute("SELECT uid, grp, source, status, kind FROM units WHERE status != 'obsolete' "
                                    "ORDER BY grp, ord, id"):
        if row["kind"] not in SKIP_KINDS:
            by[_section_of(row)].append(row)
    judged = _asset_text_files(project)
    out = []
    for section, rows in by.items():
        if len(rows) < MIN_SHOWN:
            continue
        sentences = sum(1 for r in rows if _is_sentence(r["source"]))
        skipped = sum(1 for r in rows if r["status"] == "skip")
        title = _title(project, section)
        rid = section[5:] if section.startswith("file:") else section.split(":", 1)[0]
        has_menu_labels = any(_SHOWN_LABEL.match((r["source"] or "").strip()) for r in rows)
        labels_only = sentences == 0 and len(rows) >= SUGGEST_MIN and not _SHOWN_NAME.search(title) and not has_menu_labels
        out.append({"id": section, "title": title, "total": len(rows), "skipped": skipped,
                    "todo": sum(1 for r in rows if r["status"] in ("new", "claimed")),
                    "sentences": sentences, "sample": [r["source"][:90] for r in rows[:3]],
                    "suggest_skip": bool(labels_only and rid in judged)})
    out.sort(key=lambda s: -s["total"])
    return out[:MAX_LISTED]


def set_skipped(project: Project, sections: list[str], skip: bool) -> int:
    """Switch sections off (their untranslated strings are skipped and stay in the original language) or on
    again. Strings already translated, developer text and strings in an open batch are left as they are."""
    wanted = set(sections)
    ids = [row["id"] for row in project.conn.execute(
        "SELECT id, uid, grp, kind FROM units WHERE status=? AND task_id IS NULL", ("new" if skip else "skip",))
        if row["kind"] not in SKIP_KINDS and _section_of(row) in wanted]
    with db.Tx(project.conn):
        project.conn.executemany("UPDATE units SET status=?, updated_at=? WHERE id=?",
                                 [("skip" if skip else "new", db.now(), i) for i in ids])
    return len(ids)


def skip_suggested(project: Project) -> dict:
    """Switch off the sections that look like editor-only labels (used once, when a project is made)."""
    found = [s for s in listing(project) if s["suggest_skip"] and s["todo"]]
    count = set_skipped(project, [s["id"] for s in found], True) if found else 0
    return {"sections": [s["title"] for s in found], "strings": count}
