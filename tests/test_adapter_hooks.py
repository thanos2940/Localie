"""Adapter hook isolation: non-BG3 markup rules, italic exemptions, and glossary keyword hooks."""
from __future__ import annotations

import json
import re
from pathlib import Path

from localie import formats
from localie.adapters import bg3
from localie.adapters.generic import GenericAdapter
from localie.core import db, glossary, langs, markup
from localie.core.project import Project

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
