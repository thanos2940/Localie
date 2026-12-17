"""Background jobs: stopping, the message cap, and forgetting finished jobs."""
from __future__ import annotations

import threading
import time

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

    j = wait(jobs.start("qa", work))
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

    job_id = jobs.start("scan", work)
    assert jobs.get(job_id)["can_cancel"] is True
    assert jobs.cancel(job_id) is True
    gate.set()
    j = wait(job_id)
    assert j["status"] == "cancelled" and reached == [] and j["messages"][-1] == "Stopped."
    assert jobs.cancel(job_id) is False                     # already finished


def test_an_export_cannot_be_stopped_halfway():
    gate = threading.Event()
    job_id = jobs.start("export", lambda progress: gate.wait(5))
    assert jobs.get(job_id)["can_cancel"] is False and jobs.cancel(job_id) is False
    gate.set()
    assert wait(job_id)["status"] == "done"
    assert jobs.cancel("no-such-job") is False


def test_finished_jobs_are_forgotten_later(monkeypatch):
    old = jobs.start("qa", lambda progress: 1)
    wait(old)
    monkeypatch.setattr(jobs, "KEEP_SECONDS", 0)
    time.sleep(0.02)
    new = jobs.start("qa", lambda progress: 2)
    assert jobs.get(old) is None and wait(new)["result"] == 2
