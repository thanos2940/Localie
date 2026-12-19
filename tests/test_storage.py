"""Storage checks: format round-trip verification, export fallback, and free line breaks for subtitles."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from localie import formats
from localie.core import db, gamefolder, langs, markup, qa, tasks
from localie.core.project import Project


@pytest.fixture()
def projects(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    return tmp_path


def _make_game_a(root: Path) -> tuple[Project, Path]:
    """Unreal 3 style INI (.int, UTF-16 with BOM) where embedded newlines are escaped to \\n on write."""
    game_dir = root / "game_a"
    rel = "Localization/INT/Core.int"
    file_path = game_dir / rel
    file_path.parent.mkdir(parents=True, exist_ok=True)
    text = '[Errors]\nBad="Something went wrong here"\nWorse="It is very bad today"\n'
    data = text.encode("utf-16")
    file_path.write_bytes(data)
    fmt = formats.get("ini")
    resource = {
        "id": "r01",
        "path": rel,
        "format": "ini",
        "options": fmt.detect(data, rel, "en"),
        "language": "en",
        "install": "replace",
        "strings": 2,
    }
    res = gamefolder.create_project("Game A", "Greek", "el", str(game_dir), [resource], "Test",
                                    {"id": "unknown", "name": "Test"})
    return Project(root / "projects" / res["slug"]), file_path


def _make_game_b(root: Path) -> tuple[Project, Path]:
    """Subtitle (.srt, UTF-8 with CRLF) where cues may be re-wrapped."""
    game_dir = root / "game_b"
    rel = "Movies/intro_EN.srt"
    file_path = game_dir / rel
    file_path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        "1\n"
        "00:00:01,000 --> 00:00:03,000\n"
        "I never wanted\n"
        "any of this.\n"
        "\n"
        "2\n"
        "00:00:04,000 --> 00:00:06,000\n"
        "Leave me alone.\n"
    ).replace("\n", "\r\n")
    data = text.encode("utf-8")
    file_path.write_bytes(data)
    fmt = formats.get("subtitles")
    resource = {
        "id": "r01",
        "path": rel,
        "format": "subtitles",
        "options": fmt.detect(data, rel, "en"),
        "language": "en",
        "install": "replace",
        "strings": 2,
    }
    res = gamefolder.create_project("Game B", "Greek", "el", str(game_dir), [resource], "Test",
                                    {"id": "unknown", "name": "Test"})
    return Project(root / "projects" / res["slug"]), file_path


class _StubAdapter:
    PROTECTED = re.compile(r"(?!x)x")
    OPENERS = {}
    CLOSERS = {}


def test_validate_strict_breaks():
    lang = langs.get("el", "Greek")
    strict = markup.validate("a line\nsecond", "μία γραμμή μόνο", _StubAdapter(), lang)
    assert any(i["code"] == "newlines" and i["level"] == markup.ERROR for i in strict)

    free = markup.validate("a line\nsecond", "μία γραμμή μόνο", _StubAdapter(), lang, strict_breaks=False)
    assert any(i["code"] == "newlines" and i["level"] == markup.WARNING for i in free)
    assert not any(i["level"] == markup.ERROR for i in free)


def test_stored_as_reports_changed_text(projects):
    p, _ = _make_game_a(projects)
    try:
        got = p.adapter.stored_as({
            "r01:Errors/Bad": "Κάτι\nπήγε στραβά",
            "r01:Errors/Worse": "Είναι πολύ άσχημα",
        })
        assert got == {"r01:Errors/Bad": "Κάτι\\nπήγε στραβά"}
    finally:
        p.close()


def test_free_line_breaks_by_format(projects):
    p_a, _ = _make_game_a(projects)
    p_b, _ = _make_game_b(projects)
    try:
        assert p_b.adapter.free_line_breaks("r01:c0001") is True
        assert p_a.adapter.free_line_breaks("r01:Errors/Bad") is False
    finally:
        p_a.close()
        p_b.close()


def test_check_flags_text_the_file_cannot_hold(projects):
    game_dir = projects / "game_tsv"
    rel = "Data/dialog.tsv"
    file_path = game_dir / rel
    file_path.parent.mkdir(parents=True, exist_ok=True)
    data = b"id\ttext\nBad\tSomething went wrong here\nWorse\tIt is very bad today\n"
    file_path.write_bytes(data)
    fmt = formats.get("csv")
    resource = {
        "id": "r01",
        "path": rel,
        "format": "csv",
        "options": fmt.detect(data, rel, "en"),
        "language": "en",
        "install": "replace",
        "strings": 2,
    }
    res = gamefolder.create_project("Game TSV", "Greek", "el", str(game_dir), [resource], "Test",
                                    {"id": "unknown", "name": "Test"})
    p = Project(projects / "projects" / res["slug"])
    try:
        info = tasks.claim(p)
        sources = tasks._manifest(Path(info["path"]))["sources"]
        n_bad = next(int(n) for n, src in sources.items() if "Something went wrong here" in src)
        n_worse = next(int(n) for n, src in sources.items() if "It is very bad today" in src)
        tasks.apply_lines(info["path"], "translate", {
            n_bad: {"text": "Κάτι\tπήγε στραβά εδώ"},
            n_worse: {"text": "Είναι πολύ άσχημα σήμερα"},
        })
        report = tasks.check(p, info["id"])
        assert n_bad in report["errors"]
        assert any(i["code"] == "format" for i in report["errors"][n_bad])
        assert n_worse not in report["errors"]
    finally:
        p.close()


def test_check_allows_rewrapped_subtitles(projects):
    p, _ = _make_game_b(projects)
    try:
        info = tasks.claim(p)
        sources = tasks._manifest(Path(info["path"]))["sources"]
        n_cue1 = next(int(n) for n, src in sources.items() if "I never wanted" in src)
        n_cue2 = next(int(n) for n, src in sources.items() if "Leave me alone." in src)
        tasks.apply_lines(info["path"], "translate", {
            n_cue1: {"text": "Δεν ήθελα ποτέ τίποτα από όλα αυτά."},
            n_cue2: {"text": "Άσε με ήσυχο."},
        })
        report = tasks.check(p, info["id"])
        assert not report["errors"]
        assert n_cue1 in report["warnings"]
        assert any(i["code"] == "newlines" for i in report["warnings"][n_cue1])
    finally:
        p.close()


def test_export_keeps_going_and_names_what_was_lost(projects):
    p, game_file = _make_game_a(projects)
    try:
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='test' WHERE uid=?",
                ("Κάτι\nπήγε στραβά εδώ", "r01:Errors/Bad"),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='test' WHERE uid=?",
                ("Είναι πολύ άσχημα σήμερα", "r01:Errors/Worse"),
            )
        out = gamefolder.export(p)
        written = game_file.read_bytes().decode("utf-16")
        assert "Είναι πολύ άσχημα σήμερα" in written
        assert "Something went wrong here" in written
        assert out["not_stored"] == ["r01:Errors/Bad"]
        assert any("1 strings could not be stored" in msg for msg in out["problems"])
        row = p.conn.execute("SELECT flags FROM units WHERE uid=?", ("r01:Errors/Bad",)).fetchone()
        flags = json.loads(row["flags"])
        assert any(f["code"] == "format" for f in flags)
        assert game_file.with_name("Core.int.localie-original").is_file()
    finally:
        p.close()


def test_export_unchanged_when_everything_fits(projects):
    p, game_file = _make_game_a(projects)
    try:
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='test' WHERE uid=?",
                ("Κάτι πήγε στραβά εδώ", "r01:Errors/Bad"),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='test' WHERE uid=?",
                ("Είναι πολύ άσχημα σήμερα", "r01:Errors/Worse"),
            )
        out = gamefolder.export(p)
        assert out["not_stored"] == []
        assert out["problems"] == []
        written = game_file.read_bytes().decode("utf-16")
        assert "Κάτι πήγε στραβά εδώ" in written
        assert "Είναι πολύ άσχημα σήμερα" in written
    finally:
        p.close()


def test_qa_reports_format(projects):
    p, _ = _make_game_a(projects)
    try:
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='test' WHERE uid=?",
                ("Κάτι\nπήγε στραβά εδώ", "r01:Errors/Bad"),
            )
            p.conn.execute(
                "UPDATE units SET target=?, status='translated', origin='test' WHERE uid=?",
                ("Είναι πολύ άσχημα σήμερα", "r01:Errors/Worse"),
            )
        summary = qa.run(p)
        assert summary["by_code"]["format"] == 1
    finally:
        p.close()
