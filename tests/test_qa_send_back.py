"""Tests for live QA summary recalculation on send_back, skipped counts, and error_codes API."""
from __future__ import annotations

import json
from pathlib import Path

from localie import paths as paths_mod
from localie.core import db, gamefolder, project as proj_mod, qa
from localie.server import app as server
from localie.server import runner
from tests.test_gui_backend import AUTH, _call


def _api(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    headers = {**AUTH}
    payload = b""
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body).encode("utf-8")
    status, raw = _call(method, path, headers=headers, body=payload)
    return status, json.loads(raw) if raw else {}


def _seed_project(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    strings = {
        "u_agent_multi": "Health: {0}/{1} in the REC deck?",
        "u_agent_markup": "Mana: {0}/{1}",
        "u_human_markup": "Stamina: {0}/{1}",
        "u_reviewed_markup": "Armor: {0}/{1}",
        "u_locked_markup": "Shield: {0}/{1}",
        "u_ignored_warn": "Press Tab to inspect the monitor.",
        "u_clean": "Open the ancient door.",
    }
    (game_dir / "strings.json").write_text(json.dumps(strings), encoding="utf-8")

    res = gamefolder.create_project(
        name="QA SendBack Test",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "path": "strings.json",
            "format": "json",
            "language": "en",
            "install": "replace",
            "strings": len(strings),
        }],
        title="QA SendBack Test",
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res["slug"]
    with server.opened(slug) as p:
        by_key = {}
        for r in p.conn.execute("SELECT id, source FROM units").fetchall():
            for k, src in strings.items():
                if r["source"] == src:
                    by_key[k] = r["id"]
        stamp = db.now()
        with db.Tx(p.conn):
            # Agent translation with multiple flags: markup (missing {1}), latin ("Rec"), punctuation ("?")
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Υγεία: {0} στο Rec?", stamp, by_key["u_agent_multi"]),
            )
            # Agent translation with markup error + ignored warning later? Just markup error
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Μάνα: {0}", stamp, by_key["u_agent_markup"]),
            )
            # Human-edited string with markup error -> must be skipped by send_back
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='human', updated_at=? WHERE id=?",
                ("Αντοχή: {0}", stamp, by_key["u_human_markup"]),
            )
            # Reviewed string with markup error -> must be skipped by send_back
            p.conn.execute(
                "UPDATE units SET target=?, status='reviewed', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Πανοπλία: {0}", stamp, by_key["u_reviewed_markup"]),
            )
            # Open-task string with markup error -> must be skipped by send_back
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', task_id='task-open', updated_at=? WHERE id=?",
                ("Ασπίδα: {0}", stamp, by_key["u_locked_markup"]),
            )
            # Agent translation with latin warning (will be dismissed)
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Πατήστε Tab για έλεγχο της οθόνης.", stamp, by_key["u_ignored_warn"]),
            )
            # Clean translation
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='agent:gemini', updated_at=? WHERE id=?",
                ("Άνοιξε την παλιά πόρτα.", stamp, by_key["u_clean"]),
            )
        qa.run(p)
    return slug, by_key


def test_qa_info_includes_sorted_error_codes(tmp_path: Path, monkeypatch):
    slug, _ = _seed_project(tmp_path, monkeypatch)
    try:
        status, data = _api("GET", f"/api/p/{slug}/qa")
        assert status == 200
        assert data["error_codes"] == sorted(qa.ERROR_CODES)
        assert set(data["error_codes"]) == {"empty", "markup", "format", "script", "bidi", "untranslated", "shifted"}
        assert len(data["codes"]) == 17
        assert len(data["error_codes"]) == 7
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_send_back_recalculates_live_summary_and_reports_skipped(tmp_path: Path, monkeypatch):
    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        # Dismiss 'latin' warning on u_ignored_warn so ignored > 0 before send_back
        st, _ = _api("POST", f"/api/p/{slug}/units/{ids['u_ignored_warn']}/dismissals", {"code": "latin"})
        assert st == 200
        with server.opened(slug) as p:
            before = qa.run(p)

        assert before["checked"] == 7
        assert before["by_code"]["markup"] == 5
        assert before["by_code"]["latin"] == 1
        assert before["by_code"]["punctuation"] == 1
        assert before["flagged"] == 5
        assert before["errors"] == 5
        assert before["ignored"] == 1
        assert before["ignored_by_code"] == {"latin": 1}
        original_at = before["at"]

        # Send back 'markup' via API
        status, res = _api("POST", f"/api/p/{slug}/qa/send-back", {"codes": ["markup"]})
        assert status == 200
        # u_agent_multi and u_agent_markup are requeued (2);
        # u_human_markup, u_reviewed_markup, u_locked_markup are skipped (3)
        assert res == {"count": 2, "skipped": 3}

        # Verify GET /api/p/{slug}/qa reflects exact live counts immediately
        status, info = _api("GET", f"/api/p/{slug}/qa")
        assert status == 200
        after = info["last"]
        assert after["at"] == original_at
        assert after["checked"] == 5
        assert after["flagged"] == 3
        assert after["errors"] == 3
        # Remaining 3 markup strings (human, reviewed, open-task) stay nonzero!
        assert after["by_code"].get("markup") == 3
        # Co-occurring flags on requeued multi-flag string u_agent_multi were decremented to 0
        assert after["by_code"].get("latin", 0) == 0
        assert after["by_code"].get("punctuation", 0) == 0
        # Ignored counts remain intact for untouched u_ignored_warn
        assert after["ignored"] == 1
        assert after["ignored_by_code"] == {"latin": 1}
        # Risk bands match live DB (total translated = 5)
        assert sum(after["risk"].values()) == 5
        # u_agent_multi and u_agent_markup were high-risk; remaining 3 have:
        # u_human_markup (risk 0), u_reviewed_markup (risk 0), u_locked_markup (high risk),
        # u_ignored_warn (risk 0), u_clean (risk 0)
        assert after["risk"]["high"] == 1
        assert after["risk"]["none"] == 4

        # Sending back 'markup' again requeues 0 and skips 3
        status2, res2 = _api("POST", f"/api/p/{slug}/qa/send-back", {"codes": ["markup"]})
        assert status2 == 200
        assert res2 == {"count": 0, "skipped": 3}
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_send_back_empty_or_non_retranslatable_codes(tmp_path: Path, monkeypatch):
    slug, _ = _seed_project(tmp_path, monkeypatch)
    try:
        status, res = _api("POST", f"/api/p/{slug}/qa/send-back", {"codes": []})
        assert status == 200
        assert res == {"count": 0, "skipped": 0}

        status2, res2 = _api("POST", f"/api/p/{slug}/qa/send-back", {"codes": ["glossary"]})
        assert status2 == 200
        assert res2 == {"count": 0, "skipped": 0}
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_send_back_chunks_writes_runs_summary_readonly_and_updates_fts(tmp_path: Path, monkeypatch):
    slug, _ = _seed_project(tmp_path, monkeypatch)
    try:
        with server.opened(slug) as p:
            conn = p.conn
            stamp = db.now()
            n_eligible = 1150  # 3 chunks: 500, 500, 150
            markup_flag = json.dumps([{"level": "error", "code": "markup", "msg": "missing tag"}])
            with db.Tx(conn):
                conn.executemany(
                    "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, flags, risk, updated_at) "
                    "VALUES (?, ?, ?, 'dialogue', ?, 'translated', 'agent:gemini', ?, 80, ?)",
                    [
                        (
                            f"chunk_u_{i}",
                            f"Health {i}: {{0}}/{{1}}",
                            f"h_chunk_{i}",
                            f"Υγεία {i}: {{0}} μοναδικήλέξη{i:04d}",
                            markup_flag,
                            stamp,
                        )
                        for i in range(n_eligible)
                    ],
                )
            # Confirm FTS5 indexes one of the targets before send_back
            token = db.fts_query("μοναδικήλέξη0042", ("target",))
            assert token is not None
            before_fts = conn.execute(
                "SELECT rowid FROM units_fts WHERE units_fts MATCH ?", (token,)
            ).fetchall()
            assert len(before_fts) == 1

            # Spy on _live_summary to verify it runs outside any write transaction
            summary_in_tx: list[bool] = []
            orig_live_summary = qa._live_summary

            def spy_live_summary(c, *, at=None):
                summary_in_tx.append(bool(c.in_transaction))
                return orig_live_summary(c, at=at)

            monkeypatch.setattr(qa, "_live_summary", spy_live_summary)

            stmts: list[str] = []
            conn.set_trace_callback(stmts.append)
            try:
                res = qa.send_back(p, ["markup"])
            finally:
                conn.set_trace_callback(None)

            # 1150 new + 2 seeded eligible = 1152 requeued; 3 seeded skipped
            assert res == {"count": n_eligible + 2, "skipped": 3}
            assert summary_in_tx == [False]

            # Count BEGIN IMMEDIATE transactions and verify each requeue chunk updates <= WRITE_CHUNK rows
            tx_unit_updates: list[int] = []
            in_tx = False
            cur_updates: set[str] = set()
            for s in stmts:
                up = s.strip().upper()
                if up == "BEGIN IMMEDIATE":
                    in_tx = True
                    cur_updates = set()
                elif up == "COMMIT":
                    if in_tx:
                        tx_unit_updates.append(len(cur_updates))
                    in_tx = False
                elif in_tx and up.startswith("UPDATE UNITS"):
                    cur_updates.add(s)

            # 1155 matching IDs -> 3 requeue chunks (500, 500, 155) + 1 final qa_last meta tx (0 unit updates)
            assert len(tx_unit_updates) == 4
            assert sum(tx_unit_updates) == n_eligible + 2
            assert all(c <= qa.WRITE_CHUNK for c in tx_unit_updates)
            assert tx_unit_updates[-1] == 0

            # FTS5 must immediately exclude cleared targets
            after_fts = conn.execute(
                "SELECT rowid FROM units_fts WHERE units_fts MATCH ?", (token,)
            ).fetchall()
            assert after_fts == []

            # History must preserve cleared translations
            hist_count = conn.execute(
                "SELECT count(*) FROM history h JOIN units u ON u.id = h.unit_id WHERE u.uid LIKE 'chunk_u_%'"
            ).fetchone()[0]
            assert hist_count == n_eligible
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_send_back_allows_concurrent_writer_interleaving(tmp_path: Path, monkeypatch):
    import threading
    import time

    slug, ids = _seed_project(tmp_path, monkeypatch)
    try:
        with server.opened(slug) as p:
            conn = p.conn
            stamp = db.now()
            n_eligible = 1500  # 3 chunks of 500
            markup_flag = json.dumps([{"level": "error", "code": "markup", "msg": "missing tag"}])
            with db.Tx(conn):
                conn.executemany(
                    "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, flags, risk, updated_at) "
                    "VALUES (?, ?, ?, 'dialogue', ?, 'translated', 'agent:gemini', ?, 80, ?)",
                    [
                        (
                            f"conc_u_{i}",
                            f"Spell {i}: {{0}}/{{1}}",
                            f"h_conc_{i}",
                            f"Ξόρκι {i}: {{0}}",
                            markup_flag,
                            stamp,
                        )
                        for i in range(n_eligible)
                    ],
                )

            db_path = p.folder / "localie.db"
            chunk_done = threading.Event()
            writer_done = threading.Event()
            writer_elapsed: list[float] = []
            writer_error: list[BaseException] = []

            orig_requeue = qa.requeue
            calls = 0

            def paced_requeue(c, chunk_ids):
                nonlocal calls
                out = orig_requeue(c, chunk_ids)
                calls += 1
                if calls == 1:
                    chunk_done.set()
                return out

            monkeypatch.setattr(qa, "requeue", paced_requeue)

            def concurrent_writer():
                other = db.connect(db_path)
                try:
                    assert chunk_done.wait(timeout=10.0)
                    t0 = time.perf_counter()
                    with db.Tx(other):
                        other.execute(
                            "UPDATE units SET target=?, origin='human' WHERE id=?",
                            ("Άνοιξε την αρχαία πύλη.", ids["u_clean"]),
                        )
                    writer_elapsed.append(time.perf_counter() - t0)
                except BaseException as exc:
                    writer_error.append(exc)
                finally:
                    other.close()
                    writer_done.set()

            t = threading.Thread(target=concurrent_writer, daemon=True)
            t.start()
            res = qa.send_back(p, ["markup"])
            t.join(timeout=10.0)

            assert writer_done.is_set()
            assert not writer_error, writer_error
            assert writer_elapsed and writer_elapsed[0] < 1.0, writer_elapsed
            assert res["count"] == n_eligible + 2
            assert conn.execute(
                "SELECT target, origin FROM units WHERE id=?", (ids["u_clean"],)
            ).fetchone()[:] == ("Άνοιξε την αρχαία πύλη.", "human")
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_glossary_requeue_chunks_over_500_updates_stale_count_and_fts(tmp_path: Path, monkeypatch):
    from localie.core import glossary as gloss_mod

    slug, _ = _seed_project(tmp_path, monkeypatch)
    try:
        with server.opened(slug) as p:
            conn = p.conn
            stamp = db.now()
            with db.Tx(conn):
                cur = conn.execute(
                    "INSERT INTO glossary(term, translation, type, status, case_sensitive, keep_original) "
                    "VALUES ('Aetherblade', 'Αιθερολεπίδα', 'item', 'approved', 0, 0)"
                )
                gid = cur.lastrowid
                n_eligible = 620  # 2 chunks: 500 + 120
                conn.executemany(
                    "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, updated_at) "
                    "VALUES (?, ?, ?, 'dialogue', ?, 'translated', 'agent:gemini', ?)",
                    [
                        (
                            f"gloss_u_{i}",
                            f"Draw the Aetherblade {i}.",
                            f"h_gloss_{i}",
                            f"Τράβα το παλιόσπαθο{i}.",
                            stamp,
                        )
                        for i in range(n_eligible)
                    ],
                )
                # 2 non-eligible stale units (human + reviewed) -> must remain in stale count
                conn.execute(
                    "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, updated_at) VALUES "
                    "('gloss_human', 'Draw the Aetherblade now.', 'h_gh', 'dialogue', 'Τράβα το σπαθί.', 'translated', 'human', ?),"
                    "('gloss_rev', 'Draw the Aetherblade fast.', 'h_gr', 'dialogue', 'Τράβα το σπαθί.', 'reviewed', 'agent:gemini', ?)",
                    (stamp, stamp),
                )

        # Spy on qa.requeue_chunked to verify chunked path is invoked
        chunk_calls: list[int] = []
        orig_requeue = qa.requeue

        def spy_requeue(c, chunk_ids):
            chunk_calls.append(len(chunk_ids))
            return orig_requeue(c, chunk_ids)

        monkeypatch.setattr(qa, "requeue", spy_requeue)

        status, body = _api("POST", f"/api/p/{slug}/glossary/{gid}/requeue")
        assert status == 200
        assert body == {"count": n_eligible}
        # 622 stale IDs -> 2 chunks of (500, 122)
        assert chunk_calls == [qa.WRITE_CHUNK, 122]

        with server.opened(slug) as p:
            assert gloss_mod.get_stale_counts(p.conn).get(str(gid)) == 2
            token = db.fts_query("παλιόσπαθο15", ("target",))
            assert token is not None
            assert p.conn.execute(
                "SELECT rowid FROM units_fts WHERE units_fts MATCH ?", (token,)
            ).fetchall() == []
    finally:
        runner.drop(slug)
        db.close_all_pools()

