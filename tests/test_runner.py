"""Continuous runner: direct prompts, fix rounds, quota pauses, persistence — with a fake CLI."""
from __future__ import annotations

import json
import sys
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
    sources = {n: f"We should talk about the plan {n}." for n in range(1, 41)}
    sources[7] = "Get that kid out of here!"
    sources[31] = "You want me to kill your own granddaughter?"
    big = {"items": list(range(1, 41)), "model": models[0], "tries": 0}
    assert r._after_block(big, models, 0, sources) == [{**big, "tries": 1}]            # 1. one retry
    parts = r._after_block({**big, "tries": 1}, models, 0, sources)                       # 2. set the risky lines aside
    assert [p["items"] for p in parts] == [[n for n in range(1, 41) if n not in (7, 31)], [7, 31]]
    small = parts[1]
    nxt = r._after_block(small, models, 0, sources)                                       # 3. another model family
    assert nxt[0]["model"] == "claude-sonnet-4-6" and nxt[0]["items"] == [7, 31]
    halves = r._after_block(nxt[0], models, 0, sources)                                   # 4. still refused: split
    assert [h["items"] for h in halves] == [[7], [31]] and halves[0]["model"] == "gemini-3.7-flash-low"
    assert r._after_block(halves[0], models, 0, sources) == []  # Claude already refused it: a person decides
    r.pauses["claude-sonnet-4-6"] = time.time() + 3600                                     # fallback out of quota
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
    r.start({"engine": "antigravity", "model": "fake-1", "phases": ["translate"], "lanes": 2})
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

    # Step 2: sensitive-line isolation splits rest and risky [7, 22] with filtered ctx.
    big = {"items": list(range(1, 31)), "model": models[0], "tries": 1}
    parts = r._after_block(big, models, 0, sources, project=project, ctx=ctx)
    assert [p["items"] for p in parts] == [[n for n in range(1, 31) if n not in (7, 22)], [7, 22]]
    assert len(ctx["glossary"]) == orig_glossary_len and len(ctx["examples"]) == orig_examples_len  # original ctx untouched

    risky_chunk = parts[1]
    assert [g["term"] for g in risky_chunk["ctx"]["glossary"]] == ["MoonstoneArtifact7"]
    assert all("MoonstoneArtifact7" in ex["source"] for ex in risky_chunk["ctx"]["examples"])
    assert len(risky_chunk["ctx"]["examples"]) >= 1

    # Step 3: cross-family fallback preserves the already-filtered chunk ctx.
    alt = r._after_block(risky_chunk, models, 0, sources, project=project, ctx=ctx)
    assert alt[0]["model"] == "claude-sonnet-4-6" and alt[0]["ctx"] is risky_chunk["ctx"]

    # Step 4: binary halving down to 1-line chunks re-filters glossary and TM examples per chunk.
    halves = r._after_block(alt[0], models, 0, sources, project=project, ctx=ctx)
    assert [h["items"] for h in halves] == [[7], [22]]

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
    assert reply.tokens_in == (1000 + 200) + (80 + 20)
    assert reply.tokens_out == (150 + 30) + (40 + 10)

    seen = json.loads(record.read_text(encoding="utf-8"))
    assert seen["trust_env"] is None
    assert Path(seen["cwd"]) != work_dir
    assert seen["files"] == []
    assert not Path(seen["cwd"]).exists()  # scratch dir cleaned up after subprocess exit


def test_extract_usage_nested_gemini_and_flat_claude():
    # Claude Code flat usage preserved
    claude_ev = {
        "type": "result",
        "usage": {
            "input_tokens": 400,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 250,
            "output_tokens": 90,
        },
    }
    assert runner_mod._extract_usage(claude_ev) == (1650, 90)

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
    assert runner_mod._extract_usage(gemini_ev) == (1000, 280)

    # Flat stats fallback when models is absent
    flat_stats_ev = {"type": "result", "stats": {"input_tokens": 700, "output_tokens": 140}}
    assert runner_mod._extract_usage(flat_stats_ev) == (700, 140)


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

    # Case 3: exception inside _batch() still releases recovery probe ownership.
    r.recovering["gemini-3.7-flash-low"] = 0
    bad_task = {"id": "t-missing", "path": str(project.folder / "work" / "does-not-exist")}
    with pytest.raises(FileNotFoundError):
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
        if any(str(sleeper) in str(a) for a in cmd):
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


