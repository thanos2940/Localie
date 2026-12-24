"""The parts a project's text comes from (a data table, a widget, a file), and switching a part off.

A game's files also hold text no player ever sees: the setting names of a plugin, lists of presets, labels
the developers used in the editor. Translating them costs model quota and changes nothing in the game. This
module lists a project's sections with a sample of each, suggests the ones that look like such labels, and
marks a section's untranslated strings as skipped (or brings them back)."""
from __future__ import annotations

import re
import threading
from pathlib import Path

from . import db
from .langs import is_prose
from .project import SKIP_KINDS, Project, _db_version

MIN_SHOWN = 5             # smaller sections are not listed (they are not worth a decision)
MAX_LISTED = 400
SUGGEST_MIN = 30          # a section must be this large before Localie switches it off by itself
SET_SKIPPED_BATCH = 1000
_IN_CHUNK = 500
# names of things a player sees: such a section is never switched off automatically
_SHOWN_NAME = re.compile(r"UMG|WBP|W_|UI|HUD|GUI|Menu|Widget|Subtitle|Dialog|Quest|Item|Note|Story|Credit|Tutorial|"
                         r"Objective|Hint|Cutscene|Message|Mail|Letter|Journal|Achievement", re.I)
_SHOWN_LABEL = re.compile(
    r"^(New Game|Load Game|Save Game|Continue|Options|Settings|Controls|Brightness|Audio|Video|"
    r"Graphics|Subtitles|Language|Quit|Exit|Resume|Pause|Main Menu|Credits)$",
    re.I,
)

_CACHE_LOCK = threading.Lock()
# folder -> (db_version, title_fn, listed sections)
_LISTING_CACHE: dict[str, tuple[object, object, list[dict]]] = {}
# folder -> {section_id: (total, sentences, has_menu_labels, sample_tuple)}
_METRICS_CACHE: dict[str, dict[str, tuple[int, int, bool, tuple[str, ...]]]] = {}


def clear_cache(folder: Path) -> None:
    """Drop cached section listings and source metrics for a project folder."""
    key = str(Path(folder))
    with _CACHE_LOCK:
        _LISTING_CACHE.pop(key, None)
        _METRICS_CACHE.pop(key, None)


def _clone_listing(items: list[dict]) -> list[dict]:
    return [dict(item, sample=list(item["sample"])) for item in items]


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


def _stream_section_metrics(
    conn,
    section_ids: list[str],
    totals: dict[str, int],
) -> dict[str, tuple[int, int, bool, tuple[str, ...]]]:
    """Stream source rows for qualifying sections into per-section counters and a 3-item sample buffer."""
    sentences: dict[str, int] = {s: 0 for s in section_ids}
    has_menu_labels: dict[str, bool] = {s: False for s in section_ids}
    samples: dict[str, list[tuple[tuple[int, int, int], str]]] = {s: [] for s in section_ids}
    skip_ph = ",".join("?" * len(SKIP_KINDS))
    for i in range(0, len(section_ids), _IN_CHUNK):
        chunk = section_ids[i:i + _IN_CHUNK]
        sec_ph = ",".join("?" * len(chunk))
        cursor = conn.execute(
            f"SELECT ({db.SECTION_KEY_EXPR}) AS section, ord, id, source "
            f"FROM units "
            f"WHERE status != 'obsolete' "
            f"AND ({db.SECTION_KEY_EXPR}) IN ({sec_ph}) "
            f"AND kind NOT IN ({skip_ph})",
            (*chunk, *SKIP_KINDS),
        )
        for row in cursor:
            sec = row[0]
            ord_val = row[1]
            row_id = row[2]
            source = row[3]
            if is_prose(source):
                sentences[sec] += 1
            elif sentences[sec] == 0 and not has_menu_labels[sec]:
                if _SHOWN_LABEL.match((source or "").strip()):
                    has_menu_labels[sec] = True
            buf = samples[sec]
            sort_key = (0, 0, row_id) if ord_val is None else (1, ord_val, row_id)
            if len(buf) < 3:
                buf.append((sort_key, source[:90]))
                buf.sort(key=lambda item: item[0])
            elif sort_key < buf[-1][0]:
                buf[-1] = (sort_key, source[:90])
                buf.sort(key=lambda item: item[0])
    return {
        s: (totals[s], sentences[s], has_menu_labels[s], tuple(snippet for _, snippet in samples[s]))
        for s in section_ids
    }


def listing(project: Project) -> list[dict]:
    """Sections with at least ``MIN_SHOWN`` strings, largest first: counts, a sample and a suggestion."""
    if project.config.get("game") != "generic":
        return []
    key = str(Path(project.folder))
    in_tx = project._conn is not None and project._conn.in_transaction
    db_path = project.folder / "localie.db"
    version = None if in_tx else _db_version(db_path)
    title_fn = _title
    if not in_tx and version is not None:
        with _CACHE_LOCK:
            hit = _LISTING_CACHE.get(key)
            if hit is not None and hit[0] == version and hit[1] is title_fn:
                return _clone_listing(hit[2])

    conn = project.conn
    if not in_tx and version is None:
        version = _db_version(db_path)

    skip_ph = ",".join("?" * len(SKIP_KINDS))
    summary_rows = conn.execute(
        f"SELECT ({db.SECTION_KEY_EXPR}) AS section, "
        f"COUNT(*) AS total, "
        f"SUM(CASE WHEN status = 'skip' THEN 1 ELSE 0 END) AS skipped, "
        f"SUM(CASE WHEN status IN ('new', 'claimed') THEN 1 ELSE 0 END) AS todo "
        f"FROM units "
        f"WHERE status != 'obsolete' AND kind NOT IN ({skip_ph}) "
        f"GROUP BY ({db.SECTION_KEY_EXPR}) "
        f"HAVING COUNT(*) >= ? "
        f"ORDER BY total DESC, section ASC "
        f"LIMIT ?",
        (*SKIP_KINDS, MIN_SHOWN, MAX_LISTED),
    ).fetchall()

    if not summary_rows:
        out: list[dict] = []
        if not in_tx and version is not None:
            with _CACHE_LOCK:
                _LISTING_CACHE[key] = (version, title_fn, out)
        return []

    totals = {r["section"]: int(r["total"]) for r in summary_rows}
    if in_tx:
        metrics = _stream_section_metrics(conn, list(totals.keys()), totals)
    else:
        with _CACHE_LOCK:
            cached_metrics = dict(_METRICS_CACHE.get(key, {}))
        missing = [
            sec for sec, total in totals.items()
            if sec not in cached_metrics or cached_metrics[sec][0] != total
        ]
        if missing:
            fresh = _stream_section_metrics(conn, missing, totals)
            cached_metrics.update(fresh)
            with _CACHE_LOCK:
                _METRICS_CACHE.setdefault(key, {}).update(fresh)
        metrics = cached_metrics

    judged = _asset_text_files(project)
    out = []
    for row in summary_rows:
        section = row["section"]
        total = int(row["total"])
        skipped = int(row["skipped"] or 0)
        todo = int(row["todo"] or 0)
        _, sent_count, has_menu, sample = metrics[section]
        title = title_fn(project, section)
        rid = section[5:] if section.startswith("file:") else section.split(":", 1)[0]
        labels_only = sent_count == 0 and total >= SUGGEST_MIN and not _SHOWN_NAME.search(title) and not has_menu
        out.append({
            "id": section,
            "title": title,
            "total": total,
            "skipped": skipped,
            "todo": todo,
            "sentences": sent_count,
            "sample": list(sample),
            "suggest_skip": bool(labels_only and rid in judged),
        })

    if not in_tx and version is not None:
        with _CACHE_LOCK:
            _LISTING_CACHE[key] = (version, title_fn, out)
    return _clone_listing(out)


def set_skipped(project: Project, sections: list[str], skip: bool) -> int:
    """Switch sections off (their untranslated strings are skipped and stay in the original language) or on
    again. Strings already translated, developer text and strings in an open batch are left as they are."""
    wanted = list(dict.fromkeys(sections))
    if not wanted:
        return 0
    from_status = "new" if skip else "skip"
    to_status = "skip" if skip else "new"
    skip_ph = ",".join("?" * len(SKIP_KINDS))
    ids: list[int] = []
    for i in range(0, len(wanted), _IN_CHUNK):
        part = wanted[i:i + _IN_CHUNK]
        sec_ph = ",".join("?" * len(part))
        rows = project.conn.execute(
            f"SELECT id FROM units "
            f"WHERE status != 'obsolete' "
            f"AND ({db.SECTION_KEY_EXPR}) IN ({sec_ph}) "
            f"AND status = ? "
            f"AND kind NOT IN ({skip_ph}) "
            f"AND task_id IS NULL",
            (*part, from_status, *SKIP_KINDS),
        ).fetchall()
        ids.extend(r[0] for r in rows)

    changed = 0
    if ids:
        stamp = db.now()
        for i in range(0, len(ids), SET_SKIPPED_BATCH):
            batch = ids[i:i + SET_SKIPPED_BATCH]
            ph = ",".join("?" * len(batch))
            with db.Tx(project.conn):
                cur = project.conn.execute(
                    f"UPDATE units SET status=?, updated_at=? "
                    f"WHERE id IN ({ph}) AND status=? AND task_id IS NULL",
                    (to_status, stamp, *batch, from_status),
                )
                changed += cur.rowcount

    key = str(Path(project.folder))
    with _CACHE_LOCK:
        _LISTING_CACHE.pop(key, None)
    return changed


def skip_suggested(project: Project) -> dict:
    """Switch off the sections that look like editor-only labels (used once, when a project is made)."""
    found = [s for s in listing(project) if s["suggest_skip"] and s["todo"]]
    count = set_skipped(project, [s["id"] for s in found], True) if found else 0
    return {"sections": [s["title"] for s in found], "strings": count}
