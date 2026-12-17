"""Conversation context from the game's data: which conversation a line belongs to, its place in
the conversation, who says it, the writers' notes — applied to the project's strings."""
from __future__ import annotations

from typing import Callable

from . import db, gamefiles
from .project import Project

REWRITABLE_KINDS = ("name", "description", "dialogue", "narration")


def mine(project: Project, progress: Callable[[str], None] = lambda m: None) -> dict:
    adapter = project.adapter
    if not hasattr(adapter, "iter_dialogs"):
        raise ValueError(f"{adapter.GAME_NAME} has no conversation data reader")
    p = gamefiles.paths(project)
    if not p:
        raise ValueError("set the game folder first")
    files = [f for f in p["context"] if f.is_file()]
    if not files:
        raise FileNotFoundError("none of the game data files were found: " + ", ".join(str(f) for f in p["context"]))
    progress(f"Reading conversations from {', '.join(f.name for f in files)} (in place)…")
    dialogs = list(adapter.iter_dialogs(files, progress))
    players = adapter.player_ids(dialogs)
    source = {r["uid"]: r["source"] for r in project.conn.execute("SELECT uid, source FROM units")}
    names: dict[str, str] = {}
    try:
        progress("Looking up speaker names…")
        p["work"].mkdir(parents=True, exist_ok=True)
        names = adapter.character_names(files, p["work"], source.get, progress)
    except Exception as exc:  # names are a bonus; conversations still help without them
        progress(f"Speaker names unavailable: {exc}")
    progress("Linking conversations to strings…")
    return apply(project, dialogs, names, players)


def speaker_label(line, names: dict[str, str], players: set[str]) -> str | None:
    ids = line.speaker_ids
    if line.constructor == "TagQuestion":
        return "Player (choice)"
    if line.speaker_index == -666:
        return "Narrator"
    if ids and ids[0] in players:
        return "Player"
    if ids and ids[0] in names:
        return names[ids[0]]
    return None


def apply(project: Project, dialogs: list, names: dict[str, str], players: set[str]) -> dict:
    conn = project.conn
    max_words = project.settings.get("short_twin_words", 4)
    units = {r["uid"]: r for r in conn.execute("SELECT id, uid, kind, status, source, grp FROM units")}
    assigned: set[str] = set()
    rows, groups = [], []
    named = 0
    for d in dialogs:
        count = 0
        for line in d.lines:
            u = units.get(line.handle)
            if u is None or line.handle in assigned:
                continue
            assigned.add(line.handle)
            count += 1
            speaker = speaker_label(line, names, players)
            named += speaker is not None
            kind = u["kind"]
            if kind in REWRITABLE_KINDS and u["status"] == "new":
                narr = line.speaker_index == -666 or u["source"].lstrip().startswith("*")
                kind = "narration" if narr else "dialogue"
            note = line.note or None
            ck = db.compute_context_key(u["source"], kind, u["uid"], note, max_words=max_words)
            rows.append((d.group, line.order, speaker, note, kind, ck, u["id"]))
        if count:
            groups.append((d.group, d.path, d.synopsis or None, d.trigger or None, d.category or None, count))
    cleared = [
        (db.compute_context_key(u["source"], u["kind"], u["uid"], None, max_words=max_words), u["id"])
        for uid, u in units.items()
        if u["grp"] is not None and uid not in assigned
    ]
    with db.Tx(conn):
        conn.execute("UPDATE units SET grp=NULL, ord=NULL, speaker=NULL, context=NULL WHERE grp IS NOT NULL")
        if cleared:
            conn.executemany("UPDATE units SET context_key=? WHERE id=?", cleared)
        conn.execute("DELETE FROM dialogs")
        conn.executemany("UPDATE units SET grp=?, ord=?, speaker=?, context=?, kind=?, context_key=? WHERE id=?", rows)
        conn.executemany("INSERT INTO dialogs(grp, path, synopsis, trigger, category, lines) VALUES (?,?,?,?,?,?)", groups)
        summary = {"at": db.now(), "dialogs": len(groups), "lines": len(rows), "named": named,
                   "named_pct": round(100 * named / max(1, len(rows)), 1), "characters": len(names)}
        db.set_meta(conn, "context_mined", summary)
    return summary
