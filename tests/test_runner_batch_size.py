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
    r._adapt_batch_size("m1", 150, 140, slipped=False)     # 93% answered: short
    assert r._batch_size("m1") == 75
    r._adapt_batch_size("m1", 75, 75, slipped=True)
    assert r._batch_size("m1") == BATCH_MIN                # never below the floor
    r._adapt_batch_size("m1", BATCH_MIN, BATCH_MIN, slipped=True)
    assert r._batch_size("m1") == BATCH_MIN
    for _ in range(2):
        r._adapt_batch_size("m1", BATCH_MIN, BATCH_MIN, slipped=False)
    assert r._batch_size("m1") == BATCH_MIN                # two clean batches are not enough
    r._adapt_batch_size("m1", BATCH_MIN, BATCH_MIN, slipped=False)
    assert r._batch_size("m1") == 50                       # the third: a quarter more
    assert r._batch_size("other-model") == 300             # each model has its own size
    texts = " ".join(e["text"] for e in r.log_lines)
    assert "300 → 150" in texts and "40 → 50" in texts


def test_growth_stops_at_the_setting_and_small_batches_do_not_count(project):
    r = runner(project)
    r.batch_sizes["m1"] = {"size": 280, "clean": 2}
    r._adapt_batch_size("m1", 20, 20, slipped=False)       # a short last batch says nothing
    assert r.batch_sizes["m1"] == {"size": 280, "clean": 2}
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
