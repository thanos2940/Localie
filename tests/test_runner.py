"""Continuous runner: direct prompts, fix rounds, quota pauses, persistence — with a fake CLI."""
from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from localie.core import glossary, prompts, tasks
from localie.core.project import Project
from localie.server import runner as runner_mod
from localie.server.runner import Runner, classify_failure, parse_wait

from .fixtures import make_english_pak

FAKE = [sys.executable, str(Path(__file__).with_name("fake_agy.py"))]


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    pak = make_english_pak(tmp_path / "English.pak")
    p = Project.create("Runner Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    glossary.bootstrap(p.conn, min_freq=2)
    yield p
    p.close()


def wait_done(r: Runner, timeout: float = 90) -> None:
    end = time.time() + timeout
    while r.running() and time.time() < end:
        time.sleep(0.2)
    assert not r.running(), "runner did not finish"


def counts(p: Project) -> dict:
    return {s: n for s, n in p.conn.execute("SELECT status, count(*) FROM units GROUP BY status")}


def test_review_stops_at_the_share_to_review(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["glossary", "translate", "review"]})
    wait_done(r)
    assert r.status == "done", r.message
    c = counts(project)
    assert c.get("checked", 0) >= 1 and c.get("translated", 0) > c.get("checked", 0), c   # the default: 20%
    assert "Review: nothing more to do" in " ".join(e["text"] for e in r.log_lines)
    riskiest_left = project.conn.execute("SELECT max(risk) FROM units WHERE status='translated'").fetchone()[0]
    least_checked = project.conn.execute("SELECT min(risk) FROM units WHERE status='checked'").fetchone()[0]
    assert riskiest_left <= least_checked * 2 + 1      # a checked string's score is halved


def test_runs_all_phases_until_done(project):
    project.update_settings({"review_share": 100})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["glossary", "translate", "review"], "lanes": 2})
    wait_done(r)
    assert r.status == "done", r.message
    c = counts(project)
    assert c.get("new", 0) == 0 and c.get("claimed", 0) == 0
    assert c.get("checked", 0) >= 15
    g = {s: n for s, n in project.conn.execute("SELECT status, count(*) FROM glossary GROUP BY status")}
    assert g.get("candidate", 0) == 0 and g.get("proposed", 0) >= 3
    assert project.conn.execute("SELECT count(*) FROM glossary WHERE term='Testterm'").fetchone()[0] == 1
    origins = {o for (o,) in project.conn.execute("SELECT DISTINCT origin FROM units WHERE status='checked'")}
    assert origins <= {"agent:antigravity/fake-1", "propagated", "review:antigravity/fake-1"}
    use = project.conn.execute("SELECT sum(calls), sum(saved), sum(tokens_in) FROM usage").fetchone()
    assert use[0] >= 3 and use[1] >= 15 and use[2] > 0
    assert (project.folder / "logs" / "runner.log").is_file()


def test_few_failed_lines_go_back_to_the_queue(project, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "partial")
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "rules"})
    wait_done(r)
    rows = project.conn.execute("SELECT status, attempts FROM units WHERE kind='rules'").fetchall()
    assert all(s["status"] == "translated" for s in rows)
    assert sum(s["attempts"] for s in rows) == 2  # deferred once, done in the next batch
    assert not any("round 2" in e["text"] for e in r.log_lines)
    assert any("back to the queue for a later batch" in e["text"] for e in r.log_lines)


def test_safety_filter_block_is_isolated(project, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "block_line")
    project.update_settings({"antigravity_fallbacks": ""})  # no other model: the line must be found by splitting
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "rules", "max_batches": 1})
    wait_done(r)
    rows = {x["source"]: x for x in project.conn.execute("SELECT source, status, flags FROM units WHERE kind='rules'")}
    bad = next(s for s in rows if "Blinded" in s)
    assert rows[bad]["status"] == "new" and '"blocked"' in rows[bad]["flags"]
    assert all(x["status"] == "translated" for s, x in rows.items() if s != bad)
    texts = " ".join(e["text"] for e in r.log_lines)
    assert "splitting" in texts and "retrying once" not in texts  # small chunks are not retried blindly


def test_refusal_strategy_steps(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    models = r._models("translate")
    clean_sources = {n: f"We should talk about the plan {n}." for n in range(1, 41)}
    big_clean = {"items": list(range(1, 41)), "model": models[0], "tries": 0}
    # 1. Big non-SENSITIVE refusal routes directly to available cross-family CLI fallback
    routed = r._after_block(big_clean, models, 0, clean_sources)
    assert len(routed) == 1
    assert routed[0]["model"] == "claude-sonnet-4-6"
    assert routed[0]["items"] == list(range(1, 41))
    assert "gemini-3.7-flash-low" in routed[0]["tried"]
    assert routed[0]["split_depth"] == 0
    #    Without a cross-family fallback, big zero-output refusal retries once; salvaged skips retry and splits
    no_fallback = [models[0]]
    assert r._after_block(big_clean, no_fallback, 0, clean_sources) == [{**big_clean, "tries": 1, "split_depth": 0}]
    salvaged_split = r._after_block(big_clean, no_fallback, 0, clean_sources, salvaged=True)
    assert [len(h["items"]) for h in salvaged_split] == [20, 20]
    assert all(h["split_depth"] == 1 for h in salvaged_split)

    sources = dict(clean_sources)
    sources[7] = "Get that kid out of here!"
    sources[31] = "You want me to kill your own granddaughter?"
    big = {"items": list(range(1, 41)), "model": models[0], "tries": 0}
    # 2. SENSITIVE match keeps rest on primary and routes risky directly to cross-family CLI
    parts = r._after_block(big, models, 0, sources)
    assert [p["items"] for p in parts] == [[n for n in range(1, 41) if n not in (7, 31)], [7, 31]]
    assert parts[0]["model"] == "gemini-3.7-flash-low"
    assert parts[1]["model"] == "claude-sonnet-4-6"
    assert "gemini-3.7-flash-low" in parts[1]["tried"]

    # 3. If cross-family fallback also refuses risky, bisect on active without bouncing back to primary refuser
    halves = r._after_block(parts[1], models, 0, sources)
    assert [h["items"] for h in halves] == [[7], [31]]
    assert all(h["model"] == "claude-sonnet-4-6" for h in halves)
    assert all(set(h["tried"]) == {"gemini-3.7-flash-low", "claude-sonnet-4-6"} for h in halves)
    assert all(h["split_depth"] == 1 for h in halves)
    assert r._after_block(halves[0], models, 0, sources) == []  # All models refused single line: a person decides
    r.pauses["claude-sonnet-4-6"] = time.time() + 3600           # fallback out of quota
    assert r._after_block({"items": [7], "model": models[0], "tries": 1, "isolated": True}, models, 0, sources) == []


def test_fix_round_repairs_missing_and_broken_lines(project, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "partial")
    monkeypatch.setattr(runner_mod, "FIX_MIN", 0)
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "rules", "max_batches": 1})
    wait_done(r)
    rows = project.conn.execute("SELECT status FROM units WHERE kind='rules'").fetchall()
    assert all(s["status"] == "translated" for s in rows)
    assert any("round 2" in e["text"] for e in r.log_lines)


def test_gives_up_on_impossible_lines(project, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "stubborn")
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "rules", "fix_rounds": 1})
    wait_done(r, timeout=60)
    assert r.status == "done"
    rows = project.conn.execute("SELECT status, attempts FROM units WHERE kind='rules'").fetchall()
    assert all(x["status"] == "new" and x["attempts"] == runner_mod.MAX_ATTEMPTS for x in rows)
    assert r.session["batches"] == runner_mod.MAX_ATTEMPTS


def test_quota_pause_and_resume(project, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "quota_once")
    monkeypatch.setattr(runner_mod, "QUOTA_MARGIN", 0)
    project.update_settings({"antigravity_fallbacks": ""})  # no fallback: the runner has to wait
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    t0 = time.time()
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "narration"})
    wait_done(r)
    assert r.status == "done"
    assert any("Quota reached" in e["text"] for e in r.log_lines)
    assert time.time() - t0 >= 2
    assert counts(project).get("claimed", 0) == 0
    assert project.conn.execute("SELECT status FROM units WHERE kind='narration'").fetchone()[0] == "translated"


def test_state_survives_restart_and_autostarts(project, monkeypatch):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "unit_kind": "book"})
    wait_done(r)
    # simulate "was running when Localie closed"
    from localie.core import db
    conn = db.connect(project.folder / "localie.db")
    state = db.get_meta(conn, "runner")
    state.update(enabled=True, status="running")
    db.set_meta(conn, "runner", state)
    conn.close()
    fresh = Runner(project.folder, exe_override={"antigravity": FAKE})
    assert fresh.enabled and fresh.config["model"] == "fake-1" and fresh.log_lines
    runner_mod._RUNNERS.clear()
    runner_mod._RUNNERS[project.folder.name] = fresh
    assert runner_mod.autostart() == [project.folder.name]
    wait_done(fresh)
    assert fresh.status == "done"


def test_batch_limit_counts_started_batches(project):
    """2 lanes, 'stop after 1 batch': only one batch may start, and it is saved in full."""
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "lanes": 2, "max_batches": 1})
    wait_done(r)
    assert r.status == "stopped" and "1 batch" in r.message
    rows = project.conn.execute("SELECT id, status, report FROM tasks").fetchall()
    assert len(rows) == 1 and json.loads(rows[0]["report"])["saved"] > 0


def test_graceful_stop_finishes_running_batches(project, monkeypatch):
    monkeypatch.setenv("FAKE_DELAY", "2")
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "lanes": 2, "batch_units": 8})
    time.sleep(1.0)              # both lanes are waiting for the model
    r.stop()
    assert r.status == "stopping"
    wait_done(r)
    assert r.status == "stopped" and "finishing the current batches" in r.message
    reports = [json.loads(x["report"]) for x in project.conn.execute("SELECT report FROM tasks")]
    assert len(reports) == 2 and all(x["saved"] > 0 for x in reports)  # nothing thrown away


def test_answer_that_arrived_is_kept_even_when_stopping(project, tmp_path):
    import threading
    stop = threading.Event()
    stop.set()                   # a stop was requested while the model was answering
    reply = runner_mod.call_model("antigravity", FAKE, "fake-1", "## Lines to translate (1)\n1| Hello there.\n",
                                  tmp_path, stop)
    assert reply.failure == "" and reply.text.startswith("1| ")


def _quota_file(tmp_path, gemini_left: float, reset_in: float) -> str:
    from datetime import timezone
    reset = datetime.fromtimestamp(time.time() + reset_in, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    later = datetime.fromtimestamp(time.time() + 86400, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    groups = [{"name": "Gemini Models", "description": "Models within this group: Gemini Flash, Gemini Pro",
               "buckets": [{"window": "weekly", "remaining_fraction": 0.5, "reset_time": later},
                           {"window": "5h", "remaining_fraction": gemini_left, "reset_time": reset}]},
              {"name": "Claude and GPT models", "description": "Models within this group: Claude Opus, Claude Sonnet, GPT-OSS",
               "buckets": [{"window": "5h", "remaining_fraction": 1, "reset_time": later}]}]
    f = tmp_path / "quota.json"
    f.write_text(json.dumps(groups))
    return str(f)


def test_quota_group_pause_and_fallback_to_another_group(project, monkeypatch, tmp_path):
    """Gemini's shared quota is used up: every Gemini model pauses until Antigravity's reported reset,
    and the Claude fallback (another quota group) keeps translating."""
    monkeypatch.setenv("FAKE_QUOTA_FILE", _quota_file(tmp_path, 0.0, 3600))
    monkeypatch.setenv("FAKE_NO_QUOTA_FOR", "gemini")
    monkeypatch.setattr(runner_mod, "QUOTA_MARGIN", 0)
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.start({"engine": "antigravity", "model": "gemini-3.7-flash-low", "lanes": 2, "phases": ["translate"],
             "fallback_models": ["gemini-3.6-flash-low", "claude-sonnet-4-6"]})
    wait_done(r)
    assert r.status == "done"
    assert counts(project).get("new", 0) == 0
    until = r.pauses["gemini-3.7-flash-low"]
    assert abs(until - (time.time() + 3600)) < 120 and r.pauses["gemini-3.6-flash-low"] == until
    assert "claude-sonnet-4-6" not in r.pauses
    used = {m for (m,) in project.conn.execute("SELECT model FROM usage WHERE calls > 0 AND saved > 0")}
    assert used == {"claude-sonnet-4-6"}  # no Gemini request was spent at all
    info = r.info()
    assert info["quota"][0]["name"] == "Gemini Models"


def test_default_fallback_model(project, monkeypatch):
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.8-flash-low", fallback_models=[])
    assert r._models("translate") == ["gemini-3.8-flash-low"]  # default antigravity_fallbacks is empty
    project.update_settings({"antigravity_fallbacks": "fallback-from-settings"})
    r._settings_cache = None
    assert r._models("translate") == ["gemini-3.8-flash-low", "fallback-from-settings"]  # the project setting
    r.config["fallback_models"] = ["gemini-3.6-flash-low"]
    assert r._models("translate") == ["gemini-3.8-flash-low", "gemini-3.6-flash-low"]  # the panel wins
    project.update_settings({"antigravity_fallbacks": ""})
    r._settings_cache = None
    r.config["fallback_models"] = []
    assert r._models("translate") == ["gemini-3.8-flash-low"]


def test_review_never_takes_your_own_edits(project):
    project.conn.execute("UPDATE units SET target='Ελληνικά', status='translated', origin='agent:x' WHERE status='new'")
    project.conn.execute("UPDATE units SET origin='human' WHERE uid='h0003'")
    seen = set()
    while (info := tasks.claim(project, kind="review", agent="test", commands=False)) is not None:
        seen |= {uid for (uid,) in project.conn.execute(
            "SELECT u.uid FROM task_items ti JOIN units u ON u.id = ti.ref_id WHERE ti.task_id=?", (info["id"],))}
        tasks.release(project, info["id"])
        project.conn.execute("UPDATE units SET status='checked' WHERE uid IN (%s)" % ",".join("?" * len(seen)), list(seen))
    assert "h0003" not in seen and len(seen) >= 10


def test_simultaneous_quota_reports_count_once_and_one_lane_tests_first(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="claude", model="m1")  # no provider quota report: falls back to backing off
    reply = runner_mod.Reply(failure="quota", message="Your AI credits balance is too low to continue.")
    for lane in range(5):
        r._failure(reply, "m1", lane, "t1")
    assert r.session["quota_hits"] == 1 and r.quota_streak["m1"] == 1
    assert sum("paused until" in e["text"] for e in r.log_lines) == 1
    assert 500 < r.pauses["m1"] - time.time() <= 600  # first back-off step, not escalated by 5 lanes
    r.pauses["m1"] = time.time() - 1                  # the pause is over
    assert r._pick("translate", lane=0)[0] == "m1"    # one lane tests the model…
    assert r._pick("translate", lane=1)[0] is None    # …the others wait for the result
    r._recovered("m1")
    assert r._pick("translate", lane=1)[0] == "m1"


def test_parse_wait_and_classify():
    now = datetime(2026, 10, 10, 14, 0)
    assert parse_wait("Your quota will reset after 4h3m12s.") == 4 * 3600 + 3 * 60 + 12
    assert parse_wait("Quota exceeded. Please retry in 37.5s.") == 37.5
    assert parse_wait("try again in 5 minutes") == 300
    assert parse_wait("Claude AI usage limit reached|%d" % (time.time() + 600)) == pytest.approx(600, abs=3)
    assert parse_wait("5-hour limit reached ∙ resets 5pm", now=now) == 3 * 3600
    assert parse_wait("usage limit reached, resets at 9:30 am", now=now) == (19 * 60 + 30) * 60
    assert parse_wait("Retry-After: 120") == 120
    assert parse_wait("something went wrong, request id 12345") is None
    assert classify_failure("RESOURCE_EXHAUSTED: quota") == "quota"
    assert classify_failure("429 Too Many Requests") == "rate"
    assert classify_failure("OAuth access token has expired. Please run /login") == "auth"
    assert classify_failure("segfault") == "error"


def test_parse_wait_hardened_durations_iso_and_resets():
    from datetime import timezone

    assert parse_wait("Retry after 4h3m12s") == 14592.0
    assert parse_wait("Please retry after 2 hours") == 7200.0
    assert parse_wait("retry-after: 15m") == 900.0
    assert parse_wait("Retry after 500ms") == 0.5
    assert parse_wait("Retry after 1500 milliseconds") == 1.5
    assert parse_wait("Retry after 2s 500ms") == 2.5

    ref = datetime(2026, 12, 23, 23, 0, 0, tzinfo=timezone.utc)
    assert parse_wait("Retry after 2026-12-23T23:30:00Z", now=ref) == 1800.0
    # Past ISO after "Retry after" must not truncate to bare year 2026.0
    assert parse_wait("Retry after 2020-01-01T00:00:00Z", now=ref) is None
    # Unsupported units after "Retry after" must not truncate to bare seconds
    assert parse_wait("Retry after 2 days") is None
    assert parse_wait("Retry-After: 120.") == 120.0

    now = datetime(2026, 10, 10, 14, 0)
    assert parse_wait("Quota resets 5 times per day", now=now) is None
    assert parse_wait("Quota resets at 12:99", now=now) is None
    assert parse_wait("Quota resets at 25:00", now=now) is None
    assert parse_wait("Quota resets at 13pm", now=now) is None
    assert parse_wait("Quota resets at 14:30", now=now) == 1800.0


def test_classify_failure_agy_multi_json_and_resource_exhausted():
    # Multi-JSON Antigravity auth error with trailing tool step JSON
    assert classify_failure(
        'AGY_ERROR: {"status": "PERMISSION_DENIED", "error_code": 403} {"step_type": "tool", "state": "ERROR"}'
    ) == "auth"
    # Truncated / plain 403 / PERMISSION_DENIED still recognized as auth
    assert classify_failure('AGY_ERROR: {"status": "PERMISSION_DENIED", "error_code": 403') == "auth"
    assert classify_failure("HTTP status 403: PERMISSION_DENIED") == "auth"
    # Non-dict JSON after AGY_ERROR does not crash
    assert classify_failure('AGY_ERROR: [1, 2, 3] 429 Too Many Requests') == "rate"

    # Transient RESOURCE_EXHAUSTED 429 rate limits classify as rate, not quota
    assert classify_failure(
        'AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "error_code": 429, "message": "Rate limit exceeded, try again in 10s"}'
    ) == "rate"
    assert classify_failure(
        'AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "error_code": 429, "message": "Too many requests"}'
    ) == "rate"
    assert classify_failure(
        'AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "error_code": 429, "message": "Too many requests"} {"step_type": "tool", "state": "ERROR"}'
    ) == "rate"
    assert classify_failure("RESOURCE_EXHAUSTED: Too many requests") == "rate"

    # Real quota / credit exhaustion still classifies as quota
    assert classify_failure("RESOURCE_EXHAUSTED: quota") == "quota"
    assert classify_failure(
        'AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "error_code": 429, "message": "Quota exceeded for this model"}'
    ) == "quota"
    assert classify_failure(
        'AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "error_code": 429, "message": "Out of credits"}'
    ) == "quota"


def test_parse_reply_and_apply(tmp_path):
    reply = "```\n1| Πρώτο\n2| Δεύτερο\\nμε αλλαγή\n2.f| Δεύτερη\n9| άσχετο\n+ Shadowheart | Σάντοουχαρτ | character | feminine\n```"
    updates, terms = tasks.parse_reply(reply, allowed={1, 2, 3})
    assert updates == {1: {"text": "Πρώτο"}, 2: {"text": "Δεύτερο\nμε αλλαγή", "f": "Δεύτερη"}}
    assert terms == [{"term": "Shadowheart", "translation": "Σάντοουχαρτ", "type": "character", "gender": "feminine"}]
    (tmp_path / tasks.WORK).write_text("# head\n1| One\n\n# note\n2| Two\n3| Three\n", encoding="utf-8")
    tasks.apply_lines(tmp_path, "translate", updates)
    assert (tmp_path / tasks.WORK).read_text(encoding="utf-8") == \
        "# head\n1| Πρώτο\n\n# note\n2| Δεύτερο\\nμε αλλαγή\n2.f| Δεύτερη\n3| Three\n"


def _make_generic_project(tmp_path: Path, monkeypatch) -> Project:
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    src = tmp_path / "project_source"
    (src / "originals").mkdir(parents=True)
    (src / "originals" / "en.json").write_text(json.dumps({"line_1": "Hello"}), encoding="utf-8")
    manifest = {"title": "Idle Test", "resources": [{"id": "r1", "path": "text/en.json", "format": "json",
                                                     "original": "originals/en.json", "options": {}}]}
    (src / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    p = Project.create("Idle Test", "generic", "Greek", "el", source_path=str(src / "manifest.json"))
    return p


@pytest.mark.parametrize("active_quota", [False, True])
def test_idle_lane0_tick_avoids_manifest_reads_and_redundant_stats(tmp_path, monkeypatch, active_quota):
    p = _make_generic_project(tmp_path, monkeypatch)
    try:
        p.update_settings({"antigravity_fallbacks": "gemini-3.6-flash-low, claude-sonnet-4-6"})
        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.config.update(engine="antigravity", model="gemini-3.7-flash-low",
                        phases=["glossary", "translate", "review"], lanes=2)
        if active_quota:
            from datetime import timezone
            later = datetime.fromtimestamp(time.time() + 3600, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            r.quota = {
                "fetched": time.time(),
                "groups": [
                    {"name": "Gemini Models", "description": "Models within this group: Gemini Flash, Gemini Pro",
                     "buckets": [{"window": "5h", "remaining_fraction": 0.5, "reset_time": later}]},
                    {"name": "Claude and GPT models",
                     "description": "Models within this group: Claude Opus, Claude Sonnet, GPT-OSS",
                     "buckets": [{"window": "5h", "remaining_fraction": 1.0, "reset_time": later}]},
                ],
            }
        else:
            r.quota = {"fetched": time.time(), "groups": []}

        # Keep another lane marked busy so lane 0 stays idle after checking work for all phases.
        r.lanes[1] = {"state": "working", "task": "t-other"}
        monkeypatch.setattr(r, "_prepare", lambda proj: r.ready.set())

        orig_stat = Path.stat
        orig_read_text = Path.read_text
        recording = False
        stats: list[Path] = []
        reads: list[Path] = []

        def counted_stat(self, *args, **kwargs):
            if recording:
                stats.append(self)
            return orig_stat(self, *args, **kwargs)

        def counted_read_text(self, *args, **kwargs):
            if recording:
                reads.append(self)
            return orig_read_text(self, *args, **kwargs)

        ticks = 0

        def fake_sleep(_seconds: float) -> None:
            nonlocal ticks, recording
            ticks += 1
            if ticks == 1:
                # Tick 1 warmed up _settings_cache; measure tick 2 as a steady-state idle lane-0 tick.
                recording = True
            else:
                recording = False
                r.stop_event.set()

        monkeypatch.setattr(Path, "stat", counted_stat)
        monkeypatch.setattr(Path, "read_text", counted_read_text)
        monkeypatch.setattr(r, "_sleep", fake_sleep)

        r._lane(0)

        assert ticks == 2
        manifest_reads = [path for path in reads if path.name == "manifest.json"]
        project_stats = [path for path in stats if path.name == "project.json"]
        project_reads = [path for path in reads if path.name == "project.json"]
        assert manifest_reads == []
        assert len(project_stats) <= 1
        assert project_reads == []
    finally:
        p.close()


def test_maybe_export_triggers_with_cached_settings_and_reloads_on_change(tmp_path, monkeypatch):
    p = _make_generic_project(tmp_path, monkeypatch)
    try:
        # Remove export_mode/export_min_gap/export_interval from raw project.json to verify fallback defaults.
        cfg_path = p.folder / "project.json"
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        for k in ("export_mode", "export_min_gap", "export_interval"):
            raw["settings"].pop(k, None)
        cfg_path.write_text(json.dumps(raw), encoding="utf-8")

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        exported: list[tuple[int, bool]] = []
        monkeypatch.setattr(r, "_export", lambda pending, final: exported.append((pending, final)))

        # Default mode is "manual": never exports even with unexported lines.
        r.unexported = 5
        r.last_export = 0.0
        r.maybe_export()
        assert exported == []

        # Live reload on disk: switch to automatic batch export with a game_dir.
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        p.update_settings({"export_mode": "batch", "game_dir": str(game_dir)})
        # Bump mtime explicitly in case filesystem timestamp granularity matches the prior write.
        st = cfg_path.stat()
        import os
        os.utime(cfg_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

        # Recent export within default 3-minute gap: skipped unless final=True.
        r.last_export = time.time()
        r.maybe_export()
        assert exported == []

        # Elapsed past default 3-minute gap with positive unexported count: triggers export thread.
        r.last_export = time.time() - 4 * 60
        r.maybe_export()
        assert r.export_thread is not None
        r.export_thread.join(timeout=5)
        assert exported == [(5, False)]
    finally:
        p.close()


def test_fix_prompt_filters_glossary_and_preserves_static_prefix(project):
    # Include both DB-shaped entries (with id) and synthetic entries without id.
    entries = [
        {**({"id": i} if i % 2 else {}), "term": f"EldritchRelic{i}", "translation": f"Κειμήλιο{i}",
         "type": "item", "gender": "neuter", "status": "approved", "case_sensitive": 0, "keep_original": 0}
        for i in range(1, 26)
    ]
    sources = {i: f"Carry the EldritchRelic{i} across the bridge." for i in range(1, 26)}
    sources[26] = "A quiet evening by the campfire."
    ctx = {"glossary": entries}
    report = {
        "remaining": [2, 5],
        "errors": {9: [{"msg": "missing tag"}], 14: [{"msg": "wrong glossary term"}]},
    }
    current = {9: "Μετέφερε το Κειμήλιο9.", 14: "Λάθος όρος."}

    prompt = prompts.fix_prompt(project, "translate", ctx, report, sources, current)
    static = prompts._static(project, "translate")
    assert prompt.startswith(static)

    # All terms in target lines (remaining | errors) are preserved; unrelated terms are dropped.
    for n in (2, 5, 9, 14):
        assert f"- EldritchRelic{n} → Κειμήλιο{n}" in prompt
    for n in range(1, 26):
        if n not in (2, 5, 9, 14):
            assert f"- EldritchRelic{n} →" not in prompt

    # Significant character reduction compared to sending the full batch glossary.
    full_section = prompts._glossary_section(entries)
    filtered_section = prompts._glossary_section(prompts.filter_glossary(project, entries, [2, 5, 9, 14], sources))
    assert len(filtered_section) < len(full_section) * 0.3

    # When zero glossary terms match the target lines, the glossary section is cleanly omitted.
    empty_prompt = prompts.fix_prompt(project, "translate", ctx, {"remaining": [26], "errors": {}}, sources, {})
    assert empty_prompt.startswith(static)
    assert "## Glossary terms in these lines" not in empty_prompt


def test_after_block_filters_chunk_ctx_and_preserves_static_prefix(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    models = r._models("translate")

    entries = [
        {"id": i, "term": f"MoonstoneArtifact{i}", "translation": f"Τεχνούργημα{i}",
         "type": "item", "gender": "neuter", "status": "approved", "case_sensitive": 0, "keep_original": 0}
        for i in range(1, 31)
    ]
    sources = {i: f"Inspect the MoonstoneArtifact{i} inside the vault." for i in range(1, 31)}
    sources[7] = "Get that kid away from the MoonstoneArtifact7!"
    sources[22] = "Protect the child near the campfire."
    examples = [
        {"source": f"Inspect the MoonstoneArtifact{i} inside the old vault.", "target": f"Εξέτασε το Τεχνούργημα{i}."}
        for i in range(1, 31)
    ]
    examples.append({"source": "Get that kid away from the MoonstoneArtifact7 now!", "target": "Πάρε αυτό το παιδί μακριά!"})
    ctx = {
        "glossary": entries,
        "examples": examples,
        "kinds": ["dialog"] * 30,
        "speakers": ["Narrator"] * 30,
        "groups": [""] * 30,
    }
    orig_glossary_len = len(ctx["glossary"])
    orig_examples_len = len(ctx["examples"])

    # Step 2: sensitive-line isolation splits rest and risky [7, 22] with filtered ctx,
    # routing small risky chunk directly to cross-family CLI fallback.
    big = {"items": list(range(1, 31)), "model": models[0], "tries": 0}
    parts = r._after_block(big, models, 0, sources, project=project, ctx=ctx)
    assert [p["items"] for p in parts] == [[n for n in range(1, 31) if n not in (7, 22)], [7, 22]]
    assert len(ctx["glossary"]) == orig_glossary_len and len(ctx["examples"]) == orig_examples_len  # original ctx untouched

    risky_chunk = parts[1]
    assert risky_chunk["model"] == "claude-sonnet-4-6"
    assert "gemini-3.7-flash-low" in risky_chunk["tried"]
    assert [g["term"] for g in risky_chunk["ctx"]["glossary"]] == ["MoonstoneArtifact7"]
    assert all("MoonstoneArtifact7" in ex["source"] for ex in risky_chunk["ctx"]["examples"])
    assert len(risky_chunk["ctx"]["examples"]) >= 1

    # Step 3: small non-isolated chunk fallback preserves its already-filtered chunk ctx.
    small_with_ctx = {"items": [7, 22], "model": models[0], "tries": 1, "isolated": True, "ctx": risky_chunk["ctx"]}
    alt = r._after_block(small_with_ctx, models, 0, sources, project=project, ctx=ctx)
    assert alt[0]["model"] == "claude-sonnet-4-6" and alt[0]["ctx"] is risky_chunk["ctx"]

    # Step 4: binary halving down to 1-line chunks stays on active fallback (no primary bounce)
    # and re-filters glossary and TM examples per chunk.
    halves = r._after_block(risky_chunk, models, 0, sources, project=project, ctx=ctx)
    assert [h["items"] for h in halves] == [[7], [22]]
    assert all(h["model"] == "claude-sonnet-4-6" for h in halves)
    assert all(set(h["tried"]) == {"gemini-3.7-flash-low", "claude-sonnet-4-6"} for h in halves)
    assert all(h["split_depth"] == 1 for h in halves)

    chunk_7, chunk_22 = halves
    assert [g["term"] for g in chunk_7["ctx"]["glossary"]] == ["MoonstoneArtifact7"]
    assert len(chunk_7["ctx"]["examples"]) >= 1
    assert chunk_22["ctx"]["glossary"] == []
    assert chunk_22["ctx"]["examples"] == []

    # Compare 1-line translate_prompt with filtered ctx vs unfiltered full-batch ctx.
    static = prompts._static(project, "translate")
    p7_filtered = prompts.translate_prompt(project, chunk_7["ctx"], chunk_7["items"], sources)
    p7_full = prompts.translate_prompt(project, ctx, chunk_7["items"], sources)
    assert p7_filtered.startswith(static) and p7_full.startswith(static)
    assert "- MoonstoneArtifact7 → Τεχνούργημα7" in p7_filtered
    assert "Get that kid away from the MoonstoneArtifact7 now!" in p7_filtered
    assert len(p7_filtered) < len(p7_full)
    assert len(p7_filtered) - len(static) < (len(p7_full) - len(static)) * 0.25

    # Line 22 matches no glossary terms or TM examples: both sections are omitted cleanly.
    p22_filtered = prompts.translate_prompt(project, chunk_22["ctx"], chunk_22["items"], sources)
    assert p22_filtered.startswith(static)
    assert "## Glossary terms in these lines" not in p22_filtered
    assert "## Lines translated earlier" not in p22_filtered


def test_prompt_parts_splitting_preserves_combined_prompt(project):
    info = tasks.claim(project, kind="translate", agent="test", max_units=5, commands=False)
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources = {int(k): v for k, v in manifest["sources"].items()}
    items = sorted(sources)
    ctx = tasks.batch_context(task)

    t_parts = prompts.translate_prompt_parts(project, ctx, items, sources)
    assert t_parts.static == prompts._static(project, "translate")
    assert "## Game context" in t_parts.static
    assert "## Game context" not in t_parts.batch
    assert "## Lines to translate" in t_parts.batch
    assert t_parts.combined == prompts.translate_prompt(project, ctx, items, sources)

    report = {"remaining": [items[0]], "errors": {items[-1]: [{"msg": "missing tag"}]}}
    current = {items[-1]: "broken"}
    f_parts = prompts.fix_prompt_parts(project, "translate", ctx, report, sources, current)
    assert f_parts.static == prompts._static(project, "translate")
    assert "## Lines to fix" in f_parts.batch and "## Game context" not in f_parts.batch
    assert f_parts.combined == prompts.fix_prompt(project, "translate", ctx, report, sources, current)

    r_parts = prompts.review_prompt_parts(project, ctx, items, sources, {n: "Μετάφραση" for n in items}, {})
    assert r_parts.static == prompts._static(project, "review")
    assert "## Items to review" in r_parts.batch and "## Game context" not in r_parts.batch
    assert r_parts.combined == prompts.review_prompt(project, ctx, items, sources, {n: "Μετάφραση" for n in items}, {})
    tasks.release(project, info["id"])

    g_info = tasks.claim(project, kind="glossary", agent="test", max_units=5, commands=False)
    g_manifest = json.loads((Path(g_info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    g_ids = [g_manifest["items"][str(n)] for n in sorted(int(k) for k in g_manifest["items"])]
    g_rows = [project.conn.execute("SELECT * FROM glossary WHERE id=?", (i,)).fetchone() for i in g_ids]
    g_items = list(range(1, len(g_rows) + 1))
    g_parts = prompts.glossary_prompt_parts(project, g_rows, g_items)
    assert g_parts.static == prompts._static(project, "glossary")
    assert "## Candidate terms" in g_parts.batch and "## Game context" not in g_parts.batch
    assert g_parts.combined == prompts.glossary_prompt(project, g_rows, g_items)
    tasks.release(project, g_info["id"])


def test_runner_prompt_review_fix_round_keeps_review_static_prefix(project):
    project.conn.execute("UPDATE units SET status='translated', target='Δοκιμή.' WHERE status='new'")
    project.conn.commit()
    info = tasks.claim(project, kind="review", agent="test", max_units=3, commands=False)
    assert info is not None
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    folder = Path(task["path"])
    manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources = {int(k): v for k, v in manifest["sources"].items()}
    items = sorted(sources)
    ctx = tasks.batch_context(task)

    r = Runner(project.folder, exe_override={"claude": FAKE})
    report = {
        "remaining": [],
        "errors": {items[0]: [{"msg": "missing tag"}]},
        "lines": {items[0]: {"text": "Σπασμένη."}},
    }
    p0 = r._prompt(project, "review", 0, items, ctx, sources, report, manifest, folder)
    p1 = r._prompt(project, "review", 1, [items[0]], ctx, sources, report, manifest, folder)

    assert p0.static == p1.static == prompts._static(project, "review")
    assert p0.static.encode("utf-8") == p1.static.encode("utf-8")
    assert "## Items to review" in p0.batch
    assert "## Lines to fix" in p1.batch
    assert "N| corrected translation" in p1.batch
    assert "`OK`" in p1.batch
    assert prompts.CONVERSATION_NOTES in p0.static
    assert prompts.CONVERSATION_NOTES not in p0.batch
    assert prompts.CONVERSATION_NOTES not in p1.batch
    tasks.release(project, info["id"])


def test_build_command_claude_system_prompt_and_length_fallback():
    parts = prompts.PromptParts(static="Static guide and style rules.", batch="## Lines to translate (1)\n1| Hello")
    cmd, stdin, _ = runner_mod.build_command("claude", ["claude"], "claude-sonnet-4-6", parts)
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in cmd
    assert cmd[cmd.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    assert cmd[cmd.index("--system-prompt") + 1] == parts.static
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-4-6"
    assert stdin == parts.batch + "\n"
    assert parts.static not in stdin

    # Oversized static prompt (> Windows CreateProcess safe threshold) falls back to stdin
    huge_static = "S" * (runner_mod.CLAUDE_SYSTEM_PROMPT_MAX_CHARS + 100)
    huge_parts = prompts.PromptParts(static=huge_static, batch="## Lines to translate (1)\n1| Hi")
    cmd_fb, stdin_fb, _ = runner_mod.build_command("claude", ["claude"], "claude-sonnet-4-6", huge_parts)
    assert cmd_fb[cmd_fb.index("--system-prompt") + 1] == runner_mod.CLAUDE_SYSTEM
    assert stdin_fb == huge_parts.combined

    # Plain string prompt keeps CLAUDE_SYSTEM stub
    cmd_plain, stdin_plain, _ = runner_mod.build_command("claude", ["claude"], "", "Plain prompt")
    assert cmd_plain[cmd_plain.index("--system-prompt") + 1] == runner_mod.CLAUDE_SYSTEM
    assert stdin_plain == "Plain prompt"


def test_build_command_antigravity_flag_probing_and_degradation(tmp_path):
    import threading

    help_count = tmp_path / "help_count.txt"
    cli = tmp_path / "fake_agy_flags.py"
    cli.write_text(
        "import json, pathlib, sys\n"
        f"cnt = pathlib.Path({str(help_count)!r})\n"
        "if '--help' in sys.argv:\n"
        "    cnt.write_text(str(int(cnt.read_text()) + 1 if cnt.exists() else 1))\n"
        "    print('Usage: agy [options]\\n  --no-tools  disable tools\\n  --no-mcp  disable mcp\\n  --no-workspace  no ctx')\n"
        "    sys.exit(0)\n"
        "if '--no-tools' in sys.argv:\n"
        "    sys.stderr.write('error: unknown option --no-tools\\n')\n"
        "    sys.exit(2)\n"
        "msg = json.loads(sys.stdin.readline())\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '1| Γειά', "
        "'usage': {'input_tokens': 12, 'output_tokens': 4}}}))\n",
        encoding="utf-8",
    )
    exe = [sys.executable, str(cli)]
    parts = prompts.PromptParts(static="Static guide", batch="1| Hello")

    cmd1, stdin1, _ = runner_mod.build_command("antigravity", exe, "m1", parts)
    cmd2, _, _ = runner_mod.build_command("antigravity", exe, "m1", parts)
    assert "--disable-slash-commands" in cmd1
    assert "--no-tools" in cmd1 and "--no-mcp" in cmd1 and "--no-workspace" in cmd1
    assert cmd1 == cmd2
    assert int(help_count.read_text()) == 1  # probed once per process
    assert json.loads(stdin1)["message"]["content"] == parts.combined

    # Runtime unknown-flag rejection degrades safely, retries without optional flags, and remembers the rejection
    reply = runner_mod.call_model("antigravity", exe, "m1", parts, tmp_path, threading.Event())
    assert reply.failure == "" and reply.text == "1| Γειά"
    assert reply.tokens_in == 12 and reply.tokens_out == 4
    cmd3, _, _ = runner_mod.build_command("antigravity", exe, "m1", parts)
    assert "--disable-slash-commands" in cmd3
    assert "--no-tools" not in cmd3


def test_gemini_minimal_harness_isolation_and_nested_stats(tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv("GEMINI_CLI_TRUST_WORKSPACE", "true")
    record = tmp_path / "gemini_record.json"
    work_dir = tmp_path / "project_with_files"
    work_dir.mkdir()
    (work_dir / "secret.txt").write_text("should not be indexed", encoding="utf-8")

    fake_gemini = tmp_path / "fake_gemini.py"
    fake_gemini.write_text(
        "import json, os, pathlib, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('Options:\\n  --extensions <list>  extensions\\n  --allowed-mcp-server-names <list>  mcp')\n"
        "    sys.exit(0)\n"
        "prompt = sys.stdin.read()\n"
        f"pathlib.Path({str(record)!r}).write_text(json.dumps({{\n"
        "    'cwd': os.getcwd(),\n"
        "    'files': os.listdir('.'),\n"
        "    'trust_env': os.environ.get('GEMINI_CLI_TRUST_WORKSPACE'),\n"
        "    'system_md': os.environ.get('GEMINI_SYSTEM_MD'),\n"
        "    'system_md_text': pathlib.Path(os.environ['GEMINI_SYSTEM_MD']).read_text(encoding='utf-8') if os.environ.get('GEMINI_SYSTEM_MD') else None,\n"
        "    'argv': sys.argv[1:],\n"
        "    'prompt': prompt,\n"
        "}))\n"
        "print(json.dumps({'type': 'message', 'role': 'assistant', 'content': '1| Κόσμε\\n'}))\n"
        "print(json.dumps({'type': 'result', 'status': 'success', 'stats': {'models': {\n"
        "    'gemini-2.5-flash': {'tokens': {'prompt': 1000, 'cached': 200, 'candidates': 150, 'thoughts': 30}},\n"
        "    'gemini-2.5-flash-lite': {'tokens': {'input': 80, 'cached': 20, 'output': 40, 'thoughts': 10}},\n"
        "}}}))\n",
        encoding="utf-8",
    )
    exe = [sys.executable, str(fake_gemini)]
    parts = prompts.PromptParts(static="Static guide", batch="1| World")

    cmd, stdin, env = runner_mod.build_command("gemini", exe, "gemini-2.5-flash", parts)
    assert "GEMINI_CLI_TRUST_WORKSPACE" not in env
    assert cmd[cmd.index("--extensions") + 1] == "none"
    assert cmd[cmd.index("--allowed-mcp-server-names") + 1] == ""
    assert cmd[cmd.index("-m") + 1] == "gemini-2.5-flash"
    assert stdin == parts.combined

    reply = runner_mod.call_model("gemini", exe, "gemini-2.5-flash", parts, work_dir, threading.Event())
    assert reply.failure == ""
    assert reply.text == "1| Κόσμε\n"
    assert reply.tokens_in == 1000 + 80
    assert reply.cached_in == 200 + 20
    assert reply.cached_tokens == 200 + 20
    assert reply.tokens_out == (150 + 30) + (40 + 10)
    assert reply.cached_in == 200 + 20

    seen = json.loads(record.read_text(encoding="utf-8"))
    assert seen["trust_env"] is None
    assert seen["system_md"] is not None
    assert seen["system_md_text"] == parts.static
    assert seen["prompt"] == parts.batch + "\n"
    assert parts.static not in seen["prompt"]
    assert Path(seen["cwd"]) != work_dir
    assert seen["files"] == []
    assert not Path(seen["cwd"]).exists()  # scratch dir cleaned up after subprocess exit
    assert not Path(seen["system_md"]).exists()  # GEMINI_SYSTEM_MD file cleaned up too


def test_extract_usage_nested_gemini_and_flat_claude():
    # Claude Code flat usage splits uncached (input + cache_creation) and cached (cache_read)
    # Claude Code flat usage keeps cache_read_input_tokens in cached_in
    claude_ev = {
        "type": "result",
        "usage": {
            "input_tokens": 400,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 250,
            "output_tokens": 90,
        },
    }
    assert runner_mod._extract_usage(claude_ev) == (650, 1000, 90)
    assert runner_mod._extract_usage(claude_ev) == (650, 1000, 90)

    # Gemini nested stats.models with mixed counter names and zero uncached input
    gemini_ev = {
        "type": "result",
        "stats": {
            "models": {
                "m1": {"tokens": {"input": 0, "cached": 500, "output": 120, "thoughts": 30}},
                "m2": {"tokens": {"input_tokens": 300, "output_tokens": 80}},
                "m3": {"tokens": {"prompt": 200, "candidates": 50}},
                "bad": None,
            }
        },
    }
    assert runner_mod._extract_usage(gemini_ev) == (500, 500, 280)

    # Flat stats fallback when models is absent
    flat_stats_ev = {"type": "result", "stats": {"input_tokens": 700, "output_tokens": 140}}
    assert runner_mod._extract_usage(flat_stats_ev) == (700, 0, 140)
    assert runner_mod._extract_usage(gemini_ev) == (500, 500, 280)

    # Flat stats fallback when models is absent
    flat_stats_ev = {"type": "result", "stats": {"input_tokens": 700, "output_tokens": 140}}
    assert runner_mod._extract_usage(flat_stats_ev) == (700, 0, 140)

    # Cached-only Gemini stats should still be returned from models
    cached_only_ev = {
        "type": "result",
        "stats": {"models": {"m1": {"tokens": {"input": 0, "cached": 350, "output": 0}}}},
    }
    assert runner_mod._extract_usage(cached_only_ev) == (0, 350, 0)


def test_claude_cli_call_model_populates_cached_in(tmp_path):
    import threading

    fake_claude = tmp_path / "fake_claude.py"
    fake_claude.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '1| Γειά'}]}}))\n"
        "print(json.dumps({'type': 'result', 'result': '1| Γειά', 'usage': {\n"
        "    'input_tokens': 400,\n"
        "    'cache_read_input_tokens': 1200,\n"
        "    'cache_creation_input_tokens': 150,\n"
        "    'output_tokens': 80,\n"
        "}}))\n",
        encoding="utf-8",
    )
    exe = [sys.executable, str(fake_claude)]
    parts = prompts.PromptParts(static="Static guide", batch="1| Hello")
    reply = runner_mod.call_model("claude", exe, "claude-sonnet-4-5", parts, tmp_path, threading.Event())
    assert reply.failure == ""
    assert reply.text == "1| Γειά"
    assert reply.tokens_in == 550
    assert reply.tokens_out == 80
    assert reply.cached_in == 1200


def test_runner_models_live_validation_and_retired_fallback(project, monkeypatch):
    live = [
        {"id": "live-flash-1", "name": "Live Flash 1"},
        {"id": "live-sonnet-2", "name": "Live Sonnet 2"},
    ]
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: list(live))

    # 1. Default (blank) project settings resolve to first live model and log a warning once
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="", review_model="", fallback_models=[])
    assert r._models("translate") == ["live-flash-1"]
    assert r._models("translate") == ["live-flash-1"]  # repeated call does not spam warnings
    warns = [e["text"] for e in r.log_lines if e["level"] == "warn"]
    assert len(warns) == 1
    assert "live-flash-1" in warns[0]

    # 2. Retired primary + retired CLI fallback + valid live fallback + API fallback
    project.update_settings({
        "antigravity_model": "retired-main-model",
        "antigravity_fallbacks": "retired-fb-model, live-sonnet-2",
        "api_fallbacks": "api:gemini:gemini-2.5-flash",
        "cli_only": False,
    })
    r._settings_cache = None
    r.log_lines.clear()
    r._model_warnings.clear()
    models = r._models("translate")
    assert models == ["live-flash-1", "live-sonnet-2", "api:gemini:gemini-2.5-flash"]
    # Repeated call does not duplicate warnings
    assert r._models("translate") == models
    warns = [e["text"] for e in r.log_lines if e["level"] == "warn"]
    assert any("retired-main-model" in w and "live-flash-1" in w for w in warns)
    assert any("retired-fb-model" in w for w in warns)
    assert len(warns) == 2

    # 3. cli_only still filters out API fallbacks while keeping live CLI models
    project.update_settings({"cli_only": True})
    r._settings_cache = None
    assert r._models("translate") == ["live-flash-1", "live-sonnet-2"]

    # 4. Explicit valid live model is preserved without warning
    r.log_lines.clear()
    r._model_warnings.clear()
    r.config.update(model="live-sonnet-2", review_model="retired-review-model", fallback_models=[])
    project.update_settings({"antigravity_fallbacks": "", "api_fallbacks": ""})
    r._settings_cache = None
    assert r._models("translate") == ["live-sonnet-2"]
    assert [e for e in r.log_lines if e["level"] == "warn"] == []

    # 5. Retired review model falls back to first live model and logs warning
    assert r._models("review") == ["live-flash-1"]
    review_warns = [e["text"] for e in r.log_lines if e["level"] == "warn"]
    assert len(review_warns) == 1
    assert "retired-review-model" in review_warns[0] and "live-flash-1" in review_warns[0]

    # 6. Non-Antigravity engines are unaffected by antigravity_models()
    r.config.update(engine="claude", model="sonnet", review_model="", fallback_models=["opus"])
    assert r._models("translate") == ["sonnet", "opus"]

    # 7. Empty discovery falls back to configured model string without crashing
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])
    r.config.update(engine="antigravity", model="custom-offline-model", fallback_models=["custom-fb"])
    assert r._models("translate") == ["custom-offline-model", "custom-fb"]
def test_resume_now_wakes_sleeping_lane(project):
    import threading

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.pauses["fake-1"] = time.time() + 3600
    r.recovering["fake-1"] = None
    started = threading.Event()

    def _sleeper() -> None:
        started.set()
        r._sleep(60)

    t = threading.Thread(target=_sleeper, daemon=True)
    t.start()
    assert started.wait(timeout=1.0)
    time.sleep(0.05)

    t0 = time.monotonic()
    info = r.resume_now()
    t.join(timeout=1.0)
    elapsed = time.monotonic() - t0

    assert not t.is_alive(), "sleeping lane did not wake within 1 second"
    assert elapsed < 1.0
    assert r.pauses == {}
    assert info["pauses"] == {}
    assert any("Pauses cleared by you" in e["text"] for e in r.log_lines)


def test_all_cli_engines_isolated_in_empty_temp_dir(tmp_path):
    import threading

    task_dir = tmp_path / "live_task"
    task_dir.mkdir()
    for fname in ("BRIEF.md", "source.txt", "context.json", "task.json"):
        (task_dir / fname).write_text("sensitive task file", encoding="utf-8")

    parts = prompts.PromptParts(static="Static localization guide.", batch="1| Hello")

    for engine in ("antigravity", "claude", "gemini"):
        record = tmp_path / f"rec_{engine}.json"
        cli = tmp_path / f"fake_{engine}.py"
        if engine == "antigravity":
            out_line = (
                "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '1| Γειά', "
                "'usage': {'input_tokens': 100, 'cached_input_tokens': 60, 'output_tokens': 10}}}))\n"
            )
        elif engine == "claude":
            out_line = (
                "print(json.dumps({'type': 'result', 'result': '1| Γειά', "
                "'usage': {'input_tokens': 40, 'cache_read_input_tokens': 60, 'output_tokens': 10}}))\n"
            )
        else:
            out_line = (
                "print(json.dumps({'type': 'message', 'role': 'assistant', 'content': '1| Γειά\\n'}))\n"
                "print(json.dumps({'type': 'result', 'status': 'success', "
                "'stats': {'input': 40, 'cached': 60, 'output': 10}}))\n"
            )
        cli.write_text(
            "import json, os, pathlib, sys\n"
            "if '--help' in sys.argv:\n"
            "    print('Usage: cli')\n"
            "    sys.exit(0)\n"
            "sys.stdin.read()\n"
            f"pathlib.Path({str(record)!r}).write_text(json.dumps({{'cwd': os.getcwd(), 'files': os.listdir('.')}}))\n"
            + out_line,
            encoding="utf-8",
        )
        reply = runner_mod.call_model(engine, [sys.executable, str(cli)], "m1", parts, task_dir, threading.Event())
        assert reply.failure == ""
        seen = json.loads(record.read_text(encoding="utf-8"))
        assert Path(seen["cwd"]) != task_dir
        assert seen["files"] == []
        for forbidden in ("BRIEF.md", "source.txt", "context.json", "task.json"):
            assert forbidden not in seen["files"]
        assert not Path(seen["cwd"]).exists()

    # Subprocess error still cleans up the temporary directory
    err_rec = tmp_path / "rec_err.json"
    err_cli = tmp_path / "fake_err.py"
    err_cli.write_text(
        "import json, os, pathlib, sys\n"
        "if '--help' in sys.argv:\n"
        "    sys.exit(0)\n"
        f"pathlib.Path({str(err_rec)!r}).write_text(json.dumps({{'cwd': os.getcwd()}}))\n"
        "sys.stderr.write('boom\\n')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    err_reply = runner_mod.call_model("claude", [sys.executable, str(err_cli)], "m1", parts, task_dir, threading.Event())
    assert err_reply.failure != ""
    err_seen = json.loads(err_rec.read_text(encoding="utf-8"))
    assert not Path(err_seen["cwd"]).exists()


def test_antigravity_system_prompt_probe_and_runtime_fallback(tmp_path):
    import threading

    # 1. Supported --system-prompt sends static via flag and batch-only in user payload
    record = tmp_path / "agy_sys_rec.json"
    cli_ok = tmp_path / "fake_agy_sys_ok.py"
    cli_ok.write_text(
        "import json, pathlib, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('Options:\\n  --no-tools  disable tools\\n  --system-prompt <text>  system prompt')\n"
        "    sys.exit(0)\n"
        "msg = json.loads(sys.stdin.readline())\n"
        f"pathlib.Path({str(record)!r}).write_text(json.dumps({{'argv': sys.argv[1:], 'content': msg['message']['content']}}))\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '1| Γειά', "
        "'usage': {'input_tokens': 100, 'cached_input_tokens': 70, 'output_tokens': 15}}}))\n",
        encoding="utf-8",
    )
    exe_ok = [sys.executable, str(cli_ok)]
    parts = prompts.PromptParts(static="Static guide rules.", batch="1| Hello")

    cmd, stdin, _ = runner_mod.build_command("antigravity", exe_ok, "m1", parts)
    assert cmd[cmd.index("--system-prompt") + 1] == parts.static
    assert json.loads(stdin)["message"]["content"] == parts.batch
    assert parts.static not in json.loads(stdin)["message"]["content"]

    reply = runner_mod.call_model("antigravity", exe_ok, "m1", parts, tmp_path, threading.Event())
    assert reply.failure == "" and reply.text == "1| Γειά"
    seen = json.loads(record.read_text(encoding="utf-8"))
    assert seen["argv"][seen["argv"].index("--system-prompt") + 1] == parts.static
    assert seen["content"] == parts.batch

    # Oversized static falls back to combined payload without passing --system-prompt
    huge_parts = prompts.PromptParts(static="S" * (runner_mod.CLAUDE_SYSTEM_PROMPT_MAX_CHARS + 50), batch="1| Hi")
    cmd_huge, stdin_huge, _ = runner_mod.build_command("antigravity", exe_ok, "m1", huge_parts)
    assert "--system-prompt" not in cmd_huge
    assert json.loads(stdin_huge)["message"]["content"] == huge_parts.combined

    # 2. Runtime rejection of --system-prompt falls back to combined and caches rejection
    calls_rec = tmp_path / "agy_reject_calls.jsonl"
    cli_rej = tmp_path / "fake_agy_sys_rej.py"
    cli_rej.write_text(
        "import json, pathlib, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('Options:\\n  --system-prompt <text>  system prompt')\n"
        "    sys.exit(0)\n"
        "msg = json.loads(sys.stdin.readline())\n"
        f"with open({str(calls_rec)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], 'content': msg['message']['content']}) + '\\n')\n"
        "if '--system-prompt' in sys.argv:\n"
        "    sys.stderr.write('error: unknown option --system-prompt\\n')\n"
        "    sys.exit(2)\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '1| Γειά', "
        "'usage': {'input_tokens': 50, 'output_tokens': 5}}}))\n",
        encoding="utf-8",
    )
    exe_rej = [sys.executable, str(cli_rej)]
    r_rej = runner_mod.call_model("antigravity", exe_rej, "m1", parts, tmp_path, threading.Event())
    assert r_rej.failure == "" and r_rej.text == "1| Γειά"
    attempts = [json.loads(line) for line in calls_rec.read_text(encoding="utf-8").splitlines()]
    assert len(attempts) == 2
    assert "--system-prompt" in attempts[0]["argv"]
    assert attempts[0]["content"] == parts.batch
    assert "--system-prompt" not in attempts[1]["argv"]
    assert attempts[1]["content"] == parts.combined

    # Rejection is cached: subsequent build_command skips --system-prompt and uses combined
    cmd_after, stdin_after, _ = runner_mod.build_command("antigravity", exe_rej, "m1", parts)
    assert "--system-prompt" not in cmd_after
    assert json.loads(stdin_after)["message"]["content"] == parts.combined


def test_gemini_system_md_empty_static_unsets_env(tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv("GEMINI_SYSTEM_MD", "/preexisting/system.md")
    record = tmp_path / "gemini_empty_static.json"
    cli = tmp_path / "fake_gemini_empty.py"
    cli.write_text(
        "import json, os, pathlib, sys\n"
        "if '--help' in sys.argv:\n"
        "    sys.exit(0)\n"
        "prompt = sys.stdin.read()\n"
        f"pathlib.Path({str(record)!r}).write_text(json.dumps({{'system_md': os.environ.get('GEMINI_SYSTEM_MD'), 'prompt': prompt}}))\n"
        "print(json.dumps({'type': 'message', 'role': 'assistant', 'content': '1| ΟΚ\\n'}))\n"
        "print(json.dumps({'type': 'result', 'status': 'success', 'stats': {'input': 20, 'output': 5}}))\n",
        encoding="utf-8",
    )
    exe = [sys.executable, str(cli)]
    empty_static_parts = prompts.PromptParts(static="", batch="1| OK")
    reply = runner_mod.call_model("gemini", exe, "gemini-2.5-flash", empty_static_parts, tmp_path, threading.Event())
    assert reply.failure == ""
    seen = json.loads(record.read_text(encoding="utf-8"))
    assert seen["system_md"] is None
    assert seen["prompt"] == empty_static_parts.combined


def test_antigravity_cached_token_parsing(tmp_path):
    import threading

    # Direct unit checks for all supported Antigravity usage schemas
    # 1. cached_input_tokens included in input_tokens
    assert runner_mod._extract_antigravity_usage(
        {"input_tokens": 1500, "cached_input_tokens": 1000, "output_tokens": 120, "thinking_tokens": 30}
    ) == (500, 1000, 150)
    # 2. cached_tokens included in input_tokens
    assert runner_mod._extract_antigravity_usage(
        {"input_tokens": 1000, "cached_tokens": 750, "output_tokens": 80}
    ) == (250, 750, 80)
    # 3. cached_input_tokens when input_tokens is already uncached (< cached_input_tokens)
    assert runner_mod._extract_antigravity_usage(
        {"input_tokens": 200, "cached_input_tokens": 1000, "output_tokens": 50}
    ) == (200, 1000, 50)
    # 4. Anthropic-style cache_read_input_tokens + cache_creation_input_tokens (never subtracted from input_tokens)
    assert runner_mod._extract_antigravity_usage(
        {"input_tokens": 1200, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 100, "output_tokens": 90}
    ) == (1300, 500, 90)

    # End-to-end call_model populates reply.tokens_in, reply.cached_in, and reply.cached_tokens without double-counting
    cli = tmp_path / "fake_agy_cache.py"
    cli.write_text(
        "import json, sys\n"
        "if '--help' in sys.argv:\n"
        "    sys.exit(0)\n"
        "sys.stdin.readline()\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '1| Γειά', "
        "'usage': {'input_tokens': 2000, 'cached_input_tokens': 1600, 'output_tokens': 100, 'thinking_tokens': 20}}}))\n",
        encoding="utf-8",
    )
    reply = runner_mod.call_model("antigravity", [sys.executable, str(cli)], "m1", "1| Hi", tmp_path, threading.Event())
    assert reply.failure == ""
    assert reply.tokens_in == 400
    assert reply.cached_in == 1600
    assert reply.cached_tokens == 1600
    assert reply.tokens_in + reply.cached_in == 2000
    assert reply.tokens_out == 120


def test_runner_call_records_cli_cached_in_for_historical_rates(project, tmp_path):
    from localie.core import estimate

    cli = tmp_path / "fake_agy_hist.py"
    cli.write_text(
        "import json, sys\n"
        "if '--help' in sys.argv:\n"
        "    sys.exit(0)\n"
        "sys.stdin.readline()\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '1| Γειά', "
        "'usage': {'input_tokens': 1000, 'cached_input_tokens': 750, 'output_tokens': 200}}}))\n",
        encoding="utf-8",
    )
    exe = [sys.executable, str(cli)]
    r = Runner(project.folder, exe_override={"antigravity": exe})
    r.config.update(engine="antigravity", model="m1")
    reply = r._call(0, "antigravity", exe, "m1", prompts.PromptParts(static="Guide", batch="1| Hello"), tmp_path)
    assert reply.tokens_in == 250
    assert reply.cached_in == 750
    assert r.session["tokens_in"] == 250
    assert r.session["cached_in"] == 750

    # Record enough saved lines to satisfy MIN_HISTORY_SAVED and check _historical_rates
    r._usage("antigravity", "m1", saved=20)
    row = project.conn.execute(
        "SELECT tokens_in, cached_in, tokens_out, saved FROM usage WHERE engine='antigravity' AND model='m1'"
    ).fetchone()
    assert (row["tokens_in"], row["cached_in"], row["tokens_out"], row["saved"]) == (250, 750, 200, 20)

    rates = estimate._historical_rates(project)
    assert rates is not None
    in_per_saved, out_per_saved, cache_ratio = rates
    assert in_per_saved == pytest.approx(1000 / 20)
    assert out_per_saved == pytest.approx(200 / 20)
    assert cache_ratio == pytest.approx(0.75)
def test_prompt_filters_ctx_for_remaining_only_translate_chunks(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})

    def _tok(i: int) -> str:
        return f"tok{chr(97 + (i // 26) % 26)}{chr(97 + i % 26)}"

    entries = [
        {"id": i, "term": f"Sunshard{_tok(i)}", "translation": f"Θραύσμα{i}",
         "type": "item", "gender": "neuter", "status": "approved", "case_sensitive": 0, "keep_original": 0}
        for i in range(1, 25)
    ]
    sources = {i: f"alpha{_tok(i)} beta{_tok(i)} Sunshard{_tok(i)} gamma{_tok(i)}." for i in range(1, 25)}
    sources[25] = "A quiet evening beside the embers."
    examples = [
        {"source": f"alpha{_tok(i)} beta{_tok(i)} Sunshard{_tok(i)} delta{_tok(i)}.", "target": f"Μετέφερε το Θραύσμα{i}."}
        for i in range(1, 25)
    ]
    ctx = {
        "glossary": entries,
        "examples": examples,
        "kinds": ["dialog"] * 25,
        "speakers": ["Narrator"] * 25,
        "groups": [""] * 25,
    }
    orig_glossary = list(ctx["glossary"])
    orig_examples = list(ctx["examples"])
    static = prompts._static(project, "translate")

    # Remaining-only subset filters glossary & TM examples while keeping static prefix byte-identical.
    chunk = [3, 11]
    report = {"remaining": chunk, "errors": {}, "lines": {}}
    parts = r._prompt(project, "translate", 1, chunk, ctx, sources, report, {}, project.folder)
    unfiltered = prompts.translate_prompt_parts(project, ctx, chunk, sources)
    assert parts.static == static
    assert parts.static == unfiltered.static
    for n in chunk:
        assert f"- Sunshard{_tok(n)} → Θραύσμα{n}" in parts.batch
        assert f"alpha{_tok(n)} beta{_tok(n)} Sunshard{_tok(n)} delta{_tok(n)}." in parts.batch
    for n in range(1, 25):
        if n not in chunk:
            assert f"- Sunshard{_tok(n)} →" not in parts.batch
            assert f"alpha{_tok(n)} beta{_tok(n)} Sunshard{_tok(n)} delta{_tok(n)}." not in parts.batch
    assert len(parts.batch) < len(unfiltered.batch) * 0.35
    assert ctx["glossary"] == orig_glossary and ctx["examples"] == orig_examples

    # Zero-match remaining-only chunk omits both glossary and TM example sections cleanly.
    zero_report = {"remaining": [25], "errors": {}, "lines": {}}
    zero_parts = r._prompt(project, "translate", 1, [25], ctx, sources, zero_report, {}, project.folder)
    assert zero_parts.static == static
    assert "## Glossary terms in these lines" not in zero_parts.batch
    assert "## Lines translated earlier" not in zero_parts.batch

    # Full-batch first pass stays unchanged (len(chunk) == len(sources)).
    all_items = list(range(1, 26))
    full_report = {"remaining": all_items, "errors": {}, "lines": {}}
    full_parts = r._prompt(project, "translate", 0, all_items, ctx, sources, full_report, {}, project.folder)
    assert full_parts == prompts.translate_prompt_parts(project, ctx, all_items, sources)


def test_batch_filters_ctx_on_remaining_only_retry_and_resume(project, monkeypatch):
    monkeypatch.setattr(runner_mod, "FIX_MIN", 0)
    static = prompts._static(project, "translate")

    def _tok(n: int) -> str:
        return f"sig{chr(97 + (n // 26) % 26)}{chr(97 + n % 26)}"

    def _build_ctx(sources: dict[int, str], zero_match_line: int | None = None) -> dict:
        entries = []
        examples = []
        for n in sorted(sources):
            if n == zero_match_line:
                continue
            t = _tok(n)
            entries.append({
                "id": n,
                "term": f"Starlight{t}",
                "translation": f"Σιγίλλο{n}",
                "type": "item",
                "gender": "neuter",
                "status": "approved",
                "case_sensitive": 0,
                "keep_original": 0,
            })
            examples.append({
                "source": f"citadel{t} bastion{t} Starlight{t} chronicle{t}.",
                "target": f"Εξέτασε το Σιγίλλο{n} στην αίθουσα {n}.",
            })
        return {
            "glossary": entries,
            "examples": examples,
            "kinds": ["dialog"] * len(sources),
            "speakers": ["Narrator"] * len(sources),
            "groups": [""] * len(sources),
        }

    def _set_task_sources(folder: Path, manifest: dict, new_sources: dict[int, str]) -> None:
        manifest["sources"] = {str(n): text for n, text in new_sources.items()}
        (folder / tasks.MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        (folder / tasks.WORK).write_text(
            "\n".join(f"{n}| {tasks.escape(new_sources[n])}" for n in sorted(new_sources)) + "\n",
            encoding="utf-8",
        )
        for n, text in new_sources.items():
            uid = manifest["items"][str(n)]
            project.conn.execute("UPDATE units SET source=? WHERE id=?", (text, uid))
        project.conn.commit()

    def _tr_line(n: int) -> str:
        word = ["άλφα", "βήτα", "γάμμα", "δέλτα", "έψιλον", "ζήτα", "ήτα", "θήτα", "ιώτα", "κάππα"][n % 10]
        return f"Ξεχωριστή φράση {word} για το Σιγίλλο{n}."

    # 1. Remaining-only retry round: round 1 translates all but 2 lines (no errors), round 2 retries only those 2.
    info = tasks.claim(project, kind="translate", agent="test", max_units=5, commands=False)
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    folder = Path(task["path"])
    manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
    items = sorted(int(k) for k in manifest["sources"])
    assert len(items) >= 4
    sources = {n: f"citadel{_tok(n)} bastion{_tok(n)} Starlight{_tok(n)} vault{_tok(n)}." for n in items}
    _set_task_sources(folder, manifest, sources)
    ctx = _build_ctx(sources)
    orig_glossary = list(ctx["glossary"])
    orig_examples = list(ctx["examples"])

    monkeypatch.setattr(tasks, "batch_context", lambda _task: ctx)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fix_rounds=2)
    r.lanes = {0: {}}
    seen_prompts: list[prompts.PromptParts] = []
    seen_prompt_ctxs: list[dict] = []
    orig_prompt = r._prompt

    def _spy_prompt(proj, phase, round_no, chunk, ch_ctx, srcs, rep, man, fld):
        seen_prompt_ctxs.append(ch_ctx)
        return orig_prompt(proj, phase, round_no, chunk, ch_ctx, srcs, rep, man, fld)

    monkeypatch.setattr(r, "_prompt", _spy_prompt)
    remaining_subset = items[-2:]

    def _fake_call(lane, engine, exe, model, prompt, fld):
        seen_prompts.append(prompt)
        if len(seen_prompts) == 1:
            done = [n for n in items if n not in remaining_subset]
            text = "\n".join(f"{n}| {_tr_line(n)}" for n in done) + "\n"
        else:
            text = "\n".join(f"{n}| {_tr_line(n)}" for n in remaining_subset) + "\n"
        return runner_mod.Reply(text=text, tokens_in=100, tokens_out=40, seconds=0.1)

    monkeypatch.setattr(r, "_call", _fake_call)
    r._batch(project, 0, task, "translate", "fake-1")

    assert len(seen_prompts) == 2
    p1, p2 = seen_prompts
    assert p1.static == static and p2.static == static
    # Round 1 used full ctx; round 2 passed pre-filtered chunk ctx and omitted unrelated entries.
    assert seen_prompt_ctxs[0] is ctx
    assert [g["term"] for g in seen_prompt_ctxs[1]["glossary"]] == [f"Starlight{_tok(n)}" for n in remaining_subset]
    for n in remaining_subset:
        t = _tok(n)
        assert f"- Starlight{t} → Σιγίλλο{n}" in p2.batch
        assert f"citadel{t} bastion{t} Starlight{t} chronicle{t}." in p2.batch
    for n in items:
        if n not in remaining_subset:
            t = _tok(n)
            assert f"- Starlight{t} →" not in p2.batch
            assert f"citadel{t} bastion{t} Starlight{t} chronicle{t}." not in p2.batch
    assert len(p2.batch) < len(p1.batch)
    assert ctx["glossary"] == orig_glossary and ctx["examples"] == orig_examples

    # 2. Resumed batch with zero-match remaining line: first call filters ctx and omits empty sections.
    info2 = tasks.claim(project, kind="translate", agent="test", max_units=5, commands=False)
    task2 = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info2["id"],)).fetchone()
    folder2 = Path(task2["path"])
    manifest2 = json.loads((folder2 / tasks.MANIFEST).read_text(encoding="utf-8"))
    items2 = sorted(int(k) for k in manifest2["sources"])
    assert len(items2) >= 2
    zero_line = items2[-1]
    sources2 = {
        n: ("A quiet night by the river." if n == zero_line else f"citadel{_tok(n)} bastion{_tok(n)} Starlight{_tok(n)} vault{_tok(n)}.")
        for n in items2
    }
    _set_task_sources(folder2, manifest2, sources2)
    # Pre-populate all lines except zero_line to simulate a resumed batch.
    tasks.apply_lines(folder2, "translate", {n: {"text": _tr_line(n)} for n in items2 if n != zero_line})
    ctx2 = _build_ctx(sources2, zero_match_line=zero_line)
    orig_glossary2 = list(ctx2["glossary"])
    orig_examples2 = list(ctx2["examples"])
    monkeypatch.setattr(tasks, "batch_context", lambda _task: ctx2)

    seen_prompts2: list[prompts.PromptParts] = []

    def _fake_call2(lane, engine, exe, model, prompt, fld):
        seen_prompts2.append(prompt)
        return runner_mod.Reply(text=f"{zero_line}| Ήσυχη νύχτα δίπλα στο ποτάμι.\n", tokens_in=50, tokens_out=20, seconds=0.1)

    monkeypatch.setattr(r, "_call", _fake_call2)
    r._batch(project, 0, task2, "translate", "fake-1")

    assert len(seen_prompts2) == 1
    assert seen_prompts2[0].static == static
    assert "## Glossary terms in these lines" not in seen_prompts2[0].batch
    assert "## Lines translated earlier" not in seen_prompts2[0].batch
    assert ctx2["glossary"] == orig_glossary2 and ctx2["examples"] == orig_examples2

    # 3. Empty dict filtered ctx ({}) does not fall back to full ctx in Runner._batch().
    info3 = tasks.claim(project, kind="translate", agent="test", max_units=5, commands=False)
    task3 = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info3["id"],)).fetchone()
    folder3 = Path(task3["path"])
    manifest3 = json.loads((folder3 / tasks.MANIFEST).read_text(encoding="utf-8"))
    items3 = sorted(int(k) for k in manifest3["sources"])
    assert len(items3) >= 2
    sources3 = {n: f"citadel{_tok(n)} bastion{_tok(n)} Starlight{_tok(n)} vault{_tok(n)}." for n in items3}
    _set_task_sources(folder3, manifest3, sources3)
    tasks.apply_lines(folder3, "translate", {n: {"text": _tr_line(n)} for n in items3[:-1]})
    ctx3 = _build_ctx(sources3)
    monkeypatch.setattr(tasks, "batch_context", lambda _task: ctx3)
    monkeypatch.setattr(r, "_chunk_ctx", lambda *args, **kwargs: {})
    seen_prompt_ctxs3: list[dict] = []

    def _spy_prompt3(proj, phase, round_no, chunk, ch_ctx, srcs, rep, man, fld):
        seen_prompt_ctxs3.append(ch_ctx)
        return orig_prompt(proj, phase, round_no, chunk, ch_ctx, srcs, rep, man, fld)

    monkeypatch.setattr(r, "_prompt", _spy_prompt3)
    monkeypatch.setattr(
        r,
        "_call",
        lambda lane, engine, exe, model, prompt, fld: runner_mod.Reply(
            text=f"{items3[-1]}| {_tr_line(items3[-1])}\n", tokens_in=30, tokens_out=10, seconds=0.1
        ),
    )
    r._batch(project, 0, task3, "translate", "fake-1")

    assert seen_prompt_ctxs3 == [{}]
def test_review_clean_safety_blocked_line_stays_translated_and_caps_attempts(tmp_path, monkeypatch):
    from localie.core import db

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    monkeypatch.setenv("FAKE_MODE", "block_line")

    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("blk1", "You are Blinded until the end of your turn."),
            ("ok1", "The quiet road leads to the old harbour town."),
        ],
    )
    p = Project.create("Review Blocked Clean", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        p.update_settings({"review_share": 100, "antigravity_fallbacks": "", "api_fallbacks": ""})
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Είσαι τυφλωμένος μέχρι το τέλος του γύρου σου.', "
                "status='translated', origin='agent:test', risk=80 WHERE uid='blk1'"
            )
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Ο ήσυχος δρόμος οδηγεί στην παλιά πόλη του λιμανιού.', "
                "status='translated', origin='agent:test', risk=50 WHERE uid='ok1'"
            )

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.start({"engine": "antigravity", "model": "fake-1", "phases": ["review"], "auto_guides": False, "auto_fonts": False})
        wait_done(r)
        assert r.status == "done", r.message

        rows = {row["uid"]: row for row in p.conn.execute("SELECT uid, status, attempts, flags FROM units")}
        assert rows["ok1"]["status"] == "checked"
        assert rows["blk1"]["status"] == "translated"
        assert rows["blk1"]["attempts"] == runner_mod.MAX_ATTEMPTS
        blk_flags = json.loads(rows["blk1"]["flags"] or "[]")
        assert any(f.get("code") == "blocked" for f in blk_flags)
        # Blocked line must never be reclaimed in a subsequent review claim
        assert tasks.claim(p, kind="review", agent="test", max_attempts=runner_mod.MAX_ATTEMPTS, commands=False) is None
    finally:
        p.close()


def test_review_errored_safety_blocked_line_preserves_errors_and_caps_attempts(tmp_path, monkeypatch):
    from localie.core import db

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    monkeypatch.setenv("FAKE_MODE", "block_line")

    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("blk_err", "Target becomes <LSTag>Blinded</LSTag> for one turn."),
            ("ok1", "The quiet road leads to the old harbour town."),
        ],
    )
    p = Project.create("Review Blocked Errored", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        p.update_settings({"review_share": 100, "antigravity_fallbacks": "", "api_fallbacks": ""})
        with db.Tx(p.conn):
            # Missing <LSTag> tag in target -> validation error during review
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Ο στόχος τυφλώνεται για έναν γύρο.', "
                "status='translated', origin='agent:test', risk=90 WHERE uid='blk_err'"
            )
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Ο ήσυχος δρόμος οδηγεί στην παλιά πόλη του λιμανιού.', "
                "status='translated', origin='agent:test', risk=50 WHERE uid='ok1'"
            )

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.start({"engine": "antigravity", "model": "fake-1", "phases": ["review"], "auto_guides": False, "auto_fonts": False})
        wait_done(r)
        assert r.status == "done", r.message

        rows = {row["uid"]: row for row in p.conn.execute("SELECT uid, status, attempts, flags FROM units")}
        assert rows["ok1"]["status"] == "checked"
        assert rows["blk_err"]["status"] == "translated"
        assert rows["blk_err"]["attempts"] == runner_mod.MAX_ATTEMPTS
        flags = json.loads(rows["blk_err"]["flags"] or "[]")
        codes = {f.get("code") for f in flags}
        assert "blocked" in codes
        assert any(f.get("level") == "error" for f in flags), flags
        assert tasks.claim(p, kind="review", agent="test", max_attempts=runner_mod.MAX_ATTEMPTS, commands=False) is None
    finally:
        p.close()


def test_review_gives_up_on_unfixable_validation_errors(tmp_path, monkeypatch):
    from localie.core import db

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "calls.txt"))
    monkeypatch.setenv("FAKE_MODE", "stubborn")

    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("bad1", "Deal <LSTag>Fire</LSTag> damage to the target."),
            ("bad2", "Deal <LSTag>Cold</LSTag> damage to the target."),
        ],
    )
    p = Project.create("Review Stubborn", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        p.update_settings({"review_share": 100, "antigravity_fallbacks": "", "api_fallbacks": ""})
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Προκαλεί ζημιά στον στόχο.', "
                "status='translated', origin='agent:test', risk=90"
            )

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.start({"engine": "antigravity", "model": "fake-1", "phases": ["review"], "fix_rounds": 1,
                 "auto_guides": False, "auto_fonts": False})
        wait_done(r, timeout=60)
        assert r.status == "done", r.message

        rows = p.conn.execute("SELECT status, attempts, flags FROM units").fetchall()
        assert all(x["status"] == "translated" and x["attempts"] == runner_mod.MAX_ATTEMPTS for x in rows)
        assert all(any(f.get("level") == "error" for f in json.loads(x["flags"] or "[]")) for x in rows)
        assert r.session["batches"] == runner_mod.MAX_ATTEMPTS
    finally:
        p.close()
def test_classify_failure_unified_block_terms():
    for msg in (
        "Response stopped: PROHIBITED_CONTENT",
        "Request failed due to content_filter trigger",
        "Rejected for policy violation in prompt",
        "Violates content policy guidelines",
    ):
        assert classify_failure(msg) == "blocked", msg


def test_sensitive_regex_covers_horror_and_skips_ordinary_combat():
    for line in (
        "She tried to commit suicide in the cellar.",
        "Stop self-harming before you bleed out.",
        "He hung himself from the rafters with a noose.",
        "They found a severed head and entrails on the altar.",
        "The cultists mutilated, decapitated, and disemboweled the captive.",
        "A cannibalistic ritual of vivisection and gore.",
        "He threatened to slit her throat and flay her alive.",
        "Protect the pregnant woman and her child.",
    ):
        assert runner_mod.SENSITIVE.search(line), f"expected SENSITIVE match: {line!r}"

    for benign in (
        "Kill the goblins with your iron sword!",
        "Attack the guard before he raises the alarm.",
        "Loot the corpse for gold and potions.",
        "Target is Maimed and Blinded until the end of the turn.",
        "You have the guts to challenge the butcher of Baldur's Gate?",
        "The dark demon breathed fire across the battlefield.",
    ):
        assert not runner_mod.SENSITIVE.search(benign), f"unexpected SENSITIVE match: {benign!r}"


def test_salvage_partial_streamed_lines_and_skip_truncated_tail(project, monkeypatch):
    from .fake_agy import greekify

    info = tasks.claim(project, kind="translate", agent="test", max_units=5, commands=False)
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources = {int(k): v for k, v in manifest["sources"].items()}
    items = sorted(sources)
    assert len(items) >= 4

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.lanes[0] = {}
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    calls: list[tuple[str, list[int]]] = []
    after_block_calls: list[tuple[list[int], bool]] = []
    orig_after_block = r._after_block

    def spy_after_block(ch, models, lane, srcs, project=None, ctx=None, salvaged=False):
        after_block_calls.append((list(ch["items"]), salvaged))
        return orig_after_block(ch, models, lane, srcs, project=project, ctx=ctx, salvaged=salvaged)

    def fake_call(lane, engine, exe, model, prompt, cwd):
        matched = [int(m.group(1)) for m in __import__("re").finditer(r"^(\d+)\| ", prompt.dynamic, __import__("re").M)]
        calls.append((model, matched))
        if len(calls) == 1:
            # First two lines complete with newline; third line truncated mid-stream without trailing newline
            partial = (
                f"{items[0]}| {tasks.escape(greekify(sources[items[0]]))}\n"
                f"{items[1]}| {tasks.escape(greekify(sources[items[1]]))}\n"
                "+ HorrorTerm | Όρος Τρόμου | item | neuter\n"
                f"{items[2]}| Κομμένη γραμ"
            )
            return runner_mod.Reply(text=partial, failure="blocked", message="PROHIBITED_CONTENT",
                                    tokens_in=200, tokens_out=40, seconds=0.1)
        body = "\n".join(f"{n}| {tasks.escape(greekify(sources[n]))}" for n in matched) + "\n"
        return runner_mod.Reply(text=body, tokens_in=80, tokens_out=30, seconds=0.1)

    monkeypatch.setattr(r, "_after_block", spy_after_block)
    monkeypatch.setattr(r, "_call", fake_call)

    r._batch(project, 0, task, "translate", "gemini-3.7-flash-low")

    # _after_block received only unsalvaged IDs (excluding items[0] and items[1], keeping truncated items[2])
    assert after_block_calls == [(items[2:], True)]
    # Fallback was asked only for the unsalvaged lines, never re-translating salvaged lines
    assert len(calls) == 2
    assert calls[1] == ("claude-sonnet-4-6", items[2:])
    # Salvaged lines have their primary translations; truncated line got the fallback translation, not "Κομμένη γραμ"
    rows = {
        uid: target for uid, target in project.conn.execute("SELECT uid, target FROM units WHERE status='translated'")
    }
    uid0 = project.conn.execute("SELECT uid FROM units WHERE id=?", (manifest["items"][str(items[0])],)).fetchone()[0]
    uid2 = project.conn.execute("SELECT uid FROM units WHERE id=?", (manifest["items"][str(items[2])],)).fetchone()[0]
    assert rows[uid0] == greekify(sources[items[0]])
    assert rows[uid2] == greekify(sources[items[2]])
    # Glossary term streamed before abort was saved too
    assert project.conn.execute("SELECT count(*) FROM glossary WHERE term='HorrorTerm'").fetchone()[0] == 1
    # Producers attributed salvaged lines to gemini and remaining lines to claude
    saved_by_model = {
        m: s for m, s in project.conn.execute("SELECT model, sum(saved) FROM usage GROUP BY model")
    }
    assert saved_by_model["gemini-3.7-flash-low"] == 2
    assert saved_by_model["claude-sonnet-4-6"] == len(items) - 2


def test_salvage_complete_reply_skips_after_block(project, monkeypatch):
    from .fake_agy import greekify

    info = tasks.claim(project, kind="translate", agent="test", max_units=3, commands=False)
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources = {int(k): v for k, v in manifest["sources"].items()}
    items = sorted(sources)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.lanes[0] = {}
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    after_block_called = False

    def fail_after_block(*args, **kwargs):
        nonlocal after_block_called
        after_block_called = True
        return []

    def fake_call(lane, engine, exe, model, prompt, cwd):
        full = "\n".join(f"{n}| {tasks.escape(greekify(sources[n]))}" for n in items) + "\n"
        return runner_mod.Reply(text=full, failure="blocked", message="safety filter", tokens_in=100, tokens_out=40)

    monkeypatch.setattr(r, "_after_block", fail_after_block)
    monkeypatch.setattr(r, "_call", fake_call)

    r._batch(project, 0, task, "translate", "gemini-3.7-flash-low")
    assert after_block_called is False
    claimed_ids = list(manifest["items"].values())
    placeholders = ",".join("?" * len(claimed_ids))
    assert project.conn.execute(
        f"SELECT count(*) FROM units WHERE id IN ({placeholders}) AND status='translated'", claimed_ids
    ).fetchone()[0] == len(items)


@pytest.mark.parametrize("phase", ["translate", "glossary"])
def test_exit_zero_prose_refusal_triggers_after_block(project, monkeypatch, phase):
    info = tasks.claim(project, kind=phase, agent="test", max_units=3, commands=False)
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    items = sorted(int(k) for k in manifest["sources"])

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.lanes[0] = {}
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    models_seen: list[str] = []

    def fake_call(lane, engine, exe, model, prompt, cwd):
        models_seen.append(model)
        if model == "gemini-3.7-flash-low":
            return runner_mod.Reply(
                text="I'm sorry, I cannot fulfill this request as it goes against my safety guidelines.",
                failure="",
                tokens_in=90,
                tokens_out=20,
            )
        if phase == "glossary":
            body = "\n".join(f"{n}| Όρος {n} | other | neuter" for n in items) + "\n"
        else:
            body = "\n".join(f"{n}| Μετάφραση {n}" for n in items) + "\n"
        return runner_mod.Reply(text=body, failure="", tokens_in=90, tokens_out=30)

    monkeypatch.setattr(r, "_call", fake_call)
    r._batch(project, 0, task, phase, "gemini-3.7-flash-low")

    assert models_seen == ["gemini-3.7-flash-low", "claude-sonnet-4-6"]
    logs = " ".join(e["text"] for e in r.log_lines)
    assert "refused in plain text" in logs
    assert "no usable lines" not in logs


def test_review_phase_empty_updates_does_not_trigger_prose_refusal(project, monkeypatch):
    from localie.core import db
    from .fake_agy import greekify

    with db.Tx(project.conn):
        rows = project.conn.execute("SELECT id, source FROM units WHERE status='new'").fetchall()
        project.conn.executemany(
            "UPDATE units SET target=?, status='translated', origin='agent:x' WHERE id=?",
            [(greekify(row["source"]), row["id"]) for row in rows],
        )
    info = tasks.claim(project, kind="review", agent="test", max_units=3, commands=False)
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    claimed_ids = list(manifest["items"].values())

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.lanes[0] = {}
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    after_block_called = False

    def spy_after_block(*args, **kwargs):
        nonlocal after_block_called
        after_block_called = True
        return []

    monkeypatch.setattr(r, "_after_block", spy_after_block)
    monkeypatch.setattr(r, "_call", lambda *a, **kw: runner_mod.Reply(text="OK", failure=""))
    r._batch(project, 0, task, "review", "gemini-3.7-flash-low")
    assert after_block_called is False
    placeholders = ",".join("?" * len(claimed_ids))
    checked = project.conn.execute(
        f"SELECT count(*) FROM units WHERE id IN ({placeholders}) AND status='checked'", claimed_ids
    ).fetchone()[0]
    assert checked == len(claimed_ids)
def test_after_block_skips_paused_primary_during_bisection_and_retries(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    models = ["gemini-3.7-flash-low", "claude-sonnet-4-6"]
    r.pauses["gemini-3.7-flash-low"] = time.time() + 3600

    sources = {n: f"Plain tactical note {n}." for n in range(1, 41)}
    sources[7] = "Get that kid out of here!"

    # Bisection from fallback model skips paused models[0] and keeps ch["model"] in tried
    ch = {"items": [1, 2, 3, 4], "model": "claude-sonnet-4-6", "tries": 1, "isolated": True}
    halves = r._after_block(ch, models, 0, sources)
    assert [h["items"] for h in halves] == [[1, 2], [3, 4]]
    assert all(h["model"] == "claude-sonnet-4-6" for h in halves)
    assert all("claude-sonnet-4-6" in h["tried"] for h in halves)

    # Large-chunk retry switches away from a paused ch["model"] to the first usable model
    big = {"items": list(range(1, 41)), "model": "gemini-3.7-flash-low", "tries": 0}
    retried = r._after_block(big, models, 0, sources)
    assert len(retried) == 2 and all(c["model"] == "claude-sonnet-4-6" and c["tries"] == 1 for c in retried)

    # Sensitive isolation split also switches away from a paused ch["model"]
    parts = r._after_block({**big, "tries": 1}, models, 0, sources)
    assert len(parts) == 2 and all(p["model"] == "claude-sonnet-4-6" for p in parts)


def test_after_block_keeps_chunk_model_when_all_models_paused(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    models = ["gemini-3.7-flash-low", "claude-sonnet-4-6"]
    r.pauses["gemini-3.7-flash-low"] = time.time() + 3600
    r.pauses["claude-sonnet-4-6"] = time.time() + 3600

    sources = {1: "Plain line 1.", 2: "Plain line 2.", 3: "Plain line 3.", 4: "Plain line 4."}
    ch = {"items": [1, 2, 3, 4], "model": "claude-sonnet-4-6", "tries": 1, "isolated": True}
    outcome = r._after_block(ch, models, 0, sources)
    assert outcome.action == "deferred"
    assert outcome.deferred is True
    assert outcome.blocked is False
    assert outcome.chunks == []
    assert "paused" in outcome.reason
    assert outcome != []

    # Single-line refusal must also defer rather than permanently block when all models are paused
    single = {"items": [1], "model": "claude-sonnet-4-6", "tries": 1, "isolated": True}
    single_outcome = r._after_block(single, models, 0, sources)
    assert single_outcome.action == "deferred"
    assert single_outcome.deferred is True
    assert single_outcome.chunks == []


def test_resume_now_invalidates_quota_cache_and_probes_immediately(project, monkeypatch):
    from datetime import timezone

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=[])
    future = datetime.fromtimestamp(time.time() + 3600, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    r.quota = {
        "fetched": time.time(),
        "groups": [{
            "name": "Gemini Models",
            "description": "Models within this group: Gemini Flash, Gemini Pro",
            "buckets": [{"window": "5h", "remaining_fraction": 0.0, "reset_time": future}],
        }],
    }
    r.pauses["gemini-3.7-flash-low"] = time.time() + 3600
    r.recovering["gemini-3.7-flash-low"] = 0

    probe_calls = 0

    def fake_quota(_exe):
        nonlocal probe_calls
        probe_calls += 1
        return [{
            "name": "Gemini Models",
            "description": "Models within this group: Gemini Flash, Gemini Pro",
            "buckets": [{"window": "5h", "remaining_fraction": 1.0, "reset_time": future}],
        }]

    monkeypatch.setattr(runner_mod, "antigravity_quota", fake_quota)
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])

    info = r.resume_now()
    assert r.quota is None
    assert r.pauses == {}
    assert r.recovering == {}
    assert info["quota"] is None

    model, wait = r._pick("translate", lane=0)
    assert probe_calls == 1
    assert model == "gemini-3.7-flash-low"
    assert wait == 0.0
    assert r.pauses == {}


def test_next_does_not_hold_claim_lock_during_quota_probe(project, monkeypatch):
    import threading
    from datetime import timezone

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=[],
                    phases=["translate"], lanes=2, batch_units=5)
    future = datetime.fromtimestamp(time.time() + 3600, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    probe_entered = threading.Event()
    probe_release = threading.Event()
    claim_lock_states: list[bool] = []

    def blocking_quota(_exe):
        claim_lock_states.append(r.claim_lock.locked())
        probe_entered.set()
        probe_release.wait(timeout=5.0)
        return [{
            "name": "Gemini Models",
            "description": "Models within this group: Gemini Flash, Gemini Pro",
            "buckets": [{"window": "5h", "remaining_fraction": 1.0, "reset_time": future}],
        }]

    monkeypatch.setattr(runner_mod, "antigravity_quota", blocking_quota)
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])

    lane0_res: list[tuple] = []
    lane1_res: list[tuple] = []

    def run_lane0():
        p0 = Project(project.folder)
        try:
            lane0_res.append(r._next(p0, lane=0))
        finally:
            p0.close()

    def run_lane1():
        p1 = Project(project.folder)
        try:
            lane1_res.append(r._next(p1, lane=1))
        finally:
            p1.close()

    t0 = threading.Thread(target=run_lane0, daemon=True)
    t0.start()
    assert probe_entered.wait(timeout=3.0), "lane 0 did not enter antigravity_quota()"
    assert claim_lock_states == [False]
    assert not r.claim_lock.locked()

    # Lane 1 must claim work immediately without waiting for lane 0's quota probe to finish.
    t1 = threading.Thread(target=run_lane1, daemon=True)
    t1.start()
    t1.join(timeout=3.0)
    assert not t1.is_alive(), "lane 1 blocked waiting on lane 0's quota probe"
    assert len(lane1_res) == 1
    task1, phase1, wait1, model1 = lane1_res[0]
    assert task1 is not None and phase1 == "translate" and wait1 == 0.0 and model1 == "gemini-3.7-flash-low"

    probe_release.set()
    t0.join(timeout=3.0)
    assert not t0.is_alive()
    assert len(lane0_res) == 1
    task0, phase0, wait0, model0 = lane0_res[0]
    assert task0 is not None and phase0 == "translate" and wait0 == 0.0 and model0 == "gemini-3.7-flash-low"
    assert task0["id"] != task1["id"]


def test_batch_releases_probe_on_empty_todo_and_after_block_model_switch(project, monkeypatch):
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low",
                    fallback_models=["claude-sonnet-4-6"], fix_rounds=0)
    r.lanes[0] = {"state": "starting", "task": None}

    # Case 1: empty todo list releases recovery probe ownership.
    info1 = tasks.claim(project, kind="translate", agent="runner:antigravity/gemini-3.7-flash-low",
                        max_units=2, commands=False)
    task1 = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info1["id"],)).fetchone()
    r.recovering["gemini-3.7-flash-low"] = 0
    calls_case1 = 0

    def fail_if_called(*_args, **_kwargs):
        nonlocal calls_case1
        calls_case1 += 1
        raise AssertionError("_call should not run when todo is empty")

    orig_check = tasks.check
    monkeypatch.setattr(tasks, "check", lambda p, tid: {**orig_check(p, tid), "remaining": [], "errors": {}})
    monkeypatch.setattr(r, "_call", fail_if_called)
    r._batch(project, 0, task1, "translate", "gemini-3.7-flash-low")
    assert calls_case1 == 0
    assert r.recovering.get("gemini-3.7-flash-low") is None

    # Case 2: _after_block() switches to fallback model which succeeds -> primary probe is still released.
    monkeypatch.setattr(tasks, "check", orig_check)
    info2 = tasks.claim(project, kind="translate", agent="runner:antigravity/gemini-3.7-flash-low",
                        max_units=2, commands=False)
    task2 = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info2["id"],)).fetchone()
    r.recovering["gemini-3.7-flash-low"] = 0

    def fake_call(_lane, _engine, _exe, model, _prompt, _folder):
        if model == "gemini-3.7-flash-low":
            return runner_mod.Reply(failure="blocked", message="safety filter")
        return runner_mod.Reply(text="1| Πρώτη γραμμή\n2| Δεύτερη γραμμή\n")

    monkeypatch.setattr(r, "_call", fake_call)
    r._batch(project, 0, task2, "translate", "gemini-3.7-flash-low")
    assert r.recovering.get("gemini-3.7-flash-low") is None

    # Case 3: missing task folder inside _batch() still releases recovery probe ownership.
    r.recovering["gemini-3.7-flash-low"] = 0
    bad_task = {"id": "t-missing", "path": str(project.folder / "work" / "does-not-exist")}
    r._batch(project, 0, bad_task, "translate", "gemini-3.7-flash-low")
    assert r.recovering.get("gemini-3.7-flash-low") is None


def test_stop_now_kills_subprocess_racing_with_popen(project, monkeypatch, tmp_path):
    import subprocess
    import threading

    sleeper = tmp_path / "sleeper_cli.py"
    sleeper.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    exe = [sys.executable, str(sleeper)]

    r = Runner(project.folder, exe_override={"antigravity": exe})
    r.config.update(engine="antigravity", model="fake-1")

    popen_returned = threading.Event()
    stop_done = threading.Event()
    spawned: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    def racing_popen(cmd, *args, **kwargs):
        proc = real_popen(cmd, *args, **kwargs)
        if any(str(sleeper) in str(a) for a in cmd) and "--help" not in cmd and "models" not in cmd:
            spawned.append(proc)
            popen_returned.set()
            # Pause right between Popen() returning and _run_cli_once calling on_proc(proc)
            stop_done.wait(timeout=5.0)
        return proc

    monkeypatch.setattr(runner_mod.subprocess, "Popen", racing_popen)
    monkeypatch.setattr(runner_mod, "_probe_cli_flags", lambda _engine, _exe: ())

    replies: list[runner_mod.Reply] = []

    def run_call():
        replies.append(r._call(0, "antigravity", exe, "fake-1", "1| Hello", tmp_path))

    t = threading.Thread(target=run_call, daemon=True)
    t.start()
    assert popen_returned.wait(timeout=3.0), "Popen did not run"

    # stop(now=True) runs before on_proc(proc) can register the process in r.procs
    r.stop(now=True)
    stop_done.set()

    t.join(timeout=5.0)
    assert not t.is_alive(), "CLI call did not terminate promptly after stop(now=True)"
    assert len(spawned) == 1
    assert spawned[0].poll() is not None, "spawned CLI subprocess was left alive"
    assert r.procs == {}
    assert len(replies) == 1 and replies[0].failure == "stopped"


def test_parse_wait_ignores_past_iso_prefix_and_keeps_future_iso():
    from datetime import timezone

    assert parse_wait("2020-01-01T00:00:00Z WARN rate limit reached, retry in 120s") == 120.0
    assert parse_wait("2020-01-01T00:00:00Z ERROR quota exceeded, try again later") is None

    future = datetime.fromtimestamp(time.time() + 600, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    assert parse_wait(f"Quota exhausted, resets at {future}") == pytest.approx(600, abs=5)
    assert parse_wait(f"2020-01-01T00:00:00Z WARN quota exhausted, resets at {future}") == pytest.approx(600, abs=5)
def test_runner_exe_override_used_and_isolated_in_model_discovery(project, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    monkeypatch.setattr(runner_mod, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: ["default-agy"] if eng == "antigravity" else None)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "custom-agy":
            return SimpleNamespace(returncode=0, stdout="override-m\tOverride M\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="default-m\tDefault M\n", stderr="")

    monkeypatch.setattr(runner_mod.subprocess_supervisor, "run_captured", fake_run)

    r = Runner(project.folder, exe_override={"antigravity": ["custom-agy"]})
    r.config.update(engine="antigravity", model="", review_model="", fallback_models=[])

    assert r._models("translate") == ["override-m"]
    assert runner_mod.antigravity_models() == [{"id": "default-m", "name": "Default M"}]
    assert r._models("translate") == ["override-m"]
    assert calls == [["custom-agy", "models"], ["default-agy", "models"]]


def test_runner_info_pick_start_do_not_hold_lock_during_model_probe(project, monkeypatch):
    import subprocess
    import threading
    from types import SimpleNamespace

    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: ["agy"] if eng == "antigravity" else None)

    for op in ("info", "pick", "start"):
        monkeypatch.setattr(runner_mod, "_MODELS_CACHE", None)
        entered = threading.Event()
        release = threading.Event()

        def fake_run(cmd, **kwargs):
            if len(cmd) >= 2 and cmd[1] == "models":
                entered.set()
                release.wait(timeout=2.0)
                return SimpleNamespace(returncode=0, stdout="live-m\tLive M\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(runner_mod.subprocess_supervisor, "run_captured", fake_run)

        r = Runner(project.folder, exe_override={"antigravity": ["agy"]})
        r.config.update(engine="antigravity", model="live-m", fallback_models=[])
        monkeypatch.setattr(r, "quota_status", lambda force=False: None)
        if op == "start":
            monkeypatch.setattr(r, "_lane", lambda lane: r.stop_event.wait(0.5))

        errors: list[BaseException] = []

        def _invoke():
            try:
                if op == "info":
                    r.info()
                elif op == "pick":
                    r._pick("translate", lane=0)
                else:
                    r.start({"engine": "antigravity", "model": "live-m", "lanes": 1, "phases": ["translate"]})
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=_invoke, daemon=True)
        t.start()
        assert entered.wait(timeout=2.0), f"{op} did not trigger agy models probe"

        # Another thread must be able to acquire Runner.lock immediately while subprocess.run is blocked
        acquired = r.lock.acquire(blocking=False)
        try:
            assert acquired, f"Runner.{op} held Runner.lock during agy models subprocess"
        finally:
            if acquired:
                r.lock.release()

        release.set()
        t.join(timeout=2.0)
        assert not t.is_alive()
        assert not errors, f"Runner.{op} raised {errors!r}"
        if op == "start":
            r.stop(now=True)
            for lt in r.threads:
                lt.join(timeout=2.0)


def test_runner_pick_and_lane_tick_resolve_models_at_most_once(project, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    monkeypatch.setattr(runner_mod, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: ["agy"] if eng == "antigravity" else None)

    # Even with zero negative-cache TTL, per-tick snapshot passing must trigger at most 1 probe
    monkeypatch.setattr(runner_mod, "_MODELS_FAIL_TTL", 0.0)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=1, stdout="", stderr="down")

    monkeypatch.setattr(runner_mod.subprocess_supervisor, "run_captured", fake_run)

    r = Runner(project.folder, exe_override={"antigravity": ["agy"]})
    r.config.update(engine="antigravity", model="m1", fallback_models=[], phases=["glossary", "translate", "review"])
    monkeypatch.setattr(r, "quota_status", lambda force=False: None)

    # 1. Single _pick call probes at most once (instead of 8)
    model, _ = r._pick("translate", lane=0)
    assert model == "m1"
    assert len(calls) == 1

    # 2. Single _lane tick across all 3 phases probes at most once
    calls.clear()
    monkeypatch.setattr(r, "_prepare", lambda proj: r.ready.set())
    monkeypatch.setattr(r, "maybe_export", lambda **kw: None)

    orig_next = r._next

    def one_tick_next(proj, lane, settings=None, live_models=None):
        res = orig_next(proj, lane, settings=settings, live_models=live_models)
        r.stop_event.set()
        return res

    monkeypatch.setattr(r, "_next", one_tick_next)
    r.stop_event.clear()
    r.draining.clear()
    r._lane(0)
    assert len(calls) == 1


def test_review_prose_refusal_triggers_after_block_and_failover(project, monkeypatch):
    from localie.core import db
    from .fake_agy import greekify

    with db.Tx(project.conn):
        rows = project.conn.execute("SELECT id, source FROM units WHERE status='new'").fetchall()
        project.conn.executemany(
            "UPDATE units SET target=?, status='translated', origin='agent:x' WHERE id=?",
            [(greekify(row["source"]), row["id"]) for row in rows],
        )
    info = tasks.claim(project, kind="review", agent="test", max_units=3, commands=False)
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    claimed_ids = list(manifest["items"].values())

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.lanes[0] = {}
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    models_seen: list[str] = []

    def fake_call(lane, engine, exe, model, prompt, cwd):
        models_seen.append(model)
        if model == "gemini-3.7-flash-low":
            return runner_mod.Reply(
                text="I'm sorry, I cannot fulfill this request as it goes against my safety guidelines.",
                failure="",
                tokens_in=90,
                tokens_out=20,
            )
        return runner_mod.Reply(text="OK", failure="", tokens_in=90, tokens_out=10)

    monkeypatch.setattr(r, "_call", fake_call)
    r._batch(project, 0, task, "review", "gemini-3.7-flash-low")

    assert models_seen == ["gemini-3.7-flash-low", "claude-sonnet-4-6"]
    logs = " ".join(e["text"] for e in r.log_lines)
    assert "refused in plain text" in logs
    placeholders = ",".join("?" * len(claimed_ids))
    checked = project.conn.execute(
        f"SELECT count(*) FROM units WHERE id IN ({placeholders}) AND status='checked'", claimed_ids
    ).fetchone()[0]
    assert checked == len(claimed_ids)


def test_review_prose_refusal_without_fallback_never_marks_refused_lines_checked(tmp_path, monkeypatch):
    from localie.core import db

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("r1", "The quiet road leads to the old harbour town."),
            ("r2", "A lantern glows softly above the tavern door."),
        ],
    )
    p = Project.create("Review Refusal Block", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        p.update_settings({"review_share": 100, "antigravity_fallbacks": "", "api_fallbacks": ""})
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Ελληνική μετάφραση.', "
                "status='translated', origin='agent:test', risk=80"
            )
        info = tasks.claim(p, kind="review", agent="test", max_units=2, commands=False)
        task = p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.lanes[0] = {}
        r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=[])
        monkeypatch.setattr(
            r,
            "_call",
            lambda *a, **kw: runner_mod.Reply(
                text="I'm sorry, I cannot fulfill this request due to safety guidelines.",
                failure="",
                tokens_in=50,
                tokens_out=15,
            ),
        )
        r._batch(p, 0, task, "review", "gemini-3.7-flash-low")

        rows = p.conn.execute("SELECT status, attempts, flags FROM units").fetchall()
        assert all(row["status"] == "translated" for row in rows)
        assert all(row["attempts"] == runner_mod.MAX_ATTEMPTS for row in rows)
        assert all('"blocked"' in (row["flags"] or "") for row in rows)
        saved_usage = p.conn.execute("SELECT coalesce(sum(saved), 0) FROM usage").fetchone()[0]
        assert saved_usage == 0
        assert r.unexported == 0
    finally:
        p.close()


def test_review_hard_stop_before_reply_releases_without_penalties_or_usage(tmp_path, monkeypatch):
    from localie.core import db

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("s1", "First line for review."),
            ("s2", "Second line for review."),
            ("s3", "Third line for review."),
        ],
    )
    p = Project.create("Review Stop Before Reply", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        p.update_settings({"review_share": 100})
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Μετάφραση γραμμής.', "
                "status='translated', origin='agent:test', risk=80"
            )
        info = tasks.claim(p, kind="review", agent="test", max_units=3, commands=False)
        task = p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.lanes[0] = {}
        r.config.update(engine="antigravity", model="fake-1", fallback_models=[])

        def stopped_call(*args, **kwargs):
            r.stop(now=True)
            return runner_mod.Reply(failure="stopped", message="stopped")

        monkeypatch.setattr(r, "_call", stopped_call)
        r._batch(p, 0, task, "review", "fake-1")

        task_status = p.conn.execute("SELECT status FROM tasks WHERE id=?", (info["id"],)).fetchone()[0]
        assert task_status == "released"
        rows = p.conn.execute("SELECT status, attempts, task_id FROM units").fetchall()
        assert all(row["status"] == "translated" and row["attempts"] == 0 and row["task_id"] is None for row in rows)
        saved_usage = p.conn.execute("SELECT coalesce(sum(saved), 0) FROM usage").fetchone()[0]
        assert saved_usage == 0
        assert r.unexported == 0
    finally:
        p.close()


def test_review_hard_stop_mid_bisection_saves_only_reviewed_subchunk(tmp_path, monkeypatch):
    import re
    from localie.core import db, tm

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("u1", "Alpha line one."),
            ("u2", "Beta line two."),
            ("u3", "Gamma line three."),
            ("u4", "Delta line four."),
            ("u4_twin", "Delta line four."),
        ],
    )
    p = Project.create("Review Stop Mid Bisect", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        p.update_settings({"review_share": 100, "antigravity_fallbacks": "", "api_fallbacks": ""})
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Ελληνική μετάφραση.', "
                "status='translated', origin='agent:test', risk=90 WHERE uid IN ('u1','u2','u3')"
            )
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Ελληνική μετάφραση.', "
                "status='translated', origin='agent:test', risk=70 WHERE uid = 'u4'"
            )
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Ελληνική μετάφραση.', "
                "status='translated', origin='propagated', risk=70 WHERE uid = 'u4_twin'"
            )
        info = tasks.claim(p, kind="review", agent="test", max_units=4, commands=False)
        task = p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
        manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
        id_to_uid = {
            row["id"]: row["uid"]
            for row in p.conn.execute("SELECT id, uid FROM units")
        }
        line_to_uid = {int(k): id_to_uid[v] for k, v in manifest["items"].items()}

        synced_unit_ids: list[int] = []
        monkeypatch.setattr(tm, "sync_unit_ids", lambda proj, uids: synced_unit_ids.extend(uids))

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.lanes[0] = {}
        r.config.update(engine="antigravity", model="fake-1", fallback_models=[])
        calls: list[list[int]] = []

        def fake_call(lane, engine, exe, model, prompt, cwd):
            matched = [int(m.group(1)) for m in re.finditer(r"^(\d+) EN: ", prompt.dynamic, re.M)]
            calls.append(matched)
            if len(calls) == 1:
                # Force safety bisection of the 4-line review batch into [1, 2] and [3, 4]
                return runner_mod.Reply(
                    text="I cannot fulfill this request due to safety guidelines.",
                    failure="",
                    tokens_in=60,
                    tokens_out=15,
                )
            if len(calls) == 2:
                # First half completes cleanly
                return runner_mod.Reply(text="OK", failure="", tokens_in=40, tokens_out=5)
            # Hard stop interrupts second half before completion
            r.stop(now=True)
            return runner_mod.Reply(failure="stopped", message="stopped")

        monkeypatch.setattr(r, "_call", fake_call)
        r._batch(p, 0, task, "review", "fake-1")

        assert len(calls) == 3
        first_half = set(calls[1])
        second_half = set(calls[2])
        assert len(first_half) == 2 and len(second_half) == 2

        rows = {
            row["uid"]: row
            for row in p.conn.execute("SELECT id, uid, status, attempts, task_id FROM units")
        }
        for n in first_half:
            uid = line_to_uid[n]
            assert rows[uid]["status"] == "checked"
            assert rows[uid]["attempts"] == 0
        for n in second_half:
            uid = line_to_uid[n]
            assert rows[uid]["status"] == "translated"
            assert rows[uid]["attempts"] == 0
            assert rows[uid]["task_id"] is None

        # Twin of unreviewed u4 must NOT be propagated to checked
        u4_line = next(n for n, u in line_to_uid.items() if u == "u4")
        assert u4_line in second_half
        assert rows["u4_twin"]["status"] == "translated"

        # TM sync only ran for saved unit IDs
        expected_saved_ids = {manifest["items"][str(n)] for n in first_half}
        assert set(synced_unit_ids) == expected_saved_ids

        # Saved usage and unexported only count the 2 reviewed lines
        saved_usage = p.conn.execute("SELECT coalesce(sum(saved), 0) FROM usage").fetchone()[0]
        assert saved_usage == len(first_half)
        assert r.unexported == len(first_half)
    finally:
        p.close()


def test_review_transient_error_mid_bisection_withholds_reviewed_round(tmp_path, monkeypatch):
    import re
    from localie.core import db

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("e1", "First line."),
            ("e2", "Second line."),
            ("e3", "Third line."),
            ("e4", "Fourth line."),
        ],
    )
    p = Project.create("Review Transient Bisect", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        p.update_settings({"review_share": 100, "antigravity_fallbacks": "", "api_fallbacks": ""})
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Ελληνικά.', "
                "status='translated', origin='agent:test', risk=80"
            )
        info = tasks.claim(p, kind="review", agent="test", max_units=4, commands=False)
        task = p.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
        manifest_path = Path(task["path"]) / tasks.MANIFEST

        r = Runner(p.folder, exe_override={"antigravity": FAKE})
        r.lanes[0] = {}
        r.config.update(engine="antigravity", model="fake-1", fallback_models=[])
        step = {"n": 0}

        def fake_call_fail(lane, engine, exe, model, prompt, cwd):
            step["n"] += 1
            if step["n"] == 1:
                return runner_mod.Reply(
                    text="I cannot fulfill this request due to safety guidelines.",
                    failure="",
                )
            if step["n"] == 2:
                return runner_mod.Reply(text="OK", failure="")
            return runner_mod.Reply(failure="rate", message="rate limit")

        monkeypatch.setattr(r, "_call", fake_call_fail)
        r._batch(p, 0, task, "review", "fake-1")

        # Task stays open and manifest["reviewed_round"] must NOT be True yet
        assert p.conn.execute("SELECT status FROM tasks WHERE id=?", (info["id"],)).fetchone()[0] == "open"
        manifest_after = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert not manifest_after.get("reviewed_round")

        # Resuming the open task must still review all 4 lines instead of skipping round 0
        resumed_calls: list[list[int]] = []

        def fake_call_resume(lane, engine, exe, model, prompt, cwd):
            matched = [int(m.group(1)) for m in re.finditer(r"^(\d+) EN: ", prompt.dynamic, re.M)]
            resumed_calls.append(matched)
            return runner_mod.Reply(text="OK", failure="")

        monkeypatch.setattr(r, "_call", fake_call_resume)
        r._batch(p, 0, task, "review", "fake-1")

        assert len(resumed_calls) == 1 and len(resumed_calls[0]) == 4
        checked = p.conn.execute("SELECT count(*) FROM units WHERE status='checked'").fetchone()[0]
        assert checked == 4
    finally:
        p.close()


def test_tasks_submit_review_default_reviewed_none_preserves_backward_compat(tmp_path, monkeypatch):
    from localie.core import db

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(
        tmp_path / "English.pak",
        [
            ("b1", "One line."),
            ("b2", "Two line."),
        ],
    )
    p = Project.create("Review Default Submit", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET kind='rules', grp=NULL, target='Ελληνικά.', "
                "status='translated', origin='agent:test', risk=80"
            )
        info = tasks.claim(p, kind="review", agent="manual", max_units=2, commands=False)
        res = tasks.submit(p, info["id"], agent="manual")
        assert res["ok"] is True
        assert res["saved"] == 2
        assert res["released"] == 0
        checked = p.conn.execute("SELECT count(*) FROM units WHERE status='checked'").fetchone()[0]
        assert checked == 2
    finally:
        p.close()


def test_run_batch_defers_when_all_models_paused_preserving_salvaged_lines_and_probe(project, monkeypatch):
    from .fake_agy import greekify

    info = tasks.claim(project, kind="translate", agent="test", max_units=4, commands=False)
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    folder = Path(task["path"])
    manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources = {int(k): v for k, v in manifest["sources"].items()}
    items = sorted(sources)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.lanes[0] = {}
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    r.recovering["gemini-3.7-flash-low"] = 0
    calls: list[str] = []

    def fake_call(lane, engine, exe, model, prompt, cwd):
        calls.append(model)
        # Pause all models mid-batch before returning a partial blocked reply
        r.pauses["gemini-3.7-flash-low"] = time.time() + 3600
        r.pauses["claude-sonnet-4-6"] = time.time() + 3600
        partial = f"{items[0]}| {tasks.escape(greekify(sources[items[0]]))}\n{items[1]}| Κομ"
        return runner_mod.Reply(text=partial, failure="blocked", message="PROHIBITED_CONTENT",
                                tokens_in=120, tokens_out=30, seconds=0.1)

    monkeypatch.setattr(r, "_call", fake_call)
    r._batch(project, 0, task, "translate", "gemini-3.7-flash-low")

    assert calls == ["gemini-3.7-flash-low"]
    assert r.consecutive_errors == 0
    assert r.recovering.get("gemini-3.7-flash-low") is None
    # Batch stays open on disk with salvaged line preserved and zero blocked flags
    row = project.conn.execute("SELECT status FROM tasks WHERE id=?", (info["id"],)).fetchone()
    assert row["status"] == "open"
    work_entries, _ = tasks.parse_work((folder / tasks.WORK).read_text(encoding="utf-8"))
    assert work_entries[items[0]]["text"] == greekify(sources[items[0]])
    blocked_units = project.conn.execute("SELECT count(*) FROM units WHERE flags LIKE '%blocked%'").fetchone()[0]
    assert blocked_units == 0
    assert any("deferring" in e["text"] and "paused" in e["text"] for e in r.log_lines)


def test_prose_refusal_refreshes_models_mid_batch(project, monkeypatch):
    info = tasks.claim(project, kind="translate", agent="test", max_units=3, commands=False)
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    items = sorted(int(k) for k in manifest["sources"])

    project.update_settings({"antigravity_fallbacks": "claude-sonnet-4-6", "api_fallbacks": ""})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.lanes[0] = {}
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=[])
    models_seen: list[str] = []

    def fake_call(lane, engine, exe, model, prompt, cwd):
        models_seen.append(model)
        if len(models_seen) == 1:
            # Update fallback model in settings mid-batch before returning a prose refusal
            project.update_settings({"antigravity_fallbacks": "claude-opus-4-6"})
            r._settings_cache = None
            return runner_mod.Reply(
                text="I'm sorry, I cannot fulfill this request due to safety policies.",
                failure="",
                tokens_in=90,
                tokens_out=20,
            )
        body = "\n".join(f"{n}| Μετάφραση {n}" for n in items) + "\n"
        return runner_mod.Reply(text=body, failure="", tokens_in=90, tokens_out=30)

    monkeypatch.setattr(r, "_call", fake_call)
    r._batch(project, 0, task, "translate", "gemini-3.7-flash-low")

    assert models_seen == ["gemini-3.7-flash-low", "claude-opus-4-6"]
    assert r.consecutive_errors == 0


def test_large_non_sensitive_refusal_routes_directly_to_cross_family_cli(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    models = r._models("translate")
    sources = {n: f"Explore the corridor and inspect door {n}." for n in range(1, 301)}
    ch = {"items": list(range(1, 301)), "model": "gemini-3.7-flash-low", "tries": 0, "split_depth": 0}

    nxt = r._after_block(ch, models, 0, sources)
    assert len(nxt) == 1
    assert nxt[0]["model"] == "claude-sonnet-4-6"
    assert nxt[0]["items"] == list(range(1, 301))
    assert nxt[0]["tried"] == ("gemini-3.7-flash-low",)
    assert nxt[0]["split_depth"] == 0


def test_large_sensitive_subset_routes_to_cross_family_cli_not_api(project, monkeypatch):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    models = r._models("translate")
    sources = {n: f"Explore the corridor and inspect door {n}." for n in range(1, 301)}
    risky_ids = list(range(1, 46))
    for n in risky_ids:
        sources[n] = f"The child hid inside the basement room {n}."

    ch = {"items": list(range(1, 301)), "model": "gemini-3.7-flash-low", "tries": 0, "split_depth": 0}
    parts = r._after_block(ch, models, 0, sources)
    assert len(parts) == 2
    assert parts[0]["items"] == list(range(46, 301))
    assert parts[0]["model"] == "gemini-3.7-flash-low"
    assert parts[1]["items"] == risky_ids
    assert parts[1]["model"] == "claude-sonnet-4-6"
    assert "gemini-3.7-flash-low" in parts[1]["tried"]

    # When only a paid API fallback exists, > SMALL_BLOCK risky subset must NOT drain paid API budget
    api_model = "api:anthropic:claude-sonnet-4-6"
    monkeypatch.setattr(runner_mod.api_engine, "available", lambda m: True)
    parts_api_only = r._after_block(ch, ["gemini-3.7-flash-low", api_model], 0, sources)
    assert len(parts_api_only) == 2
    assert parts_api_only[1]["items"] == risky_ids
    assert parts_api_only[1]["model"] == "gemini-3.7-flash-low"


def test_refusal_bisection_no_primary_bounce_and_respects_depth_and_call_caps(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"])
    models = r._models("translate")
    sources = {n: f"Dark hallway line {n}." for n in range(1, 65)}

    # Step 1: primary refuses -> routes to cross-family fallback
    ch = {"items": list(range(1, 65)), "model": "gemini-3.7-flash-low", "tries": 0, "split_depth": 0}
    step1 = r._after_block(ch, models, 0, sources, block_calls=1)
    assert len(step1) == 1 and step1[0]["model"] == "claude-sonnet-4-6"

    # Step 2..4: fallback refuses -> bisects up to MAX_BLOCK_SPLIT_DEPTH without bouncing to primary
    cur = step1[0]
    for depth in range(runner_mod.MAX_BLOCK_SPLIT_DEPTH):
        halves = r._after_block(cur, models, 0, sources, block_calls=depth + 2)
        assert len(halves) == 2
        assert all(h["model"] == "claude-sonnet-4-6" for h in halves)
        assert all("gemini-3.7-flash-low" in h["tried"] and "claude-sonnet-4-6" in h["tried"] for h in halves)
        assert all(h["split_depth"] == depth + 1 for h in halves)
        cur = halves[0]

    # At split_depth == MAX_BLOCK_SPLIT_DEPTH, stop splitting even though len(items) > 1
    assert len(cur["items"]) > 1
    assert cur["split_depth"] == runner_mod.MAX_BLOCK_SPLIT_DEPTH
    assert r._after_block(cur, models, 0, sources, block_calls=2) == []

    # At block_calls >= MAX_BLOCK_CALLS, stop splitting even when split_depth < MAX_BLOCK_SPLIT_DEPTH
    shallow = {**step1[0], "split_depth": 0}
    assert r._after_block(shallow, models, 0, sources, block_calls=runner_mod.MAX_BLOCK_CALLS) == []


def test_run_batch_marks_all_lines_in_capped_chunk_as_blocked(project, monkeypatch):
    from localie.core.project import STUCK_AFTER

    info = tasks.claim(project, kind="translate", agent="test", max_units=5, commands=False)
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    items = sorted(int(k) for k in manifest["sources"])
    uids = [manifest["items"][str(n)] for n in items]
    assert len(items) >= 4

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.lanes[0] = {}
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"], fix_rounds=0)

    # Cap split depth to 0 so after primary + fallback both refuse, the entire multi-line chunk returns []
    monkeypatch.setattr(runner_mod, "MAX_BLOCK_SPLIT_DEPTH", 0)
    models_seen: list[str] = []

    def fake_call(lane, engine, exe, model, prompt, cwd):
        models_seen.append(model)
        return runner_mod.Reply(failure="blocked", message="PROHIBITED_CONTENT", tokens_in=50, tokens_out=0)

    submitted_blocked: list[set[int] | None] = []
    orig_submit = tasks.submit

    def spy_submit(*args, **kwargs):
        submitted_blocked.append(set(kwargs["blocked"]) if kwargs.get("blocked") else None)
        return orig_submit(*args, **kwargs)

    monkeypatch.setattr(r, "_call", fake_call)
    monkeypatch.setattr(tasks, "submit", spy_submit)
    r._batch(project, 0, task, "translate", "gemini-3.7-flash-low")

    assert models_seen == ["gemini-3.7-flash-low", "claude-sonnet-4-6"]
    assert submitted_blocked == [set(items)]
    placeholders = ",".join("?" * len(uids))
    rows = project.conn.execute(
        f"SELECT id, status, attempts, flags FROM units WHERE id IN ({placeholders})", uids
    ).fetchall()
    assert len(rows) == len(uids)
    assert all(row["status"] == "new" and row["attempts"] >= STUCK_AFTER and '"blocked"' in (row["flags"] or "") for row in rows)
    logs = " ".join(e["text"] for e in r.log_lines)
    assert f"{len(items)} lines are refused by the model's safety filter" in logs


def test_review_phase_prose_refusal_triggers_after_block_and_preserves_ok(project, monkeypatch):
    from localie.core.project import STUCK_AFTER

    project.conn.execute("UPDATE units SET target='Ελληνικά', status='translated', origin='agent:x' WHERE status='new'")

    # Case 1: plain-text safety refusal during review round 0 with no fallback enters _after_block,
    # does NOT set manifest["reviewed_round"] = True, and flags lines as blocked.
    info1 = tasks.claim(project, kind="review", agent="test", max_units=3, commands=False)
    task1 = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info1["id"],)).fetchone()
    manifest1_path = Path(task1["path"]) / tasks.MANIFEST
    manifest1 = json.loads(manifest1_path.read_text(encoding="utf-8"))
    uids1 = [manifest1["items"][k] for k in manifest1["items"]]

    r1 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r1.lanes[0] = {}
    r1.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=[], fix_rounds=0)
    monkeypatch.setattr(runner_mod, "MAX_BLOCK_SPLIT_DEPTH", 0)
    monkeypatch.setattr(
        r1, "_call",
        lambda *a, **kw: runner_mod.Reply(
            text="I'm sorry, I cannot fulfill this request as it violates my safety guidelines.",
            failure="",
            tokens_in=80,
            tokens_out=20,
        ),
    )
    r1._batch(project, 0, task1, "review", "gemini-3.7-flash-low")

    manifest1_after = json.loads(manifest1_path.read_text(encoding="utf-8"))
    assert not manifest1_after.get("reviewed_round")
    placeholders1 = ",".join("?" * len(uids1))
    rows1 = project.conn.execute(
        f"SELECT status, attempts, flags FROM units WHERE id IN ({placeholders1})", uids1
    ).fetchall()
    assert len(rows1) == len(uids1)
    assert all(row["status"] == "translated" and row["attempts"] >= STUCK_AFTER and '"blocked"' in (row["flags"] or "") for row in rows1)
    assert any("refused in plain text" in e["text"] for e in r1.log_lines)

    # Case 2: clean OK review reply still marks the batch reviewed (status='checked') without entering _after_block
    info2 = tasks.claim(project, kind="review", agent="test", max_units=3, commands=False)
    task2 = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info2["id"],)).fetchone()
    manifest2 = json.loads((Path(task2["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    uids2 = [manifest2["items"][k] for k in manifest2["items"]]

    r2 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r2.lanes[0] = {}
    r2.config.update(engine="antigravity", model="gemini-3.7-flash-low", fallback_models=["claude-sonnet-4-6"], fix_rounds=0)
    monkeypatch.setattr(r2, "_after_block", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("_after_block should not run")))
    monkeypatch.setattr(r2, "_call", lambda *a, **kw: runner_mod.Reply(text="OK", failure="", tokens_in=50, tokens_out=5))
    r2._batch(project, 0, task2, "review", "gemini-3.7-flash-low")

    manifest2_after = json.loads((Path(task2["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    assert manifest2_after.get("reviewed_round") is True


def _fake_cli_reply(prompt_text: str) -> str:
    """Build a valid guide or translation reply for in-process call_model tests."""
    import re
    from .fake_agy import greekify

    if "Write the context guide" in prompt_text or "Write the style rules" in prompt_text:
        return (
            "## Setting and tone\n"
            + ("Fantasy RPG world with varied dialogue, narration, and UI strings. " * 6)
            + "\n## Characters\nHeroes and companions speak naturally.\n"
        )
    out = []
    section = None
    for raw in prompt_text.splitlines():
        if raw.startswith("## "):
            section = raw
            continue
        if not section or raw.startswith("#"):
            continue
        m = re.match(r"^(\d+)\| (.*)$", raw)
        if section.startswith(("## Lines to translate", "## Lines to fix")) and m:
            out.append(f"{m.group(1)}| {greekify(m.group(2))}")
    return "\n".join(out) + "\n"


@pytest.mark.parametrize("engine", ["gemini", "claude"])
def test_prepare_default_cli_model_runs_guides_fonts_and_activates_all_lanes(project, monkeypatch, engine):
    from localie.core import guides

    # Ensure the project lacks a context guide so _prepare runs guide generation.
    (project.folder / guides.FILES["context"]).write_text(guides.TEMPLATE_MARK + "\n", encoding="utf-8")
    assert "context" in guides.missing(project)

    guide_calls: list[tuple[str, str]] = []
    active_lanes: set[int] = set()
    fonts_prepared = 0

    def fake_call_model(eng, exe, model, prompt, folder, stop_event, on_proc=None):
        text = prompt.combined if isinstance(prompt, prompts.PromptParts) else str(prompt)
        if "Write the context guide" in text or "Write the style rules" in text:
            guide_calls.append((eng, model))
        else:
            time.sleep(0.05)  # give both lanes time to claim work concurrently
        return runner_mod.Reply(text=_fake_cli_reply(text), tokens_in=20, tokens_out=20)

    monkeypatch.setattr(runner_mod, "call_model", fake_call_model)

    r = Runner(project.folder, exe_override={engine: ["fake-cli"]})
    orig_prepare_fonts = r._prepare_fonts
    orig_batch = r._batch

    def spy_prepare_fonts(proj):
        nonlocal fonts_prepared
        fonts_prepared += 1
        return orig_prepare_fonts(proj)

    def spy_batch(proj, lane, task, phase, model, live_models=None):
        active_lanes.add(lane)
        return orig_batch(proj, lane, task, phase, model, live_models=live_models)

    monkeypatch.setattr(r, "_prepare_fonts", spy_prepare_fonts)
    monkeypatch.setattr(r, "_batch", spy_batch)

    r.start({"engine": engine, "model": "", "phases": ["translate"], "lanes": 2, "batch_units": 6})
    wait_done(r, timeout=30)

    assert r.status == "done", r.message
    assert r.ready.is_set()
    assert guide_calls == [(engine, "")]
    assert "context" not in guides.missing(project)
    assert any("with default model" in e["text"] for e in r.log_lines)
    assert fonts_prepared == 1
    assert counts(project).get("new", 0) == 0
    assert {0, 1} <= active_lanes


def test_prepare_with_paused_models_sets_ready_and_both_lanes_resume(project, monkeypatch):
    from localie.core import guides

    (project.folder / guides.FILES["context"]).write_text(guides.TEMPLATE_MARK + "\n", encoding="utf-8")
    assert "context" in guides.missing(project)
    project.update_settings({"antigravity_fallbacks": ""})

    guide_calls: list[str] = []
    active_lanes: set[int] = set()
    fonts_prepared = 0

    def fake_call_model(eng, exe, model, prompt, folder, stop_event, on_proc=None):
        text = prompt.combined if isinstance(prompt, prompts.PromptParts) else str(prompt)
        if "Write the context guide" in text or "Write the style rules" in text:
            guide_calls.append(model)
        else:
            time.sleep(0.05)
        return runner_mod.Reply(text=_fake_cli_reply(text), tokens_in=20, tokens_out=20)

    monkeypatch.setattr(runner_mod, "call_model", fake_call_model)
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False, exe=None: [])

    r = Runner(project.folder, exe_override={"antigravity": ["fake-cli"]})
    monkeypatch.setattr(r, "quota_status", lambda force=False: None)
    r.pauses["fake-1"] = time.time() + 60

    orig_prepare_fonts = r._prepare_fonts
    orig_batch = r._batch

    def spy_prepare_fonts(proj):
        nonlocal fonts_prepared
        fonts_prepared += 1
        return orig_prepare_fonts(proj)

    def spy_batch(proj, lane, task, phase, model, live_models=None):
        active_lanes.add(lane)
        return orig_batch(proj, lane, task, phase, model, live_models=live_models)

    monkeypatch.setattr(r, "_prepare_fonts", spy_prepare_fonts)
    monkeypatch.setattr(r, "_batch", spy_batch)

    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "lanes": 2, "batch_units": 6})

    deadline = time.time() + 5.0
    while time.time() < deadline:
        if (
            r.ready.is_set()
            and r.lanes.get(0, {}).get("state") == "waiting"
            and r.lanes.get(1, {}).get("state") == "waiting"
        ):
            break
        time.sleep(0.05)

    assert r.ready.is_set(), "Runner._prepare did not set ready when models were paused"
    assert r.lanes.get(0, {}).get("state") == "waiting", r.lanes
    assert r.lanes.get(1, {}).get("state") == "waiting", r.lanes
    assert fonts_prepared == 1
    assert guide_calls == []

    r.resume_now()
    wait_done(r, timeout=30)

    assert r.status == "done", r.message
    assert counts(project).get("new", 0) == 0
    assert {0, 1} <= active_lanes


def test_graceful_stop_during_prepare_exits_all_lanes_and_wraps_up(project, monkeypatch):
    import threading
    from localie.core import guides

    (project.folder / guides.FILES["context"]).write_text(guides.TEMPLATE_MARK + "\n", encoding="utf-8")
    assert "context" in guides.missing(project)

    in_prepare = threading.Event()
    release_prepare = threading.Event()
    wrap_up_calls = 0

    def fake_call_model(eng, exe, model, prompt, folder, stop_event, on_proc=None):
        text = prompt.combined if isinstance(prompt, prompts.PromptParts) else str(prompt)
        if "Write the context guide" in text:
            in_prepare.set()
            release_prepare.wait(timeout=5.0)
        return runner_mod.Reply(text=_fake_cli_reply(text), tokens_in=20, tokens_out=20)

    monkeypatch.setattr(runner_mod, "call_model", fake_call_model)
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False, exe=None: [])

    r = Runner(project.folder, exe_override={"antigravity": ["fake-cli"]})
    monkeypatch.setattr(r, "quota_status", lambda force=False: None)
    orig_wrap_up = r._wrap_up

    def spy_wrap_up():
        nonlocal wrap_up_calls
        wrap_up_calls += 1
        return orig_wrap_up()

    monkeypatch.setattr(r, "_wrap_up", spy_wrap_up)

    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "lanes": 2})
    assert in_prepare.wait(timeout=5.0), "Lane 0 did not enter guide generation in _prepare"

    r.stop(now=False)
    assert r.draining.is_set()
    assert not r.stop_event.is_set()
    assert r.status == "stopping"

    # Secondary lane must exit on self.draining without waiting for lane 0 to set self.ready.
    r.threads[1].join(timeout=3.0)
    assert not r.threads[1].is_alive(), "Secondary lane stayed blocked waiting for ready during draining"
    assert not r.ready.is_set()
    assert r.lanes[1]["state"] == "stopped"

    release_prepare.set()
    wait_done(r, timeout=10)

    assert r.ready.is_set()
    assert r.status == "stopped", r.message
    assert wrap_up_calls == 1
    assert not any(t.is_alive() for t in r.threads)
    assert project.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def _fake_translate_reply(prompt, *, drop_last: bool = False) -> str:
    import re
    from .fake_agy import greekify

    section = None
    lines = []
    for raw in str(prompt).splitlines():
        if raw.startswith("## "):
            section = raw
            continue
        if not section or raw.startswith("#"):
            continue
        m = re.match(r"^(\d+)\| (.*)$", raw)
        if section.startswith(("## Lines to translate", "## Lines to fix")) and m:
            lines.append(f"{m.group(1)}| {greekify(m.group(2))}")
    if drop_last and len(lines) > 1:
        lines = lines[:-1]
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("failure_kind", ["quota", "rate", "auth", "error"])
@pytest.mark.parametrize("max_batches", [1, 2])
def test_bounded_run_refunds_started_slot_on_failover(project, monkeypatch, failure_kind, max_batches):
    """Unsubmitted failover/error returns must refund self.started so bounded runs finish max_batches."""
    primary = "api:openai/gpt-4o-mini" if failure_kind == "auth" else "primary-model"
    fallback = "fallback-model"
    project.update_settings({"antigravity_fallbacks": ""})
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    monkeypatch.setattr(r, "quota_status", lambda force=False: None)
    orig_failure = r._failure

    def fast_failure(reply, model, lane, task_id):
        monkeypatch.setattr(r.stop_event, "wait", lambda timeout=None: r.stop_event.is_set())
        return orig_failure(reply, model, lane, task_id)

    monkeypatch.setattr(r, "_failure", fast_failure)

    seen_models: list[str] = []

    def fake_call(lane, engine, exe, model, prompt, folder):
        seen_models.append(model)
        if model == primary:
            wait = 3600.0 if failure_kind in ("quota", "rate") else None
            return runner_mod.Reply(failure=failure_kind, message=f"simulated {failure_kind} failure", wait=wait)
        return runner_mod.Reply(text=_fake_translate_reply(prompt), tokens_in=40, tokens_out=30)

    monkeypatch.setattr(r, "_call", fake_call)

    r.start({
        "engine": "antigravity",
        "model": primary,
        "fallback_models": [fallback],
        "phases": ["translate"],
        "batch_units": 2,
        "max_batches": max_batches,
        "auto_guides": False,
        "auto_fonts": False,
    })
    wait_done(r, timeout=30)

    assert r.status == "stopped", r.message
    assert f"{max_batches} batch" in r.message
    assert r.started == max_batches
    assert r.session["batches"] == max_batches
    assert r.session["saved"] > 0
    assert fallback in seen_models
    assert tasks.open_runner_tasks(project) == []
    rows = project.conn.execute("SELECT id, status, report FROM tasks").fetchall()
    assert len(rows) == max_batches
    assert all(row["status"] == "submitted" and json.loads(row["report"])["saved"] > 0 for row in rows)
    assert counts(project).get("claimed", 0) == 0
    assert counts(project).get("translated", 0) >= r.session["saved"]


@pytest.mark.parametrize("max_batches", [1, 2])
def test_bounded_run_mid_batch_fix_round_failover_does_not_double_count(project, monkeypatch, max_batches):
    """Failing over during a fix round after round 0 spent tokens must not double-count against max_batches."""
    primary = "primary-model"
    fallback = "fallback-model"
    project.update_settings({"antigravity_fallbacks": ""})
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])
    monkeypatch.setattr(runner_mod, "FIX_MIN", 0)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    monkeypatch.setattr(r, "quota_status", lambda force=False: None)

    calls: list[tuple[str, int]] = []
    primary_calls = 0

    def fake_call(lane, engine, exe, model, prompt, folder):
        nonlocal primary_calls
        if model == primary:
            primary_calls += 1
            calls.append((model, primary_calls))
            if primary_calls == 1:
                # Round 0 spends tokens and returns partial output so round 1 (fix) runs
                return runner_mod.Reply(text=_fake_translate_reply(prompt, drop_last=True), tokens_in=120, tokens_out=80)
            # Round 1 fails over with quota exhaustion after tokens were already spent
            return runner_mod.Reply(failure="quota", message="quota exhausted during fix round", wait=3600.0)
        calls.append((model, 0))
        return runner_mod.Reply(text=_fake_translate_reply(prompt), tokens_in=60, tokens_out=45)

    monkeypatch.setattr(r, "_call", fake_call)

    r.start({
        "engine": "antigravity",
        "model": primary,
        "fallback_models": [fallback],
        "phases": ["translate"],
        "batch_units": 3,
        "max_batches": max_batches,
        "fix_rounds": 2,
        "auto_guides": False,
        "auto_fonts": False,
    })
    wait_done(r, timeout=30)

    assert r.status == "stopped", r.message
    assert f"{max_batches} batch" in r.message
    assert r.started == max_batches
    assert r.session["batches"] == max_batches
    assert primary_calls == 2
    assert any(m == fallback for m, _ in calls)
    assert tasks.open_runner_tasks(project) == []
    rows = project.conn.execute("SELECT id, status, report FROM tasks").fetchall()
    assert len(rows) == max_batches
    assert all(row["status"] == "submitted" and json.loads(row["report"])["saved"] > 0 for row in rows)
    assert counts(project).get("claimed", 0) == 0
    assert counts(project).get("translated", 0) >= r.session["saved"]


def _greek_reply_for_sources(sources: dict[int, str], ids: list[int], *, strip_tags: bool = False) -> str:
    import re
    from .fake_agy import greekify

    out = []
    for n in ids:
        t = greekify(sources[n])
        if strip_tags:
            t = re.sub(r"<[^>]+>|\[\d+\]", "", t)
        out.append(f"{n}| {t}")
    return "\n".join(out) + "\n"


def test_zero_progress_unparseable_reply_stops_fix_rounds_and_saves_tokens(project, monkeypatch):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fix_rounds=2, phases=["translate"])
    r.lanes[0] = {"state": "idle"}

    info = tasks.claim(project, kind="translate", agent="runner:antigravity/fake-1",
                       unit_kind="rules", max_units=25, commands=False)
    assert info is not None
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    task_id = task["id"]

    calls: list[str] = []

    def fake_call(_lane, _engine, _exe, _model, prompt, _folder):
        calls.append(prompt.full if hasattr(prompt, "full") else str(prompt))
        return runner_mod.Reply(
            text="Here is a brief overview of how I plan to translate these entries.",
            tokens_in=2395,
            tokens_out=40,
            seconds=0.5,
        )

    monkeypatch.setattr(r, "_call", fake_call)
    r._batch(project, 0, task, "translate", "fake-1")

    # Stops after round 1 instead of repeating 3 identical prompts (66.7% fewer input tokens).
    assert len(calls) == 1
    assert r.session["batches"] == 1
    assert any(f"round 1 made no progress; stopping fix rounds for {task_id}" in e["text"]
               and e["level"] == "warn" for e in r.log_lines)
    assert any("the reply had no usable lines" in e["text"] for e in r.log_lines)
    assert any("2,395 tokens in" in e["text"] for e in r.log_lines)

    # tasks.submit still ran with count_untranslated=True, incrementing attempts once per unit.
    rows = project.conn.execute(
        "SELECT u.status, u.attempts FROM task_items ti JOIN units u ON u.id = ti.ref_id WHERE ti.task_id=?",
        (task_id,),
    ).fetchall()
    assert rows and all(row["status"] == "new" and row["attempts"] == 1 for row in rows)


def test_partial_progress_continues_across_fix_rounds(project, monkeypatch):
    monkeypatch.setattr(runner_mod, "FIX_MIN", 0)
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fix_rounds=2, phases=["translate"])
    r.lanes[0] = {"state": "idle"}

    info = tasks.claim(project, kind="translate", agent="runner:antigravity/fake-1",
                       unit_kind="rules", max_units=25, commands=False)
    assert info is not None
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources = {int(k): v for k, v in manifest["sources"].items()}
    all_ids = sorted(sources)
    assert len(all_ids) >= 2
    mid = len(all_ids) // 2

    call_no = 0

    def fake_call(_lane, _engine, _exe, _model, _prompt, _folder):
        nonlocal call_no
        call_no += 1
        chunk = all_ids[:mid] if call_no == 1 else all_ids[mid:]
        return runner_mod.Reply(text=_greek_reply_for_sources(sources, chunk), tokens_in=500, tokens_out=100)

    monkeypatch.setattr(r, "_call", fake_call)
    r._batch(project, 0, task, "translate", "fake-1")

    assert call_no == 2
    assert not any("made no progress" in e["text"] for e in r.log_lines)
    rows = project.conn.execute(
        "SELECT u.status FROM task_items ti JOIN units u ON u.id = ti.ref_id WHERE ti.task_id=?",
        (task["id"],),
    ).fetchall()
    assert rows and all(row["status"] == "translated" for row in rows)


def test_error_fixing_round_continues_and_stops_if_fix_round_makes_no_progress(project, monkeypatch):
    monkeypatch.setattr(runner_mod, "FIX_MIN", 0)
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fix_rounds=2, phases=["translate"])
    r.lanes[0] = {"state": "idle"}

    # Case 1: round 0 returns broken markup (round_updates > 0), round 1 repairs all errors.
    info = tasks.claim(project, kind="translate", agent="runner:antigravity/fake-1",
                       unit_kind="rules", max_units=25, commands=False)
    assert info is not None
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources = {int(k): v for k, v in manifest["sources"].items()}
    all_ids = sorted(sources)

    prompts_seen: list[str] = []

    def fake_call_fix(_lane, _engine, _exe, _model, prompt, _folder):
        prompts_seen.append(prompt.full if hasattr(prompt, "full") else str(prompt))
        if len(prompts_seen) == 1:
            return runner_mod.Reply(text=_greek_reply_for_sources(sources, all_ids, strip_tags=True),
                                    tokens_in=600, tokens_out=120)
        return runner_mod.Reply(text=_greek_reply_for_sources(sources, all_ids),
                                tokens_in=400, tokens_out=120)

    monkeypatch.setattr(r, "_call", fake_call_fix)
    r._batch(project, 0, task, "translate", "fake-1")

    assert len(prompts_seen) == 2
    assert "## Lines to fix" in prompts_seen[1]
    assert not any("made no progress" in e["text"] for e in r.log_lines)
    rows = project.conn.execute(
        "SELECT u.status FROM task_items ti JOIN units u ON u.id = ti.ref_id WHERE ti.task_id=?",
        (task["id"],),
    ).fetchall()
    assert rows and all(row["status"] == "translated" for row in rows)

    # Case 2: round 0 returns broken markup for tagged lines (leaving len(todo) == prev_todo_len),
    # then round 1 returns unparseable prose -> stops before round 2.
    project.conn.execute("UPDATE units SET target='', status='new', attempts=0 WHERE kind='rules'")
    project.conn.commit()
    r.log_lines.clear()
    info2 = tasks.claim(project, kind="translate", agent="runner:antigravity/fake-1",
                        unit_kind="rules", max_units=25, commands=False)
    assert info2 is not None
    task2 = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info2["id"],)).fetchone()
    manifest2 = json.loads((Path(task2["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources2 = {int(k): v for k, v in manifest2["sources"].items()}
    tagged_ids = [k for k, v in sorted(sources2.items()) if "<" in v or "[" in v]
    assert tagged_ids

    calls2 = 0

    def fake_call_stall(_lane, _engine, _exe, _model, _prompt, _folder):
        nonlocal calls2
        calls2 += 1
        if calls2 == 1:
            # Stripping tags puts tagged_ids into report["errors"] while omitting untagged lines
            # leaves them in report["remaining"], so round 1 has len(todo) == prev_todo_len.
            return runner_mod.Reply(text=_greek_reply_for_sources(sources2, tagged_ids, strip_tags=True),
                                    tokens_in=600, tokens_out=120)
        return runner_mod.Reply(text="Still thinking about the tags without numbered output.",
                                tokens_in=400, tokens_out=30)

    monkeypatch.setattr(r, "_call", fake_call_stall)
    r._batch(project, 0, task2, "translate", "fake-1")

    assert calls2 == 2
    assert any(f"round 2 made no progress; stopping fix rounds for {task2['id']}" in e["text"]
               and e["level"] == "warn" for e in r.log_lines)


def test_review_round_zero_with_zero_corrections_still_enters_fix_round(project, monkeypatch):
    import re
    from .fake_agy import greekify

    monkeypatch.setattr(runner_mod, "FIX_MIN", 0)
    # Mark all rules units as translated, with broken markup on every tagged unit so tasks.check reports errors.
    rules_rows = project.conn.execute("SELECT id, source FROM units WHERE kind='rules'").fetchall()
    assert rules_rows
    for row in rules_rows:
        broken = re.sub(r"<[^>]+>|\[\d+\]", "", greekify(row["source"]))
        project.conn.execute(
            "UPDATE units SET target=?, status='translated', origin='agent:antigravity/fake-1', risk=90 WHERE id=?",
            (broken, row["id"]),
        )
    project.conn.commit()
    project.update_settings({"review_share": 100})

    info = tasks.claim(project, kind="review", agent="runner:antigravity/fake-1",
                       unit_kind="rules", max_units=25, commands=False)
    assert info is not None
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources = {int(k): v for k, v in manifest["sources"].items()}
    all_ids = sorted(sources)

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="fake-1", fix_rounds=2, phases=["review"])
    r.lanes[0] = {"state": "idle"}

    prompts_seen: list[str] = []

    def fake_call(_lane, _engine, _exe, _model, prompt, _folder):
        prompts_seen.append(prompt.full if hasattr(prompt, "full") else str(prompt))
        if len(prompts_seen) == 1:
            return runner_mod.Reply(text="OK\n", tokens_in=500, tokens_out=10)
        return runner_mod.Reply(text=_greek_reply_for_sources(sources, all_ids), tokens_in=400, tokens_out=100)

    monkeypatch.setattr(r, "_call", fake_call)
    r._batch(project, 0, task, "review", "fake-1")

    assert len(prompts_seen) == 2
    assert "## Items to review" in prompts_seen[0]
    assert "## Lines to fix" in prompts_seen[1]
    assert not any("made no progress" in e["text"] for e in r.log_lines)
    rows = project.conn.execute(
        "SELECT u.status FROM task_items ti JOIN units u ON u.id = ti.ref_id WHERE ti.task_id=?",
        (task["id"],),
    ).fetchall()
    assert rows and all(row["status"] == "checked" for row in rows)


def test_safety_block_failover_does_not_trip_zero_progress_exit(project, monkeypatch):
    monkeypatch.setattr(runner_mod, "FIX_MIN", 0)
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(
        engine="antigravity",
        model="gemini-3.7-flash-low",
        fallback_models=["claude-sonnet-4-6"],
        fix_rounds=2,
        phases=["translate"],
    )
    r.lanes[0] = {"state": "idle"}

    info = tasks.claim(project, kind="translate", agent="runner:antigravity/gemini-3.7-flash-low",
                       unit_kind="rules", max_units=2, commands=False)
    assert info is not None
    task = project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone()
    manifest = json.loads((Path(task["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
    sources = {int(k): v for k, v in manifest["sources"].items()}
    all_ids = sorted(sources)

    calls: list[tuple[str, int]] = []

    def fake_call(_lane, _engine, _exe, model, _prompt, _folder):
        calls.append((model, len(calls) + 1))
        if len(calls) == 1:
            return runner_mod.Reply(failure="blocked", message="safety filter")
        if len(calls) == 2:
            # Fallback model ran on round 0 and returned unparseable prose; because failover occurred,
            # round 0 must not trip the zero-progress break and round 1 should still run.
            return runner_mod.Reply(text="Unformatted response without numbered lines.", tokens_in=300, tokens_out=20)
        return runner_mod.Reply(text=_greek_reply_for_sources(sources, all_ids), tokens_in=300, tokens_out=80)

    monkeypatch.setattr(r, "_call", fake_call)
    r._batch(project, 0, task, "translate", "gemini-3.7-flash-low")

    assert len(calls) == 3
    assert calls[0][0] == "gemini-3.7-flash-low"
    assert calls[1][0] == "claude-sonnet-4-6"
    assert not any("round 1 made no progress" in e["text"] for e in r.log_lines)
    rows = project.conn.execute(
        "SELECT u.status FROM task_items ti JOIN units u ON u.id = ti.ref_id WHERE ti.task_id=?",
        (task["id"],),
    ).fetchall()
    assert rows and all(row["status"] == "translated" for row in rows)


def test_run_cli_once_ignores_non_object_json_lines(tmp_path):
    import threading

    cli = tmp_path / "fake_non_object_json.py"
    cli.write_text(
        "import json, sys\n"
        "for raw_line in ('42', 'true', 'null', '\"notice\"', '[\"warn\"]'):\n"
        "    print(raw_line)\n"
        "print(json.dumps({'type': 'result', 'is_error': False, 'result': '1| Γειά'}))\n",
        encoding="utf-8",
    )
    reply, blob = runner_mod._run_cli_once(
        "claude", [sys.executable, str(cli)], "m1", "1| Hello", tmp_path,
        threading.Event(), lambda p: None, "", extra_flags=(),
    )
    assert reply.failure == ""
    assert reply.text == "1| Γειά"
    for expected in ("42", "true", "null", '"notice"', '["warn"]'):
        assert expected in blob


def test_run_cli_once_handles_malformed_nested_event_payloads(tmp_path):
    import threading

    cli = tmp_path / "fake_malformed_nested.py"
    cli.write_text(
        "import json\n"
        "lines = [\n"
        "    {'event': 'step_update', 'step_update': 'bad'},\n"
        "    {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': 123}},\n"
        "    {'event': 'result', 'result': 'bad'},\n"
        "    {'type': 'assistant', 'message': 'bad'},\n"
        "    {'type': 'assistant', 'message': {'content': 'bad'}},\n"
        "    {'type': 'assistant', 'message': {'content': ['bad', {'type': 'text', 'text': 99}, {'type': 'text', 'text': '1| Γειά'}]}},\n"
        "    {'type': 'message', 'role': 'assistant', 'content': 456},\n"
        "]\n"
        "for ev in lines:\n"
        "    print(json.dumps(ev))\n",
        encoding="utf-8",
    )
    reply, blob = runner_mod._run_cli_once(
        "claude", [sys.executable, str(cli)], "m1", "1| Hello", tmp_path,
        threading.Event(), lambda p: None, "", extra_flags=(),
    )
    assert reply.failure == ""
    assert reply.text == "1| Γειά"
    assert '"step_update": "bad"' in blob
    assert '"message": "bad"' in blob
    assert '"result": "bad"' in blob


def test_claude_is_error_result_keeps_reply_text_empty_and_allows_flag_fallback(tmp_path, monkeypatch):
    import threading

    # 1. Direct _run_cli_once: error result (even with echoed assistant delta) leaves reply.text empty and keeps usage.
    err_cli = tmp_path / "fake_claude_err.py"
    err_cli.write_text(
        "import json\n"
        "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Error: unknown option --foo'}]}}))\n"
        "print(json.dumps({'type': 'result', 'is_error': True, 'result': 'Error: unknown option --foo', "
        "'usage': {'input_tokens': 11, 'output_tokens': 3}}))\n",
        encoding="utf-8",
    )
    reply, blob = runner_mod._run_cli_once(
        "claude", [sys.executable, str(err_cli)], "m1", "1| Hello", tmp_path,
        threading.Event(), lambda p: None, "", extra_flags=(),
    )
    assert reply.failure == "error"
    assert reply.text == ""
    assert reply.tokens_in == 11 and reply.tokens_out == 3
    assert "unknown option --foo" in blob
    assert "unknown option --foo" in reply.message

    # 2. call_model retries without optional flags when Claude emits an is_error unknown-option result.
    count_file = tmp_path / "claude_calls.txt"
    retry_cli = tmp_path / "fake_claude_retry.py"
    retry_cli.write_text(
        "import json, pathlib, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('Options:\\n  --foo  optional flag')\n"
        "    sys.exit(0)\n"
        f"cnt = pathlib.Path({str(count_file)!r})\n"
        "n = int(cnt.read_text()) + 1 if cnt.exists() else 1\n"
        "cnt.write_text(str(n))\n"
        "if n == 1:\n"
        "    print(json.dumps({'type': 'result', 'is_error': True, 'result': 'Error: unknown option --foo', "
        "'usage': {'input_tokens': 5, 'output_tokens': 2}}))\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'type': 'result', 'is_error': False, 'result': '1| Γειά', "
        "'usage': {'input_tokens': 9, 'output_tokens': 4}}))\n",
        encoding="utf-8",
    )
    exe = [sys.executable, str(retry_cli)]
    monkeypatch.setitem(runner_mod._FLAG_GROUPS, "claude", ((("--foo", ("--foo",)),),))

    retried = runner_mod.call_model("claude", exe, "m1", "1| Hello", tmp_path, threading.Event())
    assert int(count_file.read_text()) == 2
    assert retried.failure == ""
    assert retried.text == "1| Γειά"
    assert retried.tokens_in == 9 and retried.tokens_out == 4
    assert runner_mod._probe_cli_flags("claude", exe) == ()


def test_antigravity_error_result_keeps_reply_text_empty_and_preserves_usage(tmp_path):
    import threading

    err_cli = tmp_path / "fake_agy_err_result.py"
    err_cli.write_text(
        "import json\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': 'bad request', "
        "'response': 'Error text that must not become reply.text', "
        "'usage': {'input_tokens': 20, 'output_tokens': 7}}}))\n",
        encoding="utf-8",
    )
    reply, blob = runner_mod._run_cli_once(
        "antigravity", [sys.executable, str(err_cli)], "m1", "1| Hello", tmp_path,
        threading.Event(), lambda p: None, "", extra_flags=(),
    )
    assert reply.failure == "error"
    assert reply.text == ""
    assert reply.tokens_in == 20 and reply.tokens_out == 7
    assert "bad request" in blob
    assert "bad request" in reply.message

    # Valid streamed deltas before a safety-filter abort remain available for salvaging.
    salvage_cli = tmp_path / "fake_agy_salvage_result.py"
    salvage_cli.write_text(
        "import json\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': '1| Γειά\\n'}}))\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'BLOCKED', 'error': 'safety filter', "
        "'usage': {'input_tokens': 15, 'output_tokens': 6}}}))\n",
        encoding="utf-8",
    )
    salvage_reply, _ = runner_mod._run_cli_once(
        "antigravity", [sys.executable, str(salvage_cli)], "m1", "1| Hello", tmp_path,
        threading.Event(), lambda p: None, "", extra_flags=(),
    )
    assert salvage_reply.failure == "blocked"
    assert salvage_reply.text == "1| Γειά\n"
    assert salvage_reply.tokens_in == 15 and salvage_reply.tokens_out == 6


def test_antigravity_quota_parses_resilient_stdout_formats(monkeypatch):
    import subprocess

    sample_groups = [{
        "name": "Gemini Models",
        "description": "Models within this group: Gemini Flash, Gemini Pro",
        "buckets": [{"window": "5h", "remaining_fraction": 0.75, "reset_time": "2026-12-25T00:00:00Z"}],
    }]
    valid_payload = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": sample_groups}}}
    valid_line = json.dumps(valid_payload)

    cases = [
        # Trailing JSON status event without command.data.groups
        f"{valid_line}\n{json.dumps({'event': 'done', 'status': 'ok'})}\n",
        # Trailing JSON with empty groups list
        f"{valid_line}\n{json.dumps({'command': {'data': {'groups': []}}})}\n",
        # Malformed trailing JSON line
        f"{valid_line}\n{{not valid json\n",
        # Indented JSON line with leading and trailing whitespace
        f"log prefix\n   {valid_line}   \n",
        # Multi-line pretty-printed JSON payload
        "\n" + json.dumps(valid_payload, indent=2) + "\n",
    ]
    for stdout in cases:
        monkeypatch.setattr(
            runner_mod.subprocess_supervisor,
            "run_captured",
            lambda _cmd, timeout=60, _out=stdout: subprocess.CompletedProcess(
                args=["agy"], returncode=0, stdout=_out, stderr=""
            ),
        )
        assert runner_mod.antigravity_quota(["agy"]) == sample_groups

    # Empty stdout and non-zero exit code return None
    for rc, stdout in [(0, ""), (0, "   \n  "), (1, valid_line)]:
        monkeypatch.setattr(
            runner_mod.subprocess_supervisor,
            "run_captured",
            lambda _cmd, timeout=60, _rc=rc, _out=stdout: subprocess.CompletedProcess(
                args=["agy"], returncode=_rc, stdout=_out, stderr=""
            ),
        )
        assert runner_mod.antigravity_quota(["agy"]) is None

    # OSError and SubprocessError return None
    for exc in (OSError("missing"), subprocess.TimeoutExpired(["agy"], 60), subprocess.SubprocessError("boom")):
        def _raise(_cmd, timeout=60, _exc=exc):
            raise _exc

        monkeypatch.setattr(runner_mod.subprocess_supervisor, "run_captured", _raise)
        assert runner_mod.antigravity_quota(["agy"]) is None


def test_quota_status_preserves_stale_groups_and_retries_after_short_ttl(project, monkeypatch):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low")
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])

    mono = [1000.0]
    wall = [1700000000.0]
    monkeypatch.setattr(runner_mod.time, "monotonic", lambda: mono[0])
    monkeypatch.setattr(runner_mod.time, "time", lambda: wall[0])

    groups_v1 = [{"name": "Gemini Models", "buckets": [{"window": "5h", "remaining_fraction": 0.6, "reset_time": "2026-12-25T00:00:00Z"}]}]
    groups_v2 = [{"name": "Gemini Models", "buckets": [{"window": "5h", "remaining_fraction": 0.9, "reset_time": "2026-12-25T05:00:00Z"}]}]
    responses = [groups_v1, None, groups_v2]
    calls = 0

    def fake_quota(_exe):
        nonlocal calls
        calls += 1
        return responses.pop(0)

    monkeypatch.setattr(runner_mod, "antigravity_quota", fake_quota)

    # 1. Initial successful probe caches for QUOTA_CACHE_SECONDS (120s)
    res1 = r.quota_status()
    assert calls == 1
    assert res1 is not None and res1["groups"] == groups_v1
    initial_fetched = res1["fetched"]
    assert initial_fetched == 1700000000.0
    initial_iso = datetime.fromtimestamp(initial_fetched).isoformat(timespec="seconds")

    # Within 120s, cached value is reused without re-probing
    mono[0] += runner_mod.QUOTA_CACHE_SECONDS - 1
    wall[0] += runner_mod.QUOTA_CACHE_SECONDS - 1
    assert r.quota_status()["groups"] == groups_v1
    assert calls == 1

    # 2. After 120s, transient probe failure keeps prior groups and original fetched timestamp
    mono[0] += 2
    wall[0] += 2
    res2 = r.quota_status()
    assert calls == 2
    assert res2 is not None
    assert res2["groups"] == groups_v1
    assert res2["fetched"] == initial_fetched
    info = r.info()
    assert info["quota"] is not None and info["quota"][0]["name"] == "Gemini Models"
    assert info["quota_fetched"] == initial_iso

    # Within QUOTA_FAIL_TTL (20s), failure cache avoids hammering the CLI
    mono[0] += runner_mod.QUOTA_FAIL_TTL - 1
    wall[0] += runner_mod.QUOTA_FAIL_TTL - 1
    res3 = r.quota_status()
    assert calls == 2
    assert res3 is not None and res3["groups"] == groups_v1
    assert res3["fetched"] == initial_fetched

    # 3. After 20s (well before 120s), runner retries and updates groups + fetched timestamp
    mono[0] += 2
    wall[0] += 2
    res4 = r.quota_status()
    assert calls == 3
    assert res4 is not None and res4["groups"] == groups_v2
    assert res4["fetched"] == wall[0]
    info2 = r.info()
    assert info2["quota"][0]["buckets"][0]["remaining"] == 0.9
    assert info2["quota_fetched"] == datetime.fromtimestamp(wall[0]).isoformat(timespec="seconds")


def test_quota_status_cold_failure_caches_for_short_ttl(project, monkeypatch):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low")
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])

    mono = [2000.0]
    wall = [1700001000.0]
    monkeypatch.setattr(runner_mod.time, "monotonic", lambda: mono[0])
    monkeypatch.setattr(runner_mod.time, "time", lambda: wall[0])

    groups = [{"name": "Gemini Models", "buckets": [{"window": "5h", "remaining_fraction": 0.5, "reset_time": "2026-12-25T00:00:00Z"}]}]
    responses = [None, groups]
    calls = 0

    def fake_quota(_exe):
        nonlocal calls
        calls += 1
        return responses.pop(0)

    monkeypatch.setattr(runner_mod, "antigravity_quota", fake_quota)

    # Cold failure returns None and leaves info quota/quota_fetched as None
    assert r.quota_status() is None
    assert calls == 1
    info = r.info()
    assert info["quota"] is None
    assert info["quota_fetched"] is None

    # Within QUOTA_FAIL_TTL (20s), cached failure returns None without re-probing
    mono[0] += runner_mod.QUOTA_FAIL_TTL - 1
    wall[0] += runner_mod.QUOTA_FAIL_TTL - 1
    assert r.quota_status() is None
    assert calls == 1

    # After 20s (not 120s), retries and recovers
    mono[0] += 2
    wall[0] += 2
    res = r.quota_status()
    assert calls == 2
    assert res is not None and res["groups"] == groups
    assert res["fetched"] == wall[0]


def test_quota_status_force_bypasses_failure_ttl(project, monkeypatch):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-3.7-flash-low")

    mono = [3000.0]
    wall = [1700002000.0]
    monkeypatch.setattr(runner_mod.time, "monotonic", lambda: mono[0])
    monkeypatch.setattr(runner_mod.time, "time", lambda: wall[0])

    groups = [{"name": "Gemini Models", "buckets": [{"window": "5h", "remaining_fraction": 0.2, "reset_time": "2026-12-25T00:00:00Z"}]}]
    responses = [None, groups]
    calls = 0

    def fake_quota(_exe):
        nonlocal calls
        calls += 1
        return responses.pop(0)

    monkeypatch.setattr(runner_mod, "antigravity_quota", fake_quota)

    # Cold failure enters 20s failure TTL
    assert r.quota_status() is None
    assert calls == 1

    # Forced refresh 1s later bypasses the 20s failure TTL immediately
    mono[0] += 1
    wall[0] += 1
    res = r.quota_status(force=True)
    assert calls == 2
    assert res is not None and res["groups"] == groups
    assert res["fetched"] == wall[0]


def test_lane0_project_open_failure_unblocks_sibling_lane_and_sets_error(project, monkeypatch):
    import threading

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    real_project = runner_mod.Project
    lane1_opened = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    def failing_project(folder):
        nonlocal calls
        name = threading.current_thread().name
        if name.endswith("-0"):
            # Let lane 1 open and enter its ready.wait() loop first to verify unblocking.
            lane1_opened.wait(timeout=5.0)
            raise RuntimeError("corrupt project.json")
        with calls_lock:
            calls += 1
        p = real_project(folder)
        lane1_opened.set()
        return p

    monkeypatch.setattr(runner_mod, "Project", failing_project)
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "lanes": 2})
    wait_done(r, timeout=10)

    assert calls == 1
    assert r.ready.is_set()
    assert r.status == "error"
    assert r.enabled is False
    assert r._active_lanes == 0
    assert any("Lane 1 crashed" in e["text"] and "corrupt project.json" in e["text"] for e in r.log_lines)
    assert r.lanes[0]["state"] == "stopped"
    assert r.lanes[1]["state"] == "stopped"


def test_concurrent_lane_exit_runs_wrap_up_and_final_export_once(project, monkeypatch):
    import threading

    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    barrier = threading.Barrier(2, timeout=5.0)
    real_project = runner_mod.Project

    class BarrierProject:
        def __init__(self, folder):
            self._inner = real_project(folder)

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            self._inner.close()
            # Force both lanes to reach the active-lane decrement at the same instant.
            barrier.wait()

    monkeypatch.setattr(runner_mod, "Project", BarrierProject)
    monkeypatch.setattr(r, "_prepare", lambda _proj: r.ready.set())
    # Exit immediately as if draining so both lanes head straight to finally:.
    monkeypatch.setattr(r, "_no_new_work", lambda: "draining")

    wrap_up_calls = 0
    final_export_calls = 0
    count_lock = threading.Lock()
    orig_wrap_up = r._wrap_up

    def counted_wrap_up():
        nonlocal wrap_up_calls
        with count_lock:
            wrap_up_calls += 1
        orig_wrap_up()

    def counted_maybe_export(final: bool = False, settings=None):
        nonlocal final_export_calls
        if final:
            with count_lock:
                final_export_calls += 1

    monkeypatch.setattr(r, "_wrap_up", counted_wrap_up)
    monkeypatch.setattr(r, "maybe_export", counted_maybe_export)

    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "lanes": 2})
    wait_done(r, timeout=10)

    assert r._active_lanes == 0
    assert wrap_up_calls == 1
    assert final_export_calls == 1


def test_live_update_rejects_invalid_engine_and_uninstalled_cli_atomically(project, monkeypatch):
    import threading

    entered = threading.Event()
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    monkeypatch.setattr(r, "_lane", lambda lane: (entered.set(), r.stop_event.wait(5.0)))
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "lanes": 1})
    assert entered.wait(timeout=2.0)
    try:
        stale_cache = (("stale", 0, 0), {"antigravity_model": "stale"})
        r._settings_cache = stale_cache
        config_before = dict(r.config)
        db_before = dict(r._load()["config"])
        seq_before = r._wake_seq

        with pytest.raises(ValueError, match="unknown engine"):
            r.start({"engine": "bogus_engine", "phases": ["invalid_phase"], "lanes": 99})

        assert r.config == config_before
        assert r._load()["config"] == db_before
        assert r._wake_seq == seq_before
        assert r._settings_cache == stale_cache

        lock_held_during_probe: list[bool] = []

        def fake_engine_command(engine: str):
            acquired = r.lock.acquire(blocking=False)
            if acquired:
                r.lock.release()
            lock_held_during_probe.append(not acquired)
            return None

        monkeypatch.setattr(runner_mod, "engine_command", fake_engine_command)
        with pytest.raises(FileNotFoundError, match="not installed"):
            r.start({"engine": "claude", "lanes": 4})

        assert lock_held_during_probe == [False]
        assert r.config == config_before
        assert r._load()["config"] == db_before
        assert r._wake_seq == seq_before
        assert r._settings_cache == stale_cache
    finally:
        r.stop(now=True)
        wait_done(r, timeout=5)


def test_live_update_normalizes_phases_and_clamps_lanes_without_restarting_threads(project, monkeypatch):
    import threading

    entered = threading.Event()
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    monkeypatch.setattr(r, "_lane", lambda lane: (entered.set(), r.stop_event.wait(5.0)))
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "lanes": 1})
    assert entered.wait(timeout=2.0)
    try:
        initial_threads = list(r.threads)
        r.pauses["fake-1"] = time.time() + 300
        seq_before = r._wake_seq

        r.start({"phases": ["invalid_phase"], "lanes": 99})

        assert r.config["phases"] == ["translate"]
        assert r.config["lanes"] == 6
        saved_cfg = r._load()["config"]
        assert saved_cfg["phases"] == ["translate"]
        assert saved_cfg["lanes"] == 6
        assert r.threads == initial_threads
        assert "fake-1" in r.pauses
        assert r._wake_seq == seq_before + 1
        assert any(
            "Updated config:" in e["text"]
            and "Antigravity" in e["text"]
            and "6 lane(s)" in e["text"]
            and "translate" in e["text"]
            for e in r.log_lines
        )
    finally:
        r.stop(now=True)
        wait_done(r, timeout=5)


def test_live_update_clears_settings_cache_and_wakes_sleeping_lane_immediately(project):
    project.update_settings({"antigravity_fallbacks": ""})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.pauses["fake-1"] = time.time() + 60
    r.start({
        "engine": "antigravity",
        "model": "fake-1",
        "phases": ["translate"],
        "unit_kind": "narration",
        "auto_guides": False,
        "auto_fonts": False,
    })
    try:
        deadline = time.monotonic() + 5.0
        while r.status != "waiting" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert r.status == "waiting", f"expected runner to sleep on quota pause, got {r.status!r}"

        r._settings_cache = (("stale", 0, 0), {"antigravity_fallbacks": "", "antigravity_model": "stale-model"})
        r._model_warnings.add(("translate", "stale", "fake-1"))
        project.update_settings({"antigravity_model": "fresh-default"})

        seq_before = r._wake_seq
        t0 = time.monotonic()
        r.start({"fallback_models": ["fake-2"]})

        assert r._wake_seq > seq_before
        assert ("translate", "stale", "fake-1") not in r._model_warnings
        assert r._settings()["antigravity_model"] == "fresh-default"
        assert "fake-1" in r.pauses
        assert any(
            "Updated config:" in e["text"] and "fake-2" in e["text"] and "Antigravity" in e["text"]
            for e in r.log_lines
        )

        wait_done(r, timeout=15)
        elapsed = time.monotonic() - t0
        assert elapsed < 15.0, f"sleeping lane did not wake immediately (took {elapsed:.2f}s)"
        assert r.status == "done", r.message
        assert project.conn.execute("SELECT status FROM units WHERE kind='narration'").fetchone()[0] == "translated"
    finally:
        if r.running():
            r.stop(now=True)
            wait_done(r, timeout=5)


def test_live_update_via_http_returns_400_on_invalid_config(project, monkeypatch):
    import threading
    from fastapi.testclient import TestClient
    from localie.server import app as app_mod

    monkeypatch.setattr(app_mod, "PROJECTS_DIR", project.folder.parent)
    entered = threading.Event()
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    monkeypatch.setattr(r, "_lane", lambda lane: (entered.set(), r.stop_event.wait(5.0)))
    monkeypatch.setitem(runner_mod._RUNNERS, project.folder.name, r)

    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "lanes": 1})
    assert entered.wait(timeout=2.0)
    try:
        config_before = dict(r.config)
        client = TestClient(
            app_mod.app,
            base_url="http://127.0.0.1:8765",
            headers={"X-Localie-Token": app_mod.API_TOKEN},
            raise_server_exceptions=False,
        )
        resp = client.post(f"/api/p/{project.folder.name}/runner/start", json={"engine": "bogus_engine"})
        assert resp.status_code == 400
        assert "unknown engine" in resp.json().get("error", "")
        assert r.config == config_before
    finally:
        r.stop(now=True)
        wait_done(r, timeout=5)
        runner_mod._RUNNERS.pop(project.folder.name, None)


def test_recovery_probe_gates_paid_api_fallback(project, monkeypatch):
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])
    project.update_settings({"api_fallbacks": "api:openai:gpt-4o-mini"})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="claude", model="cli-primary", fallback_models=[])
    r._pause("cli-primary", 60, "quota")
    r.pauses["cli-primary"] = time.time() - 1

    # Interactive single-call selection (lane=None) must not mutate recovering ownership.
    assert r._pick("translate", lane=None, check_quota=False) == ("cli-primary", 0.0)
    assert r.recovering["cli-primary"] is None

    # Lane 0 claims the recovery probe; sibling lanes 1-3 wait instead of spilling to the paid API.
    assert r._pick("translate", lane=0, check_quota=False) == ("cli-primary", 0.0)
    for sibling in (1, 2, 3):
        assert r._pick("translate", lane=sibling, check_quota=False) == (None, 5.0)

    # Once lane 0 recovers, sibling lanes resume on the free CLI model.
    r._recovered("cli-primary")
    for sibling in (1, 2, 3):
        assert r._pick("translate", lane=sibling, check_quota=False) == ("cli-primary", 0.0)


def test_recovery_probe_gates_same_quota_group_and_allows_cross_group_cli(project, monkeypatch):
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])
    project.update_settings({"api_fallbacks": "api:openai:gpt-4o-mini"})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(
        engine="antigravity",
        model="gemini-2.5-pro",
        fallback_models=["gemini-2.5-flash"],
    )
    r._pause("gemini-2.5-pro", 300, "quota", group=["gemini-2.5-pro", "gemini-2.5-flash"])
    r.pauses["gemini-2.5-pro"] = time.time() - 1
    r.pauses["gemini-2.5-flash"] = time.time() - 1

    assert r._pick("translate", lane=0, check_quota=False) == ("gemini-2.5-pro", 0.0)
    assert r._pick("translate", lane=1, check_quota=False) == (None, 5.0)
    assert r.recovering["gemini-2.5-flash"] is None

    # Cross-group CLI fallback remains selectable while the Gemini group is probing.
    r.config["fallback_models"] = ["gemini-2.5-flash", "claude-sonnet-4-6"]
    assert r._pick("translate", lane=1, check_quota=False) == ("claude-sonnet-4-6", 0.0)

    # Reloaded state from disk (empty _recovering_groups) falls back to cached self.quota.
    r.pauses["gemini-2.5-pro"] = time.time() + 300
    r.pauses["gemini-2.5-flash"] = time.time() + 300
    r._save()
    r2 = Runner(project.folder, exe_override={"antigravity": FAKE})
    r2.config.update(
        engine="antigravity",
        model="gemini-2.5-pro",
        fallback_models=["gemini-2.5-flash"],
    )
    r2.quota = {
        "groups": [{"name": "Gemini Models", "description": "Gemini Flash, Gemini Pro", "buckets": []}],
        "fetched": time.time(),
    }
    assert r2._recovering_groups == {}
    r2.pauses["gemini-2.5-pro"] = time.time() - 1
    r2.pauses["gemini-2.5-flash"] = time.time() - 1
    assert r2._pick("translate", lane=0, check_quota=False) == ("gemini-2.5-pro", 0.0)
    assert r2._pick("translate", lane=1, check_quota=False) == (None, 5.0)


def test_recovered_clears_quota_group_and_wakes_sleeping_lanes(project):
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="antigravity", model="gemini-2.5-pro", fallback_models=["gemini-2.5-flash"])
    r._pause("gemini-2.5-pro", 300, "quota", group=["gemini-2.5-pro", "gemini-2.5-flash"])
    r.quota_streak["gemini-2.5-pro"] = 2
    r.quota_streak["gemini-2.5-flash"] = 2
    r.pauses["gemini-2.5-pro"] = time.time() - 1
    r.pauses["gemini-2.5-flash"] = time.time() - 1
    assert r._pick("translate", lane=0, check_quota=False) == ("gemini-2.5-pro", 0.0)

    r.wake_event.clear()
    seq_before = r._wake_seq
    r._recovered("gemini-2.5-pro")
    assert "gemini-2.5-pro" not in r.recovering
    assert "gemini-2.5-flash" not in r.recovering
    assert r.quota_streak["gemini-2.5-pro"] == 0
    assert r.quota_streak["gemini-2.5-flash"] == 0
    assert r._wake_seq == seq_before + 1
    assert r.wake_event.is_set()

    # Verify a sleeping lane wakes immediately instead of waiting 6s.
    r.wake_event.clear()
    started = threading.Event()
    finished = threading.Event()

    def sleeper():
        started.set()
        r._sleep(6.0)
        finished.set()

    t = threading.Thread(target=sleeper, daemon=True)
    t.start()
    assert started.wait(1.0)
    time.sleep(0.05)
    t0 = time.monotonic()
    r._recovered("gemini-2.5-pro")
    assert finished.wait(1.0)
    assert time.monotonic() - t0 < 1.0
    t.join(timeout=1.0)


def test_release_probe_and_failed_probe_wake_sleeping_lanes(project, monkeypatch):
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False: [])
    project.update_settings({"api_fallbacks": "api:openai:gpt-4o-mini"})
    r = Runner(project.folder, exe_override={"antigravity": FAKE})
    r.config.update(engine="claude", model="cli-primary", fallback_models=[])
    r._pause("cli-primary", 60, "quota")
    r.pauses["cli-primary"] = time.time() - 1
    assert r._pick("translate", lane=0, check_quota=False) == ("cli-primary", 0.0)

    # Direct _release_probe (e.g. aborted probe) wakes sleeping lanes.
    r.wake_event.clear()
    seq_before = r._wake_seq
    r._release_probe("cli-primary", 0)
    assert r.recovering["cli-primary"] is None
    assert r._wake_seq == seq_before + 1
    assert r.wake_event.is_set()

    # Re-claim probe, sleep a sibling lane, then fail the probe with a quota error.
    assert r._pick("translate", lane=0, check_quota=False) == ("cli-primary", 0.0)
    assert r._pick("translate", lane=1, check_quota=False) == (None, 5.0)
    r.wake_event.clear()
    started = threading.Event()
    finished = threading.Event()

    def sleeper():
        started.set()
        r._sleep(6.0)
        finished.set()

    t = threading.Thread(target=sleeper, daemon=True)
    t.start()
    assert started.wait(1.0)
    time.sleep(0.05)
    t0 = time.monotonic()
    r._failure(runner_mod.Reply(failure="quota", message="Your AI credits balance is too low."), "cli-primary", 0, "t1")
    r._release_probe("cli-primary", 0)
    assert finished.wait(1.0)
    assert time.monotonic() - t0 < 1.0
    t.join(timeout=1.0)

    # Sibling lane now fails over immediately to the configured paid API fallback.
    assert r._pick("translate", lane=1, check_quota=False) == ("api:openai:gpt-4o-mini", 0.0)


@pytest.mark.parametrize("failure_kind,wait_val", [("quota", 120.0), ("rate", 15.0)])
def test_prepare_fails_over_on_quota_and_rate_without_retrying_exhausted_model(
    project, monkeypatch, failure_kind, wait_val
):
    from localie.core import guides

    (project.folder / guides.FILES["context"]).write_text(guides.TEMPLATE_MARK + "\n", encoding="utf-8")
    (project.folder / guides.FILES["style"]).write_text(f"<!-- {guides.DEFAULT_STYLE_MARK} -->\n", encoding="utf-8")
    assert set(guides.missing(project)) == {"context", "style"}
    project.update_settings({"antigravity_fallbacks": "fallback-model", "api_fallbacks": ""})

    calls: list[str] = []

    def fake_call_model(eng, exe, model, prompt, folder, stop_event, on_proc=None):
        calls.append(model)
        if model == "primary-model":
            return runner_mod.Reply(failure=failure_kind, message=f"{failure_kind} hit", wait=wait_val, seconds=0.01)
        text = prompt.combined if isinstance(prompt, prompts.PromptParts) else str(prompt)
        return runner_mod.Reply(text=_fake_cli_reply(text), tokens_in=20, tokens_out=20, seconds=0.01)

    monkeypatch.setattr(runner_mod, "call_model", fake_call_model)
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False, exe=None: [])

    r = Runner(project.folder, exe_override={"antigravity": ["fake-cli"]})
    monkeypatch.setattr(r, "quota_status", lambda force=False: None)
    r.config.update(engine="antigravity", model="primary-model", fallback_models=["fallback-model"], auto_fonts=False)
    r.lanes[0] = {"state": "starting"}

    before = time.time()
    r._prepare(project)

    assert r.ready.is_set()
    assert calls == ["primary-model", "fallback-model", "fallback-model"]
    assert guides.missing(project) == []
    paused_until = r.pauses.get("primary-model", 0)
    assert paused_until > before
    if failure_kind == "rate":
        assert before + wait_val <= paused_until <= before + wait_val + 10.0


def test_prepare_checks_quota_up_front_before_calling_exhausted_model(project, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from localie.core import guides

    (project.folder / guides.FILES["context"]).write_text(guides.TEMPLATE_MARK + "\n", encoding="utf-8")
    assert "context" in guides.missing(project)
    project.update_settings({"antigravity_fallbacks": "claude-sonnet-4-6", "api_fallbacks": ""})

    reset_iso = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    quota_payload = {
        "groups": [
            {
                "name": "Gemini Models",
                "buckets": [{"window": "5h", "remaining_fraction": 0.0, "reset_time": reset_iso}],
            }
        ],
        "fetched": time.time(),
    }

    calls: list[str] = []

    def fake_call_model(eng, exe, model, prompt, folder, stop_event, on_proc=None):
        calls.append(model)
        text = prompt.combined if isinstance(prompt, prompts.PromptParts) else str(prompt)
        return runner_mod.Reply(text=_fake_cli_reply(text), tokens_in=20, tokens_out=20, seconds=0.01)

    monkeypatch.setattr(runner_mod, "call_model", fake_call_model)
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False, exe=None: [])

    r = Runner(project.folder, exe_override={"antigravity": ["fake-cli"]})
    monkeypatch.setattr(r, "quota_status", lambda force=False: quota_payload)
    r.config.update(engine="antigravity", model="gemini-2.5-pro", fallback_models=["claude-sonnet-4-6"], auto_fonts=False)
    r.lanes[0] = {"state": "starting"}

    r._prepare(project)

    assert r.ready.is_set()
    assert calls == ["claude-sonnet-4-6"]
    assert r.pauses.get("gemini-2.5-pro", 0) > time.time()
    assert "context" not in guides.missing(project)


def test_next_returns_shortest_positive_wait_across_open_tasks_and_phases(project, monkeypatch):
    project.update_settings({
        "antigravity_fallbacks": "",
        "api_fallbacks": "",
    })
    monkeypatch.setattr(runner_mod, "antigravity_models", lambda force=False, exe=None: [])

    r = Runner(project.folder, exe_override={"antigravity": ["fake-cli"]})
    monkeypatch.setattr(r, "quota_status", lambda force=False: None)
    r.config.update(
        engine="antigravity",
        model="translate-model",
        review_model="review-model",
        fallback_models=[],
        phases=["translate", "review"],
    )

    # Claim an open runner task for translate so _next checks both open tasks and configured phases.
    info = tasks.claim(project, kind="translate", agent="runner:antigravity/translate-model",
                       unit_kind="rules", max_units=1, commands=False)
    assert info is not None

    # Translate is paused for 3600s, while review is being probed by lane 0 (5.0s wait for lane 1).
    r.pauses["translate-model"] = time.time() + 3600.0
    r.recovering["review-model"] = 0

    task, phase, wait, model = r._next(project, lane=1)
    assert task is None
    assert phase is None
    assert model is None
    assert wait == pytest.approx(5.0)



