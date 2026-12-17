"""The runner's API fallback: API models are tried only when the CLI models cannot work (refused by the
safety filter, or out of quota), never with "CLI only". The API itself is replaced by a stand-in."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from localie.core import glossary
from localie.core.project import Project
from localie.engines.api import ApiReply
from localie.server import runner as runner_mod
from localie.server.runner import Reply, Runner

from .fake_agy import greekify
from .fixtures import make_english_pak
from .test_runner import wait_done

FAKE = [sys.executable, str(Path(__file__).with_name("fake_agy.py"))]
API = "api:gemini:test-model"


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    pak = make_english_pak(tmp_path / "English.pak")
    p = Project.create("Runner API Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    glossary.bootstrap(p.conn, min_freq=2)
    yield p
    p.close()


@pytest.fixture()
def api(monkeypatch):
    """A stand-in API model that translates every line it is given; records the models it was called with."""
    calls: list[str] = []

    def call(model, prompt, stop=None, timeout=600.0):
        calls.append(model)
        lines = [f"{m.group(1)}| {greekify(m.group(2))}"
                 for m in re.finditer(r"^(\d+)\| (.*)$", prompt.split("## Lines to", 1)[-1], re.M)]
        return ApiReply(text="\n".join(lines) + "\n", tokens_in=100, tokens_out=50, seconds=0.01)

    monkeypatch.setattr(runner_mod.api_engine, "call", call)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda model: True)
    return calls


def test_api_models_come_last_and_cli_only_removes_them(project):
    project.update_settings({"antigravity_fallbacks": "claude-sonnet-5-5-low", "api_fallbacks": f"{API}, not-an-api-name"})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    assert r._models("translate") == ["fake-1", "claude-sonnet-5-5-low", API]
    project.update_settings({"cli_only": True})
    r._settings_cache = None
    assert r._models("translate") == ["fake-1", "claude-sonnet-5-5-low"]
    r.config.update(fallback_models=[API])      # typed into the Agents page: still not used with "CLI only"
    assert r._models("translate") == ["fake-1"]


def test_refused_lines_go_to_the_api_model(project, monkeypatch, api):
    monkeypatch.setenv("FAKE_MODE", "block_line")
    project.update_settings({"antigravity_fallbacks": "", "api_fallbacks": API})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "rules", "max_batches": 1})
    wait_done(r)
    rows = project.conn.execute("SELECT source, status FROM units WHERE kind='rules'").fetchall()
    assert rows and all(x["status"] == "translated" for x in rows), [dict(x) for x in rows]
    assert api == [API]                           # one call, with the refused lines as they were
    texts = " ".join(e["text"] for e in r.log_lines)
    assert "refused line(s) to " + API in texts and "splitting" not in texts
    assert project.conn.execute("SELECT sum(calls) FROM usage WHERE engine='api'").fetchone()[0] == 1


def test_cli_only_never_calls_the_api(project, monkeypatch, api):
    monkeypatch.setenv("FAKE_MODE", "block_line")
    project.update_settings({"antigravity_fallbacks": "", "api_fallbacks": API, "cli_only": True})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "rules", "max_batches": 1})
    wait_done(r)
    assert api == []
    rows = {x["source"]: x["status"] for x in project.conn.execute("SELECT source, status FROM units WHERE kind='rules'")}
    assert next(s for src, s in rows.items() if "Blinded" in src) == "new"      # left for a person, as before
    assert "splitting" in " ".join(e["text"] for e in r.log_lines)


def test_api_model_takes_over_when_the_cli_is_out_of_quota(project, monkeypatch, api):
    monkeypatch.setenv("FAKE_NO_QUOTA_FOR", "fake")
    project.update_settings({"antigravity_fallbacks": "", "api_fallbacks": API})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "rules"})
    wait_done(r)
    rows = project.conn.execute("SELECT status, origin FROM units WHERE kind='rules'").fetchall()
    assert rows and all(x["status"] == "translated" for x in rows)
    assert api and set(api) == {API}
    assert "fake-1" in r.pauses                   # the CLI model waits for its quota; the run went on


def test_a_rejected_api_key_pauses_that_model_only(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1")
    r._failure(Reply(failure="auth", message="no API key for gemini: set GEMINI_API_KEY"), API, 0, "t0001")
    assert r.status != "error" and not r.stop_event.is_set()
    assert API in r.pauses and "fake-1" not in r.pauses
    assert any("cannot be used" in e["text"] for e in r.log_lines)


def test_daily_token_budget_blocks_api_in_pick_after_block_and_call_but_keeps_cli(project, monkeypatch, api):
    from localie.core import db

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": API,
        "budget_tokens_day": 500,
    })
    db.add_usage(project.conn, "api", API, calls=1, tokens_in=300, cached_in=100, tokens_out=150, cost_usd=0.01)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[])

    # CLI model is still picked normally
    picked, wait = r._pick("translate")
    assert picked == "fake-1" and wait == 0.0
    assert API in r.pauses  # paused until local midnight
    assert any("Daily API token budget reached" in e["text"] for e in r.log_lines)

    # Even if CLI is paused, _pick will NOT return the API model
    r._pause("fake-1", 300, "quota test")
    picked2, wait2 = r._pick("translate")
    assert picked2 is None and wait2 > 0

    # _after_block must NOT route refused lines to API fallback when daily budget is reached
    ch = {"items": [1, 2, 3], "model": "fake-1", "tries": 1}
    nxt = r._after_block(ch, ["fake-1", API], 0, {1: "a", 2: "b", 3: "c"})
    assert all(not runner_mod.api_engine.is_api(c["model"]) for c in nxt)

    # _call refuses to invoke api_engine.call when budget is exceeded
    rep = r._call(0, "antigravity", FAKE, API, "prompt", project.folder)
    assert rep.failure == "budget"
    assert api == []

    # Raising the daily cap unpauses the API model immediately
    project.update_settings({"budget_tokens_day": 5000})
    r.refresh_budget()
    assert API not in r.pauses
    picked3, wait3 = r._pick("translate")
    assert picked3 == API and wait3 == 0.0


def test_project_token_budget_blocks_api_and_ignores_cli_usage(project, monkeypatch, api):
    from localie.core import db

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": API,
        "budget_tokens_project": 1000,
    })
    # Huge CLI usage must NOT trigger API budget caps
    db.add_usage(project.conn, "antigravity", "fake-1", calls=10, tokens_in=500000, tokens_out=50000)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    r._pause("fake-1", 300, "quota test")
    assert r._pick("translate")[0] == API

    # Now exceed API project token budget
    db.add_usage(project.conn, "api", API, calls=2, tokens_in=700, tokens_out=400)
    picked, wait = r._pick("translate")
    assert picked is None and wait > 0  # waiting on CLI quota recovery, not calling API
    assert any("Project API token budget reached" in e["text"] for e in r.log_lines)

    # _after_block skips API fallback
    ch = {"items": [1, 2], "model": "fake-1", "tries": 1}
    nxt = r._after_block(ch, ["fake-1", API], 0, {1: "a", 2: "b"})
    assert all(not runner_mod.api_engine.is_api(c["model"]) for c in nxt)


def test_project_cost_budget_blocks_api_and_stops_cleanly_when_only_api(project, monkeypatch, api):
    from localie.core import db

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": API,
        "budget_cost_project": 0.50,
    })
    db.add_usage(project.conn, "api", API, calls=3, tokens_in=1000, tokens_out=500, cost_usd=0.55)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    # Only API model configured (no CLI model to recover): runner stops cleanly
    r.start({"engine": "antigravity", "model": API, "phases": ["translate"], "unit_kind": "rules"})
    wait_done(r)
    assert r.status == "stopped"
    assert "Project API cost budget reached" in r.message
    assert api == []

    # When a CLI model IS configured and available, it still runs normally even with API cost cap reached
    r2 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r2.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "rules", "max_batches": 1})
    wait_done(r2)
    assert api == []
    assert project.conn.execute("SELECT count(*) FROM units WHERE kind='rules' AND status='translated'").fetchone()[0] > 0
