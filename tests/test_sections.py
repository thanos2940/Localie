"""Parts of a project's text can be switched off; editor-only label lists are switched off by themselves."""
from __future__ import annotations

import json

import pytest

from localie import archives
from localie.core import gamefolder, sections
from localie.core.project import Project
from localie.scan import scanner

from .test_gamefolder import STORY, asset_text
from .test_uetext import write_container

PRESETS = [f"Preset {name}" for name in ("Accra", "Athens", "Berlin", "Cairo", "Dakar", "Lima", "Oslo", "Rome")] + \
          [f"Cloud Layer {i}" for i in range(30)]
MENU = ["New Game", "Load Game", "Options", "Quit", "Brightness", "Controls"] + [f"Slot {i}" for i in range(30)]


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    root = tmp_path / "game"
    paks = root / "MyGame" / "Content" / "Paks"
    archives.write_patch_pak(paks / "MyGame-Windows.pak", {"MyGame/Config/DefaultGame.ini": b"[x]\n"}, version=11)

    def package(texts, start):
        return b"\x07" * 16 + b"".join(asset_text(3, f"{start + i:032X}", t) for i, t in enumerate(texts))

    write_container(paks / "MyGame-Windows.utoc", [(1, package(STORY, 1)), (1, package(PRESETS, 1000)), (1, package(MENU, 2000))])
    # the directory index is not written by the test helper: sections are named package0, package1, package2
    rep = scanner.scan(root, "en", "el")
    chosen = [r for r in rep.resources if r.selected]
    res = gamefolder.create_project("Parts", "Greek", "el", str(root), [r.__dict__ | {"id": r.id} for r in chosen],
                                    rep.title, rep.engine)
    p = Project(tmp_path / "projects" / res["slug"])
    yield p
    p.close()


def by_total(project):
    return {s["total"]: s for s in sections.listing(project)}


def test_sections_are_listed_with_counts_and_a_sample(project):
    found = by_total(project)
    assert set(found) == {len(STORY), len(PRESETS), len(MENU)}
    story = found[len(STORY)]
    assert story["sentences"] == len(STORY) and story["sample"][0] == STORY[0] and not story["suggest_skip"]
    assert found[len(PRESETS)]["sentences"] == 0 and found[len(PRESETS)]["suggest_skip"]


def test_switching_a_section_off_and_on(project):
    presets = by_total(project)[len(PRESETS)]
    assert sections.set_skipped(project, [presets["id"]], True) == len(PRESETS)
    after = by_total(project)[len(PRESETS)]
    assert after["skipped"] == len(PRESETS) and after["todo"] == 0
    left = project.conn.execute("SELECT count(*) FROM units WHERE status='new'").fetchone()[0]
    assert left == len(STORY) + len(MENU)
    assert sections.set_skipped(project, [presets["id"]], False) == len(PRESETS)
    assert by_total(project)[len(PRESETS)]["todo"] == len(PRESETS)


def test_translated_strings_are_not_touched(project):
    story = by_total(project)[len(STORY)]
    project.conn.execute("UPDATE units SET target='Πού είμαι;', status='translated' WHERE source=?", (STORY[0],))
    assert sections.set_skipped(project, [story["id"]], True) == len(STORY) - 1
    assert project.conn.execute("SELECT status FROM units WHERE source=?", (STORY[0],)).fetchone()[0] == "translated"


def test_label_lists_are_switched_off_when_a_project_is_made(project):
    out = sections.skip_suggested(project)
    assert out["strings"] == len(PRESETS) and len(out["sections"]) == 1
    assert sections.skip_suggested(project) == {"sections": [], "strings": 0}        # nothing left to do
    assert by_total(project)[len(MENU)]["todo"] == len(MENU), "a menu is labels too, but a player reads it"


def test_a_section_named_like_something_shown_is_never_suggested(project, monkeypatch):
    monkeypatch.setattr(sections, "_title", lambda p, s: "UMG_PauseMenu")
    assert not any(s["suggest_skip"] for s in sections.listing(project))


def test_the_api_lists_and_switches(project, monkeypatch):
    from localie.server import app as server

    from .test_server_guard import GOOD, TOKEN, call

    monkeypatch.setattr(server, "PROJECTS_DIR", project.folder.parent)
    status, body = call("GET", f"/api/p/{project.slug}/sections", {**GOOD, **TOKEN})
    listed = json.loads(body)["sections"]
    assert status == 200 and len(listed) == 3
    target = next(s for s in listed if s["total"] == len(PRESETS))
    status, body = call("POST", f"/api/p/{project.slug}/sections", {**GOOD, **TOKEN, "Content-Type": "application/json"},
                        json.dumps({"ids": [target["id"]], "skip": True}).encode())
    assert status == 200 and json.loads(body) == {"changed": len(PRESETS)}


def test_sections_uses_shared_prose_helper_without_local_duplicate():
    from localie.core import langs

    assert not hasattr(sections, "_is_sentence")
    assert sections.is_prose is langs.is_prose


def test_cjk_asset_section_counts_sentences_and_is_not_suggested_for_skip(tmp_path, monkeypatch):
    from localie.formats import uetext

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    cjk_story = [f"第{i}章の物語がここから始まる。" for i in range(1, 36)]
    texts = (
        [{"ns": "", "key": f"{i:032X}", "text": line, "file": "Chapter01"} for i, line in enumerate(cjk_story, 1)]
        + [{"ns": "", "key": f"{1000 + i:032X}", "text": label, "file": "EditorPresets"} for i, label in enumerate(PRESETS, 1)]
    )
    src = tmp_path / "project_source"
    (src / "originals").mkdir(parents=True)
    (src / "originals" / "Game.uetext").write_bytes(uetext.dump(texts, culture="ja"))
    manifest = {
        "title": "CJKParts",
        "resources": [{
            "id": "r01",
            "path": "MyGame/Content/Localization/Game/ja/Game.locres",
            "format": "uetext",
            "original": "originals/Game.uetext",
            "options": {},
        }],
    }
    (src / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    p = Project.create("CJKParts", "generic", "Greek", "el", source_path=str(src / "manifest.json"))
    try:
        p.import_source()
        found = by_total(p)
        assert len(cjk_story) in found and len(PRESETS) in found
        cjk_sec = found[len(cjk_story)]
        assert cjk_sec["sentences"] == len(cjk_story)
        assert not cjk_sec["suggest_skip"]
        presets_sec = found[len(PRESETS)]
        assert presets_sec["sentences"] == 0
        assert presets_sec["suggest_skip"]
    finally:
        p.close()


def test_empty_grp_and_colonless_uid_section_mapping_and_sample_order(project):
    long_text = "A" * 120
    with project.conn:
        # Mix NULL grp and empty-string grp under the same file resource prefix, with out-of-order ord/NULL ord
        project.conn.executemany(
            "INSERT INTO units(uid, source, source_hash, kind, grp, ord, status) VALUES (?,?,?,?,?,?,?)",
            [
                ("r99:k1", "Third by ord", "h1", "name", None, 20, "new"),
                ("r99:k2", long_text, "h2", "name", "", None, "new"),
                ("r99:k3", "Second by ord", "h3", "name", "", 5, "new"),
                ("r99:k4", "Fourth by ord", "h4", "name", None, 30, "new"),
                ("r99:k5", "Fifth by ord", "h5", "name", "", 40, "new"),
                # Colonless uids with NULL/empty grp map to file:<uid>
                ("bare_one", "Bare label 1", "hb1", "name", None, 1, "new"),
            ],
        )
        # Add 4 more rows sharing a colonless section? Since uid is UNIQUE, test colonless SQL expression directly
    expr_val = project.conn.execute(
        f"SELECT ({sections.db.SECTION_KEY_EXPR}) FROM units WHERE uid='bare_one'"
    ).fetchone()[0]
    assert expr_val == "file:bare_one"
    assert expr_val == sections._section_of({"grp": None, "uid": "bare_one"})
    assert expr_val == sections._section_of({"grp": "", "uid": "bare_one"})

    listed = {s["id"]: s for s in sections.listing(project)}
    assert "file:r99" in listed
    r99 = listed["file:r99"]
    assert r99["total"] == 5
    # NULL ord sorts first, then ord=5, then ord=20; sample strings are truncated to 90 chars
    assert r99["sample"] == [long_text[:90], "Second by ord", "Third by ord"]

    # Toggling file:r99 updates both NULL and "" grp rows; toggling file:bare_one updates the colonless uid row
    assert sections.set_skipped(project, ["file:r99", "file:bare_one"], True) == 6
    statuses = {
        r["uid"]: r["status"]
        for r in project.conn.execute("SELECT uid, status FROM units WHERE uid LIKE 'r99:%' OR uid='bare_one'")
    }
    assert all(st == "skip" for st in statuses.values())
    assert sections.set_skipped(project, ["file:r99", "file:bare_one"], False) == 6


def test_set_skipped_chunks_transactions_for_named_and_file_sections(project):
    named_rows = [(f"bulk_g:{i}", f"Label {i}", f"hg{i}", "name", "BulkNamedGrp", i, "new") for i in range(1250)]
    file_rows = [
        (f"r88:{i}", f"Loose {i}", f"hf{i}", "name", "" if i % 2 else None, i, "new")
        for i in range(1100)
    ]
    with sections.db.Tx(project.conn):
        project.conn.executemany(
            "INSERT INTO units(uid, source, source_hash, kind, grp, ord, status) VALUES (?,?,?,?,?,?,?)",
            named_rows + file_rows,
        )

    tx_begins = 0
    tx_commits = 0

    def trace(sql: str) -> None:
        nonlocal tx_begins, tx_commits
        upper = sql.strip().upper()
        if upper == "BEGIN IMMEDIATE":
            tx_begins += 1
        elif upper == "COMMIT":
            tx_commits += 1

    project.conn.set_trace_callback(trace)
    try:
        changed = sections.set_skipped(project, ["BulkNamedGrp", "file:r88"], True)
    finally:
        project.conn.set_trace_callback(None)

    assert changed == 2350
    assert tx_begins == 3  # ceil(2350 / 1000)
    assert tx_commits == 3

    listed = {s["id"]: s for s in sections.listing(project)}
    assert listed["BulkNamedGrp"]["skipped"] == 1250 and listed["BulkNamedGrp"]["todo"] == 0
    assert listed["file:r88"]["skipped"] == 1100 and listed["file:r88"]["todo"] == 0

    assert sections.set_skipped(project, ["BulkNamedGrp", "file:r88"], False) == 2350
    listed_after = {s["id"]: s for s in sections.listing(project)}
    assert listed_after["BulkNamedGrp"]["todo"] == 1250 and listed_after["file:r88"]["todo"] == 1100


def test_set_skipped_respects_concurrent_claim_between_chunks(project, monkeypatch):
    presets = by_total(project)[len(PRESETS)]
    sec_id = presets["id"]
    rows = project.conn.execute(
        f"SELECT id FROM units WHERE ({sections.db.SECTION_KEY_EXPR}) = ? ORDER BY id",
        (sec_id,),
    ).fetchall()
    raced_ids = [r["id"] for r in rows[12:15]]

    monkeypatch.setattr(sections, "SET_SKIPPED_BATCH", 10)
    real_tx = sections.db.Tx
    tx_calls = 0

    class RacingTx(real_tx):
        def __exit__(self, exc_type, *args):
            nonlocal tx_calls
            res = super().__exit__(exc_type, *args)
            tx_calls += 1
            if tx_calls == 1:
                # Simulate another worker claiming 3 rows before the second chunk commits
                ph = ",".join("?" * len(raced_ids))
                self.conn.execute(
                    f"UPDATE units SET status='claimed', task_id='worker-1' WHERE id IN ({ph})",
                    raced_ids,
                )
            return res

    monkeypatch.setattr(sections.db, "Tx", RacingTx)
    changed = sections.set_skipped(project, [sec_id], True)
    assert changed == len(PRESETS) - len(raced_ids)
    claimed = project.conn.execute(
        f"SELECT status, task_id FROM units WHERE id IN ({','.join('?' * len(raced_ids))})",
        raced_ids,
    ).fetchall()
    assert [(r["status"], r["task_id"]) for r in claimed] == [("claimed", "worker-1")] * len(raced_ids)


def test_listing_cache_invalidation_across_toggles_sql_and_reimport(tmp_path, monkeypatch):
    from localie.core.project import clear_caches
    from localie.formats import uetext

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    src = tmp_path / "src"
    (src / "originals").mkdir(parents=True)
    initial_texts = (
        [{"ns": "", "key": f"{i:032X}", "text": label, "file": "LabelsA"} for i, label in enumerate(PRESETS, 1)]
        + [{"ns": "", "key": f"{1000 + i:032X}", "text": line, "file": "StoryB"} for i, line in enumerate(STORY, 1)]
    )
    (src / "originals" / "Game.uetext").write_bytes(uetext.dump(initial_texts, culture="en"))
    manifest = {
        "title": "CacheTest",
        "resources": [{
            "id": "r01",
            "path": "MyGame/Content/Localization/Game/en/Game.locres",
            "format": "uetext",
            "original": "originals/Game.uetext",
            "options": {},
        }],
    }
    (src / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    p = Project.create("CacheTest", "generic", "Greek", "el", source_path=str(src / "manifest.json"))
    try:
        p.import_source()
        stream_calls = 0
        orig_stream = sections._stream_section_metrics

        def counted_stream(*args, **kwargs):
            nonlocal stream_calls
            stream_calls += 1
            return orig_stream(*args, **kwargs)

        monkeypatch.setattr(sections, "_stream_section_metrics", counted_stream)

        # 1. Cold call streams once and populates both caches
        first = {s["id"]: s for s in sections.listing(p)}
        assert stream_calls == 1
        assert first["r01:LabelsA"]["sentences"] == 0 and first["r01:LabelsA"]["suggest_skip"]

        # 2. Repeated call hits full listing cache (no streaming)
        second = {s["id"]: s for s in sections.listing(p)}
        assert stream_calls == 1
        assert second == first

        # 3. Toggle updates counts via covering index while reusing cached source metrics
        assert sections.set_skipped(p, ["r01:LabelsA"], True) == len(PRESETS)
        after_toggle = {s["id"]: s for s in sections.listing(p)}
        assert stream_calls == 1
        assert after_toggle["r01:LabelsA"]["skipped"] == len(PRESETS)
        assert after_toggle["r01:LabelsA"]["todo"] == 0

        # 4. Direct SQL status update invalidates _db_version() cache immediately
        cur = p.conn.execute(
            "UPDATE units SET status='translated', target='Μετάφραση' "
            "WHERE id = (SELECT id FROM units WHERE grp='r01:StoryB' ORDER BY id LIMIT 1)"
        )
        assert cur.rowcount == 1
        after_sql = {s["id"]: s for s in sections.listing(p)}
        assert after_sql["r01:StoryB"]["todo"] == len(STORY) - 1
        assert stream_calls == 1

        # 5. clear_caches() evicts both listing and source metrics caches
        clear_caches(p.folder)
        sections.listing(p)
        assert stream_calls == 2

        # 6. Re-import invalidates both caches so updated source text is reflected
        updated_texts = (
            [
                {"ns": "", "key": f"{i:032X}", "text": f"This is now a real narrative sentence number {i}.", "file": "LabelsA"}
                for i in range(1, len(PRESETS) + 1)
            ]
            + [{"ns": "", "key": f"{1000 + i:032X}", "text": line, "file": "StoryB"} for i, line in enumerate(STORY, 1)]
        )
        (src / "originals" / "Game.uetext").write_bytes(uetext.dump(updated_texts, culture="en"))
        p.import_source()
        after_reimport = {s["id"]: s for s in sections.listing(p)}
        assert stream_calls == 3
        assert after_reimport["r01:LabelsA"]["sentences"] == len(PRESETS)
        assert not after_reimport["r01:LabelsA"]["suggest_skip"]
    finally:
        p.close()

