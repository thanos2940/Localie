"""Tests for export approval status filter and hard QA error gate."""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from localie import cli, paths
from localie.core import build, db, gamefiles, gamefolder, project as proj_mod
from localie.server import app as server
from localie.server import jobs, runner

from .fixtures import make_english_pak


def _patch_projects_dir(tmp_path: Path, monkeypatch) -> Path:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    return projects_dir


def _make_generic_project(tmp_path: Path, monkeypatch) -> tuple[proj_mod.Project, Path]:
    projects_dir = _patch_projects_dir(tmp_path, monkeypatch)
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text(
        json.dumps(
            {
                "k_trans": "Source translated",
                "k_checked": "Source checked",
                "k_reviewed": "Source reviewed",
                "k_markup_err": "Source markup",
                "k_script_err": "Source script",
                "k_warn_only": "Source warning",
                "k_bad_json": "Source malformed",
                "k_todo": "Source todo",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    res = gamefolder.create_project(
        name="Gate Generic",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "path": "strings.json",
            "format": "json",
            "language": "en",
            "install": "replace",
            "strings": 8,
        }],
        title="Gate Generic",
        engine={"id": "unknown", "name": "Unknown"},
    )
    p = proj_mod.Project(projects_dir / res["slug"])
    rows = {r["uid"]: r["id"] for r in p.conn.execute("SELECT id, uid FROM units")}

    def _set(key_suffix: str, status: str, target: str | None, ref: str | None = None, flags: str | None = None):
        uid = next(u for u in rows if u.endswith(f":{key_suffix}"))
        p.conn.execute(
            "UPDATE units SET status=?, target=?, ref=?, flags=? WHERE id=?",
            (status, target, ref, flags, rows[uid]),
        )
        return uid

    _set("k_trans", "translated", "Μετάφραση 1", ref="Αναφορά 1")
    _set("k_checked", "checked", "Ελεγμένο 2", ref="Αναφορά 2")
    _set("k_reviewed", "reviewed", "Εγκεκριμένο 3", ref="Αναφορά 3")
    _set(
        "k_markup_err",
        "checked",
        "Σπασμένο <tag>",
        ref="Αναφορά markup",
        flags=json.dumps([{"code": "markup", "level": "error", "msg": "broken tag"}]),
    )
    _set(
        "k_script_err",
        "reviewed",
        "ΜικτόABC",
        ref="Αναφορά script",
        flags=json.dumps([{"code": "script", "level": "error", "msg": "mixed script"}]),
    )
    _set(
        "k_warn_only",
        "reviewed",
        "Προειδοποίηση μόνο",
        ref="Αναφορά warn",
        flags=json.dumps(
            [
                {"code": "glossary", "level": "warning", "msg": "glossary mismatch"},
                {"code": "length", "level": "warning", "msg": "too long"},
            ]
        ),
    )
    _set("k_bad_json", "reviewed", "Χαλασμένο JSON", ref="Αναφορά json", flags="{not valid json")
    _set("k_todo", "todo", None, ref="Αναφορά todo")
    return p, game_dir


def _uid_by_suffix(p: proj_mod.Project, suffix: str) -> str:
    row = p.conn.execute("SELECT uid FROM units WHERE uid LIKE ?", (f"%:{suffix}",)).fetchone()
    assert row is not None
    return row["uid"]


def _wait_job(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = client.get(f"/api/jobs/{job_id}")
        assert r.status_code == 200
        data = r.json()
        if data["status"] in ("done", "error", "cancelled"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")


@pytest.fixture(autouse=True)
def _cleanup_pools():
    yield
    db.close_all_pools()


# ---- collect_texts unit tests -----------------------------------------------------------------------

def test_collect_texts_defaults_match_legacy_behavior(tmp_path, monkeypatch):
    p, _ = _make_generic_project(tmp_path, monkeypatch)
    try:
        assert p.settings["export_min_status"] == "translated"
        assert p.settings["export_qa_gate"] == "off"
        texts, counts = build.collect_texts(p)
        assert counts["min_status"] == "translated"
        assert counts["qa_gate"] == "off"
        assert counts["skipped_status"] == 0
        assert counts["skipped_qa"] == 0
        assert counts["translated"] == 7
        assert counts["reference"] == 1
        assert counts["source"] == 0
        assert texts[_uid_by_suffix(p, "k_trans")] == "Μετάφραση 1"
        assert texts[_uid_by_suffix(p, "k_markup_err")] == "Σπασμένο <tag>"
        assert texts[_uid_by_suffix(p, "k_bad_json")] == "Χαλασμένο JSON"
    finally:
        p.close()


@pytest.mark.parametrize(
    ("min_status", "expected_translated", "expected_skipped_status"),
    [
        ("translated", 7, 0),
        ("checked", 6, 1),
        ("reviewed", 4, 3),
    ],
)
def test_collect_texts_min_status_filter(tmp_path, monkeypatch, min_status, expected_translated, expected_skipped_status):
    p, _ = _make_generic_project(tmp_path, monkeypatch)
    try:
        texts_ref, counts_ref = build.collect_texts(p, fallback="reference", min_status=min_status, qa_gate="off")
        assert counts_ref["translated"] == expected_translated
        assert counts_ref["skipped_status"] == expected_skipped_status
        assert counts_ref["skipped_qa"] == 0
        if min_status != "translated":
            assert texts_ref[_uid_by_suffix(p, "k_trans")] == "Αναφορά 1"
        if min_status == "reviewed":
            assert texts_ref[_uid_by_suffix(p, "k_checked")] == "Αναφορά 2"

        texts_src, counts_src = build.collect_texts(p, fallback="source", min_status=min_status, qa_gate="off")
        assert counts_src["translated"] == expected_translated
        assert counts_src["skipped_status"] == expected_skipped_status
        if min_status != "translated":
            assert _uid_by_suffix(p, "k_trans") not in texts_src
    finally:
        p.close()


def test_collect_texts_qa_gate_skip_ignores_warnings_and_malformed_json(tmp_path, monkeypatch):
    p, _ = _make_generic_project(tmp_path, monkeypatch)
    try:
        texts, counts = build.collect_texts(p, fallback="reference", min_status="translated", qa_gate="skip")
        assert counts["skipped_qa"] == 2
        assert counts["skipped_status"] == 0
        assert counts["translated"] == 5
        # Hard-error rows fall back to reference
        assert texts[_uid_by_suffix(p, "k_markup_err")] == "Αναφορά markup"
        assert texts[_uid_by_suffix(p, "k_script_err")] == "Αναφορά script"
        # Warning-only and malformed JSON rows are still exported
        assert texts[_uid_by_suffix(p, "k_warn_only")] == "Προειδοποίηση μόνο"
        assert texts[_uid_by_suffix(p, "k_bad_json")] == "Χαλασμένο JSON"

        # With source fallback, skipped rows are omitted from texts (stay original)
        texts_src, counts_src = build.collect_texts(p, fallback="source", min_status="translated", qa_gate="skip")
        assert counts_src["skipped_qa"] == 2
        assert _uid_by_suffix(p, "k_markup_err") not in texts_src
        assert _uid_by_suffix(p, "k_script_err") not in texts_src
    finally:
        p.close()


def test_collect_texts_qa_gate_block_raises_with_counts_and_respects_min_status(tmp_path, monkeypatch):
    p, _ = _make_generic_project(tmp_path, monkeypatch)
    try:
        with pytest.raises(build.ExportBlockedError) as exc_info:
            build.collect_texts(p, min_status="translated", qa_gate="block")
        err = exc_info.value
        assert err.total == 2
        assert err.by_code == {"markup": 1, "script": 1}

        # Under reviewed-only, only k_script_err (status='reviewed') is eligible; k_markup_err (status='checked') is filtered out
        with pytest.raises(build.ExportBlockedError) as exc_rev:
            build.collect_texts(p, min_status="reviewed", qa_gate="block")
        assert exc_rev.value.total == 1
        assert exc_rev.value.by_code == {"script": 1}

        # Clear the reviewed script error -> reviewed + block now succeeds even though checked markup error remains
        p.conn.execute("UPDATE units SET flags=NULL WHERE uid LIKE '%:k_script_err'")
        texts, counts = build.collect_texts(p, min_status="reviewed", qa_gate="block")
        assert counts["translated"] == 4
        assert counts["skipped_status"] == 3
        assert counts["skipped_qa"] == 0
        assert _uid_by_suffix(p, "k_warn_only") in texts
    finally:
        p.close()


def test_build_blocked_does_not_write_files(tmp_path, monkeypatch):
    p, _ = _make_generic_project(tmp_path, monkeypatch)
    try:
        build_root = p.path("build")
        assert not build_root.exists() or list(build_root.iterdir()) == []
        with pytest.raises(build.ExportBlockedError):
            build.build(p, qa_gate="block")
        assert not build_root.exists() or list(build_root.iterdir()) == []
    finally:
        p.close()


# ---- hard_qa_error_counts unit tests ----------------------------------------------------------------

def test_hard_qa_error_counts_edge_cases_and_multi_error_deduplication(tmp_path, monkeypatch):
    p, _ = _make_generic_project(tmp_path, monkeypatch)
    try:
        # k_trans (translated): multiple hard errors (including duplicate code) + warning -> counts once in total
        p.conn.execute(
            "UPDATE units SET flags=? WHERE uid LIKE '%:k_trans'",
            (
                json.dumps(
                    [
                        {"code": "markup", "level": "error", "msg": "missing tag 1"},
                        {"code": "markup", "level": "error", "msg": "missing tag 2"},
                        {"code": "shifted", "level": "error", "msg": "shifted reply"},
                        {"code": "glossary", "level": "warning", "msg": "glossary mismatch"},
                    ]
                ),
            ),
        )
        # k_checked (checked): empty target with hard error -> excluded
        p.conn.execute(
            "UPDATE units SET target='', flags=? WHERE uid LIKE '%:k_checked'",
            (json.dumps([{"code": "empty", "level": "error", "msg": "empty"}]),),
        )
        # k_reviewed (reviewed): non-array JSON flags -> ignored
        p.conn.execute(
            "UPDATE units SET flags=? WHERE uid LIKE '%:k_reviewed'",
            (json.dumps({"code": "markup"}),),
        )
        # k_todo (todo): NULL target and non-translated status with hard error -> excluded
        p.conn.execute(
            "UPDATE units SET flags=? WHERE uid LIKE '%:k_todo'",
            (json.dumps([{"code": "format", "level": "error", "msg": "bad format"}]),),
        )
        # Existing fixture rows still present:
        # - k_markup_err (checked, target='Σπασμένο <tag>', flags=[markup])
        # - k_script_err (reviewed, target='ΜικτόABC', flags=[script])
        # - k_warn_only (reviewed, warning-only flags) -> ignored
        # - k_bad_json (reviewed, malformed JSON flags) -> ignored

        res = build.hard_qa_error_counts(p)
        assert res["min_status"] == "translated"
        assert res["total"] == 3
        assert res["by_code"] == {"markup": 2, "script": 1, "shifted": 1}
        assert list(res["by_code"].items()) == [("markup", 2), ("script", 1), ("shifted", 1)]
        assert res["by_min_status"] == {
            "translated": {
                "total": 3,
                "by_code": {"markup": 2, "script": 1, "shifted": 1},
            },
            "checked": {
                "total": 2,
                "by_code": {"markup": 1, "script": 1},
            },
            "reviewed": {
                "total": 1,
                "by_code": {"script": 1},
            },
        }

        # Explicit min_status selects the matching bucket
        res_checked = build.hard_qa_error_counts(p, min_status="checked")
        assert res_checked["min_status"] == "checked"
        assert res_checked["total"] == 2
        assert res_checked["by_code"] == {"markup": 1, "script": 1}

        # Invalid min_status falls back to 'translated'
        res_invalid = build.hard_qa_error_counts(p, min_status="invalid_status")
        assert res_invalid["min_status"] == "translated"
        assert res_invalid["total"] == 3
        assert res_invalid["by_code"] == {"markup": 2, "script": 1, "shifted": 1}
    finally:
        p.close()


def test_hard_qa_error_counts_uses_unit_flags_autoindex(tmp_path, monkeypatch):
    p, _ = _make_generic_project(tmp_path, monkeypatch)
    try:
        traced: list[str] = []
        p.conn.set_trace_callback(traced.append)
        try:
            build.hard_qa_error_counts(p)
        finally:
            p.conn.set_trace_callback(None)

        flag_queries = [sql for sql in traced if "unit_flags" in sql]
        assert len(flag_queries) == 1
        plan_lines = [r[3] for r in p.conn.execute("EXPLAIN QUERY PLAN " + flag_queries[0])]
        joined = " | ".join(plan_lines)
        assert "sqlite_autoindex_unit_flags_1" in joined, f"Expected unit_flags autoindex in plan: {joined}"
        assert "SCAN units" not in joined, f"Unexpected full table scan on units: {joined}"
        assert "ix_units_risk" not in joined, f"Unexpected ix_units_risk scan: {joined}"
    finally:
        p.close()


# ---- API tests --------------------------------------------------------------------------------------

def test_api_game_settings_and_hard_qa_counts(tmp_path, monkeypatch):
    p, _ = _make_generic_project(tmp_path, monkeypatch)
    slug = p.slug
    p.close()

    client = TestClient(
        server.app,
        base_url="http://127.0.0.1:8765",
        headers={"X-Localie-Token": server.API_TOKEN},
        raise_server_exceptions=False,
    )

    r = client.get(f"/api/p/{slug}/game")
    assert r.status_code == 200
    data = r.json()
    assert data["export_min_status"] == "translated"
    assert data["export_qa_gate"] == "off"
    assert data["qa_hard_errors"]["total"] == 2
    assert data["qa_hard_errors"]["by_code"] == {"markup": 1, "script": 1}
    assert data["qa_hard_errors"]["by_min_status"]["reviewed"]["total"] == 1
    assert data["qa_hard_errors"]["by_min_status"]["reviewed"]["by_code"] == {"script": 1}

    # Update settings via PUT /api/p/{slug}/game
    r_put = client.put(
        f"/api/p/{slug}/game",
        json={"export_min_status": "reviewed", "export_qa_gate": "block"},
    )
    assert r_put.status_code == 200
    updated = r_put.json()
    assert updated["export_min_status"] == "reviewed"
    assert updated["export_qa_gate"] == "block"
    assert updated["qa_hard_errors"]["total"] == 1
    assert updated["qa_hard_errors"]["by_code"] == {"script": 1}

    # Invalid values rejected with 400
    assert client.put(f"/api/p/{slug}/game", json={"export_min_status": "invalid"}).status_code == 400
    assert client.put(f"/api/p/{slug}/game", json={"export_qa_gate": "nope"}).status_code == 400


def test_api_bg3_status_returns_export_gate_fields(tmp_path, monkeypatch):
    _patch_projects_dir(tmp_path, monkeypatch)
    pak = make_english_pak(tmp_path / "English.pak")
    p = proj_mod.Project.create("BG3 Gate Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    row = p.conn.execute("SELECT id FROM units LIMIT 1").fetchone()
    p.conn.execute(
        "UPDATE units SET status='translated', target='Broken', flags=? WHERE id=?",
        (json.dumps([{"code": "markup", "level": "error", "msg": "bad"}]), row["id"]),
    )
    slug = p.slug
    p.close()

    client = TestClient(
        server.app,
        base_url="http://127.0.0.1:8765",
        headers={"X-Localie-Token": server.API_TOKEN},
        raise_server_exceptions=False,
    )
    r = client.get(f"/api/p/{slug}/game")
    assert r.status_code == 200
    data = r.json()
    assert data["configured"] is False
    assert data["export_min_status"] == "translated"
    assert data["export_qa_gate"] == "off"
    assert data["qa_hard_errors"]["total"] == 1
    assert data["qa_hard_errors"]["by_code"] == {"markup": 1}


def test_api_build_and_game_export_endpoints(tmp_path, monkeypatch):
    p, game_dir = _make_generic_project(tmp_path, monkeypatch)
    slug = p.slug
    p.close()

    client = TestClient(
        server.app,
        base_url="http://127.0.0.1:8765",
        headers={"X-Localie-Token": server.API_TOKEN},
        raise_server_exceptions=False,
    )

    # Validation errors on invalid params
    assert client.post(f"/api/p/{slug}/build", json={"min_status": "bogus"}).status_code == 400
    assert client.post(f"/api/p/{slug}/build", json={"qa_gate": "bogus"}).status_code == 400
    assert client.post(f"/api/p/{slug}/game/export", json={"min_status": "bogus"}).status_code == 400
    assert client.post(f"/api/p/{slug}/game/export", json={"qa_gate": "bogus"}).status_code == 400

    # Standalone build blocked by qa_gate='block'
    r_blk = client.post(f"/api/p/{slug}/build", json={"min_status": "translated", "qa_gate": "block"})
    assert r_blk.status_code == 200
    job_blk = _wait_job(client, r_blk.json()["job"])
    assert job_blk["status"] == "error"
    assert "Export blocked" in (job_blk["error"] or "")

    # Standalone build with min_status='checked' and qa_gate='skip' succeeds
    r_skip = client.post(
        f"/api/p/{slug}/build",
        json={"fallback": "source", "min_status": "checked", "qa_gate": "skip"},
    )
    assert r_skip.status_code == 200
    job_skip = _wait_job(client, r_skip.json()["job"])
    assert job_skip["status"] == "done"
    assert job_skip["result"]["counts"]["translated"] == 4
    assert job_skip["result"]["counts"]["skipped_status"] == 1
    assert job_skip["result"]["counts"]["skipped_qa"] == 2

    # Game export blocked by qa_gate='block' does not modify live file
    orig_bytes = (game_dir / "strings.json").read_bytes()
    r_exp_blk = client.post(f"/api/p/{slug}/game/export", json={"min_status": "translated", "qa_gate": "block"})
    assert r_exp_blk.status_code == 200
    job_exp_blk = _wait_job(client, r_exp_blk.json()["job"])
    assert job_exp_blk["status"] == "error"
    assert "Export blocked" in (job_exp_blk["error"] or "")
    assert (game_dir / "strings.json").read_bytes() == orig_bytes

    # Game export with qa_gate='skip' and min_status='reviewed' writes only clean reviewed strings
    r_exp_ok = client.post(
        f"/api/p/{slug}/game/export",
        json={"fallback": "source", "min_status": "reviewed", "qa_gate": "skip"},
    )
    assert r_exp_ok.status_code == 200
    job_exp_ok = _wait_job(client, r_exp_ok.json()["job"])
    assert job_exp_ok["status"] == "done"
    assert job_exp_ok["result"]["counts"]["translated"] == 3
    assert job_exp_ok["result"]["counts"]["skipped_status"] == 3
    assert job_exp_ok["result"]["counts"]["skipped_qa"] == 1
    written = json.loads((game_dir / "strings.json").read_text(encoding="utf-8"))
    assert written["k_reviewed"] == "Εγκεκριμένο 3"
    assert written["k_warn_only"] == "Προειδοποίηση μόνο"
    assert written["k_bad_json"] == "Χαλασμένο JSON"
    # Filtered or QA-skipped strings stayed in source language
    assert written["k_trans"] == "Source translated"
    assert written["k_checked"] == "Source checked"
    assert written["k_script_err"] == "Source script"
    assert written["k_markup_err"] == "Source markup"


# ---- Runner & CLI tests -----------------------------------------------------------------------------

def test_runner_auto_export_handles_export_blocked_cleanly(tmp_path, monkeypatch):
    p, _ = _make_generic_project(tmp_path, monkeypatch)
    p.update_settings({"export_mode": "batch", "export_qa_gate": "block"})
    folder = p.folder
    p.close()

    r = runner.Runner(folder)
    r.unexported = 5
    r._export(pending=5, final=False)

    assert r.unexported == 5
    assert r.last_export > 0
    warn_logs = [e for e in r.info(log_since=0)["log"] if e["level"] == "warn" and "Automatic export skipped" in e["text"]]
    assert len(warn_logs) == 1
    assert "Export blocked" in warn_logs[0]["text"]


def test_cli_export_flags_and_blocked_exit(tmp_path, monkeypatch, capsys):
    p, game_dir = _make_generic_project(tmp_path, monkeypatch)
    slug = p.slug
    p.close()

    # Blocked via CLI --qa-gate block -> exits 4 with message on stderr
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["export", "-p", slug, "--min-status", "translated", "--qa-gate", "block"])
    assert exc_info.value.code == 4
    err_out = capsys.readouterr().err
    assert "Not exported:" in err_out
    assert "Export blocked" in err_out

    # Skip via CLI --min-status checked --qa-gate skip --fallback source -> succeeds
    cli.main(["export", "-p", slug, "--min-status", "checked", "--qa-gate", "skip", "--fallback", "source"])
    out = capsys.readouterr().out
    assert "Exported 4 translated strings" in out
    written = json.loads((game_dir / "strings.json").read_text(encoding="utf-8"))
    assert written["k_checked"] == "Ελεγμένο 2"
    assert written["k_trans"] == "Source translated"
    assert written["k_markup_err"] == "Source markup"
