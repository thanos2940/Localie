"""The runner's API fallback: API models are tried only when the CLI models cannot work (refused by the
safety filter, or out of quota), never with "CLI only". The API itself is replaced by a stand-in."""
from __future__ import annotations

import re
import sys
import time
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


def test_api_quota_failure_never_calls_antigravity_quota(project, monkeypatch):
    quota_calls: list[bool] = []
    monkeypatch.setattr(runner_mod, "antigravity_quota", lambda exe: (_ for _ in ()).throw(AssertionError("antigravity_quota called")))
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low")
    monkeypatch.setattr(r, "quota_status", lambda force=False: quota_calls.append(force) or None)

    r._failure(Reply(failure="quota", message="HTTP 429: quota exceeded", wait=45.0), API, 0, "t0001")
    assert quota_calls == []
    assert API in r.pauses and "gemini-3.7-flash-low" not in r.pauses
    assert 40.0 <= r.pauses[API] - time.time() <= 45.0 + runner_mod.QUOTA_MARGIN + 2.0

    # Without a retry hint, falls back to 600s backoff and still never calls quota_status
    r.pauses.clear()
    r.quota_streak.clear()
    r._failure(Reply(failure="quota", message="HTTP 429: quota exceeded", wait=None), API, 0, "t0002")
    assert quota_calls == []
    assert 590.0 <= r.pauses[API] - time.time() <= 605.0


def test_check_quota_skips_api_models(project, monkeypatch):
    project.update_settings({"antigravity_fallbacks": "", "api_fallbacks": API})
    quota_calls: list[bool] = []
    monkeypatch.setattr(runner_mod, "antigravity_quota", lambda exe: (_ for _ in ()).throw(AssertionError("antigravity_quota called")))
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    r.pauses["fake-1"] = time.time() + 3600
    monkeypatch.setattr(r, "quota_status", lambda force=False: quota_calls.append(force) or None)

    r._check_quota("translate")
    assert r._quota_group(API) == (None, [API])
    assert quota_calls == []

