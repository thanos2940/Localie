"""Tests for duck-typed adapter hooks replacing hardcoded BG3/generic checks in core, markup, glossary, and web editor."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from localie import formats
from localie.adapters import bg3
from localie.adapters.bg3 import lslib
from localie.adapters.generic import GenericAdapter
from localie.core import build, db, gamefolder, glossary, langs, markup, project as proj_mod, prompts, tasks
from localie.core.project import Project
from localie.server import app as server
from localie.server import runner

from .fixtures import make_english_pak

EL = langs.get("el")


def _generic_adapter(tmp_path: Path, fmt_ids: list[str]) -> GenericAdapter:
    """Build a GenericAdapter whose PROTECTED pattern covers the given formats."""
    src = tmp_path / "source"
    src.mkdir(parents=True, exist_ok=True)
    manifest = {
        "version": 1,
        "title": "Test Game",
        "engine": {"id": "unknown", "name": "Test"},
        "game_dir": str(tmp_path),
        "source_lang": "en",
        "resources": [{"id": f"r{i:02d}", "path": f"f{i}.txt", "format": fid}
                      for i, fid in enumerate(fmt_ids, 1)],
    }
    (src / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return GenericAdapter({"name": "Test Game"}, tmp_path)


def _codes(src: str, tgt: str, adapter, kind: str = "dialogue", **kw) -> set[tuple[str, str]]:
    return {(i["level"], i["code"]) for i in markup.validate(src, tgt, adapter, EL, kind, **kw)}


def test_asterisks_only_warn_on_bg3_not_generic(tmp_path):
    generic = _generic_adapter(tmp_path, ["json"])
    src = "*ordinary text*"
    tgt = "συνηθισμένο κείμενο"
    assert ("warning", "asterisks") not in _codes(src, tgt, generic)
    assert ("warning", "asterisks") in _codes(src, tgt, bg3)
    assert ("warning", "asterisks") not in _codes(src, "*συνηθισμένο κείμενο*", bg3)


def test_generic_exempts_bbcode_and_renpy_italics_and_strips_empty_tags(tmp_path):
    generic = _generic_adapter(tmp_path, ["renpy", "json"])
    # Include BBCode pattern alongside Ren'Py braces so [i] and {i} are both tokenized as protected
    generic.PROTECTED = re.compile(generic.PROTECTED.pattern + "|" + formats.base.PH_BBCODE)

    # Foreign words inside [i]...[/i] and {i}...{/i} are exempted from untranslated/latin checks
    assert not _codes(
        "Does she belong to the [i]Nordiland worgata[/i] family?",
        "Ανήκει στην οικογένεια [i]Nordiland worgata[/i];",
        generic,
    )
    assert not _codes(
        "Does she belong to the {i}Nordiland worgata{/i} family?",
        "Ανήκει στην οικογένεια {i}Nordiland worgata{/i};",
        generic,
    )
    # Empty [i] [/i] and {i} {/i} tags in source may be dropped in translation without markup errors
    assert not _codes("[i] [/i]Leave.", "Φύγε.", generic)
    assert not _codes("{i} {/i}Leave.", "Φύγε.", generic)


def test_bg3_still_rejects_unbalanced_and_empty_lstag():
    src = 'Deal <LSTag Tooltip="X">fire</LSTag> damage.'
    assert ("error", "markup") in _codes(src, 'Προκαλεί </LSTag>φωτιά<LSTag Tooltip="X"> ζημιά.', bg3)
    assert ("error", "markup") in _codes(
        '<i><LSTag Tooltip="X">Fire</LSTag></i>',
        '<i><LSTag Tooltip="X">Φωτιά</i></LSTag>',
        bg3,
    )
    assert ("error", "markup") in _codes(src, 'Προκαλεί <LSTag Tooltip="X">   </LSTag> ζημιά.', bg3)


def test_glossary_keywords_bg3_vs_generic(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / "English.pak")
    p = Project.create("Hooks Test", "bg3", "Greek", "el", source_path=str(pak))
    try:
        p.import_source()
        res_bg3 = glossary.bootstrap(p.conn, min_freq=2, adapter=bg3)
        assert res_bg3["keywords"] >= 1
        bg3_terms = {r["term"] for r in p.conn.execute("SELECT term FROM glossary")}
        assert "Disadvantage" in bg3_terms

        generic = _generic_adapter(tmp_path / "gen", ["json"])
        res_gen = glossary.bootstrap(p.conn, min_freq=2, adapter=generic)
        assert res_gen["keywords"] == 0
        gen_terms = {r["term"]: r["note"] for r in p.conn.execute("SELECT term, note FROM glossary")}
        assert not any("tooltip" in (n or "") for n in gen_terms.values())

        rows = [{"id": 1, "term": "Hold", "translation": "Ακινητοποίηση", "type": "mechanic", "case_sensitive": 0}]
        line = 'Cast <LSTag Tooltip="X">Hold</LSTag> now.'
        bg3_hits = glossary.Matcher(rows, {"hold"}, adapter=bg3).find(line)
        assert bg3_hits and bg3_hits[0]["in_tag"] is True

        gen_hits = glossary.Matcher(rows, {"hold"}, adapter=generic).find(line)
        assert not any(h["in_tag"] for h in gen_hits)

        none_hits = glossary.Matcher(rows, {"hold"}).find(line)
        assert not any(h["in_tag"] for h in none_hits)
    finally:
        p.close()


def test_custom_adapter_hooks_work_without_core_edits(tmp_path):
    class _ParadoxAdapter:
        PROTECTED = re.compile(r"\$[A-Z0-9_]+\$")
        OPENERS = {}
        CLOSERS = {}

        def glossary_keywords(self, source: str) -> list[tuple[str, str, str]]:
            return [(m.group(1), m.group(1).title(), "mechanic")
                    for m in re.finditer(r"\[([A-Z][a-z]+)\]", source or "")]

        def validate_extra(self, source: str, target: str) -> list[dict]:
            if "$GOLD$" in source and "!" in target:
                return [markup.issue(markup.WARNING, "custom", "avoid exclamation next to $GOLD$")]
            return []

    adapter = _ParadoxAdapter()
    issues = markup.validate("Gain $GOLD$ now.", "Κέρδισε $GOLD$ τώρα!", adapter, EL)
    assert any(i["code"] == "custom" and i["level"] == markup.WARNING for i in issues)

    rows = [{"id": 1, "term": "Prestige", "translation": "Κύρος", "type": "mechanic", "case_sensitive": 0}]
    hits = glossary.Matcher(rows, {"prestige"}, adapter=adapter).find("Gain [Prestige] today.")
    assert hits and hits[0]["in_tag"] is True

    # _plain uses adapter.PROTECTED when provided and strips <tags> when adapter is None
    assert "GOLD" not in glossary._plain("Gain $GOLD$ now.", adapter)
    assert "GOLD" in glossary._plain("Gain $GOLD$ now.")
    assert "tag" not in glossary._plain("Hello <tag>world</tag>.")

    # bootstrap mines keywords from the custom adapter
    conn = db.connect(tmp_path / "custom.db")
    db.init(conn)
    try:
        with db.Tx(conn):
            conn.execute(
                "INSERT INTO units(uid, source, source_hash, kind, status) VALUES (?,?,?,?,?)",
                ("u1", "Gain [Prestige] from victory.", "h1", "rules", "new"),
            )
        res = glossary.bootstrap(conn, min_freq=2, adapter=adapter)
        assert res["keywords"] == 1
        terms = {r["term"] for r in conn.execute("SELECT term FROM glossary")}
        assert "Prestige" in terms
    finally:
        conn.close()


def _call_api(method: str, path: str, headers: dict | None = None) -> tuple[int, bytes]:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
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
    response_done = asyncio.Event()

    async def receive():
        nonlocal done
        if done:
            await response_done.wait()
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            response_done.set()

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}


def _make_bg3_project(tmp_path: Path, monkeypatch) -> proj_mod.Project:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    pak = make_english_pak(tmp_path / "English.pak")
    p = proj_mod.Project.create("BG3 Hooks Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    return p


def _make_generic_project(tmp_path: Path, monkeypatch, extra_paradox: bool = False) -> tuple[proj_mod.Project, Path]:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text(
        json.dumps({
            "ui_welcome": "Welcome {0}, you have %s gold left.",
            "hero_desc": "A brave hero from Starfall Citadel fights in the arena.",
            "hero_name": "Starfall Citadel",
            "hero_line": "Do you know Starfall Citadel? I was born there!",
        }),
        encoding="utf-8",
    )
    resources = [{
        "path": "strings.json",
        "format": "json",
        "language": "en",
        "install": "replace",
        "strings": 4,
    }]
    if extra_paradox:
        (game_dir / "events_l_english.yml").write_text(
            'l_english:\n EVT_HELLO:0 "Greetings $KEY$ of the realm!"\n',
            encoding="utf-8",
        )
        resources.append({
            "path": "events_l_english.yml",
            "format": "paradox_yml",
            "language": "en",
            "install": "replace",
            "strings": 1,
        })

    res = gamefolder.create_project(
        name="Generic Hooks Test",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=resources,
        title="Generic Hooks Test",
        engine={"id": "unknown", "name": "Unknown"},
    )
    return proj_mod.Project(projects_dir / res["slug"]), game_dir


def test_core_modules_have_no_game_checks_or_bg3_imports():
    root = Path(__file__).resolve().parent.parent / "localie" / "core"
    for name in ("tasks.py", "prompts.py", "build.py"):
        src = (root / name).read_text(encoding="utf-8")
        assert "bg3" not in src.lower(), f"found 'bg3' in core/{name}"
        assert "generic" not in src.lower(), f"found 'generic' in core/{name}"
        assert "adapters.bg3" not in src, f"found 'adapters.bg3' import in core/{name}"


def test_core_kind_notes_are_game_neutral():
    joined = "\n".join(tasks.KIND_NOTES.values())
    for forbidden in ("<LSTag>", "Dungeon Master", "D&D", "N.f|"):
        assert forbidden not in joined


def test_bg3_briefs_context_and_prompts_preserve_bg3_rules(tmp_path, monkeypatch):
    p = _make_bg3_project(tmp_path, monkeypatch)
    try:
        p.conn.execute("UPDATE units SET context='whispering softly', speaker='Shadowheart' WHERE uid='h0001'")
        p.conn.commit()
        glossary.bootstrap(p.conn, min_freq=2)

        # Claim all kinds in translate batches and verify BG3 hooks
        t_info = tasks.claim(p, kind="translate", agent="test", max_units=50)
        t_folder = Path(t_info["path"])
        t_brief = (t_folder / tasks.BRIEF).read_text(encoding="utf-8")
        t_ctx = json.loads((t_folder / tasks.CONTEXT).read_text(encoding="utf-8"))
        t_man = json.loads((t_folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        t_sources = {int(k): v for k, v in t_man["sources"].items()}
        t_items = sorted(t_sources)
        t_prompt = prompts.translate_prompt(p, t_ctx, t_items, t_sources)

        assert "<LSTag …>" in t_brief
        assert "N.f|" in t_brief
        assert "N.f|" in t_prompt
        assert t_ctx["note_label"] == "stage note"

        # Verify stage note in work file & review prompt
        p.conn.execute("UPDATE units SET status='translated', target='Δοκιμαστική μετάφραση.' WHERE uid='h0001'")
        p.conn.commit()
        r_info = tasks.claim(p, kind="review", agent="test", max_units=10)
        r_folder = Path(r_info["path"])
        r_work = (r_folder / tasks.WORK).read_text(encoding="utf-8")
        r_ctx = json.loads((r_folder / tasks.CONTEXT).read_text(encoding="utf-8"))
        r_man = json.loads((r_folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        r_sources = {int(k): v for k, v in r_man["sources"].items()}
        r_items = sorted(r_sources)
        r_prompt = prompts.review_prompt(p, r_ctx, r_items, r_sources, {n: "Δοκιμαστική μετάφραση." for n in r_items}, {})

        assert "(stage note: whispering softly)" in r_work
        assert "stage note: whispering softly" in r_prompt

        # Glossary brief and prompt keep D&D wording for BG3
        g_info = tasks.claim(p, kind="glossary", agent="test", max_units=20)
        g_folder = Path(g_info["path"])
        g_brief = (g_folder / tasks.BRIEF).read_text(encoding="utf-8")
        g_man = json.loads((g_folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        g_rows = [
            p.conn.execute("SELECT * FROM glossary WHERE id=?", (gid,)).fetchone()
            for _, gid in sorted((int(k), v) for k, v in g_man["items"].items())
        ]
        g_prompt = prompts.glossary_prompt(p, g_rows, list(range(1, len(g_rows) + 1)))

        assert "D&D/game mechanics" in g_brief
        assert "D&D/game rules" in g_prompt

        # BG3 KIND_NOTES are used for narration and rules
        nar_prompt = prompts.translate_prompt(p, {"kinds": ["narration", "rules"]}, [1, 2], {1: "*You wait.*", 2: "Roll [1]."})
        assert "Dungeon Master voice" in nar_prompt
        assert "<LSTag>" in nar_prompt
    finally:
        p.close()


def test_generic_briefs_and_prompts_have_no_bg3_or_dnd_text(tmp_path, monkeypatch):
    p, _ = _make_generic_project(tmp_path, monkeypatch)
    try:
        p.conn.execute("UPDATE units SET context='main menu greeting' WHERE uid LIKE '%ui_welcome'")
        p.conn.commit()
        glossary.bootstrap(p.conn, min_freq=2)

        t_info = tasks.claim(p, kind="translate", agent="test", max_units=50)
        t_folder = Path(t_info["path"])
        t_brief = (t_folder / tasks.BRIEF).read_text(encoding="utf-8")
        t_ctx = json.loads((t_folder / tasks.CONTEXT).read_text(encoding="utf-8"))
        t_work = (t_folder / tasks.WORK).read_text(encoding="utf-8")
        t_man = json.loads((t_folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        t_sources = {int(k): v for k, v in t_man["sources"].items()}
        t_items = sorted(t_sources)
        t_prompt = prompts.translate_prompt(p, t_ctx, t_items, t_sources)

        for text in (t_brief, t_prompt):
            for forbidden in ("D&D", "<LSTag>", "Dungeon Master", "N.f|"):
                assert forbidden not in text

        assert t_ctx["note_label"].startswith("context")
        assert "stage note" not in t_work
        if "main menu greeting" in t_work:
            assert "(context: main menu greeting)" in t_work

        # Missing note_label in ctx defaults to 'context', not 'stage note'
        block = prompts._line_block({"notes": ["file comment"]}, [1], {1: "Hello"})
        assert any("#   context: file comment" in line for line in block)
        assert not any("stage note" in line for line in block)

        # Glossary brief and prompt use neutral wording
        g_info = tasks.claim(p, kind="glossary", agent="test", max_units=20)
        assert g_info is not None
        g_folder = Path(g_info["path"])
        g_brief = (g_folder / tasks.BRIEF).read_text(encoding="utf-8")
        g_man = json.loads((g_folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        g_rows = [
            p.conn.execute("SELECT * FROM glossary WHERE id=?", (gid,)).fetchone()
            for _, gid in sorted((int(k), v) for k, v in g_man["items"].items())
        ]
        g_prompt = prompts.glossary_prompt(p, g_rows, list(range(1, len(g_rows) + 1)))

        for text in (g_brief, g_prompt):
            assert "D&D" not in text
        assert "game mechanics" in g_brief
        assert "game rules" in g_prompt
    finally:
        p.close()


def test_build_calls_verify_build_when_present_and_skips_when_absent(tmp_path, monkeypatch):
    # 1. BG3 adapter has verify_build -> build() calls it
    p_bg3 = _make_bg3_project(tmp_path / "bg3", monkeypatch)
    try:
        called = []

        def fake_verify(out_path):
            called.append(Path(out_path))
            return {"lslib_files": 7}

        monkeypatch.setattr(bg3, "verify_build", fake_verify)
        rep = build.build(p_bg3, fallback="source", verify_lslib=True)
        assert len(called) == 1
        assert rep["lslib_files"] == 7

        # verify_lslib=False skips verify_build
        called.clear()
        rep2 = build.build(p_bg3, fallback="source", verify_lslib=False)
        assert called == []
        assert "lslib_files" not in rep2
    finally:
        p_bg3.close()

    # 2. GenericAdapter has no verify_build -> skips cleanly
    p_gen, _ = _make_generic_project(tmp_path / "gen", monkeypatch)
    try:
        assert not hasattr(p_gen.adapter, "verify_build")
        rep = build.build(p_gen, fallback="source", verify_lslib=True)
        assert rep["verified"]
        assert "lslib_files" not in rep
        assert "verify_error" not in rep
    finally:
        p_gen.close()


def test_bg3_verify_build_handles_lslib_availability_and_errors(monkeypatch, tmp_path):
    dummy = tmp_path / "English.pak"
    dummy.write_bytes(b"")

    monkeypatch.setattr(lslib, "available", lambda: False)
    assert bg3.verify_build(dummy) == {}

    monkeypatch.setattr(lslib, "available", lambda: True)
    monkeypatch.setattr(lslib, "list_package", lambda path: [("a", 1), ("b", 2), ("c", 3)])
    assert bg3.verify_build(dummy) == {"lslib_files": 3}

    def boom(path):
        raise RuntimeError("divine failed")

    monkeypatch.setattr(lslib, "list_package", boom)
    assert bg3.verify_build(dummy) == {"lslib_error": "divine failed"}


def test_build_install_and_restore_delegate_to_adapter_hooks(tmp_path, monkeypatch):
    p_gen, game_dir = _make_generic_project(tmp_path, monkeypatch)
    try:
        calls = []
        monkeypatch.setattr(
            p_gen.adapter,
            "install",
            lambda proj, built, gdir: calls.append(("install", built, gdir)) or {"delegated": "install"},
        )
        monkeypatch.setattr(
            p_gen.adapter,
            "restore",
            lambda proj, gdir, name: calls.append(("restore", gdir, name)) or {"delegated": "restore"},
        )
        assert build.install(p_gen, "built.json", str(game_dir)) == {"delegated": "install"}
        assert build.restore(p_gen, str(game_dir), "strings.json") == {"delegated": "restore"}
        assert calls == [
            ("install", "built.json", str(game_dir)),
            ("restore", str(game_dir), "strings.json"),
        ]
    finally:
        p_gen.close()


def test_api_returns_highlight_and_js_rich_highlights_bg3_and_generic_tokens(tmp_path, monkeypatch):
    p_gen, _ = _make_generic_project(tmp_path / "gen", monkeypatch, extra_paradox=True)
    try:
        status, body = _call_api("GET", f"/api/p/{p_gen.slug}", AUTH)
        assert status == 200
        gen_info = json.loads(body)
        gen_hl = gen_info["highlight"]
        assert isinstance(gen_hl, str) and gen_hl == p_gen.adapter.HIGHLIGHT
    finally:
        p_gen.close()

    p_bg3 = _make_bg3_project(tmp_path / "bg3", monkeypatch)
    try:
        status, body = _call_api("GET", f"/api/p/{p_bg3.slug}", AUTH)
        assert status == 200
        bg3_info = json.loads(body)
        bg3_hl = bg3_info["highlight"]
        assert isinstance(bg3_hl, str) and bg3_hl == bg3.HIGHLIGHT
    finally:
        p_bg3.close()

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    # Validate every format HIGHLIGHT pattern + core.js rich() behavior in Node.js
    all_patterns = {"bg3": bg3.HIGHLIGHT}
    for fid in formats.FORMATS:
        all_patterns[fid] = formats.protected_pattern([fid]).pattern

    core_js = (Path(__file__).resolve().parent.parent / "localie" / "server" / "static" / "js" / "core.js").as_uri()
    script = f"""
// Minimal DOM stub for core.js import
const makeNode = (tag, kids = []) => ({{
  tag, attrs: {{}}, className: '', style: {{}}, kids,
  setAttribute(k, v) {{ this.attrs[k] = v; }},
  append(...items) {{ this.kids.push(...items); }},
  addEventListener() {{}},
}});
globalThis.Node = class {{}};
globalThis.document = {{
  querySelector: () => null,
  createElement: (tag) => makeNode(tag),
  createTextNode: (t) => String(t),
  createDocumentFragment: () => makeNode('#frag'),
}};
globalThis.localStorage = {{ getItem: () => null, setItem() {{}} }};

const {{ rich, state }} = await import({json.dumps(core_js)});

const payload = JSON.parse(process.argv[1]);

// 1. Every format pattern compiles in JS RegExp without syntax error or zero-length matches
for (const [name, pat] of Object.entries(payload.all_patterns)) {{
  const rx = new RegExp(pat, 'g');
  for (const s of ['', 'Plain text', '{{0}} %s $KEY$ [1] <LSTag Tooltip="X">word</LSTag>']) {{
    for (const m of s.matchAll(rx)) {{
      if (m[0].length === 0) throw new Error('Zero-length match for ' + name);
    }}
  }}
}}

const tokensOf = (frag) => frag.kids.filter((k) => typeof k === 'object' && k.className === 'tok').map((k) => k.kids.join(''));

// 2. Generic project highlights {{0}}, %s, $KEY$
state.info = {{ highlight: payload.gen_hl }};
const genToks = tokensOf(rich('Hello {{0}}, you have %s gold and $KEY$!'));
for (const expected of ['{{0}}', '%s', '$KEY$']) {{
  if (!genToks.includes(expected)) throw new Error('Missing generic token ' + expected + ' in ' + JSON.stringify(genToks));
}}

// 3. BG3 project highlights <LSTag> and [1]
state.info = {{ highlight: payload.bg3_hl }};
const bg3Toks = tokensOf(rich('Deals [1] damage with <LSTag Tooltip="Disadvantage">Disadvantage</LSTag>.'));
for (const expected of ['[1]', '<LSTag Tooltip="Disadvantage">', '</LSTag>']) {{
  if (!bg3Toks.includes(expected)) throw new Error('Missing BG3 token ' + expected + ' in ' + JSON.stringify(bg3Toks));
}}

// 4. Invalid regex falls back safely without throwing
state.info = {{ highlight: '[unclosed' }};
const fbToks = tokensOf(rich('Safe [1] fallback'));
if (!fbToks.includes('[1]')) throw new Error('Fallback regex did not match [1]');

console.log('JS_OK');
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", script, json.dumps({"all_patterns": all_patterns, "gen_hl": gen_hl, "bg3_hl": bg3_hl})],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "JS_OK" in proc.stdout
