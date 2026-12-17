"""Tests for context-keyed short-string twins and copied_from lineage."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from localie.core import db, gamefolder, glossary, markup, project as proj_mod, qa, risk, tasks
from localie.server import app as server


def _call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    hdrs = [
        (b"host", b"127.0.0.1:8765"),
        (b"x-localie-token", server.API_TOKEN.encode()),
        (b"content-type", b"application/json"),
    ]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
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
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    data = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(data.decode("utf-8")) if data else {}


def _make_json_project(tmp_path: Path, monkeypatch, entries: dict[str, str], name: str = "Twin Test"):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")

    resources = [{
        "path": "strings.json",
        "format": "json",
        "language": "en",
        "install": "replace",
        "strings": len(entries),
    }]
    res = gamefolder.create_project(
        name=name,
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=resources,
        title=name,
        engine={"id": "unknown", "name": "Unknown"},
    )
    return proj_mod.Project(projects_dir / res["slug"])


def _fill(work: Path, mapping: dict[int, str]) -> None:
    out = []
    for line in work.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^(\d+)\| ", line)
        if m and int(m.group(1)) in mapping:
            line = f"{m.group(1)}| {mapping[int(m.group(1))]}"
        out.append(line)
    work.write_text("\n".join(out) + "\n", encoding="utf-8")


def test_short_strings_claim_and_propagate_independently_by_context_key(tmp_path, monkeypatch):
    p = _make_json_project(tmp_path, monkeypatch, {
        "menu": {"open": "Open", "open_alt": "Open"},
        "status": {"open": "Open"},
        "item": {
            "long_a": "Open the heavy iron door right now.",
            "long_b": "Open the heavy iron door right now.",
        },
    })
    try:
        rows = {r["uid"]: dict(r) for r in p.conn.execute("SELECT * FROM units")}
        # All 3 short strings have context keys by kind:slot; long strings have empty context_key
        assert rows["r01:menu.open"]["context_key"] == "name:menu"
        assert rows["r01:menu.open_alt"]["context_key"] == "name:menu"
        assert rows["r01:status.open"]["context_key"] == "name:status"
        assert rows["r01:item.long_a"]["context_key"] == ""
        assert rows["r01:item.long_b"]["context_key"] == ""

        # unique_left counts distinct (source_hash, context_key):
        # (Open, name:menu), (Open, name:status), (long, '') => 3
        assert p.stats()["unique_left"] == 3

        # Claim name batch: picks BOTH (Open, name:menu) and (Open, name:status), deduplicating menu.open_alt
        info = tasks.claim(p, agent="test", unit_kind="name")
        assert info is not None
        folder = Path(info["path"])
        manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        claimed_uids = {
            int(n): p.conn.execute("SELECT uid FROM units WHERE id=?", (uid,)).fetchone()[0]
            for n, uid in manifest["items"].items()
        }
        assert set(claimed_uids.values()) == {"r01:menu.open", "r01:status.open"}

        # Batch notes include cross-slot usage summary for short strings
        work_text = (folder / tasks.WORK).read_text(encoding="utf-8")
        assert "# also used as: status (name) ×1" in work_text
        assert "# also used as: menu (name) ×2" in work_text

        # Translate each short context independently
        translations = {}
        for n, uid in claimed_uids.items():
            translations[n] = "Άνοιγμα" if uid == "r01:menu.open" else "Ανοιχτό"
        _fill(folder / tasks.WORK, translations)
        res = tasks.submit(p, info["id"])
        assert res["ok"], res

        after = {r["uid"]: dict(r) for r in p.conn.execute("SELECT * FROM units")}
        assert after["r01:menu.open"]["target"] == "Άνοιγμα"
        assert after["r01:menu.open"]["copied_from"] is None
        assert after["r01:menu.open_alt"]["target"] == "Άνοιγμα"
        assert after["r01:menu.open_alt"]["origin"] == "propagated"
        assert after["r01:menu.open_alt"]["copied_from"] == after["r01:menu.open"]["id"]
        assert after["r01:status.open"]["target"] == "Ανοιχτό"
        assert after["r01:status.open"]["copied_from"] is None

        # Long strings (>= 5 words) still deduplicate globally and record copied_from
        long_info = tasks.claim(p, agent="test")
        assert long_info is not None
        lfolder = Path(long_info["path"])
        lmanifest = json.loads((lfolder / tasks.MANIFEST).read_text(encoding="utf-8"))
        assert len(lmanifest["items"]) == 1
        _fill(lfolder / tasks.WORK, {1: "Άνοιξε τη βαριά σιδερένια πόρτα αμέσως τώρα."})
        lres = tasks.submit(p, long_info["id"])
        assert lres["ok"], lres

        after_long = {r["uid"]: dict(r) for r in p.conn.execute("SELECT * FROM units")}
        assert after_long["r01:item.long_a"]["target"] == "Άνοιξε τη βαριά σιδερένια πόρτα αμέσως τώρα."
        assert after_long["r01:item.long_b"]["target"] == "Άνοιξε τη βαριά σιδερένια πόρτα αμέσως τώρα."
        assert after_long["r01:item.long_b"]["origin"] == "propagated"
        assert after_long["r01:item.long_b"]["copied_from"] == after_long["r01:item.long_a"]["id"]

        # QA reports zero inconsistent warnings because Open differs only across distinct context_keys
        summary = qa.run(p)
        assert summary["by_code"].get("inconsistent", 0) == 0
    finally:
        p.close()


def test_max_attempts_and_busy_are_scoped_by_context_key(tmp_path, monkeypatch):
    p = _make_json_project(tmp_path, monkeypatch, {
        "menu": {"open": "Open"},
        "status": {"open": "Open"},
    })
    try:
        # Mark menu.open as stuck (attempts=3)
        p.conn.execute("UPDATE units SET attempts=3 WHERE uid='r01:menu.open'")
        info = tasks.claim(p, agent="test", max_attempts=3)
        assert info is not None
        manifest = json.loads((Path(info["path"]) / tasks.MANIFEST).read_text(encoding="utf-8"))
        claimed_ids = list(manifest["items"].values())
        claimed_uids = [p.conn.execute("SELECT uid FROM units WHERE id=?", (i,)).fetchone()[0] for i in claimed_ids]
        assert claimed_uids == ["r01:status.open"]
    finally:
        p.close()


def test_configurable_short_twin_words_threshold(tmp_path, monkeypatch):
    p = _make_json_project(tmp_path, monkeypatch, {
        "menu": {"three": "Open the chest", "two": "Open chest"},
        "status": {"three": "Open the chest", "two": "Open chest"},
    })
    try:
        # Default threshold is 4 words -> 3-word strings are context-keyed
        assert p.settings["short_twin_words"] == 4
        assert p.stats()["unique_left"] == 4

        # Lower threshold to 2 words -> 3-word strings merge globally, 2-word strings stay separate
        p.update_settings({"short_twin_words": 2})
        rows = {r["uid"]: r["context_key"] for r in p.conn.execute("SELECT uid, context_key FROM units")}
        assert rows["r01:menu.three"] == ""
        assert rows["r01:status.three"] == ""
        assert rows["r01:menu.two"] == "name:menu"
        assert rows["r01:status.two"] == "name:status"
        assert p.stats()["unique_left"] == 3
    finally:
        p.close()


def test_save_unit_propagation_flags_risk_and_twin_counts(tmp_path, monkeypatch):
    p = _make_json_project(tmp_path, monkeypatch, {
        "menu": {"open": "Open", "open_copy": "Open"},
        "status": {"open": "Open"},
    })
    try:
        # Add glossary term so we can trigger and clear a glossary warning on save
        glossary.ingest_new_terms(p.conn, [
            {"term": "Open", "translation": "Άνοιγμα", "type": "mechanic", "gender": "neuter"},
        ], "test")
        rows = {r["uid"]: dict(r) for r in p.conn.execute("SELECT * FROM units")}
        menu_id = rows["r01:menu.open"]["id"]
        copy_id = rows["r01:menu.open_copy"]["id"]
        status_id = rows["r01:status.open"]["id"]

        # unit_detail returns same-context twins (2) and other-context twins (1)
        code, detail = _call("GET", f"/api/p/{p.slug}/units/{menu_id}")
        assert code == 200
        assert detail["twins"] == 2
        assert detail["other_context_twins"] == 1

        # Save a human edit with a glossary warning ("Άνοιξε" != "Άνοιγμα") and propagate=True
        code, res = _call("PUT", f"/api/p/{p.slug}/units/{menu_id}", {
            "target": "Άνοιξε",
            "propagate": True,
        })
        assert code == 200 and res["ok"]
        assert res["propagated"] == 1

        after = {r["uid"]: dict(r) for r in p.conn.execute("SELECT * FROM units")}
        # Same-context copy updated with copied_from, refreshed flags, and rescored risk > 0
        assert after["r01:menu.open_copy"]["target"] == "Άνοιξε"
        assert after["r01:menu.open_copy"]["origin"] == "propagated"
        assert after["r01:menu.open_copy"]["copied_from"] == menu_id
        copy_flags = json.loads(after["r01:menu.open_copy"]["flags"] or "[]")
        assert any(f["code"] == "glossary" for f in copy_flags)
        assert after["r01:menu.open_copy"]["risk"] > 0
        # Human original has risk == 0
        assert after["r01:menu.open"]["risk"] == 0
        # Different-context unit was NOT touched
        assert after["r01:status.open"]["target"] is None
        assert after["r01:status.open"]["status"] == "new"

        # Now fix the translation to match the glossary -> copy's flags clear and risk drops to 0
        code, res2 = _call("PUT", f"/api/p/{p.slug}/units/{menu_id}", {
            "target": "Άνοιγμα",
            "propagate": True,
        })
        assert code == 200 and res2["ok"] and res2["propagated"] == 1
        fixed = p.conn.execute("SELECT target, flags, risk, copied_from FROM units WHERE id=?", (copy_id,)).fetchone()
        assert fixed["target"] == "Άνοιγμα"
        assert fixed["flags"] is None
        assert fixed["risk"] == 0
        assert fixed["copied_from"] == menu_id
        assert p.conn.execute("SELECT target FROM units WHERE id=?", (status_id,)).fetchone()[0] is None
    finally:
        p.close()


def test_qa_inconsistent_flags_only_same_context_key(tmp_path, monkeypatch):
    p = _make_json_project(tmp_path, monkeypatch, {
        "menu": {"open_a": "Open", "open_b": "Open"},
        "status": {"open": "Open"},
    })
    try:
        p.conn.execute("UPDATE units SET target='Άνοιγμα', status='translated', origin='agent:t' WHERE uid='r01:menu.open_a'")
        p.conn.execute("UPDATE units SET target='Άνοιξε', status='translated', origin='agent:t' WHERE uid='r01:menu.open_b'")
        p.conn.execute("UPDATE units SET target='Ανοιχτό', status='translated', origin='agent:t' WHERE uid='r01:status.open'")

        summary = qa.run(p)
        assert summary["by_code"].get("inconsistent", 0) == 2

        flags = {
            r["uid"]: [f["code"] for f in json.loads(r["flags"] or "[]")]
            for r in p.conn.execute("SELECT uid, flags FROM units")
        }
        assert "inconsistent" in flags["r01:menu.open_a"]
        assert "inconsistent" in flags["r01:menu.open_b"]
        assert "inconsistent" not in flags["r01:status.open"]
    finally:
        p.close()


def test_risk_rescore_with_copies_and_requeue_lineage(tmp_path):
    conn = db.connect(tmp_path / "lineage.db")
    db.init(conn)
    try:
        flag_json = json.dumps([markup.issue(markup.WARNING, "shifted", "shifted")])
        # Original in menu context
        orig_id = conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, context_key, target, status, origin, flags) "
            "VALUES ('r01:menu.open', 'Open', 'h_open', 'name', 'name:menu', 'Άνοιγμα', 'translated', 'agent:t', ?)",
            (flag_json,),
        ).lastrowid
        # Direct copied_from descendant
        child_id = conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, context_key, target, status, origin, copied_from, flags) "
            "VALUES ('r01:menu.open_2', 'Open', 'h_open', 'name', 'name:menu', 'Άνοιγμα', 'translated', 'propagated', ?, ?)",
            (orig_id, flag_json),
        ).lastrowid
        # Legacy propagated copy (copied_from IS NULL) in SAME context_key
        legacy_same_id = conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, context_key, target, status, origin, copied_from, flags) "
            "VALUES ('r01:menu.open_3', 'Open', 'h_open', 'name', 'name:menu', 'Άνοιγμα', 'translated', 'propagated', NULL, ?)",
            (flag_json,),
        ).lastrowid
        # Propagated copy in DIFFERENT context_key (must NOT be rescored)
        other_ctx_id = conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, context_key, target, status, origin, copied_from, flags) "
            "VALUES ('r01:status.open', 'Open', 'h_open', 'name', 'name:status', 'Ανοιχτό', 'translated', 'propagated', NULL, ?)",
            (flag_json,),
        ).lastrowid

        risk.rescore_with_copies(conn, [orig_id])
        risks = {r["id"]: r["risk"] for r in conn.execute("SELECT id, risk FROM units")}
        assert risks[orig_id] == 90
        assert risks[child_id] == 90
        assert risks[legacy_same_id] == 90
        assert risks[other_ctx_id] == 0

        # Requeue clears copied_from
        with db.Tx(conn):
            count = qa.requeue(conn, [child_id])
        assert count == 1
        row = conn.execute("SELECT status, copied_from, target, origin, risk FROM units WHERE id=?", (child_id,)).fetchone()
        assert tuple(row) == ("new", None, None, None, 0)
    finally:
        conn.close()


def test_qa_alignment_propagates_along_copied_from_and_legacy_fallback(tmp_path, monkeypatch):
    p = _make_json_project(tmp_path, monkeypatch, {
        "menu": {"open": "Open", "open_child": "Open", "open_legacy": "Open"},
        "status": {"open_other": "Open"},
    })
    try:
        rows = {r["uid"]: dict(r) for r in p.conn.execute("SELECT * FROM units")}
        orig_id = rows["r01:menu.open"]["id"]
        child_id = rows["r01:menu.open_child"]["id"]
        legacy_id = rows["r01:menu.open_legacy"]["id"]
        other_id = rows["r01:status.open_other"]["id"]

        p.conn.execute(
            "UPDATE units SET target='Λάθος', status='translated', origin='agent:t' WHERE id=?",
            (orig_id,),
        )
        p.conn.execute(
            "UPDATE units SET target='Λάθος', status='translated', origin='propagated', copied_from=? WHERE id=?",
            (orig_id, child_id),
        )
        p.conn.execute(
            "UPDATE units SET target='Λάθος', status='translated', origin='propagated', copied_from=NULL WHERE id=?",
            (legacy_id,),
        )
        p.conn.execute(
            "UPDATE units SET target='Λάθος', status='translated', origin='propagated', copied_from=NULL WHERE id=?",
            (other_id,),
        )
        # Create a submitted task containing orig_id so alignment runs over it
        p.conn.execute(
            "INSERT INTO tasks(id, kind, status, agent, filter, unit_count, path, created_at) "
            "VALUES ('t1', 'translate', 'submitted', 'test', '', 1, '', ?)",
            (db.now(),),
        )
        p.conn.execute("INSERT INTO task_items(task_id, n, ref_id) VALUES ('t1', 1, ?)", (orig_id,))

        shifted_issue = markup.issue(markup.WARNING, "shifted", "slipped")
        monkeypatch.setattr(qa.align, "retrain", lambda proj, prog=None: {})
        monkeypatch.setattr(qa.align, "check_lines", lambda proj, lines, model: {0: shifted_issue})

        flags = {orig_id: [], child_id: [], legacy_id: [], other_id: []}
        found = qa.alignment(p, flags)
        assert orig_id in found
        assert child_id in found
        assert legacy_id in found
        assert other_id not in found
    finally:
        p.close()


def test_review_edit_propagates_to_copied_from_descendants_not_other_contexts(tmp_path, monkeypatch):
    p = _make_json_project(tmp_path, monkeypatch, {
        "menu": {"open": "Open", "open_copy": "Open"},
        "status": {"open": "Open"},
    })
    try:
        info = tasks.claim(p, agent="test", unit_kind="name")
        assert info is not None
        folder = Path(info["path"])
        manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        by_n = {
            int(n): p.conn.execute("SELECT uid FROM units WHERE id=?", (uid,)).fetchone()[0]
            for n, uid in manifest["items"].items()
        }
        _fill(folder / tasks.WORK, {
            n: ("Άνοιγμα" if uid == "r01:menu.open" else "Ανοιχτό")
            for n, uid in by_n.items()
        })
        assert tasks.submit(p, info["id"])["ok"]

        # Review batch: edit menu.open from Άνοιγμα -> Άνοιξε
        rev = tasks.claim(p, kind="review", agent="reviewer")
        assert rev is not None
        rfolder = Path(rev["path"])
        work = rfolder / tasks.WORK
        work.write_text(work.read_text(encoding="utf-8").replace("Άνοιγμα", "Άνοιξε"), encoding="utf-8")
        rres = tasks.submit(p, rev["id"])
        assert rres["ok"], rres

        rows = {r["uid"]: dict(r) for r in p.conn.execute("SELECT * FROM units")}
        assert rows["r01:menu.open"]["target"] == "Άνοιξε"
        assert rows["r01:menu.open_copy"]["target"] == "Άνοιξε"
        assert rows["r01:menu.open_copy"]["copied_from"] == rows["r01:menu.open"]["id"]
        # Different context untouched
        assert rows["r01:status.open"]["target"] == "Ανοιχτό"
    finally:
        p.close()
