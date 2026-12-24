"""Tests for selective conjunctive-first FTS5 retrieval and batch early exit in TM lookup."""
from __future__ import annotations

from pathlib import Path

import pytest

from localie.core import db, langs, tasks, tm
from localie.core.project import Project, text_hash


@pytest.fixture()
def isolated_projects(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", tmp_path)
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path)
    monkeypatch.setattr("localie.server.app.PROJECTS_DIR", tmp_path)
    yield tmp_path
    db.close_all_pools()


def _make_xml(path: Path, entries: list[tuple[str, str]]) -> Path:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<contentList>"]
    for uid, text in entries:
        lines.append(f'  <content contentuid="{uid}" version="1">{text}</content>')
    lines.append("</contentList>")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _make_project(tmp_path: Path, name: str, entries: list[tuple[str, str]]) -> Project:
    xml_path = _make_xml(tmp_path / f"{name.lower().replace(' ', '_')}.xml", entries)
    p = Project.create(name, "bg3", "Greek", "el", source_path=str(xml_path))
    p.import_source()
    return p


class _CountingConn:
    """Thin proxy around sqlite3.Connection that records FTS5 MATCH queries."""

    def __init__(self, conn):
        self._conn = conn
        self.fts_queries: list[tuple[str, tuple]] = []

    def execute(self, sql, params=()):
        if "MATCH ?" in sql:
            self.fts_queries.append((sql, tuple(params)))
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_expanded_stopword_filtering():
    """Expanded _STOP filters high-frequency English function words while keeping content words."""
    for word in (
        "through",
        "without",
        "because",
        "between",
        "before",
        "after",
        "during",
        "although",
        "however",
        "something",
        "everything",
        "nothing",
        "always",
        "never",
        "really",
        "perhaps",
        "another",
        "within",
        "toward",
        "until",
        "while",
    ):
        assert word in tasks._STOP
        assert word in tm._STOP

    # High-frequency function words are stripped, domain words remain
    words = tasks._content_words(
        "Although something always happens before we travel through the cavern without a lantern."
    )
    assert words == {"happens", "travel", "cavern", "lantern"}

    # Stopword-only sentence yields empty content words
    assert tasks._content_words("Because everything between them was never really enough.") == set()


def test_conjunctive_first_retrieval_and_explain_query_plan(tmp_path, isolated_projects):
    """similar_examples issues pairwise AND FTS5 queries without ORDER BY f.rank full-union scans."""
    p = _make_project(
        tmp_path,
        "Conjunctive Game",
        [
            ("u1", "Ancient obsidian lantern illuminates the hidden sanctum."),
            ("u2", "Ancient obsidian lantern warms the frozen hallway."),
            ("u3", "Ancient obsidian lantern protects the quiet shrine."),
            ("u4", "Ancient obsidian lantern reveals the secret chamber."),
            ("u5", "Ancient obsidian lantern guides the weary traveler."),
            ("u6", "Ancient obsidian lantern flickers near the doorway."),
            ("q1", "Ancient obsidian lantern lights the shadowed crypt."),
        ],
    )
    try:
        stamp = db.now()
        with db.Tx(p.conn):
            for uid in ("u1", "u2", "u3", "u4", "u5", "u6"):
                p.conn.execute(
                    "UPDATE units SET kind='dialogue', status='reviewed', origin='human', "
                    "target=?, updated_at=? WHERE uid=?",
                    (f"Μετάφραση {uid}.", stamp, uid),
                )
            p.conn.execute("UPDATE units SET kind='dialogue' WHERE uid='q1'")

        q_row = p.conn.execute("SELECT * FROM units WHERE uid='q1'").fetchone()

        # Verify query builders directly
        terms = langs.fts_query_terms(tasks._content_words(q_row["source"]), max_terms=4)
        conj_q = langs.fts_conjunctive_query(terms, max_terms=4)
        assert conj_q is not None
        assert " AND " in conj_q

        # Verify EXPLAIN QUERY PLAN does not use FTS5 rank-sorted index (INDEX 32:)
        eqp_rows = p.conn.execute(
            "EXPLAIN QUERY PLAN SELECT u.id, u.source, u.target, u.status, u.source_hash "
            "FROM units_fts f JOIN units u ON u.id = f.rowid "
            "WHERE units_fts MATCH ? AND u.status IN ('translated','checked','reviewed') "
            "AND COALESCE(u.origin, '') != 'propagated' LIMIT 16",
            (conj_q,),
        ).fetchall()
        details = [dict(r)["detail"] for r in eqp_rows]
        assert any("VIRTUAL TABLE INDEX 0:" in d for d in details), details
        assert not any("INDEX 32:" in d for d in details), details

        # Intercept queries made by similar_examples
        real_conn = p.conn
        spy = _CountingConn(real_conn)
        p._conn = spy
        try:
            examples = tasks.similar_examples(p, [q_row], limit=4)
        finally:
            p._conn = real_conn

        assert len(examples) == 4
        # Conjunctive query returned >= fallback_threshold (4) rows, so only 1 FTS query ran
        assert len(spy.fts_queries) == 1
        sql, params = spy.fts_queries[0]
        assert "ORDER BY f.rank" not in sql
        assert " AND " in params[0]
    finally:
        p.close()


def test_fallback_on_sparse_and_short_strings(tmp_path, isolated_projects):
    """When conjunctive pairs return 0 rows or a string has only 1 long word, bounded fallback still matches."""
    p = _make_project(
        tmp_path,
        "Sparse Fallback Game",
        [
            # Short string with 1 long word ("dagger") + 1 three-letter word ("run")
            ("u_short", "Dagger run."),
            # Sparse match: shares only 1 of the top longest words ("grimoire") + 1 shorter word ("key")
            ("u_sparse", "Grimoire key."),
            ("q_short", "Dagger run now."),
            ("q_sparse", "Grimoire key vault."),
        ],
    )
    try:
        stamp = db.now()
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET kind='dialogue'")
            p.conn.execute(
                "UPDATE units SET status='reviewed', origin='human', target=?, updated_at=? WHERE uid='u_short'",
                ("Διαδρομή στιλέτου.", stamp),
            )
            p.conn.execute(
                "UPDATE units SET status='reviewed', origin='human', target=?, updated_at=? WHERE uid='u_sparse'",
                ("Κλειδί γκριμουάρ.", stamp),
            )

        # Case 1: only 1 FTS term ("dagger") -> skips conjunctive, uses single-term bounded fallback
        q_short = p.conn.execute("SELECT * FROM units WHERE uid='q_short'").fetchone()
        real_conn = p.conn
        spy = _CountingConn(real_conn)
        p._conn = spy
        try:
            ex_short = tasks.similar_examples(p, [q_short], limit=4)
        finally:
            p._conn = real_conn
        assert [e["source"] for e in ex_short] == ["Dagger run."]
        assert len(spy.fts_queries) == 1
        assert "ORDER BY f.rank" not in spy.fts_queries[0][0]
        assert "LIMIT ?" in spy.fts_queries[0][0]

        # Case 2: 2 FTS terms ("grimoire", "vault"), conjunctive ("grimoire" AND "vault") returns 0,
        # bounded fallback ("grimoire" OR "vault") finds "Grimoire key." (Jaccard 2/3 = 0.67 >= 0.3)
        q_sparse = p.conn.execute("SELECT * FROM units WHERE uid='q_sparse'").fetchone()
        spy2 = _CountingConn(real_conn)
        p._conn = spy2
        try:
            ex_sparse = tasks.similar_examples(p, [q_sparse], limit=4)
        finally:
            p._conn = real_conn
        assert [e["source"] for e in ex_sparse] == ["Grimoire key."]
        assert len(spy2.fts_queries) == 2
        assert " AND " in spy2.fts_queries[0][1][0]
        assert " OR " in spy2.fts_queries[1][1][0]
        assert all("ORDER BY f.rank" not in q[0] for q in spy2.fts_queries)
    finally:
        p.close()


def test_batch_deduplication_early_exit_and_query_cap(tmp_path, isolated_projects):
    """Batch lookup deduplicates repeated signatures, exits early when full, and caps total queries."""
    entries = []
    # 20 distinct translated lines sharing vocabulary with the batch
    for i in range(1, 21):
        entries.append((f"t{i:02d}", f"Crystal spire guardian defends bastion sector{i:02d}."))
    # 10 duplicate-signature units (differ only by stopwords/punctuation)
    dup_queries = [
        (f"d{i:02d}", f"The crystal spire guardian really defends bastion {'again ' if i % 2 else ''}today!")
        for i in range(1, 11)
    ]
    # 50 distinct unmatched units to test query cap
    unmatched_queries = [
        (f"x{i:02d}", f"Unmatchedalpha{i:02d} unmatchedbeta{i:02d} unmatchedgamma{i:02d}.")
        for i in range(1, 51)
    ]
    p = _make_project(tmp_path, "Batch Cap Game", entries + dup_queries + unmatched_queries)
    try:
        stamp = db.now()
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET kind='dialogue'")
            for i in range(1, 21):
                p.conn.execute(
                    "UPDATE units SET status='reviewed', origin='human', target=?, updated_at=? WHERE uid=?",
                    (f"Κρυστάλλινος φρουρός {i:02d}.", stamp, f"t{i:02d}"),
                )

        real_conn = p.conn

        # 1) Duplicate signatures in batch: 10 units with identical content words issue only 1 conjunctive FTS query
        dup_rows = real_conn.execute("SELECT * FROM units WHERE uid LIKE 'd%' ORDER BY id").fetchall()
        spy_dup = _CountingConn(real_conn)
        p._conn = spy_dup
        try:
            ex_dup = tasks.similar_examples(p, dup_rows, limit=6)
        finally:
            p._conn = real_conn
        assert len(ex_dup) == 6
        assert len(spy_dup.fts_queries) == 1

        # 2) Early exit: 20 distinct matching units stop well before querying all 20 once limit+buffer is filled
        distinct_matching = [
            {
                "id": -100 - i,
                "kind": "dialogue",
                "source": f"Crystal spire guardian defends bastion probe{i:02d}.",
                "source_hash": text_hash(f"Crystal spire guardian defends bastion probe{i:02d}."),
            }
            for i in range(1, 21)
        ]
        spy_early = _CountingConn(real_conn)
        p._conn = spy_early
        try:
            ex_early = tasks.similar_examples(p, distinct_matching, limit=6)
        finally:
            p._conn = real_conn
        assert len(ex_early) == 6
        assert len(spy_early.fts_queries) <= 3

        # 3) Per-call query cap: 50 distinct unmatched units never exceed _TM_MAX_QUERIES
        unmatched_rows = real_conn.execute("SELECT * FROM units WHERE uid LIKE 'x%' ORDER BY id").fetchall()
        spy_cap = _CountingConn(real_conn)
        p._conn = spy_cap
        try:
            ex_unmatched = tasks.similar_examples(p, unmatched_rows, limit=18)
        finally:
            p._conn = real_conn
        assert ex_unmatched == []
        assert len(spy_cap.fts_queries) <= tasks._TM_MAX_QUERIES
    finally:
        p.close()


def test_workspace_tm_query_similar_uses_selective_fts(tmp_path, isolated_projects):
    """tm.query_similar preserves cross-project fuzzy matching with selective conjunctive + fallback queries."""
    p_src = _make_project(
        tmp_path,
        "Source Chronicle",
        [
            ("s1", "Enchanted compass points toward the sunken harbor."),
            ("s2", "Runestone key."),
        ],
    )
    p_dst = _make_project(
        tmp_path,
        "Dest Chronicle",
        [
            ("d1", "Enchanted compass points toward the sunken cavern."),
            ("d2", "Runestone key box."),
        ],
    )
    try:
        stamp = db.now()
        with db.Tx(p_src.conn):
            p_src.conn.execute("UPDATE units SET kind='dialogue'")
            p_src.conn.execute(
                "UPDATE units SET status='reviewed', origin='human', target=?, updated_at=? WHERE uid='s1'",
                ("Μαγεμένη πυξίδα δείχνει το βυθισμένο λιμάνι.", stamp),
            )
            p_src.conn.execute(
                "UPDATE units SET status='reviewed', origin='human', target=?, updated_at=? WHERE uid='s2'",
                ("Κλειδί ρουνόλιθου.", stamp),
            )
        assert tm.sync_project(p_src) == 2

        with db.Tx(p_dst.conn):
            p_dst.conn.execute("UPDATE units SET kind='dialogue'")

        d1 = p_dst.conn.execute("SELECT * FROM units WHERE uid='d1'").fetchone()
        d2 = p_dst.conn.execute("SELECT * FROM units WHERE uid='d2'").fetchone()

        res1 = tm.query_similar(p_dst, [d1], limit=4, max_chars=2000)
        assert [r["source"] for r in res1] == ["Enchanted compass points toward the sunken harbor."]

        res2 = tm.query_similar(p_dst, [d2], limit=4, max_chars=2000)
        assert [r["source"] for r in res2] == ["Runestone key."]
    finally:
        p_src.close()
        p_dst.close()
