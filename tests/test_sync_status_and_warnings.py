"""Tests for shared TM/glossary sync warning logging and API/task/CLI/runner reporting."""
from __future__ import annotations

import logging
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from localie import cli
from localie.core import db, tasks, tm, workspace_glossary
from localie.core.project import Project
from localie.server import app as server
from localie.server.runner import Reply, Runner


@pytest.fixture()
def isolated_projects(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", tmp_path)
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path)
    monkeypatch.setattr("localie.server.app.PROJECTS_DIR", tmp_path)
    yield tmp_path
    db.close_all_pools()


@pytest.fixture()
def client(isolated_projects):
    return TestClient(server.app, base_url="http://127.0.0.1:8765")


def _headers():
    return {"X-Localie-Token": server.API_TOKEN}


def _make_bg3_xml(path: Path, entries: list[tuple[str, str]]) -> Path:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<contentList>"]
    for uid, text in entries:
        lines.append(f'  <content contentuid="{uid}" version="1">{text}</content>')
    lines.append("</contentList>")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _create_project(
    tmp_path: Path,
    name: str,
    entries: list[tuple[str, str]],
    target_lang: str = "Greek",
    target_code: str = "el",
) -> Project:
    xml_path = _make_bg3_xml(tmp_path / f"{name.lower().replace(' ', '_')}.xml", entries)
    p = Project.create(name, "bg3", target_lang, target_code, source_path=str(xml_path))
    p.import_source()
    return p


def _corrupt_db(path: Path) -> None:
    db.close_pool(path)
    path.write_bytes(b"not a valid sqlite database file" * 8)


def test_workspace_stats_reports_ok_and_logs_corrupt_tm_and_glossary(
    tmp_path, isolated_projects, client, caplog
):
    p = _create_project(tmp_path, "Stats Test", [("h001", "Open the door.")])
    try:
        # Missing DBs are healthy empty states
        tm_empty = tm.workspace_stats(p)
        assert tm_empty["ok"] is True
        assert tm_empty["error"] is None

        gl_empty = workspace_glossary.workspace_stats(p)
        assert gl_empty["ok"] is True
        assert gl_empty["error"] is None

        # Corrupt both tm.db and glossary.db
        _corrupt_db(tm.tm_db_path(p))
        _corrupt_db(workspace_glossary.glossary_db_path(p))

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.core.tm"):
            tm_bad = tm.workspace_stats(p)
        assert tm_bad["ok"] is False
        assert isinstance(tm_bad["error"], str) and tm_bad["error"]
        tm_recs = [r for r in caplog.records if r.name == "localie.core.tm" and r.levelno == logging.WARNING]
        assert len(tm_recs) == 1
        assert tm_recs[0].exc_info is not None
        assert p.slug in tm_recs[0].getMessage()
        assert "workspace_stats" in tm_recs[0].getMessage()

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.core.workspace_glossary"):
            gl_bad = workspace_glossary.workspace_stats(p)
        assert gl_bad["ok"] is False
        assert isinstance(gl_bad["error"], str) and gl_bad["error"]
        gl_recs = [
            r for r in caplog.records
            if r.name == "localie.core.workspace_glossary" and r.levelno == logging.WARNING
        ]
        assert len(gl_recs) == 1
        assert gl_recs[0].exc_info is not None
        assert p.slug in gl_recs[0].getMessage()
        assert "workspace_stats" in gl_recs[0].getMessage()

        # HTTP GET /tm reflects ok=False and error
        r_tm = client.get(f"/api/p/{p.slug}/tm", headers=_headers())
        assert r_tm.status_code == 200
        tm_json = r_tm.json()
        assert tm_json["ok"] is False
        assert tm_json["error"]
    finally:
        p.close()


def test_save_unit_and_tm_settings_warn_on_corrupt_tm(
    tmp_path, isolated_projects, client, caplog, monkeypatch
):
    p = _create_project(tmp_path, "TM Route Test", [("h001", "Open the iron door.")])
    try:
        uid = p.conn.execute("SELECT id FROM units WHERE uid='h001'").fetchone()[0]
        _corrupt_db(tm.tm_db_path(p))

        # 1) save_unit
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.server.app"):
            r = client.put(
                f"/api/p/{p.slug}/units/{uid}",
                json={"target": "Άνοιξε τη σιδερένια πόρτα.", "approve": True},
                headers=_headers(),
            )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["status"] == "reviewed"
        assert body["sync_warning"]["target"] == "tm"
        assert body["sync_warning"]["operation"] == "sync_units"
        assert body["sync_warning"]["message"]
        assert "Traceback" not in body["sync_warning"]["message"]
        assert str(tmp_path) not in body["sync_warning"]["message"]
        # Local DB commit succeeded
        row = p.conn.execute("SELECT status, target FROM units WHERE id=?", (uid,)).fetchone()
        assert row["status"] == "reviewed"
        assert row["target"] == "Άνοιξε τη σιδερένια πόρτα."
        recs = [rec for rec in caplog.records if rec.name == "localie.server.app" and rec.levelno == logging.WARNING]
        assert len(recs) == 1
        assert recs[0].exc_info is not None
        assert p.slug in recs[0].getMessage()

        # 2) tm_settings enabling share_tm triggers sync_project
        p.update_settings({"share_tm": False})
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.server.app"):
            r2 = client.put(
                f"/api/p/{p.slug}/tm/settings",
                json={"share_tm": True},
                headers=_headers(),
            )
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["share_tm"] is True
        assert body2["ok"] is False
        assert body2["error"]
        assert body2["sync_warning"]["target"] == "tm"
        assert body2["sync_warning"]["operation"] == "sync_project"
        recs2 = [rec for rec in caplog.records if rec.name == "localie.server.app" and rec.levelno == logging.WARNING]
        assert len(recs2) == 1
        assert recs2[0].exc_info is not None

        # 3) Path redaction when OSError contains raw filesystem path
        def _raise_perm(*_args, **_kwargs):
            raise PermissionError(13, "Permission denied", "/secret/local/path/tm.db")

        monkeypatch.setattr(tm, "sync_units", _raise_perm)
        r3 = client.put(
            f"/api/p/{p.slug}/units/{uid}",
            json={"target": "Άνοιξε την πόρτα.", "approve": True},
            headers=_headers(),
        )
        assert r3.status_code == 200
        msg3 = r3.json()["sync_warning"]["message"]
        assert "/secret/local/path/tm.db" not in msg3
        assert "Permission denied" in msg3
    finally:
        p.close()


def test_units_bulk_aggregates_chunk_failures_without_log_flooding(
    tmp_path, isolated_projects, client, caplog, monkeypatch
):
    entries = [(f"h{i:03d}", f"Line number {i}.") for i in range(5)]
    p = _create_project(tmp_path, "Bulk TM Test", entries)
    try:
        with db.Tx(p.conn):
            for i in range(5):
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated', origin='human' WHERE uid=?",
                    (f"Γραμμή {i}.", f"h{i:03d}"),
                )
        ids = [r[0] for r in p.conn.execute("SELECT id FROM units ORDER BY id").fetchall()]
        _corrupt_db(tm.tm_db_path(p))
        monkeypatch.setattr(server, "BULK_WRITE_CHUNK", 2)

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.server.app"):
            r = client.post(
                f"/api/p/{p.slug}/units/bulk",
                json={"action": "approve", "ids": ids},
                headers=_headers(),
            )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["updated"] == 5
        assert body["sync_warning"]["target"] == "tm"
        assert body["sync_warning"]["operation"] == "sync_units"
        assert body["sync_warning"]["failed_chunks"] == 3
        assert "3 chunk" in body["sync_warning"]["message"]

        # Local DB commits succeeded for all 5 units
        reviewed = p.conn.execute("SELECT count(*) FROM units WHERE status='reviewed'").fetchone()[0]
        assert reviewed == 5

        # Single aggregated warning log with traceback, not 3 separate logs
        recs = [rec for rec in caplog.records if rec.name == "localie.server.app" and rec.levelno == logging.WARNING]
        assert len(recs) == 1
        assert recs[0].exc_info is not None
        assert p.slug in recs[0].getMessage()
        assert "3 chunk" in recs[0].getMessage()
    finally:
        p.close()


def test_glossary_routes_warn_on_corrupt_glossary_db(
    tmp_path, isolated_projects, client, caplog
):
    p = _create_project(tmp_path, "Glossary Routes Test", [("h001", "Visit Shadowheart at Emerald Grove.")])
    try:
        _corrupt_db(workspace_glossary.glossary_db_path(p))

        # 1) glossary_add
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.server.app"):
            r_add = client.post(
                f"/api/p/{p.slug}/glossary",
                json={"term": "Shadowheart", "translation": "Σκιόκαρδη", "status": "approved"},
                headers=_headers(),
            )
        assert r_add.status_code == 200
        b_add = r_add.json()
        assert b_add["ok"] is True
        assert b_add["sync_warning"]["target"] == "glossary"
        assert b_add["sync_warning"]["operation"] == "sync_term_ids"
        assert p.conn.execute("SELECT count(*) FROM glossary WHERE term='Shadowheart'").fetchone()[0] == 1
        recs = [r for r in caplog.records if r.name == "localie.server.app" and r.levelno == logging.WARNING]
        assert len(recs) == 1 and recs[0].exc_info is not None

        gid = p.conn.execute("SELECT id FROM glossary WHERE term='Shadowheart'").fetchone()[0]

        # 2) glossary_edit
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.server.app"):
            r_edit = client.put(
                f"/api/p/{p.slug}/glossary/{gid}",
                json={"translation": "Σκιόκαρδη 2", "status": "approved"},
                headers=_headers(),
            )
        assert r_edit.status_code == 200
        b_edit = r_edit.json()
        assert b_edit["translation"] == "Σκιόκαρδη 2"
        assert b_edit["sync_warning"]["target"] == "glossary"
        assert b_edit["sync_warning"]["operation"] == "sync_terms"
        recs = [r for r in caplog.records if r.name == "localie.server.app" and r.levelno == logging.WARNING]
        assert len(recs) == 1 and recs[0].exc_info is not None

        # 3) glossary_bulk action='approved'
        with db.Tx(p.conn):
            cur = p.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Emerald Grove", "Σμαραγδένιο Άλσος", "proposed", "human", db.now()),
            )
            gid2 = int(cur.lastrowid)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.server.app"):
            r_bulk_app = client.post(
                f"/api/p/{p.slug}/glossary/bulk",
                json={"action": "approved", "ids": [gid2]},
                headers=_headers(),
            )
        assert r_bulk_app.status_code == 200
        b_bulk_app = r_bulk_app.json()
        assert b_bulk_app["ok"] is True
        assert b_bulk_app["sync_warning"]["target"] == "glossary"
        assert b_bulk_app["sync_warning"]["operation"] == "sync_term_ids"
        assert p.conn.execute("SELECT status FROM glossary WHERE id=?", (gid2,)).fetchone()[0] == "approved"
        recs = [r for r in caplog.records if r.name == "localie.server.app" and r.levelno == logging.WARNING]
        assert len(recs) == 1 and recs[0].exc_info is not None

        # 4) glossary_bulk action='approve_all_proposed'
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO glossary(term, translation, status, origin, updated_at) VALUES (?,?,?,?,?)",
                ("Long Rest", "Μακρά Ανάπαυση", "proposed", "human", db.now()),
            )
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.server.app"):
            r_bulk_all = client.post(
                f"/api/p/{p.slug}/glossary/bulk",
                json={"action": "approve_all_proposed", "ids": []},
                headers=_headers(),
            )
        assert r_bulk_all.status_code == 200
        b_bulk_all = r_bulk_all.json()
        assert b_bulk_all["ok"] is True
        assert b_bulk_all["count"] == 1
        assert b_bulk_all["sync_warning"]["target"] == "glossary"
        assert b_bulk_all["sync_warning"]["operation"] == "sync_term_ids"
        recs = [r for r in caplog.records if r.name == "localie.server.app" and r.levelno == logging.WARNING]
        assert len(recs) == 1 and recs[0].exc_info is not None

        # 5) glossary_bulk action='delete'
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.server.app"):
            r_bulk_del = client.post(
                f"/api/p/{p.slug}/glossary/bulk",
                json={"action": "delete", "ids": [gid2]},
                headers=_headers(),
            )
        assert r_bulk_del.status_code == 200
        b_bulk_del = r_bulk_del.json()
        assert b_bulk_del["ok"] is True
        assert b_bulk_del["sync_warning"]["target"] == "glossary"
        assert b_bulk_del["sync_warning"]["operation"] == "delete_origin_terms"
        assert p.conn.execute("SELECT count(*) FROM glossary WHERE id=?", (gid2,)).fetchone()[0] == 0
        recs = [r for r in caplog.records if r.name == "localie.server.app" and r.levelno == logging.WARNING]
        assert len(recs) == 1 and recs[0].exc_info is not None

        # 6) glossary_workspace_settings
        p.update_settings({"share_glossary": False})
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.server.app"):
            r_ws = client.put(
                f"/api/p/{p.slug}/glossary/workspace/settings",
                json={"share_glossary": True},
                headers=_headers(),
            )
        assert r_ws.status_code == 200
        b_ws = r_ws.json()
        assert b_ws["share_glossary"] is True
        assert b_ws["ok"] is False
        assert b_ws["error"]
        assert b_ws["sync_warning"]["target"] == "glossary"
        assert b_ws["sync_warning"]["operation"] == "sync_project"
        recs = [r for r in caplog.records if r.name == "localie.server.app" and r.levelno == logging.WARNING]
        assert len(recs) == 1 and recs[0].exc_info is not None

        # 7) glossary_import
        csv_bytes = b"term,translation,type,note\nMind Flayer,\xce\x9b\xce\xb9\xce\xbb\xce\xb9\xce\xb8\xce\xb9\xce\xb4\xce\xb7\xcf\x82,creature,\n"
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.server.app"):
            r_imp = client.post(
                f"/api/p/{p.slug}/glossary/import",
                files={"file": ("terms.csv", csv_bytes, "text/csv")},
                data={"target_status": "approved", "conflict_mode": "preserve_approved", "dry_run": "false"},
                headers=_headers(),
            )
        assert r_imp.status_code == 200
        b_imp = r_imp.json()
        assert b_imp["sync_warning"]["target"] == "glossary"
        assert b_imp["sync_warning"]["operation"] == "sync_project"
        assert p.conn.execute("SELECT count(*) FROM glossary WHERE term='Mind Flayer'").fetchone()[0] == 1
        recs = [r for r in caplog.records if r.name == "localie.server.app" and r.levelno == logging.WARNING]
        assert len(recs) == 1 and recs[0].exc_info is not None
    finally:
        p.close()


def test_tasks_submit_logs_and_reports_tm_sync_failure_and_cli_prints_it(
    tmp_path, isolated_projects, caplog, capsys, monkeypatch
):
    p = _create_project(tmp_path, "Task Submit Test", [("h001", "Inspect the ancient statue.")])
    try:
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target='Εξέτασε το αρχαίο άγαλμα.', status='translated', origin='agent:test' WHERE uid='h001'"
            )
        claimed = tasks.claim(p, kind="review", agent="test", max_units=10)
        task_id = claimed["id"]
        _corrupt_db(tm.tm_db_path(p))

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="localie.core.tasks"):
            rep = tasks.submit(p, task_id, partial=True, agent="test", reviewed={1})

        assert rep["ok"] is True
        assert rep["saved"] == 1
        assert rep["sync_warning"]["target"] == "tm"
        assert rep["sync_warning"]["operation"] == "sync_unit_ids"
        assert rep["sync_warning"]["message"]
        assert any("Shared TM sync failed" in prob for prob in rep["problems"])

        # Local DB committed checked status
        assert p.conn.execute("SELECT status FROM units WHERE uid='h001'").fetchone()[0] == "checked"

        recs = [r for r in caplog.records if r.name == "localie.core.tasks" and r.levelno == logging.WARNING]
        assert len(recs) == 1
        assert recs[0].exc_info is not None
        assert p.slug in recs[0].getMessage()

        # Verify CLI cmd_submit prints sync_warning
        monkeypatch.setattr(cli, "_p", lambda _args: p)
        monkeypatch.setattr(tasks, "submit", lambda *_a, **_kw: rep)
        ns = types.SimpleNamespace(project=p.slug, task=task_id, partial=True, agent="test")
        cli.cmd_submit(ns)
        out = capsys.readouterr().out
        assert "Warning:" in out
        assert rep["sync_warning"]["message"] in out
    finally:
        p.close()


def test_runner_logs_sync_warning_from_tasks_submit(tmp_path, isolated_projects, monkeypatch):
    p = _create_project(tmp_path, "Runner Warn Test", [("h001", "Inspect the ancient statue.")])
    try:
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target='Εξέτασε το αρχαίο άγαλμα.', status='translated', origin='agent:test' WHERE uid='h001'"
            )
        claimed = tasks.claim(p, kind="review", agent="test", max_units=10)
        _corrupt_db(tm.tm_db_path(p))

        r = Runner(p.folder, exe_override={"claude": ["echo"]})
        r.config["engine"] = "claude"
        r.lanes = {0: {"status": "working", "slipped": False}}

        monkeypatch.setattr(
            r,
            "_call",
            lambda *_a, **_kw: Reply(text="1 | Εξέτασε το αρχαίο άγαλμα.", tokens_in=10, tokens_out=10),
        )
        monkeypatch.setattr(r, "maybe_export", lambda *_a, **_kw: None)

        r._run_batch(p, 0, claimed, "review", "")

        warn_lines = [entry for entry in r.log_lines if entry["level"] == "warn" and "Shared TM sync failed" in entry["text"]]
        assert len(warn_lines) == 1
    finally:
        p.close()
