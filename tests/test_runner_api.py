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
from localie.core.prompts import PromptParts
from localie.engines.api import ApiReply
from localie.server import runner as runner_mod
from localie.server.runner import Reply, Runner, usage_summary

from .fake_agy import greekify
from .fixtures import make_english_pak
from .test_runner import wait_done

FAKE = [sys.executable, str(Path(__file__).with_name("fake_agy.py"))]
API = "api:gemini:test-model"


@pytest.fixture(autouse=True)
def _no_host_agy_models(monkeypatch):
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])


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
        assert isinstance(prompt, PromptParts)
        assert prompt.static and prompt.dynamic
        calls.append(model)
        text = prompt.dynamic
        lines = [f"{m.group(1)}| {greekify(m.group(2))}"
                 for m in re.finditer(r"^(\d+)\| (.*)$", text.split("## Lines to", 1)[-1], re.M)]
        return ApiReply(text="\n".join(lines) + "\n", tokens_in=100, cached_tokens=60, tokens_out=50, seconds=0.01)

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
    project.conn.execute(
        "UPDATE units SET source=? WHERE kind='rules' AND source LIKE '%Blinded%'",
        ("The Blinded child waits until the end of the turn.",),
    )
    project.update_settings({"antigravity_fallbacks": "", "api_fallbacks": API})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "rules", "max_batches": 1})
    wait_done(r)
    rows = project.conn.execute("SELECT source, status FROM units WHERE kind='rules'").fetchall()
    assert rows and all(x["status"] == "translated" for x in rows), [dict(x) for x in rows]
    assert api == [API]                           # one API call, only for the isolated sensitive line
    texts = " ".join(e["text"] for e in r.log_lines)
    assert "setting aside 1 line(s)" in texts
    assert "refused line(s) to " + API in texts and "splitting" not in texts
    usage = {
        (row["engine"], row["model"]): (row["calls"], row["saved"])
        for row in project.conn.execute("SELECT engine, model, sum(calls) AS calls, sum(saved) AS saved FROM usage GROUP BY engine, model")
    }
    assert usage[("antigravity", "fake-1")][1] == len(rows) - 1
    assert usage[("api", API)] == (1, 1)
    assert project.conn.execute("SELECT sum(cached_in) FROM usage WHERE engine='api'").fetchone()[0] == 60
    assert usage_summary(project)["week"]["cached_in"] == 60


def _make_batch_project(tmp_path, monkeypatch, strings: list[tuple[str, str]], name: str) -> Project:
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / f"{name}_calls.txt"))
    pak = make_english_pak(tmp_path / f"{name}.pak", strings=strings)
    p = Project.create(name, "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    p.conn.execute("UPDATE units SET kind='dialogue'")
    return p


def test_sensitive_100_line_batch_keeps_clean_lines_on_cli(tmp_path, monkeypatch):
    strings = [(f"h{i:04d}", f"We travel north to camp {i} before nightfall.") for i in range(1, 101)]
    strings[12] = ("h0013", "The Blinded child hid behind the wall.")
    strings[74] = ("h0075", "The Blinded orphan asked for shelter.")
    p = _make_batch_project(tmp_path, monkeypatch, strings, "Sensitive100")
    try:
        api_sizes: list[int] = []

        def fake_api_call(model, prompt, stop=None, timeout=600.0):
            matched = list(re.finditer(r"^(\d+)\| (.*)$", str(prompt).split("## Lines to", 1)[-1], re.M))
            api_sizes.append(len(matched))
            lines = [f"{m.group(1)}| {greekify(m.group(2))}" for m in matched]
            return ApiReply(text="\n".join(lines) + "\n", tokens_in=100, tokens_out=50, seconds=0.01)

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda model: True)
        monkeypatch.setenv("FAKE_MODE", "block_line")
        p.update_settings({"antigravity_fallbacks": "", "api_fallbacks": API})
        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "batch_units": 100, "max_batches": 1})
        wait_done(r)

        rows = p.conn.execute("SELECT status FROM units").fetchall()
        assert len(rows) == 100 and all(x["status"] == "translated" for x in rows)
        assert api_sizes == [2]                   # only the 2 SENSITIVE lines went to the paid API
        usage = {
            (row["engine"], row["model"]): row["saved"]
            for row in p.conn.execute("SELECT engine, model, sum(saved) AS saved FROM usage GROUP BY engine, model")
        }
        assert usage[("antigravity", "fake-1")] == 98
        assert usage[("api", API)] == 2
    finally:
        p.close()


def test_non_sensitive_large_refusal_splits_before_api_fallback(tmp_path, monkeypatch):
    strings = [(f"h{i:04d}", f"We march toward the eastern ridge {i}.") for i in range(1, 51)]
    strings[39] = ("h0040", "A Blinded sentinel watches the stone gate.")
    p = _make_batch_project(tmp_path, monkeypatch, strings, "Split50")
    try:
        api_sizes: list[int] = []

        def fake_api_call(model, prompt, stop=None, timeout=600.0):
            matched = list(re.finditer(r"^(\d+)\| (.*)$", str(prompt).split("## Lines to", 1)[-1], re.M))
            api_sizes.append(len(matched))
            lines = [f"{m.group(1)}| {greekify(m.group(2))}" for m in matched]
            return ApiReply(text="\n".join(lines) + "\n", tokens_in=100, tokens_out=50, seconds=0.01)

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda model: True)
        monkeypatch.setenv("FAKE_MODE", "block_line")
        p.update_settings({"antigravity_fallbacks": "", "api_fallbacks": API})
        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "batch_units": 50, "max_batches": 1})
        wait_done(r)

        rows = p.conn.execute("SELECT status FROM units").fetchall()
        assert len(rows) == 50 and all(x["status"] == "translated" for x in rows)
        assert api_sizes and all(sz <= runner_mod.SMALL_BLOCK for sz in api_sizes)
        usage = {
            (row["engine"], row["model"]): row["saved"]
            for row in p.conn.execute("SELECT engine, model, sum(saved) AS saved FROM usage GROUP BY engine, model")
        }
        assert usage[("api", API)] == sum(api_sizes)
        assert usage[("antigravity", "fake-1")] == 50 - sum(api_sizes)
        assert usage[("antigravity", "fake-1")] > 0
    finally:
        p.close()


def test_after_block_prefers_cli_other_family_before_api_and_splits_large_chunks(project, api):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    project.update_settings({"api_fallbacks": API})
    models = r._models("translate")
    assert models == ["gemini-3.7-flash-low", "claude-sonnet-4-6", API]

    sources = {n: f"Clean line {n}." for n in range(1, 41)}
    sources[7] = "Get that kid out of here!"
    sources[31] = "Save the orphan now!"

    # 1. Large chunk retries once on CLI
    big = {"items": list(range(1, 41)), "model": models[0], "tries": 0}
    assert r._after_block(big, models, 0, sources) == [{**big, "tries": 1}]

    # 2. SENSITIVE isolation runs on CLI before any API fallback
    parts = r._after_block({**big, "tries": 1}, models, 0, sources)
    assert [p["items"] for p in parts] == [[n for n in range(1, 41) if n not in (7, 31)], [7, 31]]
    assert all(p["model"] == "gemini-3.7-flash-low" for p in parts)

    # 3. Small refused chunk tries CLI other-family first, then API fallback
    cli_alt = r._after_block(parts[1], models, 0, sources)
    assert len(cli_alt) == 1 and cli_alt[0]["model"] == "claude-sonnet-4-6"
    api_alt = r._after_block(cli_alt[0], models, 0, sources)
    assert len(api_alt) == 1 and api_alt[0]["model"] == API

    # 4. If API also refuses, splits back on CLI; single refused line with all models tried returns []
    halves = r._after_block(api_alt[0], models, 0, sources)
    assert [h["items"] for h in halves] == [[7], [31]] and halves[0]["model"] == "gemini-3.7-flash-low"
    assert r._after_block(halves[0], models, 0, sources) == []

    # 5. Large chunk without SENSITIVE matches splits on CLI rather than going to API
    clean_sources = {n: f"Plain tactical note {n}." for n in range(1, 41)}
    split = r._after_block({"items": list(range(1, 41)), "model": models[0], "tries": 1}, models, 0, clean_sources)
    assert [len(s["items"]) for s in split] == [20, 20]
    assert all(s["model"] == "gemini-3.7-flash-low" for s in split)


def test_single_line_refusal_without_fallback_marks_blocked(tmp_path, monkeypatch):
    p = _make_batch_project(tmp_path, monkeypatch, [("h0001", "You are Blinded until the end of your turn.")], "BlockedSingle")
    try:
        monkeypatch.setenv("FAKE_MODE", "block_line")
        p.update_settings({"antigravity_fallbacks": "", "api_fallbacks": ""})
        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "max_batches": 1})
        wait_done(r)

        row = p.conn.execute("SELECT status, flags, attempts FROM units").fetchone()
        assert row["status"] == "new"
        assert '"blocked"' in (row["flags"] or "")
        assert row["attempts"] == runner_mod.MAX_ATTEMPTS
    finally:
        p.close()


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


def test_unpriced_api_model_fails_closed_under_usd_budget(project, monkeypatch, api):
    unlisted = "api:openai:custom-unlisted-model-v9"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": unlisted,
        "budget_cost_project": 1.00,
    })

    # Runner with only the unlisted API model makes zero paid calls and stops cleanly with a clear reason
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": unlisted, "phases": ["translate"], "unit_kind": "rules"})
    wait_done(r)
    assert api == []
    assert r.status == "stopped"
    assert unlisted in r.message
    assert "prices.json" in r.message
    assert any(unlisted in e["text"] and "prices.json" in e["text"] for e in r.log_lines)

    # Direct _call() also fails closed with failure='budget'
    rep = r._call(0, "antigravity", FAKE, unlisted, "1| Hello world", project.folder)
    assert rep.failure == "budget"
    assert "prices.json" in rep.message
    assert api == []

    # _after_block() skips the unlisted model when USD budget is active
    ch = {"items": [1, 2], "model": "fake-1", "tries": 1}
    nxt = r._after_block(ch, ["fake-1", unlisted], 0, {1: "a", 2: "b"})
    assert all(c["model"] != unlisted for c in nxt)

    # Priced API model AND CLI models still run normally alongside the unlisted model
    priced = "api:gemini:gemini-2.5-flash"
    project.update_settings({"api_fallbacks": f"{unlisted}, {priced}"})
    r2 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r2.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    r2._pause("fake-1", 300, "quota test")
    picked, wait = r2._pick("translate")
    assert picked == priced and wait == 0.0


def test_unpriced_api_model_allowed_with_token_cap_only_and_tracks_unknown_cost(project, monkeypatch):
    import threading
    from localie.engines.api import ApiReply

    unlisted = "api:openai:custom-unlisted-model-v9"
    calls: list[str] = []

    def fake_call(model, prompt, stop_event):
        calls.append(model)
        return ApiReply(text="1| Γεια", tokens_in=120, tokens_out=80, cost_usd=None, cost_unknown=True, seconds=0.05)

    monkeypatch.setattr(runner_mod.api_engine, "call", fake_call)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": unlisted,
        "budget_cost_project": 0.0,
        "budget_tokens_day": 500,
    })

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=unlisted, fallback_models=[])

    picked, wait = r._pick("translate")
    assert picked == unlisted and wait == 0.0

    rep = r._call(0, "antigravity", FAKE, unlisted, "1| Hello", project.folder)
    assert not rep.failure
    assert len(calls) == 1

    spend = runner_mod.api_spend(project.conn)
    assert spend["project_tokens"] == 200
    assert spend["project_cost"] == 0.0
    assert spend["has_unknown_cost"] is True
    assert spend["unknown_cost_tokens"] == 200
    assert spend["today_has_unknown_cost"] is True

    status = runner_mod.budget_status(project.conn, project.settings)
    assert status["blocked"] is False
    assert status["has_unknown_cost"] is True
    assert status["unknown_cost_tokens"] == 200
    assert status["unpriced_blocked"] is False
    assert status["unpriced_models"] == [unlisted]

    # Once USD budget is enabled, unpriced_blocked flips True
    project.update_settings({"budget_cost_project": 2.0})
    status2 = runner_mod.budget_status(project.conn, project.settings)
    assert status2["unpriced_blocked"] is True
    assert status2["unpriced_models"] == [unlisted]
    assert "prices.json" in status2["unpriced_reason"]


def test_six_lanes_in_flight_reservations_prevent_token_cap_overshoot(project, monkeypatch):
    import threading
    from localie.engines.api import ApiReply

    # Prompt of ~1000 chars -> est_in = 250, est_out = 286, est_tokens = 536 per call.
    # Daily cap = 1200 tokens -> fits at most 2 concurrent calls (2 * 536 = 1072 <= 1200; 3 * 536 = 1608 > 1200).
    prompt = "x" * 1000
    barrier_entered = threading.Event()
    release_calls = threading.Event()
    in_flight_lock = threading.Lock()
    active_count = 0
    max_concurrent = 0
    total_calls = 0

    def slow_api_call(model, p, stop_event):
        nonlocal active_count, max_concurrent, total_calls
        with in_flight_lock:
            active_count += 1
            total_calls += 1
            max_concurrent = max(max_concurrent, active_count)
            if active_count >= 2:
                barrier_entered.set()
        release_calls.wait(timeout=3.0)
        with in_flight_lock:
            active_count -= 1
        return ApiReply(text="1| ok", tokens_in=300, tokens_out=300, cost_usd=0.0005, seconds=0.05)

    monkeypatch.setattr(runner_mod.api_engine, "call", slow_api_call)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": API,
        "budget_tokens_day": 1200,
    })
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=API, fallback_models=[])

    start_barrier = threading.Barrier(6)
    results: list[runner_mod.Reply] = [None] * 6

    def worker(lane: int):
        start_barrier.wait()
        results[lane] = r._call(lane, "antigravity", FAKE, API, prompt, project.folder)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()

    assert barrier_entered.wait(timeout=2.0)
    # Give the other 4 lanes time to hit _reserve_api_budget while 2 calls are in flight
    time.sleep(0.15)
    release_calls.set()
    for t in threads:
        t.join(timeout=5.0)

    assert max_concurrent == 2
    assert total_calls == 2
    budget_blocked = [rep for rep in results if rep.failure == "budget"]
    succeeded = [rep for rep in results if not rep.failure]
    assert len(succeeded) == 2
    assert len(budget_blocked) == 4
    # Reservations must be fully drained
    assert r._in_flight_reservations == {}
    spend = runner_mod.api_spend(project.conn)
    assert spend["today_tokens"] == 1200


def test_six_lanes_in_flight_reservations_prevent_usd_cap_overshoot(project, monkeypatch):
    import threading
    from localie.engines.api import ApiReply

    # claude-opus-4-6: $15/1M in, $75/1M out.
    # Prompt of 4000 chars -> est_in = 1000 ($0.015), est_out = 1143 ($0.085725), est_cost ~= $0.100725.
    # Cap = $0.25 -> fits at most 2 concurrent calls ($0.20145 <= $0.25; 3 calls = $0.302 > $0.25).
    opus = "api:anthropic:claude-opus-4-6"
    prompt = "a" * 4000
    two_in = threading.Event()
    release_calls = threading.Event()
    lock = threading.Lock()
    active = 0
    total_calls = 0

    def slow_api_call(model, p, stop_event):
        nonlocal active, total_calls
        with lock:
            active += 1
            total_calls += 1
            if active >= 2:
                two_in.set()
        release_calls.wait(timeout=3.0)
        with lock:
            active -= 1
        return ApiReply(text="1| ok", tokens_in=1000, tokens_out=1100, cost_usd=0.0975, seconds=0.05)

    monkeypatch.setattr(runner_mod.api_engine, "call", slow_api_call)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": opus,
        "budget_cost_project": 0.25,
    })
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=opus, fallback_models=[])

    start_barrier = threading.Barrier(6)
    results: list[runner_mod.Reply] = [None] * 6

    def worker(lane: int):
        start_barrier.wait()
        results[lane] = r._call(lane, "antigravity", FAKE, opus, prompt, project.folder)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()

    assert two_in.wait(timeout=2.0)
    time.sleep(0.15)
    release_calls.set()
    for t in threads:
        t.join(timeout=5.0)

    assert total_calls == 2
    assert sum(1 for rep in results if rep.failure == "budget") == 4
    assert r._in_flight_reservations == {}
    spend = runner_mod.api_spend(project.conn)
    assert spend["project_cost"] <= 0.25


def test_probe_call_allows_single_lane_below_headroom_and_releases_on_exception(project, monkeypatch):
    import threading
    from localie.core import db
    from localie.engines.api import ApiReply

    # Committed = 900 tokens, cap = 1000 tokens -> headroom = 100 tokens.
    # Prompt of 1000 chars estimates ~536 tokens (> 100 headroom).
    # With 0 calls in flight, exactly ONE probe lane should proceed; the other 5 must be blocked.
    prompt = "x" * 1000
    one_in = threading.Event()
    release_call = threading.Event()
    calls = 0
    lock = threading.Lock()

    def probe_call(model, p, stop_event):
        nonlocal calls
        with lock:
            calls += 1
            one_in.set()
        release_call.wait(timeout=3.0)
        return ApiReply(text="1| ok", tokens_in=50, tokens_out=40, cost_usd=0.0001, seconds=0.05)

    monkeypatch.setattr(runner_mod.api_engine, "call", probe_call)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": API,
        "budget_tokens_day": 1000,
    })
    db.add_usage(project.conn, "api", API, calls=1, tokens_in=600, tokens_out=300, cost_usd=0.001)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=API, fallback_models=[])

    start_barrier = threading.Barrier(6)
    results: list[runner_mod.Reply] = [None] * 6

    def worker(lane: int):
        start_barrier.wait()
        results[lane] = r._call(lane, "antigravity", FAKE, API, prompt, project.folder)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()

    assert one_in.wait(timeout=2.0)
    time.sleep(0.15)
    release_call.set()
    for t in threads:
        t.join(timeout=5.0)

    assert calls == 1
    assert sum(1 for rep in results if not rep.failure) == 1
    assert sum(1 for rep in results if rep.failure == "budget") == 5
    assert r._in_flight_reservations == {}

    # Now verify reservation is always released when api_engine.call raises an exception
    def boom(model, p, stop_event):
        raise RuntimeError("simulated network timeout")

    monkeypatch.setattr(runner_mod.api_engine, "call", boom)
    with pytest.raises(RuntimeError, match="simulated network timeout"):
        r._call(0, "antigravity", FAKE, API, prompt, project.folder)
    assert r._in_flight_reservations == {}

