"""Batch size that follows the model: cut after a reply that lost its place or came back short, grown back
after clean batches, remembered across restarts."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from localie.core import glossary
from localie.core.project import Project
from localie.server import runner as runner_mod
from localie.server.runner import BATCH_MIN, Runner

from .fixtures import make_english_pak
from .test_runner import wait_done

FAKE = [sys.executable, str(Path(__file__).with_name("fake_agy.py"))]


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    pak = make_english_pak(tmp_path / "English.pak")
    p = Project.create("Batch Size Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    glossary.bootstrap(p.conn, min_freq=2)
    yield p
    p.close()


def runner(project) -> Runner:
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="m1")
    return r


def test_starts_at_the_configured_size(project):
    r = runner(project)
    assert r._batch_size("m1") == 300                      # the project setting
    r.config["batch_units"] = 80
    assert r._batch_size("m1") == 80                       # the Agents page wins
    assert r.batch_sizes == {}


def test_a_slip_halves_and_clean_batches_grow_back(project):
    r = runner(project)
    r._adapt_batch_size("m1", 300, 300, slipped=True)
    assert r._batch_size("m1") == 150
    r._adapt_batch_size("m1", 150, 110, slipped=False)     # 73% answered (< 80%): severe shortfall halves
    assert r._batch_size("m1") == 75
    r._adapt_batch_size("m1", 75, 75, slipped=True)
    assert r._batch_size("m1") == BATCH_MIN                # never below the floor
    r._adapt_batch_size("m1", BATCH_MIN, BATCH_MIN, slipped=True)
    assert r._batch_size("m1") == BATCH_MIN
    r._adapt_batch_size("m1", BATCH_MIN, BATCH_MIN, slipped=False)
    assert r._batch_size("m1") == BATCH_MIN                # one clean batch is not enough
    r._adapt_batch_size("m1", BATCH_MIN, BATCH_MIN, slipped=False)
    assert r._batch_size("m1") == 50                       # two clean batches: a quarter more
    assert r._batch_size("other-model") == 300             # each model has its own size
    texts = " ".join(e["text"] for e in r.log_lines)
    assert "300 → 150" in texts and "40 → 50" in texts


def test_minor_shortfalls_use_damped_two_strike_shrink(project):
    r = runner(project)
    # Two 94.7% replies (284/300) without a slip keep batch size above 200 instead of dropping to 75
    r._adapt_batch_size("m1", 300, 284, slipped=False)
    assert r._batch_size("m1") == 300                      # first minor shortfall: warning strike only
    assert Runner(project.folder, exe_override={"antigravity": FAKE}).batch_sizes["m1"].get("strikes") == 1
    r._adapt_batch_size("m1", 300, 284, slipped=False)
    assert r._batch_size("m1") == 225                      # second consecutive minor shortfall: 0.75x shrink
    assert r._batch_size("m1") > 200
    assert "strikes" not in r.batch_sizes["m1"]

    # A clean batch after a single minor shortfall clears the strike without shrinking
    r._adapt_batch_size("m1", 225, 210, slipped=False)     # 93.3%: strike 1
    assert r._batch_size("m1") == 225
    r._adapt_batch_size("m1", 225, 225, slipped=False)     # clean: clears strike, clean=1
    assert r._batch_size("m1") == 225
    assert "strikes" not in r.batch_sizes["m1"]
    r._adapt_batch_size("m1", 225, 225, slipped=False)     # second clean: grows 25% (225 -> 282)
    assert r._batch_size("m1") == 282


def test_severe_shortfall_and_slip_still_halve_immediately(project):
    r = runner(project)
    # 79% coverage (< 80%) halves immediately without waiting for a second strike
    r._adapt_batch_size("m1", 300, 237, slipped=False)
    assert r._batch_size("m1") == 150
    # 80% exact is in the minor band, not severe
    r._adapt_batch_size("m1", 150, 120, slipped=False)
    assert r._batch_size("m1") == 150
    # Alignment slip halves immediately even with 100% line count
    r._adapt_batch_size("m1", 150, 150, slipped=True)
    assert r._batch_size("m1") == 75
    r._adapt_batch_size("m1", 75, 50, slipped=False)       # 66.7%: halves to floor
    assert r._batch_size("m1") == BATCH_MIN


def test_growth_stops_at_the_setting_and_small_batches_do_not_count(project):
    r = runner(project)
    r.batch_sizes["m1"] = {"size": 280, "clean": 1}        # legacy persisted format without 'strikes'
    r._adapt_batch_size("m1", 20, 20, slipped=False)       # a short last batch says nothing
    assert r.batch_sizes["m1"] == {"size": 280, "clean": 1}
    r._adapt_batch_size("m1", 280, 280, slipped=False)
    assert r._batch_size("m1") == 300
    r._adapt_batch_size("m1", 10, 9, slipped=False)        # one line missing of ten is not a pattern
    assert r._batch_size("m1") == 300


def test_a_clean_full_batch_keeps_the_size(project):
    r = runner(project)
    r._adapt_batch_size("m1", 300, 300, slipped=False)
    assert "m1" in r.batch_sizes and r.batch_sizes["m1"]["size"] == 300


def test_the_size_survives_a_restart_and_a_lower_setting_caps_it(project):
    r = runner(project)
    r._adapt_batch_size("m1", 300, 300, slipped=True)
    again = runner(project)                                # a new Runner reads the saved state
    assert again._batch_size("m1") == 150
    again.config["batch_units"] = 100
    assert again._batch_size("m1") == 100


def test_a_reply_that_loses_its_place_cuts_the_next_batch(project, monkeypatch):
    """The wiring: when the alignment step reports that a reply slipped, the model's size is halved."""
    def slipped(project, order, updates, extra, sources, unit_ids):
        return updates, {"from": order[0], "gap": 1, "moved": 1, "dropped": 0, "evidence": 30.0}

    monkeypatch.setattr(runner_mod.align, "repair_reply", slipped)
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "max_batches": 1})
    wait_done(r)
    texts = " ".join(e["text"] for e in r.log_lines)
    assert "lost its place" in texts
    assert r._batch_size("fake-1") == 150, texts
    assert "Batch size for fake-1: 300 → 150 lines (a reply lost its place)" in texts
    assert Runner(project.folder, exe_override={"antigravity": FAKE})._batch_size("fake-1") == 150   # saved


def test_char_capped_clean_batches_recover_batch_size(project):
    r = runner(project)
    r.batch_sizes["m1"] = {"size": 150, "clean": 0, "strikes": 1}

    # First clean char-capped batch (100 < 0.8 * 150, but char_capped=True): clears strike, clean=1
    r._adapt_batch_size("m1", 100, 100, slipped=False, char_capped=True)
    assert r._batch_size("m1") == 150
    assert r.batch_sizes["m1"] == {"size": 150, "clean": 1}

    # Second consecutive clean char-capped batch: grows 25% toward ceiling (150 -> 188)
    r._adapt_batch_size("m1", 100, 100, slipped=False, char_capped=True)
    assert r._batch_size("m1") == 188
    assert r.batch_sizes["m1"] == {"size": 188, "clean": 0}

    # Continued clean char-capped batches recover all the way to _batch_ceiling()
    for _ in range(6):
        r._adapt_batch_size("m1", 100, 100, slipped=False, char_capped=True)
    assert r._batch_size("m1") == r._batch_ceiling() == 300


def test_short_non_capped_tail_and_tiny_capped_batches_do_not_increment_clean(project):
    r = runner(project)
    r.batch_sizes["m1"] = {"size": 280, "clean": 1}

    # Short non-capped tail batch does not count toward growth
    r._adapt_batch_size("m1", 20, 20, slipped=False, char_capped=False)
    assert r.batch_sizes["m1"] == {"size": 280, "clean": 1}

    # Even if char-capped, fewer than 20 lines is too small to count as a clean batch
    r._adapt_batch_size("m1", 10, 10, slipped=False, char_capped=True)
    assert r.batch_sizes["m1"] == {"size": 280, "clean": 1}


def test_batch_wiring_passes_char_capped_and_recovers_size(tmp_path, monkeypatch):
    """End-to-end wiring: clean char-capped translation batches recover batch size in Runner._batch."""
    from localie.core import db

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))

    # 60 lines of ~200 chars each, with batch_chars=5000 -> ~25 lines per batch (>= 20 lines, >= 80% of 5000 chars)
    entries = [(f"b{i:04}", f"Long book entry {i:04}: " + "word " * 36) for i in range(60)]
    pak = make_english_pak(tmp_path / "LongBooks.pak", entries)
    p = Project.create("Char Cap Wiring", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET kind='book', grp=NULL")
        p.update_settings({"batch_chars": 5000})

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.batch_sizes["fake-1"] = {"size": 150, "clean": 0}
        r._save()
        r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "max_batches": 2})
        wait_done(r)

        assert r._batch_size("fake-1") == 188, [e["text"] for e in r.log_lines]
    finally:
        p.close()

