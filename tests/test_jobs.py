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


def test_concurrent_get_during_progress_and_error_trace_has_no_dict_race(caplog):
    errors: list[Exception] = []
    done = threading.Event()

    def work(progress):
        for i in range(400):
            progress(f"step {i}")
        raise RuntimeError("boom")

    with caplog.at_level("ERROR", logger="localie.server.jobs"):
        job_id = jobs.start("qa", work, project="demo-slug")

        def poller():
            while not done.is_set():
                try:
                    snap = jobs.get(job_id)
                    if snap is not None:
                        # Iterating messages snapshot must never race with runner mutations
                        _ = list(snap["messages"])
                        if snap["status"] == "error":
                            assert "trace" not in snap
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

    assert final["status"] == "error"
    assert final["error"] == "Internal server error"
    assert "trace" not in final
    assert any(
        job_id in rec.getMessage()
        and "qa" in rec.getMessage()
        and "demo-slug" in rec.getMessage()
        and rec.exc_info is not None
        and "RuntimeError: boom" in (rec.exc_text or "") or "RuntimeError" in str(rec.exc_info)
        for rec in caplog.records
    )


def test_user_error_message_is_preserved_without_trace_and_http_endpoint_omits_trace(caplog):
    from fastapi.testclient import TestClient
    from localie.server import app as server

    with caplog.at_level("ERROR", logger="localie.server.jobs"):
        user_job = jobs.start("qa", lambda progress: (_ for _ in ()).throw(ValueError("bad input value")), project="proj-u")
        user_final = wait(user_job)

        internal_job = jobs.start("build", lambda progress: (_ for _ in ()).throw(RuntimeError("/secret/local/path")), project="proj-i")
        internal_final = wait(internal_job)

    assert user_final["status"] == "error"
    assert user_final["error"] == "bad input value"
    assert "trace" not in user_final

    assert internal_final["status"] == "error"
    assert internal_final["error"] == "Internal server error"
    assert "trace" not in internal_final

    client = TestClient(server.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)
    auth = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}
    resp = client.get(f"/api/jobs/{internal_job}", headers=auth)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["status"] == "error"
    assert payload["error"] == "Internal server error"
    assert "trace" not in payload
    assert "/secret/local/path" not in resp.text

    assert any(
        internal_job in rec.getMessage() and "build" in rec.getMessage() and "proj-i" in rec.getMessage()
        for rec in caplog.records
    )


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


def test_group_rescan_is_cancellable_and_scoped_to_member_projects():
    gate = threading.Event()
    entered = threading.Event()
    reached: list[str] = []

    def work(progress):
        progress("starting")
        entered.set()
        gate.wait(5)
        progress("after-gate")
        reached.append("done")

    job_id = jobs.start("group-rescan", work, project=None, projects=["proj-el", "proj-fr"])
    assert jobs.get(job_id)["can_cancel"] is True
    assert entered.wait(5)

    # Unrelated slug must not cancel or block on this job
    assert jobs.cancel_and_wait("proj-de", timeout=0.05) is True
    assert jobs.get(job_id)["status"] == "running"

    # Member slug cancels and waits for worker exit
    def release_soon():
        time.sleep(0.05)
        gate.set()

    releaser = threading.Thread(target=release_soon)
    releaser.start()
    try:
        assert jobs.cancel_and_wait("proj-fr", timeout=5.0) is True
    finally:
        releaser.join(timeout=5.0)

    j = jobs.get(job_id)
    assert j["status"] == "cancelled"
    assert reached == []


def test_coalesce_tracks_projects_collection_for_cancel_and_wait():
    gate = threading.Event()
    entered = threading.Event()
    seen_batches: list[list] = []

    def work(batch, progress):
        seen_batches.append(list(batch))
        progress("processing")
        entered.set()
        gate.wait(5)
        progress("next")
        return {"count": len(batch)}

    key = "test-multi-proj-coalesce"
    job_id = jobs.coalesce(key, "glossary-propagate", ["a"], work, project=None, projects=["p-one", "p-two"])
    assert entered.wait(5)
    # Queue another item while running
    job_id_2 = jobs.coalesce(key, "glossary-propagate", ["b"], work, project=None, projects=["p-three"])
    assert job_id_2 == job_id

    def release_soon():
        time.sleep(0.05)
        gate.set()

    releaser = threading.Thread(target=release_soon)
    releaser.start()
    try:
        assert jobs.cancel_and_wait("p-three", timeout=5.0) is True
    finally:
        releaser.join(timeout=5.0)

    j = jobs.get(job_id)
    assert j["status"] == "cancelled"
    assert len(seen_batches) == 1


