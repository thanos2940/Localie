"""Background jobs: stopping, the message cap, and forgetting finished jobs."""
from __future__ import annotations

import threading
import time

import pytest

from localie.server import jobs


def wait(job_id: str, seconds: float = 5.0) -> dict:
    end = time.time() + seconds
    while time.time() < end:
        j = jobs.get(job_id)
        if j["status"] != "running":
            return j
        time.sleep(0.01)
    raise AssertionError("job did not finish")


def test_a_job_reports_its_result_and_keeps_the_newest_messages():
    def work(progress):
        for i in range(jobs.MAX_MESSAGES + 50):
            progress(f"step {i}")
        return {"ok": 1}

    j = wait(jobs.start("qa", work, project=None))
    assert j["status"] == "done" and j["result"] == {"ok": 1}
    assert len(j["messages"]) == jobs.MAX_MESSAGES and j["messages"][-1] == f"step {jobs.MAX_MESSAGES + 49}"
    assert not any(k.startswith("_") for k in j)


def test_a_stoppable_job_stops_at_its_next_message():
    gate, reached = threading.Event(), []

    def work(progress):
        progress("one")
        gate.wait(5)
        progress("two")
        reached.append("after")

    job_id = jobs.start("scan", work, project=None)
    assert jobs.get(job_id)["can_cancel"] is True
    assert jobs.cancel(job_id) is True
    gate.set()
    j = wait(job_id)
    assert j["status"] == "cancelled" and reached == [] and j["messages"][-1] == "Stopped."
    assert jobs.cancel(job_id) is False                     # already finished


def test_an_export_cannot_be_stopped_halfway():
    gate = threading.Event()
    job_id = jobs.start("export", lambda progress: gate.wait(5), project=None)
    assert jobs.get(job_id)["can_cancel"] is False and jobs.cancel(job_id) is False
    gate.set()
    assert wait(job_id)["status"] == "done"
    assert jobs.cancel("no-such-job") is False


def test_finished_jobs_are_forgotten_later(monkeypatch):
    old = jobs.start("qa", lambda progress: 1, project=None)
    wait(old)
    monkeypatch.setattr(jobs, "KEEP_SECONDS", 0)
    time.sleep(0.02)
    new = jobs.start("qa", lambda progress: 2, project=None)
    assert jobs.get(old) is None and wait(new)["result"] == 2


def test_finished_jobs_are_forgotten_on_get(monkeypatch):
    old = jobs.start("scan", lambda progress: {"ok": True}, project=None)
    assert wait(old)["status"] == "done"
    monkeypatch.setattr(jobs, "KEEP_SECONDS", 0)
    time.sleep(0.02)
    assert jobs.get(old) is None


def test_concurrent_get_during_progress_and_error_trace_has_no_dict_race():
    errors: list[Exception] = []
    done = threading.Event()

    def work(progress):
        for i in range(400):
            progress(f"step {i}")
        raise RuntimeError("boom")

    job_id = jobs.start("qa", work, project=None)

    def poller():
        while not done.is_set():
            try:
                snap = jobs.get(job_id)
                if snap is not None:
                    # Iterating messages snapshot must never race with runner mutations
                    _ = list(snap["messages"])
                    if snap["status"] == "error":
                        assert "trace" in snap
                        done.set()
            except Exception as exc:
                errors.append(exc)
                done.set()

    threads = [threading.Thread(target=poller) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    final = wait(job_id)
    assert final["status"] == "error" and final["error"] == "boom" and "RuntimeError: boom" in final["trace"]


def test_read_only_and_idempotent_jobs_are_cancellable_while_import_is_not():
    for label in ("context", "fonts", "rescan", "glossary"):
        gate, reached = threading.Event(), []

        def work(progress, g=gate, r=reached):
            progress("starting")
            g.wait(5)
            progress("next")
            r.append("after")

        job_id = jobs.start(label, work, project=None)
        assert jobs.get(job_id)["can_cancel"] is True
        assert jobs.cancel(job_id) is True
        gate.set()
        j = wait(job_id)
        assert j["status"] == "cancelled" and reached == []

    imp_gate = threading.Event()
    imp_id = jobs.start("import", lambda progress: imp_gate.wait(5), project=None)
    assert jobs.get(imp_id)["can_cancel"] is False and jobs.cancel(imp_id) is False
    imp_gate.set()
    assert wait(imp_id)["status"] == "done"


def test_start_requires_explicit_project_argument():
    with pytest.raises(TypeError):
        jobs.start("qa", lambda progress: 1)  # type: ignore[call-arg]

