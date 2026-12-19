"""Tests for batched stored_as validation, verified-byte reuse, fast build verification,
and O(1) normalized export_file_state checkpoints."""
from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path

import pytest

from localie import formats
from localie.adapters.generic import GenericAdapter, sequence
from localie.core import build, db, gamefiles, gamefolder, interchange, project as proj_mod
from localie.server import app as server
from localie.server import runner
from tests.test_gui_backend import AUTH, _call


def _make_ini_project(tmp_path: Path, monkeypatch, num_files: int = 3, rows_per_file: int = 10) -> tuple[proj_mod.Project, Path]:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    loc = game_dir / "loc"
    loc.mkdir(parents=True, exist_ok=True)
    resources = []
    for fidx in range(num_files):
        lines = ["[UI]"]
        for ridx in range(rows_per_file):
            lines.append(f"Key{ridx}=Original value {fidx}_{ridx}")
        rel = f"loc/file_{fidx}.ini"
        data = ("\n".join(lines) + "\n").encode("utf-8")
        (game_dir / rel).write_bytes(data)
        resources.append({
            "id": f"r{fidx:02d}",
            "path": rel,
            "format": "ini",
            "options": {},
            "language": "en",
            "install": "replace",
            "strings": rows_per_file,
        })
    res = gamefolder.create_project(
        "BatchPerf", "Greek", "el", str(game_dir), resources, "BatchPerf", {"id": "custom"}
    )
    return proj_mod.Project(projects_dir / res["slug"]), game_dir


def test_import_strings_batches_stored_as_once_and_matches_per_row(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    loc = game_dir / "loc"
    loc.mkdir(parents=True, exist_ok=True)
    resources = []
    for fidx in range(2):
        rows_xml = "\n".join(
            f"  <Row><Cell>k{ridx}</Cell><Cell>Original value {fidx}_{ridx}</Cell></Row>"
            for ridx in range(5)
        )
        data = f"<Table>\n{rows_xml}\n</Table>\n".encode("utf-8")
        rel = f"loc/strings_{fidx}.xml"
        (game_dir / rel).write_bytes(data)
        fmt = formats.get("xml_table")
        opts = fmt.detect(data, rel, "en")
        resources.append({
            "id": f"r{fidx:02d}",
            "path": rel,
            "format": "xml_table",
            "options": opts,
            "language": "en",
            "install": "replace",
            "strings": 5,
        })
    created = gamefolder.create_project(
        "BatchImp", "Greek", "el", str(game_dir), resources, "BatchImp", {"id": "custom"}
    )
    p = proj_mod.Project(projects_dir / created["slug"])
    try:
        rows = p.conn.execute("SELECT uid, source, kind FROM units ORDER BY id").fetchall()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["uid", "source", "target"])
        targets_by_uid: dict[str, str] = {}
        for i, r in enumerate(rows):
            # Illegal XML 1.0 control char triggers format_issue warning without markup error
            tgt = f"Κακό\x0bκείμενο {i}" if i in (1, 7) else f"Μετάφραση {i}"
            targets_by_uid[r["uid"]] = tgt
            writer.writerow([r["uid"], r["source"], tgt])
        csv_bytes = buf.getvalue().encode("utf-8")

        stored_calls: list[dict[str, str]] = []
        real_stored_as = p.adapter.stored_as

        def spy_stored_as(texts: dict[str, str]):
            stored_calls.append(dict(texts))
            return real_stored_as(texts)

        monkeypatch.setattr(p.adapter, "stored_as", spy_stored_as)
        res = interchange.import_strings(p, csv_bytes, "import.csv", dry_run=True)

        assert len(stored_calls) == 1
        assert len(stored_calls[0]) == len(rows)
        assert res["updated"] == len(rows) - 2
        assert res["invalid"] == 2

        # Confirm exact error entries match per-row _validate_candidate()
        monkeypatch.setattr(p.adapter, "stored_as", real_stored_as)
        vocab = p.vocab()
        expected_errors = []
        for r in rows:
            issues = interchange._validate_candidate(
                p, r["uid"], r["source"], targets_by_uid[r["uid"]], r["kind"], set(), vocab
            )
            err_msgs = [i["msg"] for i in issues if i["level"] == "error"]
            if err_msgs:
                expected_errors.append({"uid": r["uid"], "errors": err_msgs})
        assert res["errors"] == expected_errors
        assert {e["uid"] for e in res["errors"]} == {rows[1]["uid"], rows[7]["uid"]}

        # Apply import and confirm stored_as is still called once and valid rows are applied
        monkeypatch.setattr(p.adapter, "stored_as", spy_stored_as)
        stored_calls.clear()
        applied = interchange.import_strings(p, csv_bytes, "import.csv", dry_run=False)
        assert len(stored_calls) == 1
        assert applied["updated"] == len(rows) - 2
        assert applied["invalid"] == 2
    finally:
        p.close()


def test_units_bulk_replace_batches_stored_as_once_and_matches_per_row(tmp_path: Path, monkeypatch):
    p, _ = _make_ini_project(tmp_path, monkeypatch, num_files=2, rows_per_file=5)
    slug = p.slug
    try:
        rows = p.conn.execute("SELECT id, uid, source, kind FROM units ORDER BY id").fetchall()
        with db.Tx(p.conn):
            for i, r in enumerate(rows):
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated' WHERE id=?",
                    (f"Παλιά τιμή {i}" if i != 3 else "Παλιά ΕΙΔΙΚΗ τιμή", r["id"]),
                )
    finally:
        p.close()

    stored_calls: list[dict[str, str]] = []
    real_stored_as = GenericAdapter.stored_as

    def spy_stored_as(self, texts: dict[str, str]):
        stored_calls.append(dict(texts))
        return real_stored_as(self, texts)

    monkeypatch.setattr(GenericAdapter, "stored_as", spy_stored_as)
    status, dry = _call(
        "POST",
        f"/api/p/{slug}/units/bulk",
        headers={**AUTH, "Content-Type": "application/json"},
        body=json.dumps({
            "filter": {},
            "action": "replace",
            "find": "Παλιά",
            "replace": "Νέα\nΓραμμή",
            "dry_run": True,
        }).encode("utf-8"),
    )
    assert status == 200
    payload = json.loads(dry)
    assert payload["ok"] is True
    assert payload["matched"] == 10
    assert len(stored_calls) == 1
    assert len(stored_calls[0]) == 10

    # Verify exact parity with single-unit _validate()
    monkeypatch.setattr(GenericAdapter, "stored_as", real_stored_as)
    with server.opened(slug) as p2:
        for row in payload["rows"]:
            db_row = p2.conn.execute("SELECT source, kind FROM units WHERE id=?", (row["id"],)).fetchone()
            expected = server._validate(p2, db_row["source"], row["after"], db_row["kind"], uid=row["uid"])
            assert row["issues"] == expected
            assert any(i.get("code") == "format" for i in row["issues"])
    runner.drop(slug)


def test_build_writes_once_per_clean_resource_and_skips_classify_and_sequence(tmp_path: Path, monkeypatch):
    p, _ = _make_ini_project(tmp_path, monkeypatch, num_files=3, rows_per_file=5)
    try:
        with db.Tx(p.conn):
            for r in p.conn.execute("SELECT id, uid FROM units").fetchall():
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated' WHERE id=?",
                    (f"Μετάφραση {r['id']}", r["id"]),
                )

        ini_fmt = formats.get("ini")
        write_calls = 0
        real_write = ini_fmt.write

        def counting_write(data, texts, opts=None):
            nonlocal write_calls
            write_calls += 1
            return real_write(data, texts, opts)

        def fail_sequence(*a, **k):
            raise AssertionError("sequence.assign() should not be called during build verification")

        def fail_classify(*a, **k):
            raise AssertionError("classify() should not be called during build verification")

        monkeypatch.setattr(ini_fmt, "write", counting_write)
        monkeypatch.setattr(sequence, "assign", fail_sequence)
        monkeypatch.setattr(p.adapter, "classify", fail_classify)

        rep = build.build(p)
        assert rep["verified"] is True
        assert rep["mismatches"] == 0
        assert rep["not_stored"] == []
        assert rep["replaced"] == 15
        assert write_calls == 3  # exactly 1 fmt.write() per clean resource
    finally:
        p.close()


def test_gamefolder_export_writes_once_and_uses_o1_export_file_state(tmp_path: Path, monkeypatch):
    p, game_dir = _make_ini_project(tmp_path, monkeypatch, num_files=4, rows_per_file=3)
    try:
        with db.Tx(p.conn):
            for r in p.conn.execute("SELECT id FROM units").fetchall():
                p.conn.execute(
                    "UPDATE units SET target=?, status='translated' WHERE id=?",
                    (f"Εξαγωγή {r['id']}", r["id"]),
                )

        ini_fmt = formats.get("ini")
        write_calls = 0
        real_write = ini_fmt.write

        def counting_write(data, texts, opts=None):
            nonlocal write_calls
            write_calls += 1
            return real_write(data, texts, opts)

        set_meta_calls: list[bool] = []
        real_set_meta = db.set_meta

        def spy_set_meta(conn, key, value):
            if key == "game_export" and isinstance(value, dict):
                set_meta_calls.append(bool(value.get("in_progress")))
            return real_set_meta(conn, key, value)

        monkeypatch.setattr(ini_fmt, "write", counting_write)
        monkeypatch.setattr(db, "set_meta", spy_set_meta)

        info = gamefolder.export(p)
        assert not info["problems"]
        assert info["in_progress"] is False
        assert len(info["files"]) == 4
        assert write_calls == 4  # exactly 1 fmt.write() per clean resource
        # meta["game_export"] written once at start (in_progress=True) and once at finish (in_progress=False),
        # NOT twice per file (which would have been 2 * 4 + 1 = 9 calls)
        assert set_meta_calls == [True, False]

        # Normalized export_file_state has all 4 committed rows with NULL pending_sha1
        rows = p.conn.execute("SELECT path, written_sha1, pending_sha1 FROM export_file_state").fetchall()
        assert len(rows) == 4
        assert all(r["written_sha1"] and r["pending_sha1"] is None for r in rows)
    finally:
        p.close()


def test_export_file_state_migration_idempotent_and_hydrates_status(tmp_path: Path, monkeypatch):
    p, game_dir = _make_ini_project(tmp_path, monkeypatch, num_files=2, rows_per_file=2)
    try:
        # Migration is idempotent
        db._export_file_state(p.conn)
        assert db.schema_version(p.conn) == db.SCHEMA_VERSION

        with db.Tx(p.conn):
            for r in p.conn.execute("SELECT id FROM units").fetchall():
                p.conn.execute("UPDATE units SET target='Οκ', status='translated' WHERE id=?", (r["id"],))

        target_b = game_dir / "loc" / "file_1.ini"
        real_replace = os.replace

        def lock_second(src, dst, *a, **k):
            if Path(dst) == target_b:
                raise PermissionError("locked")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(os, "replace", lock_second)
        with pytest.raises(gamefiles.GameLocked):
            gamefolder.export(p)

        # status() hydrates files/pending from export_file_state while in_progress is True
        st = gamefolder.status(p)
        by_path = {f["path"]: f for f in st["files"]}
        assert by_path["loc/file_0.ini"]["exported"] is True
        assert by_path["loc/file_1.ini"]["exported"] is False
        assert st["last_export"]["in_progress"] is True
        assert "loc/file_0.ini" in st["last_export"]["files"]
        assert st["last_export"]["pending"] == {}
    finally:
        p.close()
