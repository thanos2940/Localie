"""Tests for stdlib safety bounds, symlink containment, disk-backed ZIP streaming, and export escaping."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from localie.core import build as builder
from localie.core import db, gamefolder, interchange
from localie.core.project import Project
from localie.formats import gettext as po_fmt
from localie.server import app as server


@pytest.fixture()
def isolated_projects(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", tmp_path)
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path)
    monkeypatch.setattr("localie.server.app.PROJECTS_DIR", tmp_path)
    return tmp_path


@pytest.fixture()
def client(isolated_projects):
    return TestClient(server.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)


def _headers():
    return {"X-Localie-Token": server.API_TOKEN}


def _make_bg3_xml(path: Path, entries: list[tuple[str, str]]) -> Path:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<contentList>"]
    for uid, text in entries:
        lines.append(f'  <content contentuid="{uid}" version="1">{text}</content>')
    lines.append("</contentList>")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _seed_generic_project(tmp_path: Path, isolated_projects: Path, name: str = "Safety Demo") -> tuple[str, Path]:
    game_dir = tmp_path / "game"
    game_dir.mkdir(exist_ok=True)
    (game_dir / "strings.csv").write_text("key,en\nk1,Start\nk2,Options\n", encoding="utf-8")
    res = gamefolder.create_project(
        name=name,
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "id": "r01",
            "path": "strings.csv",
            "format": "csv",
            "options": {"delimiter": ",", "quoting": True, "header": True, "key_col": 0, "text_col": 1},
            "language": "en",
            "install": "replace",
            "strings": 2,
        }],
        title=name,
        engine={"name": "Custom"},
    )
    return res["slug"], isolated_projects / res["slug"]


# ---- Requirement 1: Bounded upload reader & HTTP 413 -----------------------------------------

class _FakeUploadFile:
    """Tracks how many bytes were actually pulled from the upload stream."""

    def __init__(self, total_bytes: int, chunk_byte: bytes = b"a"):
        self._remaining = total_bytes
        self._byte = chunk_byte
        self.bytes_read = 0
        self.closed = False

    async def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        n = self._remaining if size < 0 else min(size, self._remaining)
        self._remaining -= n
        self.bytes_read += n
        return self._byte * n

    async def close(self) -> None:
        self.closed = True


def test_read_upload_bounded_stops_early_and_closes():
    # Exact boundary succeeds
    exact = _FakeUploadFile(128)
    data = asyncio.run(server._read_upload_bounded(exact, max_bytes=128))
    assert len(data) == 128
    assert exact.bytes_read == 128
    assert exact.closed is True

    # Oversized upload fails fast without reading the rest of a 10 MiB stream
    huge = _FakeUploadFile(10 * 1024 * 1024)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(server._read_upload_bounded(huge, max_bytes=1024))
    assert exc_info.value.status_code == 413
    assert huge.bytes_read <= 1025
    assert huge.closed is True


def test_api_upload_size_limit_returns_413(tmp_path, isolated_projects, client, monkeypatch):
    slug, _ = _seed_generic_project(tmp_path, isolated_projects)
    monkeypatch.setenv("LOCALIE_MAX_UPLOAD_BYTES", "64")

    oversized_glossary = b"term,translation\n" + (b"word,trans\n" * 20)
    r_g = client.post(
        f"/api/p/{slug}/glossary/import",
        headers=_headers(),
        files={"file": ("big.csv", oversized_glossary, "text/csv")},
        data={"target_status": "proposed"},
    )
    assert r_g.status_code == 413

    oversized_strings = b"uid,target\n" + (b"r01:k1,Start\n" * 20)
    r_s = client.post(
        f"/api/p/{slug}/interchange/import",
        headers=_headers(),
        files={"file": ("big.csv", oversized_strings, "text/csv")},
        data={"conflict_mode": "overwrite_unapproved", "dry_run": "true"},
    )
    assert r_s.status_code == 413

    oversized_tmx = b'<?xml version="1.0"?><tmx version="1.4"><body>' + (b" " * 100) + b"</body></tmx>"
    r_tm = client.post(
        f"/api/p/{slug}/tm/import",
        headers=_headers(),
        files={"file": ("big.tmx", oversized_tmx, "application/x-tmx+xml")},
        data={"dry_run": "true"},
    )
    assert r_tm.status_code == 413

    # Under the cap still works
    small_glossary = b"term,translation\nHi,Hey\n"
    r_ok = client.post(
        f"/api/p/{slug}/glossary/import",
        headers=_headers(),
        files={"file": ("ok.csv", small_glossary, "text/csv")},
        data={"target_status": "proposed"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["created"] == 1


# ---- Requirements 2 & 3: Symlink containment & disk-backed ZIP streaming ---------------------

def _can_symlink(tmp_path: Path) -> bool:
    src = tmp_path / "_sym_src"
    dst = tmp_path / "_sym_dst"
    src.write_text("ok", encoding="utf-8")
    try:
        os.symlink(src, dst)
        dst.unlink()
        src.unlink()
        return True
    except OSError:
        src.unlink(missing_ok=True)
        return False


def test_build_symlink_artifact_rejected_and_excluded(tmp_path, isolated_projects, client):
    if not _can_symlink(tmp_path):
        pytest.skip("symlinks unavailable on this platform")

    slug, proj_dir = _seed_generic_project(tmp_path, isolated_projects)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET_DATA", encoding="utf-8")

    # 1) Build folder containing ONLY a symlinked artifact pointing outside build_dir
    b1 = proj_dir / "build" / "20260101-000001"
    b1.mkdir(parents=True)
    os.symlink(secret, b1 / "escape.pak")

    # 2) Build folder itself is a symlink to an external directory
    ext_dir = tmp_path / "external_build"
    ext_dir.mkdir()
    (ext_dir / "leaked.pak").write_text("LEAKED", encoding="utf-8")
    os.symlink(ext_dir, proj_dir / "build" / "20260101-000002")

    p = Project(proj_dir)
    try:
        assert builder._find_build_artifact(b1) is None
        assert builder.list_builds(p) == []
        with pytest.raises(FileNotFoundError):
            builder.resolve_build_artifact(p, "20260101-000001")
        with pytest.raises(ValueError):
            builder.resolve_build_artifact(p, "20260101-000002")
    finally:
        p.close()

    r1 = client.get(f"/api/p/{slug}/builds/20260101-000001/download", headers=_headers())
    assert r1.status_code in (400, 404)
    assert b"TOP_SECRET_DATA" not in r1.content

    r2 = client.get(f"/api/p/{slug}/builds/20260101-000002/download", headers=_headers())
    assert r2.status_code in (400, 404)
    assert b"LEAKED" not in r2.content


def test_manifest_build_symlink_in_files_rejected_and_temp_cleaned(tmp_path, isolated_projects, client, monkeypatch):
    if not _can_symlink(tmp_path):
        pytest.skip("symlinks unavailable on this platform")

    slug, proj_dir = _seed_generic_project(tmp_path, isolated_projects)
    secret = tmp_path / "outside_secret.txt"
    secret.write_text("SENSITIVE_CONTENT_1234567890", encoding="utf-8")

    bdir = proj_dir / "build" / "20260101-120000"
    files_dir = bdir / "files"
    files_dir.mkdir(parents=True)
    manifest = bdir / "manifest.json"
    manifest.write_text(json.dumps({"files": ["strings.csv"]}), encoding="utf-8")
    legit = files_dir / "strings.csv"
    legit.write_text("key,en\nk1,Start\n", encoding="utf-8")
    os.symlink(secret, files_dir / "escape.txt")

    # list_builds must NOT count the symlinked secret file in size
    p = Project(proj_dir)
    try:
        listed = builder.list_builds(p)
        assert len(listed) == 1
        assert listed[0]["size"] == manifest.stat().st_size + legit.stat().st_size
    finally:
        p.close()

    # Track temporary files created by build_manifest_archive
    created_tmps: list[Path] = []
    real_ntf = builder.tempfile.NamedTemporaryFile

    def _tracking_ntf(*args, **kwargs):
        f = real_ntf(*args, **kwargs)
        created_tmps.append(Path(f.name))
        return f

    monkeypatch.setattr(builder.tempfile, "NamedTemporaryFile", _tracking_ntf)

    # Downloading manifest with symlink must fail with 400 and clean up the temp ZIP
    r = client.get(f"/api/p/{slug}/builds/20260101-120000/download", headers=_headers())
    assert r.status_code == 400
    assert b"SENSITIVE_CONTENT" not in r.content
    assert len(created_tmps) == 1
    assert not created_tmps[0].exists()


def test_manifest_build_streams_from_disk_and_deletes_temp_zip(tmp_path, isolated_projects, client, monkeypatch):
    slug, proj_dir = _seed_generic_project(tmp_path, isolated_projects)

    bdir = proj_dir / "build" / "20260101-130000"
    files_dir = bdir / "files"
    files_dir.mkdir(parents=True)
    (bdir / "manifest.json").write_text('{"ok": true}', encoding="utf-8")
    (files_dir / "strings.csv").write_text("key,en\nk1,Start\n", encoding="utf-8")

    created_tmps: list[Path] = []
    real_build_zip = builder.build_manifest_archive

    def _spy_build_zip(artifact: Path) -> Path:
        p = real_build_zip(artifact)
        assert p.is_file()
        created_tmps.append(p)
        return p

    monkeypatch.setattr(builder, "build_manifest_archive", _spy_build_zip)

    r = client.get(f"/api/p/{slug}/builds/20260101-130000/download", headers=_headers())
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert f'attachment; filename="{slug}-20260101-130000.zip"' == r.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert set(zf.namelist()) == {"manifest.json", "files/strings.csv"}
    # Temp ZIP must be deleted by Starlette BackgroundTask after response completes
    assert len(created_tmps) == 1
    assert not created_tmps[0].exists()


# ---- Requirement 4: Expat DTD & entity expansion blocking ------------------------------------

def test_tbx_and_xliff_dtd_payloads_rejected_immediately():
    # ~16 KB entity expansion payload (5000-char base entity * 1000 refs = 5,000,000 chars if expanded)
    base = "A" * 5000
    refs = "&a;" * 1000
    tbx_bomb = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<!DOCTYPE martif [<!ENTITY a "{base}">]>\n'
        f'<martif type="TBX" xml:lang="en"><text><body>'
        f'<termEntry id="g-1"><langSet xml:lang="en"><tig><term>{refs}</term></tig></langSet></termEntry>'
        f'</body></text></martif>'
    ).encode("utf-8")
    assert len(tbx_bomb) > 8000

    with pytest.raises(ValueError, match="DTD"):
        interchange._parse_glossary_tbx(tbx_bomb, "en", "el")

    xliff_bomb = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<!DOCTYPE xliff [<!ENTITY a "{base}">]>\n'
        '<xliff version="1.2" xmlns="urn:oasis:names:tc:xliff:document:1.2">'
        '<file original="x" source-language="en" target-language="el" datatype="plaintext">'
        f'<body><trans-unit id="u1"><source>Hi</source><target>{refs}</target></trans-unit></body>'
        '</file></xliff>'
    ).encode("utf-8")

    with pytest.raises(ValueError, match="DTD"):
        interchange._parse_xliff_import(xliff_bomb)

    # External entity reference also rejected
    xxe_xliff = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE xliff [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>\n'
        '<xliff version="1.2"><file original="x" source-language="en" target-language="el">'
        '<body><trans-unit id="u1"><source>Hi</source><target>&xxe;</target></trans-unit></body>'
        '</file></xliff>'
    ).encode("utf-8")
    with pytest.raises(ValueError, match="DTD"):
        interchange._parse_xliff_import(xxe_xliff)

    # TMX DTD / entity expansion payload rejected
    tmx_bomb = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<!DOCTYPE tmx [<!ENTITY a "{base}">]>\n'
        '<tmx version="1.4"><header srclang="en" datatype="plaintext"/><body>'
        f'<tu tuid="u1"><tuv xml:lang="en"><seg>Hi</seg></tuv>'
        f'<tuv xml:lang="el"><seg>{refs}</seg></tuv></tu>'
        '</body></tmx>'
    ).encode("utf-8")
    with pytest.raises(ValueError, match="DTD"):
        interchange.parse_tmx(tmx_bomb, "en", "el")

    # TMX external entity reference also rejected
    xxe_tmx = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE tmx [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>\n'
        '<tmx version="1.4"><header srclang="en" datatype="plaintext"/><body>'
        '<tu tuid="u1"><tuv xml:lang="en"><seg>Hi</seg></tuv>'
        '<tuv xml:lang="el"><seg>&xxe;</seg></tuv></tu>'
        '</body></tmx>'
    ).encode("utf-8")
    with pytest.raises(ValueError, match="DTD"):
        interchange.parse_tmx(xxe_tmx, "en", "el")


def test_tmx_dtd_payloads_rejected_by_api_endpoints(tmp_path, isolated_projects, client):
    slug, _ = _seed_generic_project(tmp_path, isolated_projects)
    tmx_dtd = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<!DOCTYPE tmx [<!ENTITY boom "expanded">]>\n'
        b'<tmx version="1.4"><header srclang="en" datatype="plaintext"/><body>'
        b'<tu tuid="u1"><tuv xml:lang="en"><seg>Hello</seg></tuv>'
        b'<tuv xml:lang="el"><seg>&boom;</seg></tuv></tu>'
        b'</body></tmx>'
    )
    tmx_xxe = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<!DOCTYPE tmx [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>\n'
        b'<tmx version="1.4"><header srclang="en" datatype="plaintext"/><body>'
        b'<tu tuid="u1"><tuv xml:lang="en"><seg>Hello</seg></tuv>'
        b'<tuv xml:lang="el"><seg>&xxe;</seg></tuv></tu>'
        b'</body></tmx>'
    )

    for payload in (tmx_dtd, tmx_xxe):
        r_tm = client.post(
            f"/api/p/{slug}/tm/import",
            files={"file": ("evil.tmx", payload, "application/x-tmx+xml")},
            data={"dry_run": "true"},
            headers=_headers(),
        )
        assert r_tm.status_code == 400
        assert "DTD" in r_tm.json()["detail"]

        r_interchange = client.post(
            f"/api/p/{slug}/interchange/import",
            files={"file": ("evil.tmx", payload, "application/x-tmx+xml")},
            data={"conflict_mode": "fill_empty", "dry_run": "true"},
            headers=_headers(),
        )
        assert r_interchange.status_code == 400
        assert "DTD" in r_interchange.json()["detail"]


# ---- Requirement 5: _detect_glossary_format whitespace guard ---------------------------------

def test_detect_glossary_format_leading_spaces_no_index_error():
    spaces_csv = (b" " * 2048) + b"term,translation\nHero,\xce\x89\xcf\x81\xcf\x89\xce\xb1\xcf\x82\n"
    assert interchange._detect_glossary_format("upload_no_ext", spaces_csv) == "csv"

    spaces_tsv = (b" " * 2048) + b"term\ttranslation\nHero\t\xce\x89\xcf\x81\xcf\x89\xce\xb1\xcf\x82\n"
    assert interchange._detect_glossary_format("upload_no_ext", spaces_tsv) == "tsv"

    spaces_tbx = (b" " * 2048) + b'<martif type="TBX"></martif>'
    assert interchange._detect_glossary_format("upload_no_ext", spaces_tbx) == "tbx"

    only_spaces = b" " * 4096
    assert interchange._detect_glossary_format("upload_no_ext", only_spaces) == "csv"
    assert interchange._detect_glossary_format("upload_no_ext", b"") == "csv"


# ---- Requirement 6: Glossary status allowlist & Content-Disposition sanitization -------------

def test_glossary_export_status_allowlist_and_content_disposition(tmp_path, isolated_projects, client):
    slug, _ = _seed_generic_project(tmp_path, isolated_projects)

    # Valid statuses accepted
    for st in ("", "candidate", "proposed", "approved", "rejected"):
        r = client.get(f"/api/p/{slug}/glossary/export?format=csv&status={st}", headers=_headers())
        assert r.status_code == 200
        cd = r.headers["content-disposition"]
        assert cd.startswith('attachment; filename="')
        assert "\r" not in cd and "\n" not in cd

    # Crafted status rejected with HTTP 400
    r_bad = client.get(
        f"/api/p/{slug}/glossary/export?format=csv&status=approved%22%3B%20filename%3D%22evil.exe",
        headers=_headers(),
    )
    assert r_bad.status_code == 400

    # Shared helper strips control chars, quotes, and path separators
    cd_clean = server._content_disposition('foo"bar/baz\\qux\r\nX-Evil: 1;.csv')
    assert cd_clean == 'attachment; filename="foobarbazquxX-Evil: 1.csv"'
    assert "\r" not in cd_clean and "\n" not in cd_clean and "/" not in cd_clean and "\\" not in cd_clean


def test_tm_export_content_disposition_sanitized(tmp_path, isolated_projects, client, monkeypatch):
    slug, _ = _seed_generic_project(tmp_path, isolated_projects)

    # Normal ASCII filename preserves standard attachment header
    r_ok = client.get(f"/api/p/{slug}/tm/export", headers=_headers())
    assert r_ok.status_code == 200
    assert r_ok.headers["content-disposition"] == 'attachment; filename="workspace-tm-en-el.tmx"'

    # Unsafe / non-ASCII filename is sanitized and RFC 5987 encoded via _content_disposition
    monkeypatch.setattr(
        interchange,
        "stream_workspace_tm_tmx",
        lambda _p: (iter([b'<tmx version="1.4"><header/><body/></tmx>']), 'tm"bad/έλλην\r\nX-Inject: 1;.tmx', "application/x-tmx+xml; charset=utf-8"),
    )
    r_sanitized = client.get(f"/api/p/{slug}/tm/export", headers=_headers())
    assert r_sanitized.status_code == 200
    cd = r_sanitized.headers["content-disposition"]
    assert "\r" not in cd and "\n" not in cd and "/" not in cd and "\\" not in cd
    assert "filename*=UTF-8''" in cd
    assert cd == server._content_disposition('tm"bad/έλλην\r\nX-Inject: 1;.tmx')


# ---- Requirement 7: CSV/TSV formula neutralization & PO header escaping ----------------------

def test_csv_and_glossary_formula_neutralization(tmp_path, isolated_projects):
    src = _make_bg3_xml(
        tmp_path / "en.xml",
        [
            ("u1", "=CMD|' /C calc'!A0"),
            ("u2", "+SUM(A1:A2)"),
            ("u3", "-SUM(A1:A2)"),
            ("u4", "@SUM(A1:A2)"),
            ("u5", "\t=FormulaTab"),
            ("u6", "\r=FormulaCR"),
            ("u7", "Normal text"),
        ],
    )
    p = Project.create('Quote "Test"\nEvil: injected', "bg3", "Greek", "el", source_path=str(src))
    try:
        p.import_source()
        stamp = db.now()
        with db.Tx(p.conn):
            p.conn.execute("UPDATE units SET status='new' WHERE status='skip'")
            p.conn.execute("UPDATE units SET source=? WHERE uid='u6'", ("\r=FormulaCR",))
            p.conn.execute(
                "UPDATE units SET target=?, note=?, status='translated', updated_at=? WHERE uid='u1'",
                ("=HYPERLINK(\"http://evil\")", "+note", stamp),
            )
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, gender, status, sense, note, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("=FormulaTerm", "@SUM(1,2)", "other", "", "approved", "-sense", "\t+note", stamp),
            )

        # Strings CSV
        csv_bytes, _, _, _ = interchange.export_strings(p, "csv", "active")
        rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8"))))
        by_uid = {r["uid"]: r for r in rows}
        assert by_uid["u1"]["source"].startswith("'=")
        assert by_uid["u1"]["target"].startswith("'=")
        assert by_uid["u1"]["note"].startswith("'+")
        assert by_uid["u2"]["source"].startswith("'+")
        assert by_uid["u3"]["source"].startswith("'-")
        assert by_uid["u4"]["source"].startswith("'@")
        assert by_uid["u5"]["source"].startswith("'\t")
        assert by_uid["u6"]["source"].startswith("'\r")
        assert by_uid["u7"]["source"] == "Normal text"

        # Glossary CSV & TSV
        for fmt, delim in (("csv", ","), ("tsv", "\t")):
            g_bytes, _, _, _ = interchange.export_glossary(p, fmt)
            g_rows = list(csv.DictReader(io.StringIO(g_bytes.decode("utf-8")), delimiter=delim))
            assert len(g_rows) == 1
            assert g_rows[0]["term"] == "'=FormulaTerm"
            assert g_rows[0]["translation"] == "'@SUM(1,2)"
            assert g_rows[0]["sense"] == "'-sense"
            assert g_rows[0]["note"] == "'\t+note"

        # PO header escaping when project.name contains quotes and newlines
        po_bytes, _, _, _ = interchange.export_strings(p, "po", "active")
        po_text = po_bytes.decode("utf-8")
        parsed = po_fmt._parse_po(po_text)
        assert len(parsed) == 8  # header + 7 entries
        assert parsed[0].fields["msgid"][0] == ""
        hdr = parsed[0].fields["msgstr"][0]
        assert 'Project-Id-Version: Quote "Test"\nEvil: injected\n' in hdr
        assert "Language: el\n" in hdr
        assert "MIME-Version: 1.0\n" in hdr
    finally:
        p.close()
