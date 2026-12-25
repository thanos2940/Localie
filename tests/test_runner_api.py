"""The runner's API fallback: API models are tried only when the CLI models cannot work (refused by the
safety filter, or out of quota), never with "CLI only". The API itself is replaced by a stand-in."""
from __future__ import annotations

import http.server
import json
import re
import sys
import threading
import time
from collections import deque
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

    # 1. Large zero-output chunk WITHOUT SENSITIVE matches routes directly to cross-family CLI fallback
    clean_sources = {n: f"Plain tactical note {n}." for n in range(1, 41)}
    big_clean = {"items": list(range(1, 41)), "model": models[0], "tries": 0}
    routed_clean = r._after_block(big_clean, models, 0, clean_sources)
    assert len(routed_clean) == 1 and routed_clean[0]["model"] == "claude-sonnet-4-6"
    assert "gemini-3.7-flash-low" in routed_clean[0]["tried"]
    #    Without a cross-family CLI fallback, big chunk retries once on CLI rather than going to paid API
    assert r._after_block(big_clean, [models[0], API], 0, clean_sources) == [{**big_clean, "tries": 1, "split_depth": 0}]

    # 2. SENSITIVE match keeps rest on CLI and routes risky directly to CLI other-family
    big = {"items": list(range(1, 41)), "model": models[0], "tries": 0}
    parts = r._after_block(big, models, 0, sources)
    assert [p["items"] for p in parts] == [[n for n in range(1, 41) if n not in (7, 31)], [7, 31]]
    assert parts[0]["model"] == "gemini-3.7-flash-low"
    assert parts[1]["model"] == "claude-sonnet-4-6"
    assert "gemini-3.7-flash-low" in parts[1]["tried"]

    # 3. If CLI other-family also refuses risky, routes to API fallback (len <= SMALL_BLOCK)
    api_alt = r._after_block(parts[1], models, 0, sources)
    assert len(api_alt) == 1 and api_alt[0]["model"] == API

    # 4. If API also refuses, splits without bouncing back to primary refuser; single refused line returns []
    halves = r._after_block(api_alt[0], models, 0, sources)
    assert [h["items"] for h in halves] == [[7], [31]] and halves[0]["model"] == API
    assert set(halves[0]["tried"]) == {"gemini-3.7-flash-low", "claude-sonnet-4-6", API}
    assert r._after_block(halves[0], models, 0, sources) == []

    # 5. Large chunk without SENSITIVE matches splits on CLI rather than going to API after retry
    split = r._after_block({"items": list(range(1, 41)), "model": models[0], "tries": 1}, [models[0], API], 0, clean_sources)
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


def test_http_400_auth_credit_and_402_isolate_failing_api_model(project, monkeypatch):
    queue: deque[tuple[int, dict]] = deque()
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            with lock:
                status, resp_body = queue.popleft()
            payload = json.dumps(resp_body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    monkeypatch.setenv("GEMINI_BASE_URL", base)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", base)
    monkeypatch.setenv("OPENAI_BASE_URL", base)
    monkeypatch.setenv("GEMINI_API_KEY", "k-gem")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k-ant")
    monkeypatch.setenv("OPENAI_API_KEY", "k-oai")

    gem_model = "api:gemini:test-model"
    ant_model = "api:anthropic:claude-sonnet-5-5"
    oai_model = "api:openai:gpt-4o-mini"

    try:
        r = Runner(project.folder, exe_override={"antigravity": FAKE})
        r.config.update(engine="antigravity", model="fake-1")

        queue.append((
            400,
            {
                "error": {
                    "code": 400,
                    "message": "API key not valid. Please pass a valid API key.",
                    "details": [{"reason": "API_KEY_INVALID"}],
                }
            },
        ))
        gem_api_reply = runner_mod.api_engine.call(gem_model, "Translate")
        assert gem_api_reply.failure == "auth"
        r._failure(
            Reply(failure=gem_api_reply.failure, message=gem_api_reply.message, wait=gem_api_reply.wait),
            gem_model,
            0,
            "t0001",
        )
        assert r.status != "error" and not r.stop_event.is_set()
        assert r.consecutive_errors == 0
        assert gem_model in r.pauses and "fake-1" not in r.pauses
        assert any("cannot be used" in e["text"] for e in r.log_lines)

        queue.append((
            400,
            {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "Your credit balance is too low to access the Anthropic API.",
                },
            },
        ))
        ant_api_reply = runner_mod.api_engine.call(ant_model, "Translate")
        assert ant_api_reply.failure == "quota"
        r._failure(
            Reply(failure=ant_api_reply.failure, message=ant_api_reply.message, wait=ant_api_reply.wait),
            ant_model,
            0,
            "t0002",
        )
        assert r.status != "error" and not r.stop_event.is_set()
        assert r.consecutive_errors == 0
        assert ant_model in r.pauses and "fake-1" not in r.pauses
        assert any("Quota reached" in e["text"] for e in r.log_lines)

        queue.append((402, {"error": {"message": "Insufficient credits"}}))
        oai_api_reply = runner_mod.api_engine.call(oai_model, "Translate")
        assert oai_api_reply.failure == "quota"
        r._failure(
            Reply(failure=oai_api_reply.failure, message=oai_api_reply.message, wait=oai_api_reply.wait),
            oai_model,
            0,
            "t0003",
        )
        assert r.status != "error" and not r.stop_event.is_set()
        assert r.consecutive_errors == 0
        assert oai_model in r.pauses and "fake-1" not in r.pauses
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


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
    assert "Blocked unpriced API model" in r.message
    assert any(unlisted in e["text"] and "Blocked unpriced API model" in e["text"] for e in r.log_lines)

    # Direct _call() also fails closed with failure='budget'
    rep = r._call(0, "antigravity", FAKE, unlisted, "1| Hello world", project.folder)
    assert rep.failure == "budget"
    assert "Blocked unpriced API model" in rep.message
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


def test_probe_call_allows_single_lane_below_headroom_and_releases_on_exception(project, monkeypatch):
    from localie.core import db
    from localie.engines.api import ApiReply

    # Committed = 900 tokens, cap = 1000 tokens -> headroom = 100 tokens.
    # Prompt of 1000 chars estimates > 100 tokens headroom.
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
    assert r._reserved_spend()["in_flight"] == 0

    # Now verify reservation is always released when api_engine.call raises an exception
    def boom(model, p, stop_event):
        raise RuntimeError("simulated network timeout")

    monkeypatch.setattr(runner_mod.api_engine, "call", boom)
    with pytest.raises(RuntimeError, match="simulated network timeout"):
        r._call(0, "antigravity", FAKE, API, prompt, project.folder)
    assert r._reserved_spend()["in_flight"] == 0


@pytest.mark.parametrize("mode", ["cli_only", "project_budget"])
def test_multi_phase_waits_for_paused_cli_when_other_phase_has_zero_wait(project, monkeypatch, api, mode):
    from localie.core import db

    if mode == "cli_only":
        project.update_settings({"cli_only": True, "antigravity_fallbacks": "", "api_fallbacks": ""})
    else:
        project.update_settings({
            "cli_only": False,
            "antigravity_fallbacks": "",
            "api_fallbacks": "",
            "budget_cost_project": 0.50,
        })
        db.add_usage(project.conn, "api", API, calls=2, tokens_in=1000, tokens_out=500, cost_usd=0.55)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(
        engine="antigravity",
        model="fake-1",
        review_model=API,
        fallback_models=[],
        phases=["translate", "review"],
        auto_guides=False,
        auto_fonts=False,
    )
    r._pause("fake-1", 120, "quota test")
    r.status = "running"
    r.enabled = True
    r.stop_event.clear()
    r.draining.clear()

    sleeps: list[tuple[float, str]] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append((seconds, r.status))
        r.stop_event.set()

    monkeypatch.setattr(r, "_sleep", fake_sleep)
    r._lane(0)

    assert len(sleeps) == 1
    assert 0 < sleeps[0][0] <= 60
    assert sleeps[0][1] == "waiting"
    assert r.status != "stopped"
    assert api == []


def test_multi_phase_permanent_stop_uses_accurate_message(project, monkeypatch, api):
    from localie.core import db

    # 1. Both phases permanently blocked by project cost cap -> reports budget reason
    project.update_settings({
        "cli_only": False,
        "antigravity_fallbacks": "",
        "api_fallbacks": "",
        "budget_cost_project": 0.50,
    })
    db.add_usage(project.conn, "api", API, calls=2, tokens_in=1000, tokens_out=500, cost_usd=0.55)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(
        engine="antigravity",
        model=API,
        review_model=API,
        fallback_models=[],
        phases=["translate", "review"],
        auto_guides=False,
        auto_fonts=False,
    )
    r.status = "running"
    r.enabled = True
    r.stop_event.clear()
    r.draining.clear()

    sleeps: list[float] = []
    monkeypatch.setattr(r, "_sleep", lambda s: sleeps.append(s))
    r._lane(0)

    assert sleeps == []
    assert r.status == "stopped"
    assert "Project API cost budget reached" in r.message
    assert api == []

    # 2. No budget cap active when all phases return (None, 0.0) -> falls back to _no_models_message
    project.update_settings({"budget_cost_project": 0.0, "cli_only": True})
    r2 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r2.config.update(
        engine="antigravity",
        model="fake-1",
        review_model=API,
        fallback_models=[],
        phases=["translate", "review"],
        auto_guides=False,
        auto_fonts=False,
    )
    r2.status = "running"
    r2.enabled = True
    r2.stop_event.clear()
    r2.draining.clear()

    monkeypatch.setattr(r2, "_pick", lambda phase, **kw: (None, 0.0))
    sleeps2: list[float] = []
    monkeypatch.setattr(r2, "_sleep", lambda s: sleeps2.append(s))
    r2._lane(0)

    assert sleeps2 == []
    assert r2.status == "stopped"
    assert r2.message == r2._no_models_message(project.settings)
    assert "CLI only" in r2.message
    assert "API budget" not in r2.message
    assert api == []


def test_after_block_isolated_risky_routes_to_api_only_within_budget_and_not_cli_only(project, api):
    from localie.core import db

    project.update_settings({"antigravity_fallbacks": "", "api_fallbacks": API, "cli_only": False})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=[])
    models = r._models("translate")
    sources = {n: f"Clean line {n}." for n in range(1, 41)}
    sources[5] = "They discovered a mutilated corpse with a severed head."
    big = {"items": list(range(1, 41)), "model": models[0], "tries": 0}

    # Within budget & cli_only=False: risky chunk routes directly to API fallback
    parts = r._after_block(big, models, 0, sources)
    assert parts[0]["model"] == "gemini-3.7-flash-low"
    assert parts[1]["model"] == API and parts[1]["items"] == [5]
    assert "gemini-3.7-flash-low" in parts[1]["tried"]

    # Daily budget exceeded: risky chunk must NOT route to API
    project.update_settings({"budget_tokens_day": 100})
    db.add_usage(project.conn, "api", API, calls=1, tokens_in=150, tokens_out=50)
    r._settings_cache = None
    parts_over_budget = r._after_block(big, models, 0, sources)
    assert parts_over_budget[1]["model"] == "gemini-3.7-flash-low"

    # cli_only=True: even if API appears in models list, risky chunk must NOT route to API
    project.update_settings({"budget_tokens_day": 0, "cli_only": True})
    r._settings_cache = None
    parts_cli_only = r._after_block(big, ["gemini-3.7-flash-low", API], 0, sources)
    assert parts_cli_only[1]["model"] == "gemini-3.7-flash-low"


def test_salvage_partial_api_blocked_reply(tmp_path, monkeypatch):
    strings = [(f"h{i:04d}", f"We walk down the dark corridor {i}.") for i in range(1, 6)]
    strings[2] = ("h0003", "He tried to commit suicide in the basement.")
    p = _make_batch_project(tmp_path, monkeypatch, strings, "ApiSalvage")
    try:
        from localie.core import tasks as core_tasks

        api_calls: list[tuple[str, list[int]]] = []

        def fake_api_call(model, prompt, stop=None, timeout=600.0):
            matched = [int(m.group(1)) for m in re.finditer(r"^(\d+)\| ", prompt.dynamic, re.M)]
            api_calls.append((model, matched))
            if model == "api:openai:primary" and len(api_calls) == 1:
                # Streamed 1 and 2 cleanly, aborted mid-line on 3 with content_filter
                return ApiReply(
                    text="1| Πρώτη γραμμή\n2| Δεύτερη γραμμή\n3| Κομμέν",
                    tokens_in=120,
                    tokens_out=30,
                    failure="blocked",
                    message="content_filter",
                )
            lines = [f"{n}| Μετάφραση {n}" for n in matched]
            return ApiReply(text="\n".join(lines) + "\n", tokens_in=60, tokens_out=20)

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda model: True)
        p.update_settings({"antigravity_fallbacks": "", "api_fallbacks": "api:anthropic:fallback"})
        info = core_tasks.claim(p, kind="translate", agent="test", max_units=5, commands=False)
        task = p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.lanes[0] = {}
        r.config.update(engine="antigravity", model="api:openai:primary", fallback_models=[])
        r._batch(p, 0, task, "translate", "api:openai:primary")

        # Line 1 & 2 salvaged; remaining [3, 4, 5] isolated into clean [4, 5] on primary and risky [3] on anthropic fallback
        assert api_calls[0] == ("api:openai:primary", [1, 2, 3, 4, 5])
        assert ("api:openai:primary", [4, 5]) in api_calls
        assert ("api:anthropic:fallback", [3]) in api_calls
        rows = p.conn.execute("SELECT status, target FROM units ORDER BY uid").fetchall()
        assert len(rows) == 5 and all(row["status"] == "translated" for row in rows)
        assert rows[0]["target"] == "Πρώτη γραμμή"
        assert rows[1]["target"] == "Δεύτερη γραμμή"
        assert rows[2]["target"] == "Μετάφραση 3"
    finally:
        p.close()
def test_after_block_skips_budget_blocked_api_primary_during_bisection_and_retries(project, api):
    from localie.core import db

    project.update_settings({"antigravity_fallbacks": "", "api_fallbacks": API, "budget_tokens_day": 500})
    db.add_usage(project.conn, "api", API, calls=1, tokens_in=350, tokens_out=200, cost_usd=0.01)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=API, fallback_models=["fake-1"])
    models = [API, "fake-1"]
    sources = {n: f"Plain tactical note {n}." for n in range(1, 41)}
    sources[7] = "Get that kid out of here!"

    # Bisection skips budget-blocked API models[0] and routes to usable CLI fallback
    ch = {"items": [1, 2, 3, 4], "model": "fake-1", "tries": 1, "isolated": True}
    halves = r._after_block(ch, models, 0, sources)
    assert [h["items"] for h in halves] == [[1, 2], [3, 4]]
    assert all(h["model"] == "fake-1" for h in halves)
    assert all("fake-1" in h["tried"] for h in halves)

    # Retry and sensitive-split also replace budget-blocked API ch["model"] with usable CLI model
    big = {"items": list(range(1, 41)), "model": API, "tries": 0}
    retried = r._after_block(big, models, 0, sources)
    assert len(retried) == 2 and all(c["model"] == "fake-1" and c["tries"] == 1 for c in retried)
    parts = r._after_block({**big, "tries": 1}, models, 0, sources)
    assert len(parts) == 2 and all(p["model"] == "fake-1" for p in parts)


def test_after_block_respects_live_cli_only_with_stale_models_list(project, api):
    project.update_settings({"antigravity_fallbacks": "", "api_fallbacks": API, "cli_only": False})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    stale_models = r._models("translate")
    assert stale_models == ["fake-1", API]

    # Toggle cli_only on after stale_models was captured
    project.update_settings({"cli_only": True})
    r._settings_cache = None

    sources = {n: f"Plain tactical note {n}." for n in range(1, 41)}
    sources[7] = "Get that kid out of here!"

    # Small refused chunk must not fall back to API; it must bisect on CLI instead
    small = {"items": [1, 2, 3, 4], "model": "fake-1", "tries": 1, "isolated": True}
    nxt = r._after_block(small, stale_models, 0, sources)
    assert [h["items"] for h in nxt] == [[1, 2], [3, 4]]
    assert all(h["model"] == "fake-1" for h in nxt)

    # Even if API was models[0] and ch["model"], retry, sensitive-split, and bisection move to CLI
    api_first = [API, "fake-1"]
    big = {"items": list(range(1, 41)), "model": API, "tries": 0}
    retried = r._after_block(big, api_first, 0, sources)
    assert len(retried) == 2 and all(c["model"] == "fake-1" for c in retried)
    parts = r._after_block({**big, "tries": 1}, api_first, 0, sources)
    assert len(parts) == 2 and all(p["model"] == "fake-1" for p in parts)
    halves = r._after_block({"items": [1, 2, 3, 4], "model": "fake-1", "tries": 1, "isolated": True}, api_first, 0, sources)
    assert [h["items"] for h in halves] == [[1, 2], [3, 4]]
    assert all(h["model"] == "fake-1" for h in halves)
    assert all("fake-1" in h["tried"] for h in halves)


def test_batch_mid_batch_cli_only_toggle_refreshes_models_and_isolates_refusal(project, monkeypatch, api):
    from localie.core import tasks

    project.update_settings({"antigravity_fallbacks": "", "api_fallbacks": API, "cli_only": False})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[], phases=["translate"])
    r.lanes[0] = {}

    task = tasks.claim(project, kind="translate", unit_kind="rules")
    assert task is not None

    called_models: list[str] = []
    toggled = {"done": False}
    orig_call = r._call

    def fake_call(lane, engine, exe, model, prompt, folder):
        called_models.append(model)
        if runner_mod.api_engine.is_api(model):
            return orig_call(lane, engine, exe, model, prompt, folder)
        if not toggled["done"]:
            toggled["done"] = True
            project.update_settings({"cli_only": True})
            r._settings_cache = None
        text = str(prompt).split("## Lines to", 1)[-1]
        matched = list(re.finditer(r"^(\d+)\| (.*)$", text, re.M))
        if any("Blinded" in m.group(2) for m in matched):
            return Reply(failure="blocked", message="safety filter refusal")
        lines = [f"{m.group(1)}| {greekify(m.group(2))}" for m in matched]
        return Reply(text="\n".join(lines) + "\n", tokens_in=50, tokens_out=25, seconds=0.01)

    monkeypatch.setattr(r, "_call", fake_call)
    r._batch(project, 0, task, "translate", "fake-1")

    assert api == []
    assert called_models and all(not runner_mod.api_engine.is_api(m) for m in called_models)
    assert not any("Blocked API model" in e["text"] for e in r.log_lines)
    rows = {x["source"]: x for x in project.conn.execute("SELECT source, status, flags FROM units WHERE kind='rules'")}
    bad = next(s for s in rows if "Blinded" in s)
    assert rows[bad]["status"] == "new" and '"blocked"' in (rows[bad]["flags"] or "")
    assert all(x["status"] == "translated" for s, x in rows.items() if s != bad)
def _translate_api_reply(prompt, *, tokens_in=300, tokens_out=200, cost_usd=0.05):
    text = prompt.dynamic if isinstance(prompt, PromptParts) else str(prompt)
    lines = [f"{m.group(1)}| {greekify(m.group(2))}"
             for m in re.finditer(r"^(\d+)\| (.*)$", text.split("## Lines to", 1)[-1], re.M)]
    return ApiReply(
        text="\n".join(lines) + "\n",
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost_usd,
        seconds=0.01,
    )


@pytest.mark.parametrize("lanes", [4, 6])
@pytest.mark.parametrize(
    "cap_settings,expect_waiting",
    [
        ({"budget_cost_project": 0.05}, False),
        ({"budget_tokens_project": 500}, False),
        ({"budget_tokens_day": 500}, True),
    ],
)
def test_concurrent_lanes_barrier_stops_after_one_api_call_at_cap(
    tmp_path, monkeypatch, lanes, cap_settings, expect_waiting
):
    model = "api:anthropic:claude-opus-4-6"
    strings = [(f"h{i:04d}", f"Concurrent budget line {i} heading north.") for i in range(1, lanes * 4 + 1)]
    p = _make_batch_project(tmp_path, monkeypatch, strings, f"Cap_{lanes}_{next(iter(cap_settings))}")
    try:
        p.update_settings({"antigravity_fallbacks": "", "api_fallbacks": model, **cap_settings})
        call_count = 0
        call_lock = threading.Lock()
        barrier = threading.Barrier(lanes, timeout=5.0)
        barrier_done = threading.Event()

        def fake_api_call(m, prompt, stop=None, timeout=600.0):
            nonlocal call_count
            with call_lock:
                call_count += 1
            time.sleep(0.05)
            return _translate_api_reply(prompt, tokens_in=300, tokens_out=200, cost_usd=0.05)

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        orig_call = r._call

        def synchronized_call(lane, engine, exe, m, prompt, folder):
            if not barrier_done.is_set():
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
                barrier_done.set()
            return orig_call(lane, engine, exe, m, prompt, folder)

        monkeypatch.setattr(r, "_call", synchronized_call)
        r.start({
            "engine": "antigravity",
            "model": model,
            "phases": ["translate"],
            "lanes": lanes,
            "batch_units": 2,
            "auto_guides": False,
            "auto_fonts": False,
        })

        if expect_waiting:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and r.status != "waiting":
                time.sleep(0.05)
            assert r.status == "waiting"
            assert model in r.pauses
            r.stop(now=True)
            wait_done(r)
        else:
            wait_done(r, timeout=10.0)
            assert r.status == "stopped"

        assert call_count == 1
        assert r._reserved_spend()["in_flight"] == 0
        summary = usage_summary(p)
        assert summary["api"]["project_tokens"] == 500
        assert summary["api"]["project_cost"] == pytest.approx(0.05, abs=1e-6)
    finally:
        p.close()


def test_generous_caps_preserve_parallel_multi_lane_api_execution(tmp_path, monkeypatch):
    lanes = 4
    model = "api:gemini:gemini-2.5-flash"
    strings = [(f"h{i:04d}", f"Parallel line {i} for generous cap run.") for i in range(1, lanes * 2 + 1)]
    p = _make_batch_project(tmp_path, monkeypatch, strings, "GenerousParallel")
    try:
        p.update_settings({
            "antigravity_fallbacks": "",
            "api_fallbacks": model,
            "budget_tokens_day": 500_000,
            "budget_tokens_project": 500_000,
            "budget_cost_project": 50.0,
        })
        in_call_barrier = threading.Barrier(lanes, timeout=5.0)
        max_concurrent = 0
        active = 0
        lock = threading.Lock()
        barrier_passed = False

        def fake_api_call(m, prompt, stop=None, timeout=600.0):
            nonlocal active, max_concurrent, barrier_passed
            with lock:
                active += 1
                max_concurrent = max(max_concurrent, active)
            try:
                if not barrier_passed:
                    in_call_barrier.wait()
                    barrier_passed = True
                return _translate_api_reply(prompt, tokens_in=100, tokens_out=50, cost_usd=0.0001)
            finally:
                with lock:
                    active -= 1

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.start({
            "engine": "antigravity",
            "model": model,
            "phases": ["translate"],
            "lanes": lanes,
            "batch_units": 2,
            "auto_guides": False,
            "auto_fonts": False,
        })
        wait_done(r, timeout=10.0)
        assert r.status == "done"
        assert barrier_passed is True
        assert max_concurrent == lanes
        assert r._reserved_spend()["in_flight"] == 0
    finally:
        p.close()


def test_failed_and_under_estimate_api_calls_release_reservations_for_waiting_lanes(tmp_path, monkeypatch):
    model = "api:gemini:gemini-2.5-flash"
    strings = [(f"h{i:04d}", f"Release headroom line {i}.") for i in range(1, 7)]
    p = _make_batch_project(tmp_path, monkeypatch, strings, "ReleaseHeadroom")
    try:
        p.update_settings({
            "antigravity_fallbacks": "",
            "api_fallbacks": model,
            "budget_tokens_project": 500,
        })
        first_entered = threading.Event()
        release_first = threading.Event()
        calls: list[int] = []
        call_lock = threading.Lock()

        def fake_api_call(m, prompt, stop=None, timeout=600.0):
            with call_lock:
                idx = len(calls) + 1
                calls.append(idx)
            if idx == 1:
                first_entered.set()
                release_first.wait(timeout=5.0)
                # Network failure: 0 tokens committed; reservation must release cleanly
                return ApiReply(failure="error", message="transient network error", tokens_in=0, tokens_out=0, seconds=0.01)
            if idx == 2:
                # Under-estimate usage: only 150 tokens committed (< 500 cap)
                return _translate_api_reply(prompt, tokens_in=100, tokens_out=50, cost_usd=0.0001)
            return _translate_api_reply(prompt, tokens_in=200, tokens_out=150, cost_usd=0.0002)

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.start({
            "engine": "antigravity",
            "model": model,
            "phases": ["translate"],
            "lanes": 2,
            "batch_units": 2,
            "auto_guides": False,
            "auto_fonts": False,
        })

        assert first_entered.wait(timeout=5.0)
        # While call 1 is in flight, reservation saturates the 500-token cap without pausing the model
        assert r._reserved_spend()["in_flight"] == 1
        assert model not in r.pauses
        assert model not in r._budget_paused
        # Committed spend in budget_status remains 0 (no double-counting of estimates)
        assert runner_mod.budget_status(p.conn, p.settings)["spend"]["project_tokens"] == 0

        release_first.set()
        wait_done(r, timeout=15.0)

        assert len(calls) >= 3
        assert r._reserved_spend()["in_flight"] == 0
        # All 6 lines translated using remaining headroom after failure + under-estimate call
        translated = p.conn.execute("SELECT count(*) FROM units WHERE status='translated'").fetchone()[0]
        assert translated >= 4
    finally:
        p.close()


def test_unlisted_api_model_serializes_when_project_cost_cap_active(tmp_path, monkeypatch):
    lanes = 4
    model = "api:gemini:unlisted-custom-model"
    assert runner_mod.api_engine.price_for("gemini", "unlisted-custom-model") is None
    strings = [(f"h{i:04d}", f"Unlisted model line {i}.") for i in range(1, lanes * 4 + 1)]
    p = _make_batch_project(tmp_path, monkeypatch, strings, "UnlistedCostCap")
    try:
        p.update_settings({
            "antigravity_fallbacks": "",
            "api_fallbacks": model,
            "budget_cost_project": 0.05,
        })
        barrier = threading.Barrier(lanes, timeout=5.0)
        barrier_done = threading.Event()
        active = 0
        max_active = 0
        calls = 0
        lock = threading.Lock()

        def fake_api_call(m, prompt, stop=None, timeout=600.0):
            nonlocal active, max_active, calls
            with lock:
                active += 1
                max_active = max(max_active, active)
                calls += 1
            try:
                time.sleep(0.05)
                return _translate_api_reply(prompt, tokens_in=100, tokens_out=50, cost_usd=0.05)
            finally:
                with lock:
                    active -= 1

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        orig_call = r._call

        def synchronized_call(lane, engine, exe, m, prompt, folder):
            if not barrier_done.is_set():
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
                barrier_done.set()
            return orig_call(lane, engine, exe, m, prompt, folder)

        monkeypatch.setattr(r, "_call", synchronized_call)
        r.start({
            "engine": "antigravity",
            "model": model,
            "phases": ["translate"],
            "lanes": lanes,
            "batch_units": 2,
            "auto_guides": False,
            "auto_fonts": False,
        })
        wait_done(r, timeout=10.0)
        assert r.status == "stopped"
        assert "Blocked unpriced API model" in r.message
        assert max_active == 0
        assert calls == 0
        assert usage_summary(p)["api"]["project_cost"] == pytest.approx(0.0, abs=1e-6)
    finally:
        p.close()


def test_reservation_saturation_in_pick_after_block_refresh_and_start_reset(project, monkeypatch, api):
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": API,
        "budget_tokens_project": 500,
    })
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    r._pause("fake-1", 300, "quota test")

    # Reserve headroom directly to simulate an active in-flight API call saturating the cap
    call_id, reason, saturated = r._reserve_api_budget(API, "prompt")
    assert call_id is not None and reason == "" and saturated is False

    # _pick sees saturation -> returns short retry wait, does NOT pause API model
    picked, wait = r._pick("translate")
    assert picked is None and 0 < wait <= 1.0
    assert API not in r.pauses
    assert API not in r._budget_paused

    # _after_block skips API fallback while reservations saturate the cap
    ch = {"items": [1, 2], "model": "fake-1", "tries": 1}
    nxt = r._after_block(ch, ["fake-1", API], 0, {1: "a", 2: "b"})
    assert all(not runner_mod.api_engine.is_api(c["model"]) for c in nxt)

    # Raising cap + refresh_budget wakes waiting lanes and allows new reservations immediately
    woken = threading.Event()
    orig_wake = r._wake

    def track_wake():
        woken.set()
        orig_wake()

    monkeypatch.setattr(r, "_wake", track_wake)
    project.update_settings({"budget_tokens_project": 5000})
    r.refresh_budget()
    assert woken.is_set()
    picked2, wait2 = r._pick("translate")
    assert picked2 == API and wait2 == 0.0

    # Runner.start resets stale in-memory reservations cleanly
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "rules", "max_batches": 1})
    wait_done(r)
    assert r._reserved_spend()["in_flight"] == 0
def test_unpriced_model_blocked_when_usd_cap_active(project, monkeypatch, api):
    unpriced = "api:openai:deepseek-chat"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": unpriced,
        "budget_cost_project": 0.50,
    })
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[])

    # Direct _call must fail closed before invoking api_engine.call
    rep = r._call(0, "antigravity", FAKE, unpriced, "prompt", project.folder)
    assert rep.failure == "budget"
    assert "deepseek-chat" in rep.message
    assert "Settings" in rep.message
    assert api == []
    assert any("Blocked unpriced API model" in e["text"] for e in r.log_lines)
    assert project.conn.execute("SELECT count(*) FROM usage WHERE engine='api'").fetchone()[0] == 0

    # CLI model remains unaffected
    picked, wait = r._pick("translate")
    assert picked == "fake-1" and wait == 0.0

    # _after_block must skip unpriced API fallback while USD cap is active
    ch = {"items": [1, 2], "model": "fake-1", "tries": 1}
    nxt = r._after_block(ch, ["fake-1", unpriced], 0, {1: "a", 2: "b"})
    assert all(not runner_mod.api_engine.is_api(c["model"]) for c in nxt)

    # Full runner with only an unpriced API model stops cleanly without calling HTTP
    r2 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r2.start({"engine": "antigravity", "model": unpriced, "phases": ["translate"], "unit_kind": "rules"})
    wait_done(r2)
    assert r2.status == "stopped"
    assert "Blocked unpriced API model" in r2.message
    assert api == []


def test_prefixed_api_model_tracks_real_cost_and_hits_usd_cap(project, monkeypatch):
    prefixed = "api:gemini:models/gemini-2.5-flash"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": prefixed,
        "budget_cost_project": 0.50,
    })

    calls: list[str] = []

    def fake_call(model, prompt, stop=None, timeout=600.0):
        calls.append(model)
        provider, model_name = runner_mod.api_engine.parse(model)
        cost = runner_mod.api_engine.calculate_cost(provider, model_name, 1_000_000, 700_000, 0)
        assert cost is not None and cost > 0.50
        return ApiReply(
            text="1| Γειά\n",
            tokens_in=1_000_000,
            cached_in=0,
            tokens_out=700_000,
            cost_usd=cost,
            cost_unknown=False,
            seconds=0.01,
        )

    monkeypatch.setattr(runner_mod.api_engine, "call", fake_call)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda model: True)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=prefixed, fallback_models=[])

    # First call succeeds and records real USD cost > $0.50
    rep1 = r._call(0, "antigravity", FAKE, prefixed, "prompt", project.folder)
    assert rep1.failure == ""
    assert len(calls) == 1

    # Second call is blocked by budget_cost_project
    rep2 = r._call(0, "antigravity", FAKE, prefixed, "prompt", project.folder)
    assert rep2.failure == "budget"
    assert "Project API cost budget reached" in rep2.message
    assert len(calls) == 1

    summary = usage_summary(project)
    assert summary["budget"]["blocked"] is True
    assert summary["budget"]["has_unknown_cost"] is False
    assert summary["api"]["project_unpriced_tokens"] == 0
    assert summary["api"]["project_cost"] >= 0.50
    row = next(x for x in summary["today"] if x["model"] == prefixed)
    assert row["cost_unknown"] is False


def test_unpriced_api_call_without_usd_cap_tracks_unpriced_tokens_and_flags_unknown_cost(project, monkeypatch):
    unpriced = "api:openai:deepseek-chat"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": unpriced,
        "budget_cost_project": 0.0,
    })

    calls: list[str] = []

    def fake_call(model, prompt, stop=None, timeout=600.0):
        calls.append(model)
        return ApiReply(
            text="1| Γειά\n",
            tokens_in=400,
            cached_in=100,
            tokens_out=200,
            cost_usd=None,
            cost_unknown=True,
            seconds=0.01,
        )

    monkeypatch.setattr(runner_mod.api_engine, "call", fake_call)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda model: True)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=unpriced, fallback_models=[])

    # With budget_cost_project == 0, unpriced model is allowed and unpriced_tokens are persisted
    rep = r._call(0, "antigravity", FAKE, unpriced, "prompt", project.folder)
    assert rep.failure == ""
    assert calls == [unpriced]

    status_uncapped = runner_mod.budget_status(project.conn, project.settings)
    assert status_uncapped["blocked"] is False
    assert status_uncapped["has_unknown_cost"] is True
    assert status_uncapped["spend"]["today_unpriced_tokens"] == 700
    assert status_uncapped["spend"]["project_unpriced_tokens"] == 700
    assert status_uncapped["spend"]["project_cost"] == 0.0

    summary = usage_summary(project)
    assert summary["budget"]["has_unknown_cost"] is True
    assert summary["api"]["project_unpriced_tokens"] == 700
    assert summary["today"][0]["cost_unknown"] is True

    # Enabling budget_cost_project later fails closed because unpriced tokens were recorded
    project.update_settings({"budget_cost_project": 0.50})
    status_capped = runner_mod.budget_status(project.conn, project.settings)
    assert status_capped["blocked"] is True
    assert status_capped["scope"] == "project"
    assert status_capped["has_unknown_cost"] is True
    assert "cannot be verified" in status_capped["reason"]


def test_is_model_eligible_evaluates_all_policy_rules(project, monkeypatch):
    from localie.core import db

    unpriced = "api:openai:deepseek-chat"
    priced = "api:gemini:gemini-2.5-flash"
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    # Baseline eligible
    assert r._is_model_eligible("fake-1").eligible is True
    assert r._is_model_eligible(priced).eligible is True

    # Pause state
    r.pauses["fake-1"] = time.time() + 120
    elig_paused = r._is_model_eligible("fake-1")
    assert not elig_paused and elig_paused.reason == "paused" and elig_paused.wait > 0
    r.pauses.pop("fake-1", None)

    # cli_only blocks API but keeps CLI
    project.update_settings({"cli_only": True})
    r._settings_cache = None
    elig_cli = r._is_model_eligible(priced)
    assert not elig_cli and elig_cli.reason == "cli_only"
    assert r._is_model_eligible("fake-1").eligible is True

    # Unpriced API cap when budget_cost_project > 0
    project.update_settings({"cli_only": False, "budget_cost_project": 1.00})
    r._settings_cache = None
    elig_unpriced = r._is_model_eligible(unpriced)
    assert not elig_unpriced and elig_unpriced.reason == "unpriced"
    assert r._is_model_eligible(priced).eligible is True

    # API provider availability
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: False)
    elig_unavail = r._is_model_eligible(priced)
    assert not elig_unavail and elig_unavail.reason == "unavailable"
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    # Reservation saturation
    project.update_settings({"budget_cost_project": 0.0, "budget_tokens_project": 500})
    r._settings_cache = None
    call_id, _, _ = r._reserve_api_budget(priced, "prompt")
    assert call_id is not None
    elig_sat = r._is_model_eligible(priced)
    assert not elig_sat and elig_sat.reason == "saturated" and elig_sat.wait == runner_mod.API_RESERVATION_WAIT
    r._release_api_reservation(call_id)

    # Committed budget block (daily scope reports wait until midnight)
    project.update_settings({"budget_tokens_project": 0, "budget_tokens_day": 100})
    db.add_usage(project.conn, "api", priced, calls=1, tokens_in=150, tokens_out=50)
    r._settings_cache = None
    elig_budget = r._is_model_eligible(priced)
    assert not elig_budget and elig_budget.reason == "budget" and elig_budget.wait > 0


def test_after_block_skips_unpriced_api_cap_on_retry_isolation_and_defers_when_only_unpriced(project, api):
    unpriced = "api:openai:deepseek-chat"
    priced = "api:gemini:gemini-2.5-flash"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": f"{unpriced}, {priced}",
        "budget_cost_project": 0.50,
    })
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=unpriced, fallback_models=[])

    clean_sources = {n: f"Plain tactical note {n}." for n in range(1, 41)}
    mixed_sources = dict(clean_sources)
    mixed_sources[7] = "Get that kid out of here!"

    # Retry skips unpriced ch["model"] and routes to priced API model
    big_clean = {"items": list(range(1, 41)), "model": unpriced, "tries": 0}
    retried = r._after_block(big_clean, [unpriced, priced], 0, clean_sources)
    assert retried.action == "chunks"
    assert len(retried) == 1 and retried[0]["model"] == priced

    # SENSITIVE isolation routes BOTH rest and risky away from unpriced API model
    big_mixed = {"items": list(range(1, 41)), "model": unpriced, "tries": 0}
    parts = r._after_block(big_mixed, [unpriced, priced], 0, mixed_sources)
    assert parts.action == "chunks"
    assert len(parts) == 2
    assert all(p["model"] == priced for p in parts)

    # When ONLY the unpriced API model is configured, _after_block defers instead of falling back to ch["model"]
    deferred = r._after_block(big_mixed, [unpriced], 0, mixed_sources)
    assert deferred.action == "deferred"
    assert deferred.deferred is True
    assert deferred.chunks == []
    assert "unpriced" in deferred.reason
    assert deferred != []


def test_run_batch_defers_on_mid_batch_cli_only_toggle_with_only_api_model(tmp_path, monkeypatch):
    from localie.core import tasks as core_tasks

    strings = [(f"h{i:04d}", f"We walk down the corridor {i}.") for i in range(1, 5)]
    p = _make_batch_project(tmp_path, monkeypatch, strings, "CliOnlyDefer")
    try:
        p.update_settings({"antigravity_fallbacks": "", "api_fallbacks": "", "cli_only": False})
        info = core_tasks.claim(p, kind="translate", agent="test", max_units=4, commands=False)
        task = p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
        folder = Path(task["path"])

        api_calls: list[str] = []

        def fake_api_call(model, prompt, stop=None, timeout=600.0):
            api_calls.append(model)
            # User enables cli_only mid-batch while API call is in flight
            p.update_settings({"cli_only": True})
            r._settings_cache = None
            return ApiReply(
                text="1| Πρώτη γραμμή\n2| Κομμέν",
                tokens_in=100,
                tokens_out=25,
                failure="blocked",
                message="content_filter",
            )

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda model: True)

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.lanes[0] = {}
        r.config.update(engine="antigravity", model=API, fallback_models=[])
        r.recovering[API] = 0

        r._batch(p, 0, task, "translate", API)

        # No follow-up call to the forbidden API model, no consecutive_errors increment
        assert api_calls == [API]
        assert r.consecutive_errors == 0
        assert r.recovering.get(API) is None
        assert not any("Blocked API model" in e["text"] for e in r.log_lines)
        assert any("deferring" in e["text"] and "cli_only" in e["text"] for e in r.log_lines)
        # Task stays open with salvaged line 1 preserved on disk and zero blocked lines
        row = p.conn.execute("SELECT status FROM tasks WHERE id=?", (info["id"],)).fetchone()
        assert row["status"] == "open"
        work_entries, _ = core_tasks.parse_work((folder / core_tasks.WORK).read_text(encoding="utf-8"))
        assert work_entries[1]["text"] == "Πρώτη γραμμή"
        assert p.conn.execute("SELECT count(*) FROM units WHERE flags LIKE '%blocked%'").fetchone()[0] == 0
    finally:
        p.close()


def test_runner_forwards_phase_and_api_reasoning_settings(project, monkeypatch):
    assert project.settings["api_thinking_budget"] == ""
    assert project.settings["api_reasoning_effort"] == ""

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": "api:gemini:gemini-2.5-flash",
        "api_thinking_budget": "256",
        "api_reasoning_effort": "medium",
    })
    assert project.settings["api_thinking_budget"] == "256"
    assert project.settings["api_reasoning_effort"] == "medium"

    seen: list[dict] = []

    def fake_api_call(model, prompt, stop=None, timeout=600.0, *, phase="", thinking_budget=None, reasoning_effort=None):
        seen.append({
            "model": model,
            "phase": phase,
            "thinking_budget": thinking_budget,
            "reasoning_effort": reasoning_effort,
        })
        lines = [int(m.group(1)) for m in re.finditer(r"^(\d+)\| ", str(prompt).split("## Lines to", 1)[-1], re.M)]
        body = "\n".join(f"{n}| Μετάφραση {n}" for n in lines) + "\n"
        return ApiReply(text=body or "1| Γειά\n", tokens_in=50, tokens_out=20, seconds=0.01)

    monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda model: True)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="api:gemini:gemini-2.5-flash", fallback_models=[])
    r.lanes[0] = {}

    # _batch forwards phase="translate" into _call and api_engine.call
    task = runner_mod.tasks.claim(project, "translate", max_units=2)
    assert task is not None
    r._batch(project, 0, task, "translate", "api:gemini:gemini-2.5-flash")
    assert seen and seen[-1] == {
        "model": "api:gemini:gemini-2.5-flash",
        "phase": "translate",
        "thinking_budget": "256",
        "reasoning_effort": "medium",
    }

    # Direct _call forwards review phase and project settings
    rep = r._call(0, "antigravity", FAKE, "api:gemini:gemini-2.5-flash", "prompt", project.folder, phase="review")
    assert rep.failure == ""
    assert seen[-1] == {
        "model": "api:gemini:gemini-2.5-flash",
        "phase": "review",
        "thinking_budget": "256",
        "reasoning_effort": "medium",
    }

    # Empty settings reset cleanly and forward None overrides
    project.update_settings({"api_thinking_budget": "", "api_reasoning_effort": ""})
    r._call(0, "antigravity", FAKE, "api:openai:gpt-5", "prompt", project.folder, phase="translate")
    assert seen[-1] == {
        "model": "api:openai:gpt-5",
        "phase": "translate",
        "thinking_budget": None,
        "reasoning_effort": None,
    }


def test_parse_reply_truncated_drops_trailing_line_and_incomplete_term():
    from localie.core import tasks as core_tasks

    updates, terms = core_tasks.parse_reply(
        "1| Ο ιππότης σηκώνει το σπαθί.\n2| Ο ιππότης τραβάει το σπα",
        allowed={1, 2},
        truncated=True,
    )
    assert updates == {1: {"text": "Ο ιππότης σηκώνει το σπαθί."}}
    assert terms == []

    # Single-line truncated reply yields nothing
    updates_one, terms_one = core_tasks.parse_reply("1| Ο ιππότης τραβάει το σπα", allowed={1}, truncated=True)
    assert updates_one == {}
    assert terms_one == []

    # Truncated mid-glossary-term drops the trailing term and preserves complete lines and earlier terms
    updates_term, terms_term = core_tasks.parse_reply(
        "1| Γραμμή ένα.\n2| Γραμμή δύο.\n+ Sword | Σπαθί | item | n | A blade\n+ Shield | Ασπ",
        allowed={1, 2},
        truncated=True,
    )
    assert updates_term == {1: {"text": "Γραμμή ένα."}, 2: {"text": "Γραμμή δύο."}}
    assert terms_term == [{"term": "Sword", "translation": "Σπαθί", "type": "item", "gender": "n", "note": "A blade"}]


def test_runner_batch_truncated_two_line_reply_drops_trailing_line(tmp_path, monkeypatch):
    strings = [
        ("h0001", "The knight raises his sword."),
        ("h0002", "The knight draws his sword from the scabbard."),
    ]
    p = _make_batch_project(tmp_path, monkeypatch, strings, "TruncTwo")
    try:
        from localie.core import tasks as core_tasks

        def fake_api_call(model, prompt, stop=None, timeout=600.0):
            return ApiReply(
                text="1| Ο ιππότης σηκώνει το σπαθί του.\n2| Ο ιππότης τραβάει το σπα",
                tokens_in=80,
                tokens_out=16000,
                truncated=True,
                finish_reason="MAX_TOKENS",
            )

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda model: True)
        p.update_settings({"antigravity_fallbacks": "", "api_fallbacks": ""})

        info = core_tasks.claim(p, kind="translate", agent="test", max_units=2, commands=False)
        task = p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.lanes[0] = {}
        r.config.update(engine="antigravity", model=API, fallback_models=[], fix_rounds=0)
        r._batch(p, 0, task, "translate", API)

        rows = p.conn.execute("SELECT status, target FROM units ORDER BY uid").fetchall()
        assert rows[0]["status"] == "translated"
        assert rows[0]["target"] == "Ο ιππότης σηκώνει το σπαθί του."
        assert rows[1]["status"] == "new"
        assert not rows[1]["target"]
        warns = [e["text"] for e in r.log_lines if e.get("level") == "warn"]
        assert any("truncated" in w.lower() and "MAX_TOKENS" in w for w in warns)
    finally:
        p.close()


def test_runner_batch_truncated_single_line_reply_saves_zero_lines(tmp_path, monkeypatch):
    p = _make_batch_project(tmp_path, monkeypatch, [("h0001", "The knight draws his sword.")], "TruncOne")
    try:
        from localie.core import tasks as core_tasks

        def fake_api_call(model, prompt, stop=None, timeout=600.0):
            return ApiReply(
                text="1| Ο ιππότης τραβάει το σπα",
                tokens_in=40,
                tokens_out=16000,
                truncated=True,
                finish_reason="length",
            )

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda model: True)
        p.update_settings({"antigravity_fallbacks": "", "api_fallbacks": ""})

        info = core_tasks.claim(p, kind="translate", agent="test", max_units=1, commands=False)
        task = p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.lanes[0] = {}
        r.config.update(engine="antigravity", model="api:openai:gpt-4o-mini", fallback_models=[], fix_rounds=0)
        r._batch(p, 0, task, "translate", "api:openai:gpt-4o-mini")

        row = p.conn.execute("SELECT status, target FROM units").fetchone()
        assert row["status"] == "new"
        assert not row["target"]
        warns = [e["text"] for e in r.log_lines if e.get("level") == "warn"]
        assert any("truncated" in w.lower() and "length" in w for w in warns)
    finally:
        p.close()


@pytest.mark.parametrize(
    "provider_model,payload",
    [
        (
            "api:openai:gpt-4o-mini",
            {
                "choices": [
                    {
                        "message": {"content": None, "refusal": "I cannot translate this content."},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 8},
            },
        ),
        (
            "api:gemini:gemini-2.5-flash",
            {
                "candidates": [
                    {
                        "content": {"parts": [{"text": "1| Μερική γραμμή\n2| Κομμέν"}]},
                        "finishReason": "PROHIBITED_CONTENT",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 12},
            },
        ),
    ],
)
def test_runner_batch_invokes_after_block_on_openai_refusal_and_partial_gemini_block(
    tmp_path, monkeypatch, provider_model, payload
):
    from localie.core import tasks as core_tasks
    from localie.engines import api as api_mod

    strings = [
        ("h0001", "We walk into the quiet tavern."),
        ("h0002", "We sit beside the warm fireplace."),
    ]
    p = _make_batch_project(tmp_path, monkeypatch, strings, "RefusalBlock")
    try:
        provider, _ = api_mod.parse(provider_model)
        parsed_block = api_mod._parse_response(provider, payload)
        assert parsed_block.failure == "blocked"

        after_block_calls: list[list[int]] = []

        def fake_api_call(model, prompt, stop=None, timeout=600.0):
            return parsed_block

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda model: True)
        p.update_settings({"antigravity_fallbacks": "", "api_fallbacks": ""})

        info = core_tasks.claim(p, kind="translate", agent="test", max_units=2, commands=False)
        task = p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.lanes[0] = {}
        r.config.update(engine="antigravity", model=provider_model, fallback_models=[], fix_rounds=0)

        orig_after_block = r._after_block

        def spy_after_block(ch, models, lane, srcs, project=None, ctx=None, salvaged=False):
            after_block_calls.append(list(ch["items"]))
            return orig_after_block(ch, models, lane, srcs, project=project, ctx=ctx, salvaged=salvaged)

        monkeypatch.setattr(r, "_after_block", spy_after_block)
        r._batch(p, 0, task, "translate", provider_model)

        assert after_block_calls, "_after_block should be invoked for blocked API replies"
        rows = p.conn.execute("SELECT status, target FROM units ORDER BY uid").fetchall()
        assert all(row["status"] == "new" and not row["target"] for row in rows)
    finally:
        p.close()


def test_adapt_batch_size_does_not_count_truncated_batch_as_clean(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(batch_units=200)
    r.batch_sizes[API] = {"size": 100, "clean": runner_mod.BATCH_CLEAN - 1}

    # Even with only 1 line dropped (99/100 >= 95%), truncated=True must reset clean instead of growing
    r._adapt_batch_size(API, sent=100, back=99, slipped=False, truncated=True)
    assert r.batch_sizes[API]["size"] == 100
    assert r.batch_sizes[API]["clean"] == 0

    # Severe shortfall from truncation halves batch size as usual
    r._adapt_batch_size(API, sent=100, back=60, slipped=False, truncated=True)
    assert r.batch_sizes[API]["size"] == 50
    assert r.batch_sizes[API]["clean"] == 0


def test_call_single_releases_reservation_on_error_and_exception(project, monkeypatch):
    priced = "api:gemini:gemini-2.5-flash"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": priced,
        "budget_cost_project": 1.0,
    })
    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: None)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    r = Runner(project.folder)
    r.config.update(engine="antigravity", model="", fallback_models=[])

    # 1. API error reply releases reservation cleanly and logs failure
    monkeypatch.setattr(
        runner_mod.api_engine,
        "call",
        lambda m, p, stop=None, timeout=45.0: ApiReply(failure="error", message="upstream 500", seconds=0.02),
    )
    rep, model = r.call_single("Translate hello", settings=project.settings)
    assert rep.failure == "error"
    assert model == priced
    assert r._reserved_spend()["in_flight"] == 0

    # 2. Raised exception still releases reservation in finally block
    def explode(m, p, stop=None, timeout=45.0):
        assert r._reserved_spend()["in_flight"] == 1
        raise RuntimeError("socket reset")

    monkeypatch.setattr(runner_mod.api_engine, "call", explode)
    with pytest.raises(RuntimeError, match="socket reset"):
        r.call_single("Translate hello", settings=project.settings)
    assert r._reserved_spend()["in_flight"] == 0


def test_call_single_unpriced_without_cap_logs_unpriced_tokens(project, monkeypatch):
    unpriced = "api:openai:deepseek-chat"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": unpriced,
        "budget_cost_project": 0.0,
    })
    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: None)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)
    monkeypatch.setattr(
        runner_mod.api_engine,
        "call",
        lambda m, p, stop=None, timeout=45.0: ApiReply(
            text="1| Γεια",
            tokens_in=50,
            tokens_out=25,
            cached_in=10,
            cost_usd=None,
            cost_unknown=True,
            seconds=0.05,
        ),
    )

    r = Runner(project.folder)
    r.config.update(engine="antigravity", model="", fallback_models=[])
    rep, model = r.call_single("Translate hello", settings=project.settings)
    assert rep.failure == ""
    assert model == unpriced
    row = project.conn.execute(
        "SELECT tokens_in, tokens_out, cached_in, cost_usd, unpriced_tokens FROM usage WHERE engine='api' AND model=?",
        (unpriced,),
    ).fetchone()
    assert row is not None
    assert (row["tokens_in"], row["tokens_out"], row["cached_in"], row["unpriced_tokens"]) == (50, 25, 10, 85)
    assert row["cost_usd"] == pytest.approx(0.0, abs=1e-9)


def test_call_single_quota_and_auth_failover_and_batch_lane_isolation(project, monkeypatch):
    priced = "api:gemini:gemini-2.5-flash"
    project.update_settings({
        "antigravity_fallbacks": "cli-fallback",
        "api_fallbacks": priced,
        "budget_cost_project": 1.0,
    })
    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: FAKE if eng == "antigravity" else None)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="cli-primary", fallback_models=["cli-fallback"])
    # Simulate an active batch lane holding probe ownership and a process entry
    sentinel_proc = object()
    r.procs[0] = sentinel_proc
    r.recovering["cli-primary"] = 0
    r.recovering["cli-fallback"] = 0

    cli_seen: list[str] = []

    def fake_cli_call(engine, exe, model, prompt, cwd, stop, **kw):
        cli_seen.append(model)
        if model == "cli-primary":
            return Reply(failure="quota", message="Quota exceeded", wait=120.0, seconds=0.01)
        if model == "cli-fallback":
            return Reply(failure="auth", message="CLI auth expired", seconds=0.01)
        return Reply(text="1| Unexpected")

    api_seen: list[str] = []

    def fake_api_call(model, prompt, stop=None, timeout=45.0):
        api_seen.append(model)
        assert timeout <= 45.0
        return ApiReply(text="1| Επιτυχής εναλλακτική", tokens_in=30, tokens_out=15, cost_usd=0.001, seconds=0.02)

    monkeypatch.setattr(runner_mod, "call_model", fake_cli_call)
    monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)

    rep, model = r.call_single("Translate line", settings=project.settings, timeout=45.0)
    assert rep.failure == ""
    assert rep.text == "1| Επιτυχής εναλλακτική"
    assert model == priced
    assert cli_seen == ["cli-primary", "cli-fallback"]
    assert api_seen == [priced]

    # Both failed CLI models were paused in self.pauses
    assert r.pauses.get("cli-primary", 0) > time.time()
    assert r.pauses.get("cli-fallback", 0) > time.time()

    # Batch-lane isolation: stop_event, procs, and recovering probe ownership were never mutated
    assert not r.stop_event.is_set()
    assert r.procs.get(0) is sentinel_proc
    assert r.recovering["cli-primary"] == 0
    assert r.recovering["cli-fallback"] == 0

    # Interactive CLI timeout must not set self.stop_event or touch self.procs
    r2 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r2.config.update(engine="antigravity", model="slow-cli", fallback_models=[])
    r2.procs[0] = sentinel_proc

    def slow_cli_call(engine, exe, model, prompt, cwd, stop, **kw):
        stop.wait(timeout=2.0)
        return Reply(failure="stopped", message="timed out")

    monkeypatch.setattr(runner_mod, "call_model", slow_cli_call)
    rep_to, _ = r2.call_single("Translate slow", settings={"cli_only": True}, timeout=0.1)
    assert rep_to.failure == "stopped"
    assert "timed out" in rep_to.message.lower()
    assert not r2.stop_event.is_set()
    assert r2.procs.get(0) is sentinel_proc


def test_anthropic_cache_write_tokens_counted_in_usage_budgets_and_exact_usd(project, monkeypatch):
    model = "api:anthropic:claude-sonnet-4-5"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": model,
        "budget_tokens_project": 5000,
    })

    provider, model_name = runner_mod.api_engine.parse(model)
    expected_cost = runner_mod.api_engine.calculate_cost(
        provider, model_name, tokens_in=200, tokens_out=300, cached_in=100, cache_write_in=5000
    )
    assert expected_cost is not None

    calls: list[str] = []

    def fake_call(m, prompt, stop=None, timeout=600.0):
        calls.append(m)
        return ApiReply(
            text="1| Γειά\n",
            tokens_in=200,
            cached_in=100,
            cache_write_in=5000,
            tokens_out=300,
            cost_usd=expected_cost,
            cost_unknown=False,
            seconds=0.01,
        )

    monkeypatch.setattr(runner_mod.api_engine, "call", fake_call)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=model, fallback_models=[])

    rep = r._call(0, "antigravity", FAKE, model, "prompt", project.folder)
    assert rep.failure == ""
    assert rep.tokens_in == 5200
    assert rep.cache_write_in == 5000
    assert rep.cached_in == 100
    assert rep.tokens_out == 300
    assert rep.cost_usd == pytest.approx(expected_cost, abs=1e-9)

    assert r.session["tokens_in"] == 5200
    assert r.session["cached_in"] == 100
    assert r.session["tokens_out"] == 300
    assert r.session["cost_usd"] == pytest.approx(expected_cost, abs=1e-9)

    row = project.conn.execute(
        "SELECT tokens_in, cached_in, tokens_out, unpriced_tokens, cost_usd FROM usage WHERE engine='api' AND model=?",
        (model,),
    ).fetchone()
    assert row["tokens_in"] == 5200
    assert row["cached_in"] == 100
    assert row["tokens_out"] == 300
    assert row["unpriced_tokens"] == 0
    assert row["cost_usd"] == pytest.approx(expected_cost, abs=1e-9)

    spend = runner_mod.api_spend(project.conn)
    assert spend["today_tokens"] == 5600
    assert spend["project_tokens"] == 5600
    assert spend["project_unpriced_tokens"] == 0
    assert spend["project_cost"] == pytest.approx(expected_cost, abs=1e-9)

    status = runner_mod.budget_status(project.conn, project.settings)
    assert status["blocked"] is True
    assert status["scope"] == "project"
    assert "Project API token budget reached" in status["reason"]

    # Subsequent call is blocked by the 5,000-token project cap
    rep2 = r._call(0, "antigravity", FAKE, model, "prompt", project.folder)
    assert rep2.failure == "budget"
    assert len(calls) == 1


def test_unpriced_anthropic_cache_write_tokens_tracked_in_unpriced_and_caps(project, monkeypatch):
    unpriced = "api:anthropic:claude-unlisted-custom"
    assert runner_mod.api_engine.price_for("anthropic", "claude-unlisted-custom") is None
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": unpriced,
        "budget_tokens_day": 5000,
        "budget_cost_project": 0.0,
    })

    calls: list[str] = []

    def fake_call(m, prompt, stop=None, timeout=600.0):
        calls.append(m)
        return ApiReply(
            text="1| Γειά\n",
            tokens_in=150,
            cached_in=50,
            cache_write_in=5000,
            tokens_out=200,
            cost_usd=None,
            cost_unknown=True,
            seconds=0.01,
        )

    monkeypatch.setattr(runner_mod.api_engine, "call", fake_call)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=unpriced, fallback_models=[])

    rep = r._call(0, "antigravity", FAKE, unpriced, "prompt", project.folder)
    assert rep.failure == ""
    assert rep.tokens_in == 5150
    assert rep.cache_write_in == 5000
    assert r.session["tokens_in"] == 5150

    row = project.conn.execute(
        "SELECT tokens_in, cached_in, tokens_out, unpriced_tokens, cost_usd FROM usage WHERE engine='api' AND model=?",
        (unpriced,),
    ).fetchone()
    assert row["tokens_in"] == 5150
    assert row["cached_in"] == 50
    assert row["tokens_out"] == 200
    assert row["unpriced_tokens"] == 5400
    assert row["cost_usd"] == 0.0

    spend = runner_mod.api_spend(project.conn)
    assert spend["today_tokens"] == 5400
    assert spend["project_tokens"] == 5400
    assert spend["today_unpriced_tokens"] == 5400
    assert spend["project_unpriced_tokens"] == 5400

    status = runner_mod.budget_status(project.conn, project.settings)
    assert status["blocked"] is True
    assert status["scope"] == "day"
    assert status["has_unknown_cost"] is True
    assert "Daily API token budget reached" in status["reason"]

    rep2 = r._call(0, "antigravity", FAKE, unpriced, "prompt", project.folder)
    assert rep2.failure == "budget"
    assert len(calls) == 1


def test_anthropic_blocked_refusal_and_defensive_cache_write_values(project, monkeypatch):
    from types import SimpleNamespace

    model = "api:anthropic:claude-sonnet-4-5"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": model,
        "budget_tokens_project": 6000,
    })

    responses = deque([
        # Missing cache_write_in attribute on a test double
        SimpleNamespace(
            text="1| ΟΚ\n", tokens_in=100, cached_in=0, cached_tokens=0, tokens_out=20,
            cost_usd=0.001, cost_unknown=False, seconds=0.01, failure="", message="", wait=None, truncated=False, finish_reason="",
        ),
        # Negative cache_write_in clamped to 0
        ApiReply(
            text="1| ΟΚ\n", tokens_in=100, cached_in=0, cache_write_in=-500, tokens_out=20,
            cost_usd=0.001, cost_unknown=False, seconds=0.01,
        ),
        # Blocked Anthropic refusal still bills cache_write_in toward token budgets
        ApiReply(
            text="", tokens_in=100, cached_in=0, cache_write_in=5800, tokens_out=10,
            cost_usd=0.0222, cost_unknown=False, seconds=0.01, failure="blocked", message="refusal",
        ),
    ])

    monkeypatch.setattr(runner_mod.api_engine, "call", lambda m, p, stop=None, timeout=600.0: responses.popleft())
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=model, fallback_models=[])

    rep1 = r._call(0, "antigravity", FAKE, model, "prompt", project.folder)
    assert rep1.tokens_in == 100 and rep1.cache_write_in == 0

    rep2 = r._call(0, "antigravity", FAKE, model, "prompt", project.folder)
    assert rep2.tokens_in == 100 and rep2.cache_write_in == 0

    rep3 = r._call(0, "antigravity", FAKE, model, "prompt", project.folder)
    assert rep3.failure == "blocked"
    assert rep3.tokens_in == 5900
    assert rep3.cache_write_in == 5800

    spend = runner_mod.api_spend(project.conn)
    assert spend["project_tokens"] == (100 + 20) + (100 + 20) + (5900 + 10)
    assert runner_mod.budget_status(project.conn, project.settings)["blocked"] is True


def test_daily_budget_pause_persists_across_restart_and_clears_on_settings_put(project, monkeypatch, api):
    from starlette.testclient import TestClient
    from localie import paths as paths_mod
    from localie.core import db
    from localie.server import app as app_mod

    projects_root = project.folder.parent
    monkeypatch.setattr(paths_mod, "PROJECTS_DIR", projects_root)
    monkeypatch.setattr(app_mod, "PROJECTS_DIR", projects_root)

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": API,
        "budget_tokens_day": 500,
    })
    db.add_usage(project.conn, "api", API, calls=1, tokens_in=300, cached_in=100, tokens_out=150, cost_usd=0.01)

    # First runner hits the daily token cap and persists both pauses and budget_paused to SQLite
    r1 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r1.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    r1._pause("fake-1", 300, "quota test")
    picked1, wait1 = r1._pick("translate")
    assert picked1 is None and wait1 > 0
    assert API in r1.pauses
    assert API in r1._budget_paused

    saved = db.get_meta(project.conn, "runner", {})
    assert API in saved["pauses"]
    assert saved["budget_paused"] == [API]

    # Simulate restart: construct a fresh Runner from the same project database
    r2 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r2.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    assert API in r2.pauses
    assert r2._budget_paused == {API}
    assert "fake-1" in r2.pauses and "fake-1" not in r2._budget_paused

    # Register restarted runner and raise budget_tokens_day via PUT /api/p/{slug}/settings
    woken = threading.Event()
    orig_wake = r2._wake

    def track_wake():
        woken.set()
        orig_wake()

    monkeypatch.setattr(r2, "_wake", track_wake)
    monkeypatch.setitem(runner_mod._RUNNERS, project.slug, r2)

    client = TestClient(
        app_mod.app,
        base_url="http://127.0.0.1:8765",
        headers={"X-Localie-Token": app_mod.API_TOKEN},
    )
    resp = client.put(f"/api/p/{project.slug}/settings", json={"budget_tokens_day": 5000})
    assert resp.status_code == 200
    assert woken.is_set()
    assert API not in r2.pauses
    assert r2._budget_paused == set()
    # Non-budget pause on CLI model remains intact
    assert "fake-1" in r2.pauses

    saved_after = db.get_meta(project.conn, "runner", {})
    assert API not in saved_after["pauses"]
    assert saved_after["budget_paused"] == []

    # _pick selects the API model immediately
    picked2, wait2 = r2._pick("translate")
    assert picked2 == API and wait2 == 0.0

    # Also verify disabling budget_tokens_day (setting to 0) clears a restored daily budget pause
    project.update_settings({"budget_tokens_day": 500})
    r2.refresh_budget()
    assert API in r2.pauses and API in r2._budget_paused

    r3 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r3.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    assert API in r3.pauses and r3._budget_paused == {API}
    monkeypatch.setitem(runner_mod._RUNNERS, project.slug, r3)

    resp2 = client.put(f"/api/p/{project.slug}/settings", json={"budget_tokens_day": 0})
    assert resp2.status_code == 200
    assert API not in r3.pauses
    assert r3._budget_paused == set()
    picked3, wait3 = r3._pick("translate")
    assert picked3 == API and wait3 == 0.0


def test_non_budget_pause_survives_restart_and_daily_budget_cap_does_not_overwrite_longer_pause(project, api):
    from localie.core import db

    api_auth = "api:openai:gpt-4o-mini"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": f"{API}, {api_auth}",
        "budget_tokens_day": 500,
    })
    db.add_usage(project.conn, "api", API, calls=1, tokens_in=300, cached_in=100, tokens_out=150, cost_usd=0.01)

    r1 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r1.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    # Give api_auth a non-budget pause longer than local midnight (48 hours)
    r1._pause(api_auth, 48 * 3600, "invalid API key")
    auth_until = r1.pauses[api_auth]

    # Trigger daily budget cap: API gets midnight pause + budget_paused, api_auth keeps its longer auth pause
    r1._check_budget()
    assert API in r1.pauses and API in r1._budget_paused
    assert r1.pauses[api_auth] == auth_until
    assert api_auth not in r1._budget_paused

    # Restart and raise daily cap: API unpauses, api_auth stays paused until auth_until
    r2 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r2.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    assert r2._budget_paused == {API}
    assert r2.pauses[api_auth] == pytest.approx(auth_until, abs=1.0)

    project.update_settings({"budget_tokens_day": 5000})
    r2.refresh_budget()
    assert API not in r2.pauses
    assert r2._budget_paused == set()
    assert api_auth in r2.pauses
    assert r2.pauses[api_auth] == pytest.approx(auth_until, abs=1.0)


def test_runner_loads_missing_or_malformed_budget_paused_and_filters_expired(project):
    from localie.core import db

    future = time.time() + 3600
    past = time.time() - 60

    # Legacy state without budget_paused field
    db.set_meta(project.conn, "runner", {
        "enabled": False,
        "config": {},
        "pauses": {API: future, "api:openai:expired": past},
        "batch_sizes": {},
        "status": "stopped",
        "message": "",
    })
    r_legacy = Runner(project.folder, exe_override={"antigravity": FAKE})
    assert API in r_legacy.pauses
    assert "api:openai:expired" not in r_legacy.pauses
    assert r_legacy._budget_paused == set()

    # Malformed non-list budget_paused values default cleanly to empty set
    for bad in (None, API, 123, {"a": 1}, True):
        db.set_meta(project.conn, "runner", {
            "enabled": False,
            "config": {},
            "pauses": {API: future},
            "budget_paused": bad,
            "batch_sizes": {},
            "status": "stopped",
            "message": "",
        })
        r_bad = Runner(project.folder, exe_override={"antigravity": FAKE})
        assert r_bad._budget_paused == set()

    # Mixed list keeps only string IDs with active unexpired pauses
    db.set_meta(project.conn, "runner", {
        "enabled": False,
        "config": {},
        "pauses": {API: future, "api:openai:expired": past},
        "budget_paused": [API, "api:openai:expired", "api:openai:missing", 42, None],
        "batch_sizes": {},
        "status": "stopped",
        "message": "",
    })
    r_mixed = Runner(project.folder, exe_override={"antigravity": FAKE})
    assert r_mixed._budget_paused == {API}


def test_resume_now_clears_and_persists_empty_budget_paused(project, api):
    from localie.core import db

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": API,
        "budget_tokens_day": 500,
    })
    db.add_usage(project.conn, "api", API, calls=1, tokens_in=300, cached_in=100, tokens_out=150, cost_usd=0.01)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[])
    r._check_budget()
    assert API in r.pauses
    assert r._budget_paused == {API}

    r.resume_now()
    assert r.pauses == {}
    assert r.recovering == {}
    assert r._budget_paused == set()

    saved = db.get_meta(project.conn, "runner", {})
    assert saved["pauses"] == {}
    assert saved["budget_paused"] == []


def test_unlisted_variant_suffixes_fail_closed_under_usd_cap_while_snapshots_pass(project, monkeypatch):
    from localie.server.runner import ModelEligibility

    unlisted_variants = [
        "api:openai:gpt-5-pro",
        "api:openai:gpt-5-codex",
        "api:openai:gpt-4o-realtime-preview",
        "api:gemini:gemini-2.5-pro-preview-tts",
    ]
    allowed_snapshots = [
        "api:gemini:google/models/gemini-2.5-flash-001",
        "api:openai:OPENAI/GPT-4O-MINI-2024-07-18",
        "api:anthropic:anthropic/claude-sonnet-4-5-20250929",
        "api:anthropic:claude-3-5-haiku-20241022",
        "api:anthropic:anthropic/claude-opus-4-6-20260101",
        "api:gemini:gemini-2.5-flash-latest",
    ]

    for m in unlisted_variants:
        assert runner_mod._is_priced_api_model(m) is False
    for m in allowed_snapshots:
        assert runner_mod._is_priced_api_model(m) is True

    # budget_status reports unlisted variants and blocks when project USD cap > 0
    project.update_settings({
        "api_fallbacks": ", ".join(unlisted_variants + allowed_snapshots),
        "budget_cost_project": 2.50,
    })
    status = runner_mod.budget_status(project.conn, project.settings)
    assert status["unpriced_blocked"] is True
    assert status["unpriced_models"] == unlisted_variants

    # Allowed snapshot aliases alone do not trigger unpriced_blocked
    status_snapshots = runner_mod.budget_status(
        project.conn, project.settings, api_models=allowed_snapshots
    )
    assert status_snapshots["unpriced_blocked"] is False
    assert status_snapshots["unpriced_models"] == []

    # _is_model_eligible fails closed for unlisted variants and allows valid snapshots
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[])

    for m in unlisted_variants:
        assert r._is_model_eligible(m) == ModelEligibility(False, "unpriced", 0.0)
    for m in allowed_snapshots:
        assert r._is_model_eligible(m).eligible is True


@pytest.mark.parametrize("finish_reason", ["length", "MAX_TOKENS"])
def test_call_single_and_call_propagate_truncated_and_finish_reason(project, monkeypatch, finish_reason):
    model_id = "api:gemini:gemini-2.5-flash" if finish_reason == "MAX_TOKENS" else "api:openai:gpt-4o-mini"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": model_id,
        "budget_cost_project": 0.0,
    })
    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: None)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    def fake_api_call(model, prompt, stop=None, timeout=600.0, **kwargs):
        return ApiReply(
            text="1| Κομμένη μετάφρα",
            tokens_in=80,
            tokens_out=256,
            cached_in=20,
            cost_usd=0.0005,
            cost_unknown=False,
            seconds=0.03,
            truncated=True,
            finish_reason=finish_reason,
        )

    monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)

    r = Runner(project.folder)
    r.config.update(engine="antigravity", model="", fallback_models=[])

    single_reply, chosen_model = r.call_single("1| Hello", settings=project.settings)
    batch_reply = r._call(0, "antigravity", FAKE, model_id, "1| Hello", project.folder)

    assert chosen_model == model_id
    for rep in (single_reply, batch_reply):
        assert rep.failure == ""
        assert rep.truncated is True
        assert rep.finish_reason == finish_reason
        assert rep.tokens_in == 80
        assert rep.tokens_out == 256
        assert rep.cached_in == 20
        assert rep.cached_tokens == 20


def test_unpriced_select_candidates_and_reserve_avoid_save_thrash_and_duplicate_warnings(project, monkeypatch):
    unpriced = "api:openai:custom-unpriced"
    priced = "api:openai:gpt-5-mini"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": f"{unpriced}, {priced}",
        "budget_cost_project": 5.0,
    })
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=unpriced, fallback_models=[])

    save_calls = 0
    orig_save = r._save

    def counting_save():
        nonlocal save_calls
        save_calls += 1
        orig_save()

    monkeypatch.setattr(r, "_save", counting_save)

    warnings: list[str] = []
    orig_log = r.log

    def capture_log(text: str, level: str = "info"):
        if level == "warn" and "Blocked unpriced API model" in text:
            warnings.append(text)
        orig_log(text, level)

    monkeypatch.setattr(r, "log", capture_log)

    settings = r._settings()
    for _ in range(5):
        sel = r._select_candidates("translate", settings, live_models=[])
        assert sel["selected"] is not None
        assert sel["selected"][0] == priced
        assert sel["unpriced_skipped"] is True

    assert save_calls == 0
    assert len(warnings) == 1
    assert r._budget_paused == set()
    assert r._budget_logged is None

    # Reserving a priced fallback while an unpriced model is configured triggers zero _save calls
    res_id, reason, saturated = r._reserve_api_budget(priced, "1| Hello", settings=settings)
    assert res_id is not None and reason == "" and saturated is False
    assert save_calls == 0
    r._release_api_reservation(res_id)

    # Direct _prepare_api_call and call_single on an unpriced model do not mutate _budget_paused
    prep_id, prep_rep = r._prepare_api_call(unpriced, "1| Hello", settings)
    assert prep_id is None and prep_rep is not None and prep_rep.failure == "budget"
    assert r._budget_paused == set()

    only_unpriced = {**settings, "api_fallbacks": unpriced}
    single_rep, _ = r.call_single("1| Hello", settings=only_unpriced)
    assert single_rep.failure == "budget"
    assert r._budget_paused == set()

    # refresh_budget() and resume_now() clear _unpriced_logged so the warning logs once again
    before_refresh = len(warnings)
    r.refresh_budget()
    assert r._unpriced_logged == {}
    r._select_candidates("translate", r._settings(), live_models=[])
    assert len(warnings) == before_refresh + 1

    r.resume_now()
    assert r._unpriced_logged == {}
    r._select_candidates("translate", r._settings(), live_models=[])
    assert len(warnings) == before_refresh + 2


def test_failed_and_stopped_zero_token_unpriced_calls_do_not_block_priced_fallbacks(project, monkeypatch):
    from localie.core import db

    unpriced = "api:openai:custom-unpriced"
    priced = "api:openai:gpt-5-mini"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": f"{unpriced}, {priced}",
        "budget_cost_project": 5.0,
    })
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=unpriced, fallback_models=[])

    # 1. Failed zero-token call (calls=1, failures=1, tokens=0) does not set has_unknown_cost
    r._record_call_usage(
        "api",
        unpriced,
        runner_mod.Reply(failure="error", message="connection reset", cost_unknown=True),
    )
    spend = runner_mod.api_spend(project.conn)
    assert spend["has_unknown_cost"] is False
    assert spend["today_has_unknown_cost"] is False
    status = runner_mod.budget_status(project.conn, project.settings)
    assert status["blocked"] is False
    assert status["has_unknown_cost"] is False

    # Priced fallback remains selectable under budget_cost_project
    sel = r._select_candidates("translate", r._settings(), live_models=[])
    assert sel["selected"] is not None
    assert sel["selected"][0] == priced

    # 2. Stopped zero-token call does not increment calls and leaves has_unknown_cost False
    calls_before = r.session["calls"]
    r._record_call_usage(
        "api",
        unpriced,
        runner_mod.Reply(failure="stopped", message="cancelled", cost_unknown=True),
    )
    assert r.session["calls"] == calls_before
    row = project.conn.execute(
        "SELECT calls, failures FROM usage WHERE engine='api' AND model=?",
        (unpriced,),
    ).fetchone()
    assert int(row["calls"]) == 1
    assert int(row["failures"]) == 1
    assert runner_mod.api_spend(project.conn)["has_unknown_cost"] is False
    assert runner_mod.budget_status(project.conn, project.settings)["blocked"] is False

    # 3. Successful zero-token call (calls > failures) sets has_unknown_cost=True and fails closed
    r._record_call_usage(
        "api",
        unpriced,
        runner_mod.Reply(text="1| Γειά", cost_unknown=True),
    )
    spend_after = runner_mod.api_spend(project.conn)
    assert spend_after["has_unknown_cost"] is True
    assert spend_after["today_has_unknown_cost"] is True
    status_after = runner_mod.budget_status(project.conn, project.settings)
    assert status_after["blocked"] is True
    assert status_after["has_unknown_cost"] is True


def test_unpriced_failed_or_stopped_call_with_nonzero_tokens_still_fails_closed(project):
    unpriced = "api:openai:custom-unpriced"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": unpriced,
        "budget_cost_project": 5.0,
    })

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r._record_call_usage(
        "api",
        unpriced,
        runner_mod.Reply(
            failure="stopped",
            message="cancelled mid-stream",
            tokens_in=40,
            tokens_out=10,
            cost_unknown=True,
        ),
    )
    assert r.session["calls"] == 1
    spend = runner_mod.api_spend(project.conn)
    assert spend["has_unknown_cost"] is True
    assert spend["today_has_unknown_cost"] is True
    assert spend["project_unpriced_tokens"] == 50
    status = runner_mod.budget_status(project.conn, project.settings)
    assert status["blocked"] is True
    assert status["has_unknown_cost"] is True


def test_partial_headroom_saturation_gate_sleeps_lane_and_wakes_on_release(tmp_path, monkeypatch):
    from localie.core import db

    model = "api:gemini:gemini-2.5-flash"
    strings = [(f"h{i:04d}", f"Partial headroom line {i} for multi-lane test.") for i in range(1, 5)]
    p = _make_batch_project(tmp_path, monkeypatch, strings, "PartialHeadroomSpin")
    try:
        p.update_settings({
            "antigravity_fallbacks": "",
            "api_fallbacks": model,
            "budget_tokens_day": 10_000,
        })
        # 8,000 committed tokens today -> 2,000 remaining headroom
        db.add_usage(p.conn, "api", model, calls=1, tokens_in=5_000, cached_in=0, tokens_out=3_000, cost_usd=0.01)

        first_entered = threading.Event()
        release_first = threading.Event()
        calls: list[int] = []
        call_lock = threading.Lock()
        estimate_calls = 0

        def fake_estimate(m, prompt, max_tokens=None):
            nonlocal estimate_calls
            estimate_calls += 1
            # First call reserves 1,000 tokens (leaving 1,000 partial headroom);
            # subsequent calls estimate 1,500 tokens (> 1,000 remaining headroom).
            toks = 1_000 if estimate_calls == 1 else 1_500
            return {
                "model": m,
                "tokens_in": toks // 2,
                "tokens_out": toks - (toks // 2),
                "tokens_day": toks,
                "tokens_project": toks,
                "cost_usd": 0.001,
                "cost_unknown": False,
            }

        def fake_api_call(m, prompt, stop=None, timeout=600.0):
            with call_lock:
                idx = len(calls) + 1
                calls.append(idx)
            if idx == 1:
                first_entered.set()
                release_first.wait(timeout=5.0)
                # Commit only 200 tokens so 1,800 headroom remains after release
                return _translate_api_reply(prompt, tokens_in=100, tokens_out=100, cost_usd=0.0001)
            return _translate_api_reply(prompt, tokens_in=100, tokens_out=100, cost_usd=0.0001)

        monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)
        monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        monkeypatch.setattr(r, "_estimate_api_call", fake_estimate)

        sleep_calls: list[float] = []
        orig_sleep = r._sleep

        def track_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            orig_sleep(seconds)

        monkeypatch.setattr(r, "_sleep", track_sleep)

        woken = threading.Event()
        orig_wake = r._wake

        def track_wake() -> None:
            woken.set()
            orig_wake()

        monkeypatch.setattr(r, "_wake", track_wake)

        r.start({
            "engine": "antigravity",
            "model": model,
            "phases": ["translate"],
            "lanes": 2,
            "batch_units": 2,
            "auto_guides": False,
            "auto_fonts": False,
        })

        assert first_entered.wait(timeout=5.0)
        # Wait until the second lane hits reservation rejection and arms the saturation gate
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if r._api_saturation_gate["tokens_day"] is not None and sleep_calls:
                break
            time.sleep(0.02)

        assert r._api_saturation_gate["tokens_day"] == 1_500
        assert r._reserved_spend()["in_flight"] == 1
        assert r._pick("translate") == (None, runner_mod.API_RESERVATION_WAIT)
        assert model not in r.pauses
        assert model not in r._budget_paused

        # Hold the first call in flight and confirm the waiting lane emits no further batch-claim logs
        claims_before = [e["text"] for e in list(r.log_lines) if "translate items with" in e["text"]]
        time.sleep(0.35)
        claims_after = [e["text"] for e in list(r.log_lines) if "translate items with" in e["text"]]
        assert claims_after == claims_before
        assert any(l.get("state") == "waiting" for l in r.lanes.values())

        # Release the first call: reservation release clears the gate and wakes the sleeping lane immediately
        woken.clear()
        release_first.set()
        wait_done(r, timeout=10.0)

        assert woken.is_set()
        assert r.status == "done"
        assert len(calls) == 2
        assert r._reserved_spend()["in_flight"] == 0
        assert r._api_saturation_gate["tokens_day"] is None
        translated = p.conn.execute("SELECT count(*) FROM units WHERE status='translated'").fetchone()[0]
        assert translated == 4
    finally:
        p.close()


def test_partial_headroom_refresh_budget_and_release_clear_gate(project, monkeypatch, api):
    from localie.core import db

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": API,
        "budget_tokens_day": 10_000,
    })
    db.add_usage(project.conn, "api", API, calls=1, tokens_in=5_000, cached_in=0, tokens_out=3_000, cost_usd=0.01)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=API, fallback_models=[])

    estimates = iter([1_000, 1_500, 1_500])

    def fake_estimate(m, prompt, max_tokens=None):
        toks = next(estimates)
        return {
            "model": m,
            "tokens_in": toks // 2,
            "tokens_out": toks - (toks // 2),
            "tokens_day": toks,
            "tokens_project": toks,
            "cost_usd": 0.001,
            "cost_unknown": False,
        }

    monkeypatch.setattr(r, "_estimate_api_call", fake_estimate)

    # First call reserves 1,000 of 2,000 remaining tokens
    call_id, reason, saturated = r._reserve_api_budget(API, "first")
    assert call_id is not None and reason == "" and saturated is False

    # Second call needs 1,500 > 1,000 remaining -> rejected with wait=API_RESERVATION_WAIT and gate armed
    res_id, reply = r._prepare_api_call(API, "second", project.settings)
    assert res_id is None
    assert reply is not None
    assert reply.failure == "budget"
    assert reply.wait == runner_mod.API_RESERVATION_WAIT
    assert r._pick("translate") == (None, runner_mod.API_RESERVATION_WAIT)

    # Raising cap + refresh_budget clears the saturation gate, wakes lanes, and allows _pick immediately
    woken = threading.Event()
    orig_wake = r._wake

    def track_wake() -> None:
        woken.set()
        orig_wake()

    monkeypatch.setattr(r, "_wake", track_wake)
    project.update_settings({"budget_tokens_day": 20_000})
    r.refresh_budget()
    assert woken.is_set()
    assert r._api_saturation_gate["tokens_day"] is None
    assert r._pick("translate") == (API, 0.0)

    # Lower cap again, re-arm the gate, and confirm _release_api_reservation clears it and wakes lanes
    project.update_settings({"budget_tokens_day": 10_000})
    r._settings_cache = None
    res_id2, reply2 = r._prepare_api_call(API, "third", project.settings)
    assert res_id2 is None and reply2 is not None and reply2.wait == runner_mod.API_RESERVATION_WAIT
    assert r._pick("translate") == (None, runner_mod.API_RESERVATION_WAIT)

    woken.clear()
    r._release_api_reservation(call_id)
    assert woken.is_set()
    assert r._api_saturation_gate["tokens_day"] is None
    assert r._pick("translate") == (API, 0.0)


def test_partial_headroom_mixed_cli_and_api_fallback_allows_cli(project, monkeypatch, api):
    from localie.core import db

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": API,
        "budget_tokens_day": 10_000,
    })
    db.add_usage(project.conn, "api", API, calls=1, tokens_in=5_000, cached_in=0, tokens_out=3_000, cost_usd=0.01)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fallback_models=[])

    estimates = iter([1_000, 1_500])
    monkeypatch.setattr(
        r,
        "_estimate_api_call",
        lambda m, prompt, max_tokens=None: (lambda t: {
            "model": m,
            "tokens_in": t // 2,
            "tokens_out": t - (t // 2),
            "tokens_day": t,
            "tokens_project": t,
            "cost_usd": 0.001,
            "cost_unknown": False,
        })(next(estimates)),
    )

    call_id, _, _ = r._reserve_api_budget(API, "first")
    assert call_id is not None
    res_id, _, saturated = r._reserve_api_budget(API, "second")
    assert res_id is None and saturated is True

    # While API fallback is gated by saturation, eligible CLI primary is still picked with 0.0 wait
    assert r._pick("translate") == ("fake-1", 0.0)

    # If CLI primary is paused, _pick returns API_RESERVATION_WAIT (not 0.0)
    r._pause("fake-1", 300, "cli quota test")
    assert r._pick("translate") == (None, runner_mod.API_RESERVATION_WAIT)
    r._release_api_reservation(call_id)


def test_failure_sleeps_only_on_saturated_budget_and_call_single_stays_nonblocking(project, monkeypatch, api):
    from localie.core import db

    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": API,
        "budget_tokens_day": 10_000,
    })
    db.add_usage(project.conn, "api", API, calls=1, tokens_in=5_000, cached_in=0, tokens_out=3_000, cost_usd=0.01)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model=API, fallback_models=[])
    r.lanes[0] = {"state": "working", "task": "t-1", "model": API, "since": db.now()}

    slept: list[float] = []
    monkeypatch.setattr(r, "_sleep", lambda s: slept.append(s))

    # Reservation-saturated reply -> lane transitions to waiting and sleeps API_RESERVATION_WAIT
    sat_reply = runner_mod.Reply(failure="budget", message="reserved", wait=runner_mod.API_RESERVATION_WAIT)
    r._failure(sat_reply, API, 0, "t-1")
    assert slept == [runner_mod.API_RESERVATION_WAIT]
    assert r.lanes[0]["state"] == "waiting"
    assert r.lanes[0]["task"] is None

    # Hard committed-cap reply (wait=None) -> returns immediately without sleeping
    slept.clear()
    r.lanes[0].update(state="working", task="t-2")
    hard_reply = runner_mod.Reply(failure="budget", message="Daily API token budget reached")
    r._failure(hard_reply, API, 0, "t-2")
    assert slept == []
    assert r.lanes[0]["state"] == "working"

    # Interactive call_single stays non-blocking when headroom is reserved
    estimates = iter([1_000, 1_500])
    monkeypatch.setattr(
        r,
        "_estimate_api_call",
        lambda m, prompt, max_tokens=None: (lambda t: {
            "model": m,
            "tokens_in": t // 2,
            "tokens_out": t - (t // 2),
            "tokens_day": t,
            "tokens_project": t,
            "cost_usd": 0.001,
            "cost_unknown": False,
        })(next(estimates)),
    )
    call_id, _, _ = r._reserve_api_budget(API, "first")
    assert call_id is not None

    t0 = time.monotonic()
    single_reply, _ = r.call_single("translate hello", settings=project.settings)
    elapsed = time.monotonic() - t0
    assert single_reply.failure == "budget"
    assert "reserved" in single_reply.message.lower()
    assert elapsed < 0.25
    assert slept == []

    # Second call_single hits the armed saturation gate in _select_candidates and also returns immediately
    t1 = time.monotonic()
    single_reply2, _ = r.call_single("translate hello again", settings=project.settings)
    elapsed2 = time.monotonic() - t1
    assert single_reply2.failure == "budget"
    assert "reserved" in single_reply2.message.lower()
    assert elapsed2 < 0.25
    r._release_api_reservation(call_id)


def test_call_single_rate_limit_failover_pauses_and_preserves_batch_isolation(project, monkeypatch):
    priced = "api:gemini:gemini-2.5-flash"
    project.update_settings({
        "antigravity_fallbacks": "cli-fallback",
        "api_fallbacks": priced,
        "budget_cost_project": 1.0,
    })
    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: FAKE if eng == "antigravity" else None)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="cli-primary", fallback_models=["cli-fallback"])
    sentinel_proc = object()
    r.procs[0] = sentinel_proc
    r.recovering["cli-primary"] = 0
    r.recovering["cli-fallback"] = 0

    cli_seen: list[str] = []

    def fake_cli_call(engine, exe, model, prompt, cwd, stop, **kw):
        cli_seen.append(model)
        if model == "cli-primary":
            return Reply(failure="rate", message="HTTP 429 retry later", wait=12.0, seconds=0.01)
        if model == "cli-fallback":
            return Reply(failure="rate", message="HTTP 429 overloaded", wait=None, seconds=0.01)
        return Reply(text="1| Unexpected")

    api_seen: list[str] = []

    def fake_api_call(model, prompt, stop=None, timeout=45.0):
        api_seen.append(model)
        assert timeout <= 45.0
        return ApiReply(text="1| Επιτυχής πρόταση", tokens_in=20, tokens_out=10, cost_usd=0.001, seconds=0.02)

    monkeypatch.setattr(runner_mod, "call_model", fake_cli_call)
    monkeypatch.setattr(runner_mod.api_engine, "call", fake_api_call)

    before = time.time()
    rep, model = r.call_single("Suggest translation", settings=project.settings, timeout=45.0)
    assert rep.failure == ""
    assert rep.text == "1| Επιτυχής πρόταση"
    assert model == priced
    assert cli_seen == ["cli-primary", "cli-fallback"]
    assert api_seen == [priced]

    # cli-primary paused for reply.wait + 5 (17s); cli-fallback paused for default 90s
    assert before + 14.0 <= r.pauses.get("cli-primary", 0) <= before + 22.0
    assert before + 85.0 <= r.pauses.get("cli-fallback", 0) <= before + 95.0

    # Batch-lane isolation preserved
    assert not r.stop_event.is_set()
    assert r.procs.get(0) is sentinel_proc
    assert r.recovering["cli-primary"] == 0
    assert r.recovering["cli-fallback"] == 0


def test_call_single_rate_limit_stops_retrying_after_deadline(project, monkeypatch):
    api_first = "api:gemini:gemini-2.5-flash"
    api_second = "api:openai:gpt-4o-mini"
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": f"{api_first}, {api_second}",
    })
    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: None)
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)

    r = Runner(project.folder)
    r.config.update(engine="antigravity", model="", fallback_models=[])

    api_seen: list[str] = []

    def slow_rate_api(model, prompt, stop=None, timeout=45.0):
        api_seen.append(model)
        time.sleep(0.15)
        return ApiReply(failure="rate", message="HTTP 429", wait=10.0, seconds=0.15)

    monkeypatch.setattr(runner_mod.api_engine, "call", slow_rate_api)

    rep, model = r.call_single("Suggest translation", settings=project.settings, timeout=0.1)
    assert api_seen == [api_first]
    assert rep.failure == "stopped"
    assert "timed out" in rep.message.lower()
    assert model == api_first
    assert r.pauses.get(api_first, 0) > time.time()
    assert not r.stop_event.is_set()



