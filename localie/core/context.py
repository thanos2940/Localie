"""Conversation context from the game's data: which conversation a line belongs to, its place in
the conversation, who says it, the writers' notes — applied to the project's strings."""
from __future__ import annotations

import sqlite3
from typing import Callable

from . import db, gamefiles
from .project import Project

REWRITABLE_KINDS = ("name", "description", "dialogue", "narration")
WRITE_CHUNK = 1000
CHECKPOINT_EVERY_CHUNKS = 10


def _passive_checkpoint(conn: sqlite3.Connection) -> None:
    """Checkpoint WAL frames passively outside any open transaction to bound WAL growth."""
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except sqlite3.Error:
        pass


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
    conn = project.conn

    def _lookup_source(uid: str) -> str | None:
        row = conn.execute("SELECT source FROM units WHERE uid=?", (uid,)).fetchone()
        return row[0] if row is not None else None

    names: dict[str, str] = {}
    try:
        progress("Looking up speaker names…")
        p["work"].mkdir(parents=True, exist_ok=True)
        names = adapter.character_names(files, p["work"], _lookup_source, progress)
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
    cur = conn.cursor()
    cur.row_factory = None
    try:
        units: dict[str, tuple[int, str, str, str | None, int | None, str | None, str | None, bool]] = {}
        for unit_id, uid, kind, status, grp, ord_, speaker, ctx, src in cur.execute(
            "SELECT id, uid, kind, status, grp, ord, speaker, context, source FROM units"
        ):
            starts_star = bool(src and src.lstrip().startswith("*")) if (
                status == "new" and kind in REWRITABLE_KINDS
            ) else False
            units[uid] = (unit_id, kind, status, grp, ord_, speaker, ctx, starts_star)
        existing_dialogs: dict[str, tuple[str, str | None, str | None, str | None, str | None, int]] = {
            row[0]: row
            for row in cur.execute("SELECT grp, path, synopsis, trigger, category, lines FROM dialogs")
        }
    finally:
        cur.close()

    assigned: set[str] = set()
    updates: list[tuple[str, int | None, str | None, str | None, str, int]] = []
    target_dialogs: dict[str, tuple[str, str | None, str | None, str | None, str | None, int]] = {}
    matched_lines = 0
    named = 0
    for d in dialogs:
        count = 0
        for line in d.lines:
            u = units.get(line.handle)
            if u is None or line.handle in assigned:
                continue
            assigned.add(line.handle)
            count += 1
            matched_lines += 1
            speaker = speaker_label(line, names, players)
            named += speaker is not None
            unit_id, cur_kind, cur_status, cur_grp, cur_ord, cur_speaker, cur_ctx, starts_star = u
            kind = cur_kind
            if kind in REWRITABLE_KINDS and cur_status == "new":
                narr = line.speaker_index == -666 or starts_star
                kind = "narration" if narr else "dialogue"
            note = line.note or None
            if (
                cur_grp != d.group
                or cur_ord != line.order
                or cur_speaker != speaker
                or cur_ctx != note
                or cur_kind != kind
            ):
                updates.append((d.group, line.order, speaker, note, kind, unit_id))
        if count:
            target_dialogs[d.group] = (
                d.group,
                d.path,
                d.synopsis or None,
                d.trigger or None,
                d.category or None,
                count,
            )

    stale_clear_ids = [
        (u[0],)
        for uid, u in units.items()
        if u[3] is not None and uid not in assigned
    ]
    dialogs_to_delete = [(grp,) for grp in existing_dialogs if grp not in target_dialogs]
    dialogs_to_upsert = [
        row for grp, row in target_dialogs.items() if existing_dialogs.get(grp) != row
    ]
    dialog_count = len(target_dialogs)

    units.clear()
    assigned.clear()
    existing_dialogs.clear()
    target_dialogs.clear()

    chunks_written = 0
    for i in range(0, len(stale_clear_ids), WRITE_CHUNK):
        chunk = stale_clear_ids[i:i + WRITE_CHUNK]
        with db.Tx(conn):
            conn.executemany(
                "UPDATE units SET grp=NULL, ord=NULL, speaker=NULL, context=NULL WHERE id=?",
                chunk,
            )
        chunks_written += 1
        if chunks_written % CHECKPOINT_EVERY_CHUNKS == 0:
            _passive_checkpoint(conn)

    for i in range(0, len(updates), WRITE_CHUNK):
        chunk = updates[i:i + WRITE_CHUNK]
        with db.Tx(conn):
            conn.executemany(
                "UPDATE units SET grp=?, ord=?, speaker=?, context=?, kind=? WHERE id=?",
                chunk,
            )
        chunks_written += 1
        if chunks_written % CHECKPOINT_EVERY_CHUNKS == 0:
            _passive_checkpoint(conn)

    summary = {
        "at": db.now(),
        "dialogs": dialog_count,
        "lines": matched_lines,
        "named": named,
        "named_pct": round(100 * named / max(1, matched_lines), 1),
        "characters": len(names),
    }
    with db.Tx(conn):
        if dialogs_to_delete:
            conn.executemany("DELETE FROM dialogs WHERE grp=?", dialogs_to_delete)
        if dialogs_to_upsert:
            conn.executemany(
                "INSERT OR REPLACE INTO dialogs(grp, path, synopsis, trigger, category, lines) VALUES (?,?,?,?,?,?)",
                dialogs_to_upsert,
            )
        db.set_meta(conn, "context_mined", summary)
    _passive_checkpoint(conn)
    return summary
