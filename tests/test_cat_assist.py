"""Tests for interactive CAT assist backend features:
- format-aware protected_pattern on project info (BG3 + Generic)
- scored similar_examples (similarity_pct) including kind == 'name' and short strings
- read-only /api/p/{slug}/concordance endpoint backed by units_fts (max 20 results)
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from localie.adapters import bg3
from localie.core import db, gamefolder, project as proj_mod, tasks
from localie.server import app as server
from localie.server import runner


def _call(method: str, path: str, query: str = "", headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": (path + (f"?{query}" if query else "")).encode(),
        "query_string": query.encode(),
        "headers": hdrs,
        "scheme": "http",
        "server": ("127.0.0.1", 8765),
        "client": ("127.0.0.1", 50000),
        "http_version": "1.1",
        "asgi": {"version": "3.0"},
        "root_path": "",
    }
    sent: list[dict] = []
    done = False

    async def receive():
        nonlocal done
        if done:
            await asyncio.Event().wait()
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}


def _setup_bg3_project(tmp_path: Path, monkeypatch) -> str:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    slug = "bg3-test"
    folder = projects_dir / slug
    folder.mkdir(parents=True)
    (folder / "project.json").write_text(json.dumps({
        "name": "BG3 Test",
        "game": "bg3",
        "source_lang": "English",
        "target_lang": "Greek",
        "target_code": "el",
        "settings": {},
    }), encoding="utf-8")

    with server.opened(slug) as p:
        units = [
            ("h1", "Don't touch the <LSTag Tooltip=\"Artefact\">Mysterious Artefact</LSTag>. Are you ready to face the Mind Flayers?", "dialogue", "translated",
             "Μην αγγίζεις το <LSTag Tooltip=\"Artefact\">Μυστηριώδες Τεχνούργημα</LSTag>. Είσαι έτοιμος να αντιμετωπίσεις τους Νουφάγους;"),
            ("h2", "Are you ready to face the Mind Flayers?", "dialogue", "reviewed",
             "Είσαι έτοιμος να αντιμετωπίσεις τους Νουφάγους;"),
            ("h3", "Don't touch the Mysterious Artefact.", "dialogue", "translated",
             "Μην αγγίζεις το Μυστηριώδες Τεχνούργημα."),
            ("h4", "Emerald Grove", "name", "new", None),
            ("h5", "Emerald Grove Gate", "name", "reviewed", "Πύλη του Σμαραγδένιου Άλσους"),
            ("h6", "Shadowheart", "name", "new", None),
            ("h7", "Shadowheart's Camp", "name", "reviewed", "Καταυλισμός της Σκιόκαρδης"),
            ("h8", "Untranslated Mind Flayers line", "dialogue", "new", None),
        ]
        with db.Tx(p.conn):
            for uid, src, kind, status, tgt in units:
                p.conn.execute(
                    "INSERT INTO units(uid, source, source_hash, kind, status, target) VALUES (?,?,?,?,?,?)",
                    (uid, src, proj_mod.text_hash(src), kind, status, tgt),
                )
    return slug


def _setup_generic_project(tmp_path: Path, monkeypatch) -> str:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text(
        json.dumps({"dmg": "Deal {0} damage to %s"}), encoding="utf-8"
    )
    res = gamefolder.create_project(
        name="Generic JSON Game",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "path": "strings.json",
            "format": "json",
            "language": "en",
            "install": "replace",
            "strings": 1,
        }],
        title="Generic JSON Game",
        engine={"id": "unknown", "name": "Unknown"},
    )
    return res["slug"]


def test_project_info_exposes_format_aware_protected_pattern(tmp_path, monkeypatch):
    slug = _setup_bg3_project(tmp_path, monkeypatch)
    status, body = _call("GET", f"/api/p/{slug}", headers=AUTH)
    assert status == 200
    data = json.loads(body)
    assert data["protected_pattern"] == bg3.PROTECTED.pattern
    rx = re.compile(data["protected_pattern"])
    assert rx.findall("Pay [463b0f43-5410-412d-aba3-875cf81c38ca] gold and [1]") == [
        "[463b0f43-5410-412d-aba3-875cf81c38ca]",
        "[1]",
    ]

    gslug = _setup_generic_project(tmp_path / "gen", monkeypatch)
    status, body = _call("GET", f"/api/p/{gslug}", headers=AUTH)
    assert status == 200
    gdata = json.loads(body)
    grx = re.compile(gdata["protected_pattern"])
    assert grx.findall("Deal {0} damage to %s") == ["{0}", "%s"]


def test_unit_detail_similar_includes_similarity_pct_and_name_units(tmp_path, monkeypatch):
    slug = _setup_bg3_project(tmp_path, monkeypatch)
    with server.opened(slug) as p:
        u_dialog = p.conn.execute("SELECT id FROM units WHERE uid='h1'").fetchone()["id"]
        u_name_two = p.conn.execute("SELECT id FROM units WHERE uid='h4'").fetchone()["id"]
        u_name_one = p.conn.execute("SELECT id FROM units WHERE uid='h6'").fetchone()["id"]

    # Dialogue unit: every similar entry has integer similarity_pct 0..100
    status, body = _call("GET", f"/api/p/{slug}/units/{u_dialog}", headers=AUTH)
    assert status == 200
    detail = json.loads(body)
    assert len(detail["similar"]) >= 1
    for s in detail["similar"]:
        assert isinstance(s["similarity_pct"], int)
        assert 0 <= s["similarity_pct"] <= 100

    # Two-word name unit ("Emerald Grove" -> matches "Emerald Grove Gate")
    status, body = _call("GET", f"/api/p/{slug}/units/{u_name_two}", headers=AUTH)
    assert status == 200
    name_detail = json.loads(body)
    assert any(s["source"] == "Emerald Grove Gate" for s in name_detail["similar"])
    for s in name_detail["similar"]:
        assert isinstance(s["similarity_pct"], int)
        assert 0 < s["similarity_pct"] <= 100

    # Single-word short name unit ("Shadowheart" -> matches "Shadowheart's Camp")
    status, body = _call("GET", f"/api/p/{slug}/units/{u_name_one}", headers=AUTH)
    assert status == 200
    short_detail = json.loads(body)
    assert any(s["source"] == "Shadowheart's Camp" for s in short_detail["similar"])
    for s in short_detail["similar"]:
        assert isinstance(s["similarity_pct"], int)
        assert 0 < s["similarity_pct"] <= 100


def test_concordance_search_fts_cap_and_safety(tmp_path, monkeypatch):
    slug = _setup_bg3_project(tmp_path, monkeypatch)

    # Empty query returns empty results
    status, body = _call("GET", f"/api/p/{slug}/concordance", query="q=", headers=AUTH)
    assert status == 200
    assert json.loads(body)["results"] == []

    # FTS search returns only translated/checked/reviewed units, never 'new'
    status, body = _call("GET", f"/api/p/{slug}/concordance", query="q=Mind+Flayers", headers=AUTH)
    assert status == 200
    res = json.loads(body)["results"]
    assert len(res) == 2
    assert all(r["status"] in ("translated", "checked", "reviewed") for r in res)
    assert all(r["uid"] != "h8" for r in res)

    # Target-language search works too
    status, body = _call("GET", f"/api/p/{slug}/concordance", query="q=%CE%A3%CE%BA%CE%B9%CE%BF%CE%BA%CE%B1%CF%81%CE%B4", headers=AUTH)
    assert status == 200
    res = json.loads(body)["results"]
    assert any(r["uid"] == "h7" for r in res)

    # Special FTS characters do not cause 500
    status, body = _call("GET", f"/api/p/{slug}/concordance", query="q=%22foo%22+OR+%28bar%3A*-%29", headers=AUTH)
    assert status == 200
    assert "results" in json.loads(body)

    # Enforces max 20 results even if limit=50 is requested
    with server.opened(slug) as p:
        with db.Tx(p.conn):
            for idx in range(30):
                src = f"Radiant damage spell number {idx}"
                p.conn.execute(
                    "INSERT INTO units(uid, source, source_hash, kind, status, target) VALUES (?,?,?,?,?,?)",
                    (f"rad_{idx}", src, proj_mod.text_hash(src), "rules", "translated", f"Λαμπρή ζημιά {idx}"),
                )
    status, body = _call("GET", f"/api/p/{slug}/concordance", query="q=Radiant&limit=50", headers=AUTH)
    assert status == 200
    res = json.loads(body)["results"]
    assert len(res) == 20
