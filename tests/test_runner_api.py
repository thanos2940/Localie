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


def test_cli_only_filters_api_primary_models_and_keeps_cli_fallbacks(project):
    project.update_settings({"cli_only": True, "antigravity_fallbacks": "", "api_fallbacks": API})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})

    # api: in config.model with and without CLI fallback (including whitespace)
    r.config.update(engine="antigravity", model=f"  {API}  ", review_model="", fallback_models=["fake-2", API])
    assert r._models("translate") == ["fake-2"]
    r.config.update(fallback_models=[API])
    assert r._models("translate") == []

    # api: in config.review_model with and without CLI fallback
    r.config.update(model="fake-1", review_model=API, fallback_models=["fake-2"])
    assert r._models("translate") == ["fake-1", "fake-2"]
    assert r._models("review") == ["fake-2"]
    r.config.update(fallback_models=[])
    assert r._models("review") == []

    # api: in <engine>_model setting with and without CLI fallback
    project.update_settings({"antigravity_model": API, "antigravity_fallbacks": "fake-3, " + API})
    r._settings_cache = None
    r.config.update(model="", review_model="", fallback_models=[])
    assert r._models("translate") == ["fake-3"]
    project.update_settings({"antigravity_fallbacks": ""})
    r._settings_cache = None
    assert r._models("translate") == []

    # Empty string main model is preserved as the CLI engine default
    project.update_settings({"antigravity_model": ""})
    r._settings_cache = None
    assert r._models("translate") == [""]

    # When cli_only is False, api: primary model is kept
    project.update_settings({"cli_only": False, "antigravity_model": API})
    r._settings_cache = None
    assert r._models("translate") == [API]


def test_cli_only_start_errors_when_no_usable_models_remain(project, api):
    project.update_settings({"cli_only": True, "antigravity_model": "", "antigravity_fallbacks": "", "api_fallbacks": API})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    info = r.start({"engine": "antigravity", "model": API, "fallback_models": [], "phases": ["translate"]})
    assert info["status"] == "error"
    assert info["enabled"] is False
    assert info["running"] is False
    assert "CLI only" in info["message"]
    assert api == []
    assert not any("Started:" in e["text"] for e in r.log_lines)
    assert any(e["level"] == "error" and "CLI only" in e["text"] for e in r.log_lines)


def test_cli_only_mid_run_finishes_lane_with_error_instead_of_pausing(project, api):
    project.update_settings({"cli_only": True, "antigravity_fallbacks": "", "api_fallbacks": ""})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=API, fallback_models=[], phases=["translate"],
                    auto_guides=False, auto_fonts=False)
    r.status = "running"
    r.enabled = True
    r.stop_event.clear()
    r.draining.clear()
    r._lane(0)
    assert r.status == "error"
    assert r.enabled is False
    assert "CLI only" in r.message
    assert api == []


def test_cli_only_primary_api_model_uses_cli_fallback_without_calling_api(project, api):
    project.update_settings({"cli_only": True, "antigravity_fallbacks": "", "api_fallbacks": API})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": API, "fallback_models": ["fake-1"],
             "phases": ["translate"], "unit_kind": "rules", "max_batches": 1})
    wait_done(r)
    assert api == []
    rows = project.conn.execute("SELECT status FROM units WHERE kind='rules'").fetchall()
    assert rows and any(x["status"] == "translated" for x in rows)
    assert project.conn.execute("SELECT count(*) FROM usage WHERE engine='api'").fetchone()[0] == 0


def test_call_guard_blocks_api_when_cli_only_enabled(project, api):
    project.update_settings({"cli_only": True})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    reply = r._call(0, "antigravity", FAKE, API, "prompt", project.folder)
    assert reply.failure == "error"
    assert "CLI only" in reply.message
    assert api == []
    assert r.session["calls"] == 0
    assert project.conn.execute("SELECT count(*) FROM usage WHERE engine='api'").fetchone()[0] == 0
    assert any(e["level"] == "warn" and API in e["text"] for e in r.log_lines)

