"""Tests for unit facet filters, sorting cursor pagination, facets API, bulk filters, and saved views."""
from __future__ import annotations

import asyncio
import json
from urllib.parse import urlencode

import pytest

from localie.core import db
from localie.core.project import Project
from localie.server import app as server

from .fixtures import make_english_pak
from .test_server_guard import GOOD, TOKEN


def _asgi_request(method: str, path: str, *, params: dict | None = None, body: dict | None = None) -> tuple[int, dict]:
    qs = urlencode({k: v for k, v in (params or {}).items() if v is not None})
    full = f"{path}?{qs}" if qs else path
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = {**GOOD, **TOKEN}
    if body is not None:
        headers["Content-Type"] = "application/json"
    hdrs = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": full.encode(),
        "query_string": qs.encode(),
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
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": raw_body, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    resp_body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(resp_body)


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(server, "PROJECTS_DIR", tmp_path / "projects")
    strings = [
        ("u01", "Keep your voice down. The Watch has ears."),
        ("u02", "Then let them hear. I paid for this room."),
        ("u03", "Ale is two coppers, friend."),
        ("u04", "Fresh bread and apples!"),
        ("u05", "Move along, citizen."),
        ("u06", "Settings"),
        ("u07", "Legacy removed line from patch 1."),
        ("u08", "Another loose line without group."),
        ("u09", "Tavern line with null ord."),
    ]
    pak = make_english_pak(tmp_path / "English.pak", strings)
    p = Project.create("Facet Test", "bg3", "German", "de", source_path=str(pak))
    p.import_source()
    with db.Tx(p.conn):
        updates = [
            # uid, grp, ord, speaker, origin, note, status, target, updated_at, risk
            ("u01", "act1/tavern.dlg", 20, "Bram", "agent:claude", "Check tone", "translated", "Halt die Stimme gesenkt.", "2026-05-05T12:00:00+00:00", 42),
            ("u02", "act1/tavern.dlg", 10, "Bram", "agent:claude", "Voice match", "reviewed", "Dann sollen sie es hören.", "2026-05-05T12:00:00+00:00", 0),
            ("u03", "act1/tavern.dlg", 30, "Innkeeper", "human", None, "reviewed", "Bier kostet zwei Kupfer.", "2026-05-04T09:00:00+00:00", 0),
            ("u04", "act1/market.dlg", 5, "Vendor", "agent:gemini", "", "translated", "Frisches Brot!", "2026-05-06T08:00:00+00:00", 15),
            ("u05", "act1/market.dlg", None, "Guard", "agent:claude", "Strict voice", "checked", "Weitergehen, Bürger.", None, 60),
            ("u06", "ui/menus.json", 1, None, "human", None, "reviewed", "Einstellungen", "2026-05-01T00:00:00+00:00", 0),
            ("u07", "act1/tavern.dlg", 40, "Bram", "agent:claude", "Old patch note", "obsolete", "Alte entfernte Zeile.", "2026-05-02T00:00:00+00:00", 0),
            ("u08", None, None, None, None, None, "new", None, None, 0),
            ("u09", "act1/tavern.dlg", None, "Lyra", "agent:claude", None, "translated", "Zeile ohne Nummer.", None, 25),
        ]
        for uid, grp, ord_val, speaker, origin, note, status, target, upd, risk in updates:
            p.conn.execute(
                "UPDATE units SET grp=?, ord=?, speaker=?, origin=?, note=?, status=?, target=?, updated_at=?, risk=? WHERE uid=?",
                (grp, ord_val, speaker, origin, note, status, target, upd, risk, uid),
            )
    yield p
    p.close()
    db.close_all_pools()


def test_migration_creates_saved_filters_and_indexes_idempotently(tmp_path):
    conn = db.connect(tmp_path / "m.db")
    db.init(conn)
    assert db.schema_version(conn) == db.SCHEMA_VERSION

    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "saved_filters" in tables

    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    assert {"ix_units_speaker", "ix_units_origin", "ix_units_updated", "ix_units_has_note"} <= indexes

    # Running the migration twice is a safe no-op
    db._facets_and_saved_filters(conn)
    conn.close()


def test_units_facet_filtering_and_obsolete_guard(project):
    slug = project.slug

    # Default hides obsolete
    st, data = _asgi_request("GET", f"/api/p/{slug}/units")
    assert st == 200
    assert data["total"] == 8
    assert "u07" not in [r["uid"] for r in data["rows"]]

    # include_obsolete=true reveals obsolete
    st, data = _asgi_request("GET", f"/api/p/{slug}/units", params={"include_obsolete": "true"})
    assert st == 200
    assert data["total"] == 9
    assert "u07" in [r["uid"] for r in data["rows"]]

    # status=obsolete explicitly shows only obsolete
    st, data = _asgi_request("GET", f"/api/p/{slug}/units", params={"status": "obsolete"})
    assert st == 200
    assert [r["uid"] for r in data["rows"]] == ["u07"]

    # Combined grp + speaker + origin + has_note
    st, data = _asgi_request(
        "GET",
        f"/api/p/{slug}/units",
        params={"grp": "act1/tavern.dlg", "speaker": "Bram", "origin": "agent:claude", "has_note": "true"},
    )
    assert st == 200
    assert data["total"] == 2
    assert {r["uid"] for r in data["rows"]} == {"u01", "u02"}

    # has_note ignores empty string note (u04 has note="")
    st, data = _asgi_request("GET", f"/api/p/{slug}/units", params={"has_note": "true"})
    assert st == 200
    assert {r["uid"] for r in data["rows"]} == {"u01", "u02", "u05"}

    # Invalid sort returns HTTP 400
    st, _ = _asgi_request("GET", f"/api/p/{slug}/units", params={"sort": "invalid_sort"})
    assert st == 400


@pytest.mark.parametrize("sort_mode", ["default", "risk", "updated_desc", "updated_asc", "grp_ord"])
def test_cursor_pagination_all_sorts_forward_and_backward_with_nulls(project, sort_mode):
    slug = project.slug

    # Full unpaginated reference order
    st, full = _asgi_request(
        "GET",
        f"/api/p/{slug}/units",
        params={"sort": sort_mode, "limit": 50, "include_obsolete": "true"},
    )
    assert st == 200
    expected_ids = [r["id"] for r in full["rows"]]
    assert len(expected_ids) > 0

    # Walk forward with limit=2
    pages_forward: list[list[int]] = []
    cursor = None
    last_prev = None
    for _ in range(20):
        st, page = _asgi_request(
            "GET",
            f"/api/p/{slug}/units",
            params={"sort": sort_mode, "limit": 2, "include_obsolete": "true", "cursor": cursor, "direction": "next"},
        )
        assert st == 200
        ids = [r["id"] for r in page["rows"]]
        pages_forward.append(ids)
        last_prev = page["prev_cursor"]
        cursor = page["next_cursor"]
        if not cursor:
            break

    flattened_fwd = [i for pg in pages_forward for i in pg]
    assert flattened_fwd == expected_ids

    # Walk backward from the last page using prev_cursor
    if len(pages_forward) > 1:
        pages_backward: list[list[int]] = [pages_forward[-1]]
        prev_cur = last_prev
        for _ in range(20):
            if not prev_cur:
                break
            st, page = _asgi_request(
                "GET",
                f"/api/p/{slug}/units",
                params={"sort": sort_mode, "limit": 2, "include_obsolete": "true", "cursor": prev_cur, "direction": "prev"},
            )
            assert st == 200
            pages_backward.append([r["id"] for r in page["rows"]])
            prev_cur = page["prev_cursor"]

        pages_backward.reverse()
        flattened_bwd = [i for pg in pages_backward for i in pg]
        assert flattened_bwd == expected_ids


def test_sort_ordering_semantics(project):
    slug = project.slug

    # grp_ord: act1/market.dlg (5, NULL) -> act1/tavern.dlg (10, 20, 30, NULL) -> ui/menus.json (1) -> NULL grp (u08)
    st, data = _asgi_request("GET", f"/api/p/{slug}/units", params={"sort": "grp_ord"})
    assert st == 200
    assert [r["uid"] for r in data["rows"]] == ["u04", "u05", "u02", "u01", "u03", "u09", "u06", "u08"]

    # updated_desc: newest first, NULLs last (u05, u08, u09)
    st, data = _asgi_request("GET", f"/api/p/{slug}/units", params={"sort": "updated_desc"})
    assert st == 200
    uids = [r["uid"] for r in data["rows"]]
    assert uids[:5] == ["u04", "u01", "u02", "u03", "u06"]
    assert uids[5:] == ["u05", "u08", "u09"]

    # updated_asc: oldest non-NULL first, NULLs last
    st, data = _asgi_request("GET", f"/api/p/{slug}/units", params={"sort": "updated_asc"})
    assert st == 200
    uids = [r["uid"] for r in data["rows"]]
    assert uids[:5] == ["u06", "u03", "u01", "u02", "u04"]
    assert uids[5:] == ["u05", "u08", "u09"]


def test_units_facets_endpoint(project):
    slug = project.slug

    # Default excludes obsolete (u07)
    st, data = _asgi_request("GET", f"/api/p/{slug}/units/facets")
    assert st == 200
    assert data["grp"] == [
        {"value": "act1/tavern.dlg", "count": 4},
        {"value": "act1/market.dlg", "count": 2},
        {"value": "ui/menus.json", "count": 1},
    ]
    assert data["speaker"][0] == {"value": "Bram", "count": 2}
    assert data["origin"] == [
        {"value": "agent:claude", "count": 4},
        {"value": "human", "count": 2},
        {"value": "agent:gemini", "count": 1},
    ]

    # include_obsolete=true includes u07 (act1/tavern.dlg, Bram, agent:claude)
    st, data = _asgi_request("GET", f"/api/p/{slug}/units/facets", params={"include_obsolete": "true"})
    assert st == 200
    assert data["grp"][0] == {"value": "act1/tavern.dlg", "count": 5}
    assert data["speaker"][0] == {"value": "Bram", "count": 3}
    assert data["origin"][0] == {"value": "agent:claude", "count": 5}


def test_bulk_actions_honor_new_facets_and_obsolete_guard(project):
    slug = project.slug

    # Approve all agent:claude strings with a note (u01 is translated, u02 already reviewed, u05 is checked; u07 is obsolete so excluded)
    st, res = _asgi_request(
        "POST",
        f"/api/p/{slug}/units/bulk",
        body={
            "action": "approve",
            "filter": {"origin": "agent:claude", "has_note": True},
        },
    )
    assert st == 200
    assert res["updated"] == 3  # u01, u02, u05; obsolete u07 is excluded
    statuses = {
        r["uid"]: r["status"]
        for r in project.conn.execute("SELECT uid, status FROM units WHERE uid IN ('u01','u02','u05','u07')").fetchall()
    }
    assert statuses == {"u01": "reviewed", "u02": "reviewed", "u05": "reviewed", "u07": "obsolete"}

    # Find & Replace dry_run scoped by grp + speaker
    st, res = _asgi_request(
        "POST",
        f"/api/p/{slug}/units/bulk",
        body={
            "action": "replace",
            "find": "Stimme",
            "replace": "Lautstärke",
            "dry_run": True,
            "filter": {"grp": "act1/tavern.dlg", "speaker": "Bram"},
        },
    )
    assert st == 200
    assert res["matched"] == 1
    assert [r["uid"] for r in res["rows"]] == ["u01"]


def test_saved_filters_crud(project):
    slug = project.slug

    # Initially empty
    st, data = _asgi_request("GET", f"/api/p/{slug}/saved-filters")
    assert st == 200
    assert data == {"views": []}

    # Validation errors
    st, _ = _asgi_request("POST", f"/api/p/{slug}/saved-filters", body={"name": "   ", "filters": {}})
    assert st == 400
    st, _ = _asgi_request("POST", f"/api/p/{slug}/saved-filters", body={"name": "Bad sort", "filters": {"sort": "bogus"}})
    assert st == 400

    # Create saved view
    st, created = _asgi_request(
        "POST",
        f"/api/p/{slug}/saved-filters",
        body={
            "name": "Bram - Act 1 Tavern",
            "filters": {
                "grp": "act1/tavern.dlg",
                "speaker": "Bram",
                "has_note": True,
                "sort": "grp_ord",
                "field": "both",
                "ignored_key": "nope",
            },
        },
    )
    assert st == 200
    assert created["name"] == "Bram - Act 1 Tavern"
    assert created["filters"] == {
        "grp": "act1/tavern.dlg",
        "speaker": "Bram",
        "has_note": True,
        "sort": "grp_ord",
    }
    view_id = created["id"]

    # List returns persisted view
    st, listed = _asgi_request("GET", f"/api/p/{slug}/saved-filters")
    assert st == 200
    assert len(listed["views"]) == 1
    assert listed["views"][0]["id"] == view_id

    # Upsert with same name updates filters cleanly
    st, updated = _asgi_request(
        "POST",
        f"/api/p/{slug}/saved-filters",
        body={
            "name": "Bram - Act 1 Tavern",
            "filters": {"grp": "act1/tavern.dlg", "speaker": "Bram", "origin": "agent:claude", "sort": "updated_desc"},
        },
    )
    assert st == 200
    assert updated["id"] == view_id
    assert updated["filters"]["origin"] == "agent:claude"

    # Delete removes the view
    st, deleted = _asgi_request("DELETE", f"/api/p/{slug}/saved-filters/{view_id}")
    assert st == 200
    assert deleted == {"ok": True, "id": view_id}

    # Deleting again returns 404
    st, _ = _asgi_request("DELETE", f"/api/p/{slug}/saved-filters/{view_id}")
    assert st == 404

    # List is empty again
    st, listed = _asgi_request("GET", f"/api/p/{slug}/saved-filters")
    assert st == 200
    assert listed == {"views": []}
