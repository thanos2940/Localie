"""Tests for project retention: trimming batch folders, archiving old batches, pruning history and builds."""
from __future__ import annotations

import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from localie.core import retention, tasks
from localie.core.project import Project

from .fixtures import make_english_pak


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / "English.pak")
    p = Project.create("Retention Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    yield p
    p.close()


def _claim(project: Project) -> dict:
    task = tasks.claim(project, kind="translate", agent="test", max_units=5, commands=False)
    assert task is not None
    return task


def _finish(project: Project, task_id: str, iso_time: str) -> None:
    project.conn.execute(
        "UPDATE tasks SET status='submitted', finished_at=? WHERE id=?",
        (iso_time, task_id),
    )


def test_compacting_leaves_no_second_copy_in_the_write_ahead_file(project):
    retention.clean(project, vacuum=True)
    wal = project.path("localie.db-wal")
    assert not wal.exists() or wal.stat().st_size == 0


def test_trim_task_removes_only_rebuildable_files(project, tmp_path):
    task = _claim(project)
    folder = Path(task["path"])
    expected_present = ("BRIEF.md", "context.json", "source.txt", "translation.txt", "task.json", "new_terms.json")
    for name in expected_present:
        assert (folder / name).is_file()

    freed = retention.trim_task(folder)
    assert freed > 0
    for name in ("BRIEF.md", "context.json", "source.txt"):
        assert not (folder / name).exists()
    for name in ("translation.txt", "task.json", "new_terms.json"):
        assert (folder / name).is_file()

    assert retention.trim_task(folder) == 0
    assert retention.trim_task(tmp_path / "nothing") == 0


def test_trim_finished_leaves_open_batches_alone(project):
    t1 = _claim(project)
    t2 = _claim(project)
    _finish(project, t1["id"], "2026-03-01T00:00:00+00:00")

    res = retention.trim_finished(project)
    assert res["folders"] == 1
    assert res["bytes"] > 0
    assert not (Path(t1["path"]) / "BRIEF.md").exists()
    assert (Path(t2["path"]) / "BRIEF.md").is_file()


def test_archive_packs_old_finished_batches(project):
    a = _claim(project)
    b = _claim(project)
    c = _claim(project)
    _finish(project, a["id"], "2026-01-10T08:00:00+00:00")
    _finish(project, b["id"], "2026-03-01T08:00:00+00:00")

    now = datetime(2026, 3, 15, tzinfo=timezone.utc)
    res = retention.archive_finished(project, days=30, now=now)
    assert res["folders"] == 1
    assert res["bytes"] > 0
    assert res["archives"] == ["archive-2026-01.zip"]
    assert not Path(a["path"]).exists()
    assert Path(b["path"]).is_dir()
    assert Path(c["path"]).is_dir()

    zip_path = project.path("work", "archive-2026-01.zip")
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
    assert f"{a['id']}/translation.txt" in names
    assert f"{a['id']}/task.json" in names
    assert f"{a['id']}/BRIEF.md" not in names

    again = retention.archive_finished(project, days=30, now=now)
    assert again["folders"] == 0
    assert again["archives"] == []

    later = datetime(2026, 6, 1, tzinfo=timezone.utc)
    zero = retention.archive_finished(project, days=0, now=later)
    assert zero == {"folders": 0, "bytes": 0, "archives": []}
    assert Path(b["path"]).is_dir()


def test_prune_history_keeps_people_and_the_newest(project):
    conn = project.conn
    rows = [
        (1, "t1-a", "agent:a", "2026-01-01T00:00:00+00:00"),
        (1, "t1-human", "human", "2026-01-02T00:00:00+00:00"),
        (1, "t1-b", "agent:b", "2026-01-03T00:00:00+00:00"),
        (1, "t1-c", "agent:c", "2026-01-04T00:00:00+00:00"),
        (1, "t1-d", "agent:d", "2026-01-05T00:00:00+00:00"),
        (1, "t1-none", None, "2026-01-06T00:00:00+00:00"),
        (2, "t2-a", "agent:a", "2026-01-01T00:00:00+00:00"),
    ]
    conn.executemany("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)", rows)

    assert retention.prune_history(conn, 2) == 3
    unit1 = [r[0] for r in conn.execute("SELECT target FROM history WHERE unit_id=1 ORDER BY id")]
    unit2 = [r[0] for r in conn.execute("SELECT target FROM history WHERE unit_id=2 ORDER BY id")]
    assert unit1 == ["t1-human", "t1-d", "t1-none"]
    assert unit2 == ["t2-a"]
    assert retention.prune_history(conn, 0) == 0


def test_prune_builds_keeps_the_newest(project):
    build_root = project.path("build")
    for stamp in ("20260101-000000", "20260201-000000", "20260301-000000"):
        d = build_root / stamp
        d.mkdir(parents=True, exist_ok=True)
        (d / "English.pak").write_bytes(b"pak-data")
    readme = build_root / "readme.txt"
    readme.write_text("keep me", encoding="utf-8")

    res = retention.prune_builds(project, 2)
    assert res["removed"] == 1
    assert res["bytes"] == len(b"pak-data")
    assert not (build_root / "20260101-000000").exists()
    assert (build_root / "20260201-000000").is_dir()
    assert (build_root / "20260301-000000").is_dir()
    assert readme.is_file()


def test_sizes_and_clean(project):
    old = _claim(project)
    _finish(project, old["id"], "2026-01-10T08:00:00+00:00")

    for i in range(5):
        project.conn.execute(
            "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
            (1, f"v{i}", "agent:test", f"2026-01-0{i + 1}T00:00:00+00:00"),
        )
    for stamp in ("20260101-000000", "20260201-000000", "20260301-000000", "20260401-000000"):
        d = project.path("build", stamp)
        d.mkdir(parents=True, exist_ok=True)
        (d / "English.pak").write_bytes(b"data")

    before = retention.sizes(project)
    assert set(before) == {"database", "work", "builds", "backups", "logs", "source", "history", "total"}
    assert set(before["work"]) == {"bytes", "files", "folders", "archives"}
    assert set(before["builds"]) == {"bytes", "count"}
    assert before["work"]["folders"] == 1
    assert before["total"] >= before["database"]

    msgs: list[str] = []
    now = datetime(2026, 3, 15, tzinfo=timezone.utc)
    res = retention.clean(project, vacuum=True, progress=msgs.append, now=now)
    assert set(res) == {"before", "after", "freed", "trimmed", "archived", "history_rows", "builds"}
    assert res["history_rows"] == 2
    assert res["builds"]["removed"] == 1
    assert res["archived"]["folders"] == 1
    assert res["after"]["work"]["folders"] == 0
    assert res["after"]["work"]["archives"] == 1
    assert len(msgs) == 5
    assert project.conn.execute("SELECT count(*) FROM units").fetchone()[0] > 0


def test_archive_and_trim_edge_cases(project):
    assert retention.folder_size(project.path("missing-folder")) == (0, 0)

    # Stale tasks.path in DB should be ignored; work/<task_id> inside the project is used.
    t1 = _claim(project)
    t2 = _claim(project)
    project.conn.execute("UPDATE tasks SET path=? WHERE id=?", ("Z:/stale/path", t1["id"]))
    _finish(project, t1["id"], "2026-01-05T12:00:00")  # naive UTC timestamp
    _finish(project, t2["id"], "not-a-date")

    # Add a nested sub-folder inside t1; archive_finished should ignore sub-folders when zipping.
    (Path(t1["path"]) / "nested").mkdir()
    (Path(t1["path"]) / "nested" / "ignored.txt").write_text("x", encoding="utf-8")

    res = retention.archive_finished(project, days=30, now=datetime(2026, 3, 15, tzinfo=timezone.utc))
    assert res["folders"] == 1
    assert res["archives"] == ["archive-2026-01.zip"]
    assert not Path(t1["path"]).exists()
    assert Path(t2["path"]).is_dir()

    with zipfile.ZipFile(project.path("work", "archive-2026-01.zip"), "r") as zf:
        names = zf.namelist()
    assert all("ignored.txt" not in name for name in names)
