"""Tests for Project.vocab() single-flight locking, SQLite meta persistence, and cache lifecycle."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from localie.core import db, gamefolder, interchange, project as proj_mod


def _make_generic_project(
    tmp_path: Path,
    monkeypatch,
    *,
    name: str = "Vocab Test",
    strings: dict[str, str] | None = None,
) -> tuple[Path, Path]:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / f"game-{proj_mod.slugify(name)}"
    game_dir.mkdir(parents=True, exist_ok=True)
    payload = strings or {
        f"k{i}": "hero brave sword tavern don't Hero123"
        for i in range(6)
    }
    (game_dir / "en_strings.json").write_text(json.dumps(payload), encoding="utf-8")

    res = gamefolder.create_project(
        name=name,
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "path": "en_strings.json",
            "format": "json",
            "language": "en",
            "install": "replace",
            "strings": len(payload),
        }],
        title=name,
        engine={"id": "unknown", "name": "Unknown"},
    )
    return projects_dir / res["slug"], game_dir


def test_vocab_single_flight_concurrency(tmp_path: Path, monkeypatch):
    folder, _ = _make_generic_project(tmp_path, monkeypatch, name="Single Flight Vocab")
    proj_mod.clear_caches(folder, include_vocab=True)

    # Ensure cold meta table too
    p0 = proj_mod.Project(folder)
    try:
        with db.Tx(p0.conn):
            p0.conn.execute("DELETE FROM meta WHERE key=?", (proj_mod._VOCAB_META_KEY,))
    finally:
        p0.close()

    orig_compute = proj_mod.Project._compute_vocab
    scan_calls = 0
    scan_lock = threading.Lock()

    def slow_tracked_compute(self):
        nonlocal scan_calls
        with scan_lock:
            scan_calls += 1
        time.sleep(0.05)
        return orig_compute(self)

    monkeypatch.setattr(proj_mod.Project, "_compute_vocab", slow_tracked_compute)

    barrier = threading.Barrier(4)
    results: list[set[str]] = []
    errors: list[BaseException] = []

    def worker():
        p = proj_mod.Project(folder)
        try:
            barrier.wait(timeout=5.0)
            results.append(p.vocab())
        except BaseException as exc:
            errors.append(exc)
        finally:
            p.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert len(results) == 4
    assert scan_calls == 1
    expected = {"hero", "brave", "sword", "tavern", "don't"}
    assert all(r == expected for r in results)


def test_vocab_persists_to_meta_and_reloads_after_restart(tmp_path: Path, monkeypatch):
    folder, _ = _make_generic_project(tmp_path, monkeypatch, name="Persist Vocab")
    proj_mod.clear_caches(folder, include_vocab=True)

    p1 = proj_mod.Project(folder)
    try:
        words1 = p1.vocab()
        assert words1 == {"hero", "brave", "sword", "tavern", "don't"}
        saved = db.get_meta(p1.conn, proj_mod._VOCAB_META_KEY)
        assert saved == {
            "imported_at": p1.config.get("imported_at"),
            "words": sorted(words1),
        }
    finally:
        p1.close()

    # Simulate process restart by dropping the in-memory vocab cache
    proj_mod.clear_caches(folder, include_vocab=True)
    assert not any(k[0] == str(folder) for k in proj_mod._VOCAB)

    # Guard against any units.source scan on reload
    def fail_compute(self):
        raise AssertionError("_compute_vocab should not run when SQLite meta cache is warm")

    monkeypatch.setattr(proj_mod.Project, "_compute_vocab", fail_compute)

    p2 = proj_mod.Project(folder)
    try:
        words2 = p2.vocab()
        assert words2 == words1
        assert (str(folder), p2.config.get("imported_at")) in proj_mod._VOCAB
    finally:
        p2.close()


def test_non_source_imports_preserve_vocab_cache(tmp_path: Path, monkeypatch):
    folder, game_dir = _make_generic_project(tmp_path, monkeypatch, name="Non Source Imports")
    proj_mod.clear_caches(folder, include_vocab=True)

    p = proj_mod.Project(folder)
    try:
        expected_vocab = p.vocab()
        vocab_key = (str(folder), p.config.get("imported_at"))
        assert vocab_key in proj_mod._VOCAB

        # 1. interchange.import_strings()
        p.stats()
        assert str(folder) in proj_mod._STATS
        first_uid = p.conn.execute("SELECT uid FROM units LIMIT 1").fetchone()["uid"]
        csv_data = f"uid,source,target\n{first_uid},hero brave sword tavern don't Hero123,ήρωας γενναίος\n".encode("utf-8")
        res_str = interchange.import_strings(p, csv_data, "translations.csv", dry_run=False)
        assert res_str["updated"] == 1
        assert str(folder) not in proj_mod._STATS
        assert vocab_key in proj_mod._VOCAB

        # 2. interchange.import_glossary()
        p.stats()
        assert str(folder) in proj_mod._STATS
        gloss_csv = "term,translation,type\nSword,Σπαθί,item\n".encode("utf-8")
        res_gloss = interchange.import_glossary(p, gloss_csv, "glossary.csv", dry_run=False)
        assert res_gloss["created"] == 1
        assert str(folder) not in proj_mod._STATS
        assert vocab_key in proj_mod._VOCAB

        # 3. Project.import_reference(..., as_editable=True)
        p.stats()
        assert str(folder) in proj_mod._STATS
        ref_file = tmp_path / "ref_el.json"
        ref_file.write_text(json.dumps({"k1": "Δοκιμαστική μετάφραση"}), encoding="utf-8")
        res_ref = p.import_reference(str(ref_file), as_editable=True)
        assert res_ref["editable_imported"] >= 1
        assert str(folder) not in proj_mod._STATS
        assert vocab_key in proj_mod._VOCAB

        # 4. gamefolder.import_reference_resources(..., as_editable=True)
        p.stats()
        assert str(folder) in proj_mod._STATS
        (game_dir / "el_strings.json").write_text(
            json.dumps({"k2": "Μετάφραση αναφοράς"}), encoding="utf-8"
        )
        res_gref = gamefolder.import_reference_resources(
            p,
            str(game_dir),
            [{"path": "el_strings.json", "format": "json", "language": "el"}],
            as_editable=True,
        )
        assert res_gref["editable_imported"] >= 1
        assert str(folder) not in proj_mod._STATS
        assert vocab_key in proj_mod._VOCAB

        # Vocab remains warm in memory without rescanning
        monkeypatch.setattr(
            proj_mod.Project,
            "_compute_vocab",
            lambda self: (_ for _ in ()).throw(AssertionError("unexpected rescan")),
        )
        assert p.vocab() == expected_vocab
    finally:
        p.close()


def test_import_source_invalidates_vocab_and_prunes_stale_keys(tmp_path: Path, monkeypatch):
    folder, game_dir = _make_generic_project(tmp_path, monkeypatch, name="Reimport Vocab")
    proj_mod.clear_caches(folder, include_vocab=True)

    p = proj_mod.Project(folder)
    try:
        old_ts = p.config.get("imported_at")
        old_words = p.vocab()
        assert old_words == {"hero", "brave", "sword", "tavern", "don't"}
        assert (str(folder), old_ts) in proj_mod._VOCAB

        # Update the source file copied into the project manifest source folder and advance imported_at
        new_strings = {f"k{i}": "wizard arcane spellbook" for i in range(6)}
        manifest = json.loads((folder / "source" / "manifest.json").read_text(encoding="utf-8"))
        src_copy = folder / "source" / manifest["resources"][0]["original"]
        src_copy.write_text(json.dumps(new_strings), encoding="utf-8")

        new_ts = "2099-01-01T00:00:00+00:00"
        monkeypatch.setattr(db, "now", lambda: new_ts)
        p.import_source()
        assert p.config.get("imported_at") == new_ts

        new_words = p.vocab()
        assert new_words == {"wizard", "arcane", "spellbook"}

        # Old key must be evicted from _VOCAB and only the new key kept for this folder
        folder_keys = [k for k in proj_mod._VOCAB if k[0] == str(folder)]
        assert folder_keys == [(str(folder), new_ts)]

        # SQLite meta must be overwritten with the refreshed vocab
        saved = db.get_meta(p.conn, proj_mod._VOCAB_META_KEY)
        assert saved == {"imported_at": new_ts, "words": sorted(new_words)}
    finally:
        p.close()


def test_delete_project_clears_stats_vocab_and_locks(tmp_path: Path, monkeypatch):
    folder, _ = _make_generic_project(tmp_path, monkeypatch, name="Delete Vocab")
    p = proj_mod.Project(folder)
    try:
        p.vocab()
    finally:
        p.close()

    # Open a read-only pass so stats() stays populated in _STATS after close()
    p2 = proj_mod.Project(folder)
    try:
        p2.stats()
        p2.vocab()
    finally:
        p2.close()

    key = str(folder)
    assert key in proj_mod._STATS
    assert any(k[0] == key for k in proj_mod._VOCAB)
    assert key in proj_mod._VOCAB_LOCKS

    proj_mod.delete_project(folder)

    assert key not in proj_mod._STATS
    assert not any(k[0] == key for k in proj_mod._VOCAB)
    assert key not in proj_mod._VOCAB_LOCKS
    assert key not in proj_mod._STATS_LOCKS
    assert not folder.exists()


def test_vocab_skips_meta_write_in_open_transaction_and_readonly(tmp_path: Path, monkeypatch):
    folder, _ = _make_generic_project(tmp_path, monkeypatch, name="Tx And Readonly Vocab")
    proj_mod.clear_caches(folder, include_vocab=True)

    p = proj_mod.Project(folder)
    try:
        with db.Tx(p.conn):
            p.conn.execute("DELETE FROM meta WHERE key=?", (proj_mod._VOCAB_META_KEY,))

        # 1. Open transaction: must not fail or write to meta
        p.conn.execute("BEGIN")
        try:
            assert p.conn.in_transaction
            words_tx = p.vocab()
            assert words_tx == {"hero", "brave", "sword", "tavern", "don't"}
            assert db.get_meta(p.conn, proj_mod._VOCAB_META_KEY) is None
        finally:
            p.conn.execute("ROLLBACK")

        # 2. Read-only connection: must catch OperationalError and still return computed set
        proj_mod.clear_caches(folder, include_vocab=True)
        p.conn.execute("PRAGMA query_only = ON")
        try:
            words_ro = p.vocab()
            assert words_ro == {"hero", "brave", "sword", "tavern", "don't"}
            assert db.get_meta(p.conn, proj_mod._VOCAB_META_KEY) is None
        finally:
            p.conn.execute("PRAGMA query_only = OFF")
    finally:
        p.close()


def test_vocab_preserves_tokenization_and_floor(tmp_path: Path, monkeypatch):
    strings = {
        "u1": "alpha beta's Gamma x",
        "u2": "alpha beta's Gamma x",
        "u3": "alpha beta's Gamma x",
        "u4": "alpha beta's Gamma x",
        "u5": "alpha beta's rare",
    }
    folder, _ = _make_generic_project(tmp_path, monkeypatch, name="Token Rules", strings=strings)
    proj_mod.clear_caches(folder, include_vocab=True)

    p = proj_mod.Project(folder)
    try:
        # 'alpha' and "beta's" appear 5 times (lowercase >= 2 chars), 'Gamma' is capitalized, 'x' is 1 char, 'rare' appears once
        assert p.vocab() == {"alpha", "beta's"}
    finally:
        p.close()
