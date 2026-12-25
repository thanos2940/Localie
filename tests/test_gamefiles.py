"""Game files in place: original backup, export into the game, game updates, conversations."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from localie.adapters import bg3
from localie.adapters.bg3.loca import LocaEntry, write_loca
from localie.adapters.bg3.pak import write_pak
from localie.core import context, db, gamefiles, glossary, prompts, tasks
from localie.core.project import Project
from localie.server import runner as runner_mod
from localie.server.runner import Runner

from .fixtures import STRINGS, make_game

FAKE = [sys.executable, str(Path(__file__).with_name("fake_agy.py"))]


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    game = make_game(tmp_path / "Baldurs Gate 3")
    live = game / "Data" / "Localization" / "English.pak"
    p = Project.create("Game Test", "bg3", "Greek", "el", source_path=str(live))
    p.import_source()
    p.update_settings({"game_dir": str(game)})
    yield p, game, live
    p.close()


def translate_all(p: Project, prefix: str = "Ελληνικά") -> None:
    p.conn.execute("UPDATE units SET target=? || ' ' || id, status='translated' WHERE status='new'", (prefix,))


def test_status_backup_and_source(setup):
    p, game, live = setup
    st = gamefiles.status(p)
    assert st["source"]["language"] == "source" and not st["backup"]["exists"]
    res = gamefiles.ensure_original(p)
    backup = live.with_name("English.pak.localie-original")
    assert backup.is_file() and res["copied_from"] == str(live)
    assert p.config["source_path"] == str(backup)
    assert gamefiles.status(p)["using_backup"]


def test_never_backs_up_a_translation(setup, tmp_path):
    p, game, live = setup
    translate_all(p)
    gamefiles.export_to_game(p)            # backs up the original first, then writes the translation
    live.with_name("English.pak.localie-original").unlink()
    p.config["source_path"] = str(live)    # pretend the only file left is the translated one
    with pytest.raises(ValueError, match="No original"):
        gamefiles.ensure_original(p)


def test_export_in_place_and_game_update(setup):
    p, game, live = setup
    translate_all(p)
    res = gamefiles.export_to_game(p)
    out = {e.uid: e.text for e in bg3.extract(live)}
    assert out["h0001"].startswith("Ελληνικά") and res["counts"]["translated"] >= 15
    assert not live.with_name("English.pak.localie-tmp").exists()
    assert db.get_meta(p.conn, "last_export")["size"] == live.stat().st_size
    # a game patch replaces English.pak with a new original where one line changed
    entries = [LocaEntry(uid, 2 if uid == "h0012" else 1, "The grove is burning!" if uid == "h0012" else text)
               for uid, text in STRINGS]
    time.sleep(0.05)
    write_pak(live, [("Localization/English/english.loca", write_loca(entries))])
    res = gamefiles.export_to_game(p)
    assert res["game_updated"]["changed"] == 1
    assert {e.uid: e.text for e in bg3.extract(live.with_name("English.pak.localie-original"))}["h0012"] == "The grove is burning!"
    row = p.conn.execute("SELECT status FROM units WHERE uid='h0012'").fetchone()
    assert row["status"] == "new"  # the changed line goes back to the queue; the rest stays translated
    assert {e.uid: e.text for e in bg3.extract(live)}["h0012"] == "The grove is burning!"


def test_game_running_postpones_export(setup, monkeypatch):
    p, game, live = setup
    translate_all(p)
    before = live.read_bytes()

    real_replace = os.replace

    def locked(src, dst, *a, **k):  # the running game holds English.pak open
        if Path(dst) == live:
            raise PermissionError("in use")
        return real_replace(src, dst, *a, **k)
    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(gamefiles.GameLocked):
        gamefiles.export_to_game(p)
    assert live.read_bytes() == before
    assert not live.with_name("English.pak.localie-tmp").exists()


def test_conversations_are_read_in_place(setup):
    p, game, live = setup
    glossary.ingest_new_terms(p.conn, [{"term": "Shadowheart", "translation": "Σάντοουχαρτ", "type": "character",
                                        "gender": "feminine"}], "test")
    dialogs = list(bg3.iter_dialogs([game / "Data" / "Gustav.pak"]))
    assert len(dialogs) == 1 and [l.handle for l in dialogs[0].lines] == ["h0001", "h0006", "h0002", "h0019"]
    summary = context.apply(p, dialogs, {"char-shadowheart": "Shadowheart"}, set())
    assert summary["dialogs"] == 1 and summary["lines"] == 4
    rows = {r["uid"]: r for r in p.conn.execute("SELECT * FROM units WHERE grp IS NOT NULL")}
    assert rows["h0001"]["speaker"] == "Shadowheart" and rows["h0006"]["speaker"] == "Player (choice)"
    assert rows["h0002"]["speaker"] == "Narrator" and rows["h0002"]["context"] == "The tadpole stirs."
    assert rows["h0006"]["kind"] == "dialogue"  # was 'name'; it is a dialogue option
    assert p.import_source()["reclassified"] == 0  # a re-import must not undo what the conversations decided
    assert p.conn.execute("SELECT kind FROM units WHERE uid='h0006'").fetchone()[0] == "dialogue"
    info = tasks.claim(p, agent="test", commands=False)
    assert info["id"].endswith("-mixed")
    first_claimed = p.conn.execute(
        "SELECT u.kind, u.grp FROM task_items t JOIN units u ON u.id=t.ref_id WHERE t.task_id=? ORDER BY t.n",
        (info["id"],),
    ).fetchone()
    assert first_claimed["kind"] == "name" and first_claimed["grp"] is None  # standalone names still come first
    tasks.release(p, info["id"])
    p.conn.execute("UPDATE units SET status='skip' WHERE grp IS NULL AND kind='name'")
    info = tasks.claim(p, agent="test", commands=False)
    assert info["id"].endswith("-mixed")
    ctx = tasks.batch_context(p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone())
    manifest = json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources = {int(k): v for k, v in manifest["sources"].items()}
    text = prompts.translate_prompt(p, ctx, sorted(sources), sources)
    assert "# === Conversation: Camp/CAMP_Shadowheart_Talk ===" in text
    assert "# About: Shadowheart wants to talk about the Absolute." in text
    assert "# Shadowheart (f):" in text and "# Player (choice):" in text and "stage note: The tadpole stirs." in text
    lines = [l for l in text.splitlines() if l[:1].isdigit()]
    assert [sources[int(l.split("|")[0])] for l in lines][0].startswith("Shadowheart, wait!")
    # one line sent back to be translated again: it comes with its translated neighbours
    tasks.release(p, info["id"])
    p.conn.execute("UPDATE units SET status='translated', target='Μετάφραση ' || uid WHERE grp IS NOT NULL AND uid != 'h0002'")
    info = tasks.claim(p, agent="test", commands=False)
    assert info["unit_count"] >= 1
    ctx = tasks.batch_context(p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone())
    src = json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))["sources"]["1"]
    text = prompts.translate_prompt(p, ctx, [1], {1: src})
    block = text.split("## Lines to translate", 1)[1].splitlines()
    i = next(k for k, l in enumerate(block) if l.startswith("1| "))
    assert any("(already translated) Shadowheart: Shadowheart, wait!" in l and "Μετάφραση h0001" in l for l in block[:i])
    assert any("(already translated) Player (choice): Ask Shadowheart" in l for l in block[i + 1:])
    work = (Path(info["path"]) / tasks.WORK).read_text(encoding="utf-8")
    assert "(already translated) Player (choice): <i>Leave.</i> → Μετάφραση h0006" in work


def test_context_mine_uses_indexed_source_lookup(setup, monkeypatch):
    p, game, live = setup
    seen_lookups: list[tuple[str, str | None]] = []

    def fake_character_names(files, work_dir, text_of, progress=lambda m: None):
        seen_lookups.append(("h0001", text_of("h0001")))
        seen_lookups.append(("missing_uid", text_of("missing_uid")))
        return {"char-shadowheart": "Shadowheart"}

    monkeypatch.setattr(p.adapter, "character_names", fake_character_names)

    stmts: list[str] = []
    p.conn.set_trace_callback(stmts.append)
    try:
        summary = context.mine(p)
    finally:
        p.conn.set_trace_callback(None)

    assert summary["dialogs"] == 1 and summary["lines"] == 4 and summary["characters"] == 1
    assert seen_lookups[0][0] == "h0001" and seen_lookups[0][1].startswith("Shadowheart, wait!")
    assert seen_lookups[1] == ("missing_uid", None)
    assert not any("SELECT uid, source FROM units" in s for s in stmts)
    assert any("SELECT source FROM units WHERE uid=" in s for s in stmts)
    assert p.conn.execute("SELECT speaker FROM units WHERE uid='h0001'").fetchone()[0] == "Shadowheart"


def test_context_apply_parity_idempotent_remine_and_stale_removal(setup):
    from localie.adapters.bg3.game import Dialog, DialogLine

    p, game, live = setup
    conn = p.conn

    # Add edge-case units:
    # - u_nbsp_star: status='new', rewritable kind='name', Unicode NBSP before '*' -> narration
    # - u_translated: status='translated', rewritable kind='name' -> kind must NOT be rewritten
    # - u_rules: status='new', non-rewritable kind='rules' -> kind must NOT be rewritten
    with db.Tx(conn):
        conn.executemany(
            "INSERT INTO units(uid, source, source_hash, kind, status, target) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("u_nbsp_star", "\u00a0*whispers softly*", "h_nbsp_star", "name", "new", None),
                ("u_translated", "Already done.", "h_translated", "name", "translated", "Έτοιμο."),
                ("u_rules", "*Rule asterisk*", "h_rules", "rules", "new", None),
            ],
        )

    dialogs = list(bg3.iter_dialogs([game / "Data" / "Gustav.pak"]))
    extra_dialog = Dialog(
        group="Camp/CAMP_Extra",
        path="Mods/Gustav/Story/Dialogs/Camp/CAMP_Extra.lsj",
        synopsis="Extra conversation.",
        trigger="Camp trigger",
        category="Camp",
        lines=[
            DialogLine("u_nbsp_star", 0, "TagAnswer", 0, ["char-shadowheart"], "whispers"),
            DialogLine("u_translated", 1, "TagAnswer", 0, [], ""),
            DialogLine("u_rules", 2, "TagAnswer", 0, ["char-player"], "rule note"),
        ],
    )
    all_dialogs = dialogs + [extra_dialog]
    names = {"char-shadowheart": "Shadowheart"}
    players = {"char-player"}

    summary1 = context.apply(p, all_dialogs, names, players)
    assert summary1["dialogs"] == 2
    assert summary1["lines"] == 7
    assert summary1["named"] == 6  # u_translated has no speaker; the other 6 are named
    assert summary1["named_pct"] == round(100 * 6 / 7, 1)
    assert summary1["characters"] == 1
    assert db.get_meta(conn, "context_mined") == summary1

    rows1 = {
        r["uid"]: dict(r)
        for r in conn.execute("SELECT uid, grp, ord, speaker, context, kind FROM units WHERE grp IS NOT NULL")
    }
    assert rows1["u_nbsp_star"]["kind"] == "narration"
    assert rows1["u_nbsp_star"]["speaker"] == "Shadowheart"
    assert rows1["u_translated"]["kind"] == "name"  # non-'new' status preserved
    assert rows1["u_rules"]["kind"] == "rules"      # non-rewritable kind preserved
    assert rows1["u_rules"]["speaker"] == "Player"
    assert rows1["h0006"]["kind"] == "dialogue"

    # Zero-write idempotent re-mine: identical inputs must issue zero unit/dialog writes.
    stmts: list[str] = []
    conn.set_trace_callback(stmts.append)
    try:
        summary2 = context.apply(p, all_dialogs, names, players)
    finally:
        conn.set_trace_callback(None)

    assert {k: v for k, v in summary2.items() if k != "at"} == {k: v for k, v in summary1.items() if k != "at"}
    assert [s for s in stmts if s.strip().upper().startswith("UPDATE UNITS")] == []
    assert [
        s for s in stmts
        if s.strip().upper().startswith(("DELETE FROM DIALOGS", "INSERT OR REPLACE INTO DIALOGS", "INSERT INTO DIALOGS", "UPDATE DIALOGS"))
    ] == []
    assert [s for s in stmts if s.strip().upper() == "BEGIN IMMEDIATE"] == ["BEGIN IMMEDIATE"]
    assert any("WAL_CHECKPOINT(PASSIVE)" in s.upper() for s in stmts)

    # Stale group removal + selective diff update:
    # Drop extra_dialog completely (its 3 units become stale) and change only h0001's note in dialog 0.
    updated_first = Dialog(
        group=dialogs[0].group,
        path=dialogs[0].path,
        synopsis=dialogs[0].synopsis,
        trigger=dialogs[0].trigger,
        category=dialogs[0].category,
        lines=[
            DialogLine(
                l.handle,
                l.order,
                l.constructor,
                l.speaker_index,
                list(l.speaker_ids),
                "Updated stage direction." if l.handle == "h0001" else l.note,
            )
            for l in dialogs[0].lines
        ],
    )
    unit_update_ids: list[int] = []
    conn.create_function("_audit_ctx_upd", 1, lambda uid: (unit_update_ids.append(uid), 0)[1])
    conn.execute(
        "CREATE TEMP TRIGGER _audit_ctx_units_upd AFTER UPDATE ON units "
        "BEGIN SELECT _audit_ctx_upd(new.id); END"
    )
    try:
        summary3 = context.apply(p, [updated_first], names, players)
    finally:
        conn.execute("DROP TRIGGER IF EXISTS temp._audit_ctx_units_upd")

    assert summary3["dialogs"] == 1 and summary3["lines"] == 4
    # Only the 3 stale rows were cleared and only the 1 changed row (h0001) was updated.
    assert len(unit_update_ids) == 4
    stale_rows = {
        r["uid"]: dict(r)
        for r in conn.execute(
            "SELECT uid, grp, ord, speaker, context, kind FROM units WHERE uid IN ('u_nbsp_star','u_translated','u_rules')"
        )
    }
    for uid, expected_kind in (("u_nbsp_star", "narration"), ("u_translated", "name"), ("u_rules", "rules")):
        assert stale_rows[uid]["grp"] is None
        assert stale_rows[uid]["ord"] is None
        assert stale_rows[uid]["speaker"] is None
        assert stale_rows[uid]["context"] is None
        assert stale_rows[uid]["kind"] == expected_kind
    assert conn.execute("SELECT context FROM units WHERE uid='h0001'").fetchone()[0] == "Updated stage direction."
    dialog_grps = [r[0] for r in conn.execute("SELECT grp FROM dialogs ORDER BY grp")]
    assert dialog_grps == [dialogs[0].group]


def test_context_apply_chunked_commits_and_concurrent_writer_interleaving(setup, monkeypatch):
    import threading
    from localie.adapters.bg3.game import Dialog, DialogLine

    p, game, live = setup
    conn = p.conn

    n_rows = 120
    chunk_size = 25
    monkeypatch.setattr(context, "WRITE_CHUNK", chunk_size)
    monkeypatch.setattr(context, "CHECKPOINT_EVERY_CHUNKS", 2)

    with db.Tx(conn):
        conn.executemany(
            "INSERT INTO units(uid, source, source_hash, kind, status) VALUES (?, ?, ?, 'name', 'new')",
            [(f"chunk_{i:04d}", f"Line {i}", f"hc_{i:04d}") for i in range(n_rows)],
        )
        conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, status) VALUES "
            "('concurrent_target', 'Standalone line', 'hc_conc', 'dialogue', 'new')"
        )

    dialog = Dialog(
        group="Camp/CAMP_Bulk",
        path="Mods/Gustav/Story/Dialogs/Camp/CAMP_Bulk.lsj",
        synopsis="Bulk conversation",
        lines=[DialogLine(f"chunk_{i:04d}", i, "TagAnswer", 0, ["char-shadowheart"], "") for i in range(n_rows)],
    )

    # First verify chunked transactions and passive checkpoints outside transactions.
    tx_update_counts: list[int] = []
    in_tx = False
    cur_updates = 0
    checkpoints_outside_tx = 0

    def _on_trace(s: str) -> None:
        nonlocal in_tx, cur_updates, checkpoints_outside_tx
        up = s.strip().upper()
        if up == "BEGIN IMMEDIATE":
            in_tx = True
            cur_updates = 0
        elif up == "COMMIT":
            if in_tx:
                tx_update_counts.append(cur_updates)
            in_tx = False
        elif "WAL_CHECKPOINT(PASSIVE)" in up:
            assert not in_tx, "passive WAL checkpoint must run outside any open transaction"
            checkpoints_outside_tx += 1

    def _on_unit_update(_uid: int) -> int:
        nonlocal cur_updates
        if in_tx:
            cur_updates += 1
        return 0

    conn.create_function("_audit_chunk_upd", 1, _on_unit_update)
    conn.execute(
        "CREATE TEMP TRIGGER _audit_chunk_units_upd AFTER UPDATE ON units "
        "BEGIN SELECT _audit_chunk_upd(new.id); END"
    )
    conn.set_trace_callback(_on_trace)
    try:
        summary = context.apply(p, [dialog], {"char-shadowheart": "Shadowheart"}, set())
    finally:
        conn.set_trace_callback(None)
        conn.execute("DROP TRIGGER IF EXISTS temp._audit_chunk_units_upd")

    assert summary["dialogs"] == 1 and summary["lines"] == n_rows

    expected_chunks = (n_rows + chunk_size - 1) // chunk_size  # 120 / 25 => 5 chunks
    assert len(tx_update_counts) == expected_chunks + 1
    assert sum(tx_update_counts) == n_rows
    assert all(c <= chunk_size for c in tx_update_counts)
    assert tx_update_counts[-1] == 0
    assert checkpoints_outside_tx >= 2

    # Now re-apply with changed notes so all 120 rows rewrite across 5 chunks, and interleave a
    # concurrent writer on an independent connection mid-apply to verify it commits without stalling.
    dialog_v2 = Dialog(
        group="Camp/CAMP_Bulk",
        path="Mods/Gustav/Story/Dialogs/Camp/CAMP_Bulk.lsj",
        synopsis="Bulk conversation v2",
        lines=[DialogLine(f"chunk_{i:04d}", i, "TagAnswer", 0, ["char-shadowheart"], f"note {i}") for i in range(n_rows)],
    )

    other = db.connect(p.folder / "localie.db")
    writer_ready = threading.Event()
    writer_done = threading.Event()
    writer_errors: list[Exception] = []
    interleaved_commits = 0
    orig_checkpoint = context._passive_checkpoint

    def concurrent_writer():
        nonlocal interleaved_commits
        try:
            writer_ready.wait(timeout=10)
            for k in range(3):
                with db.Tx(other):
                    other.execute(
                        "UPDATE units SET target=?, status='translated' WHERE uid='concurrent_target'",
                        (f"Concurrent edit {k}",),
                    )
                interleaved_commits += 1
        except Exception as exc:  # pragma: no cover - asserted empty below
            writer_errors.append(exc)
        finally:
            writer_done.set()

    def hooked_checkpoint(c):
        orig_checkpoint(c)
        if not writer_ready.is_set():
            writer_ready.set()
            assert writer_done.wait(timeout=10), "concurrent writer did not complete between chunks"

    monkeypatch.setattr(context, "_passive_checkpoint", hooked_checkpoint)
    t = threading.Thread(target=concurrent_writer, daemon=True)
    t.start()
    try:
        summary_v2 = context.apply(p, [dialog_v2], {"char-shadowheart": "Shadowheart"}, set())
        t.join(timeout=10)
    finally:
        other.close()

    assert summary_v2["lines"] == n_rows
    assert writer_errors == []
    assert interleaved_commits == 3
    row = conn.execute("SELECT target, status FROM units WHERE uid='concurrent_target'").fetchone()
    assert row["target"] == "Concurrent edit 2" and row["status"] == "translated"
    assert conn.execute("SELECT context FROM units WHERE uid='chunk_0119'").fetchone()[0] == "note 119"


def test_runner_exports_automatically(setup):
    p, game, live = setup
    p.update_settings({"export_mode": "batch", "export_min_gap": 1})
    r = Runner(p.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "narration"})
    end = time.time() + 60
    while (r.running() or (r.export_thread and r.export_thread.is_alive())) and time.time() < end:
        time.sleep(0.2)
    texts = {e.uid: e.text for e in bg3.extract(live)}
    assert texts["h0002"].startswith("*") and any("α" <= c <= "ω" for c in texts["h0002"])
    assert any("Exported to the game" in e["text"] for e in r.log_lines)
    assert live.with_name("English.pak.localie-original").is_file()


def test_restore_original_atomic_and_preserves_live_on_gamelocked(setup, monkeypatch):
    p, game, live = setup
    orig = live.read_bytes()
    translate_all(p)
    gamefiles.export_to_game(p)
    translated = live.read_bytes()
    assert translated != orig

    real_replace = os.replace
    replaced_via_tmp = []

    def locked(src, dst, *a, **k):
        if Path(dst) == live:
            assert Path(src).parent == live.parent
            assert Path(src).name.startswith(f".{live.name}.") and Path(src).name.endswith(".tmp")
            raise PermissionError("in use")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(gamefiles.GameLocked):
        gamefiles.restore_original(p)
    assert live.read_bytes() == translated
    assert not list(live.parent.glob(f".{live.name}.*.tmp"))
    assert db.get_meta(p.conn, "last_export") is not None

    def track_replace(src, dst, *a, **k):
        if Path(dst) == live:
            replaced_via_tmp.append(Path(src).name)
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", track_replace)
    res = gamefiles.restore_original(p)
    assert res["restored"] == str(live)
    assert len(replaced_via_tmp) == 1
    assert replaced_via_tmp[0].startswith(f".{live.name}.") and replaced_via_tmp[0].endswith(".tmp")
    assert live.read_bytes() == orig
    assert db.get_meta(p.conn, "last_export") is None


def test_ensure_original_and_patch_refresh_use_atomic_copy_and_gamelocked(setup, monkeypatch):
    p, game, live = setup
    backup = live.with_name("English.pak.localie-original")
    prev = live.with_name("English.pak.localie-original.prev")
    real_replace = os.replace

    # ensure_original raises GameLocked and cleans up temp file when backup replacement is locked
    def lock_backup(src, dst, *a, **k):
        if Path(dst) == backup:
            assert Path(src).parent == backup.parent
            assert Path(src).name.startswith(f".{backup.name}.") and Path(src).name.endswith(".tmp")
            raise PermissionError("locked")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", lock_backup)
    with pytest.raises(gamefiles.GameLocked):
        gamefiles.ensure_original(p)
    assert not backup.exists()
    assert not list(backup.parent.glob(f".{backup.name}.*.tmp"))

    # ensure_original succeeds atomically via an exclusive sibling temp file
    seen: list[tuple[str, Path]] = []

    def track_replace(src, dst, *a, **k):
        seen.append((Path(src).name, Path(dst)))
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", track_replace)
    gamefiles.ensure_original(p)
    assert any(name.startswith(f".{backup.name}.") and name.endswith(".tmp") and dst == backup for name, dst in seen)

    # export_to_game patch refresh copies .prev and backup atomically and raises GameLocked on lock
    translate_all(p)
    gamefiles.export_to_game(p)
    entries = [LocaEntry(uid, 2 if uid == "h0012" else 1, "Updated line!" if uid == "h0012" else text)
               for uid, text in STRINGS]
    time.sleep(0.05)
    write_pak(live, [("Localization/English/english.loca", write_loca(entries))])

    monkeypatch.setattr(os, "replace", lock_backup)
    with pytest.raises(gamefiles.GameLocked):
        gamefiles.export_to_game(p)
    assert not list(backup.parent.glob(f".{backup.name}.*.tmp"))

    seen.clear()
    monkeypatch.setattr(os, "replace", track_replace)
    res = gamefiles.export_to_game(p)
    assert res["game_updated"]["changed"] == 1
    assert any(name.startswith(f".{prev.name}.") and name.endswith(".tmp") and dst == prev for name, dst in seen)
    assert any(name.startswith(f".{backup.name}.") and name.endswith(".tmp") and dst == backup for name, dst in seen)


def test_build_install_and_restore_use_atomic_copy_and_gamelocked(setup, monkeypatch, tmp_path):
    from localie.core import build

    p, game, live = setup
    orig = live.read_bytes()
    build_dir = p.path("build")
    build_dir.mkdir(parents=True, exist_ok=True)
    built = build_dir / "English.pak"
    bg3.build(live, built, {"h0001": "Μετάφραση"})
    built_bytes = built.read_bytes()
    backup = live.with_name("English.pak.localie-original")
    real_replace = os.replace

    # build.install raises GameLocked on locked target, cleans temp file, and leaves live untouched
    def lock_live(src, dst, *a, **k):
        if Path(dst) == live:
            assert Path(src).parent == live.parent
            assert Path(src).name.startswith(f".{live.name}.") and Path(src).name.endswith(".tmp")
            raise PermissionError("locked")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", lock_live)
    with pytest.raises(gamefiles.GameLocked):
        build.install(p, str(built), str(game))
    assert live.read_bytes() == orig
    assert backup.read_bytes() == orig
    assert not list(live.parent.glob(f".{live.name}.*.tmp"))

    # build.install succeeds atomically
    seen: list[tuple[str, Path]] = []

    def track_replace(src, dst, *a, **k):
        seen.append((Path(src).name, Path(dst)))
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", track_replace)
    backup.unlink()
    inst = build.install(p, str(built), str(game))
    assert inst["backup_created"] is True
    assert any(name.startswith(f".{backup.name}.") and name.endswith(".tmp") and dst == backup for name, dst in seen)
    assert any(name.startswith(f".{live.name}.") and name.endswith(".tmp") and dst == live for name, dst in seen)
    assert live.read_bytes() == built_bytes

    # build.restore raises GameLocked on locked target, cleans temp file, and leaves live untouched
    monkeypatch.setattr(os, "replace", lock_live)
    with pytest.raises(gamefiles.GameLocked):
        build.restore(p, str(game), "English.pak")
    assert live.read_bytes() == built_bytes
    assert not list(live.parent.glob(f".{live.name}.*.tmp"))

    # build.restore succeeds atomically
    seen.clear()
    monkeypatch.setattr(os, "replace", track_replace)
    rest = build.restore(p, str(game), "English.pak")
    assert rest["restored"] == str(live)
    assert any(name.startswith(f".{live.name}.") and name.endswith(".tmp") and dst == live for name, dst in seen)
    assert live.read_bytes() == orig


def test_gamefiles_settings_and_paths_containment(setup, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from localie.server import app as server

    p, game, live = setup
    monkeypatch.setattr(server, "PROJECTS_DIR", tmp_path / "projects")
    headers = {"X-Localie-Token": server.API_TOKEN}
    client = TestClient(server.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_pak = outside_dir / "secret.pak"
    outside_pak.write_bytes(b"SECRET_PAK")

    # 1. Valid default sibling Localie-work, game_dir, and project folder work_dir are accepted
    default_work = bg3.default_work_dir(game)
    assert gamefiles.paths(p)["work"] == default_work.resolve()

    for valid_work in (str(default_work), str(default_work / "sub"), str(game), str(game / "tmp"), str(p.folder), str(p.folder / "scratch")):
        resp = client.put(f"/api/p/{p.slug}/game", headers=headers, json={"work_dir": valid_work})
        assert resp.status_code == 200, f"expected 200 for valid work_dir={valid_work!r}, got {resp.status_code}: {resp.text}"

    # Valid source and context files inside game_dir (absolute or relative) are accepted
    resp = client.put(
        f"/api/p/{p.slug}/game",
        headers=headers,
        json={
            "game_source_file": str(live),
            "game_context_files": f"{game / 'Data' / 'Gustav.pak'};Data/Shared.pak",
            "work_dir": "",
        },
    )
    assert resp.status_code == 200

    # Valid project still exports and restores cleanly using default sibling Localie-work
    translate_all(p)
    exp = gamefiles.export_to_game(p)
    assert exp["counts"]["translated"] >= 15
    rest = gamefiles.restore_original(p)
    assert rest["restored"] == str(live)

    # 2. Invalid game_source_file, game_context_files, and work_dir rejected by PUT /api/p/{slug}/game
    bad_source_values = [
        str(outside_pak),
        "../outside/secret.pak",
        "..\\outside\\secret.pak",
        "C:/Windows/win.ini",
        "C:\\Windows\\win.ini",
        "Data/bad\x00.pak",
        str(game),
    ]
    bad_work_values = [
        str(outside_dir),
        "../outside",
        "..\\outside",
        "C:/Windows/Temp",
        "work\x00dir",
    ]

    sym_source = game / "Data" / "sym_escape.pak"
    sym_work_in_game = game / "sym_work"
    try:
        sym_source.symlink_to(outside_pak)
        sym_work_in_game.symlink_to(outside_dir, target_is_directory=True)
        bad_source_values.append(str(sym_source))
        bad_source_values.append("Data/sym_escape.pak")
        bad_work_values.append(str(sym_work_in_game))
    except OSError:
        pass

    for bad_src in bad_source_values:
        r_src = client.put(f"/api/p/{p.slug}/game", headers=headers, json={"game_source_file": bad_src})
        assert r_src.status_code == 400, f"expected 400 for game_source_file={bad_src!r}"
        r_ctx = client.put(f"/api/p/{p.slug}/game", headers=headers, json={"game_context_files": f"{game / 'Data' / 'Gustav.pak'};{bad_src}"})
        assert r_ctx.status_code == 400, f"expected 400 for game_context_files={bad_src!r}"

    for bad_work in bad_work_values:
        r_work = client.put(f"/api/p/{p.slug}/game", headers=headers, json={"work_dir": bad_work})
        assert r_work.status_code == 400, f"expected 400 for work_dir={bad_work!r}"

    # 3. Tampered settings on disk are rejected by paths(), ensure_original(), export_to_game(), restore_original()
    orig_settings = dict(p.settings)
    try:
        for bad_src in bad_source_values:
            p.settings["game_source_file"] = bad_src
            with pytest.raises(ValueError):
                gamefiles.paths(p)
            with pytest.raises(ValueError):
                gamefiles.ensure_original(p)
            with pytest.raises(ValueError):
                gamefiles.export_to_game(p)
            with pytest.raises(ValueError):
                gamefiles.restore_original(p)
            assert outside_pak.read_bytes() == b"SECRET_PAK"

        p.settings.update(orig_settings)
        for bad_work in bad_work_values:
            p.settings["work_dir"] = bad_work
            with pytest.raises(ValueError):
                gamefiles.paths(p)
            # ... but the game page still opens, says why, and so lets the user correct the setting.
            st = gamefiles.status(p)
            assert st["configured"] is False
            assert "work directory" in st["problem"]

        # Symlinked default Localie-work pointing outside must also be rejected
        p.settings.update(orig_settings)
        p.settings["work_dir"] = ""
        if not default_work.exists():
            try:
                default_work.symlink_to(outside_dir, target_is_directory=True)
            except OSError:
                pass
            else:
                with pytest.raises(ValueError, match="escapes"):
                    gamefiles.paths(p)
                default_work.unlink()
    finally:
        p.settings.update(orig_settings)
        db.close_all_pools()


