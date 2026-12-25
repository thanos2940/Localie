"""Tests for format-delegated markup QA validation and translatable text extraction hooks."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from localie import formats
from localie.adapters import bg3
from localie.adapters.generic import GenericAdapter
from localie.core import langs, markup

EL = langs.get("el")
RU = langs.get("ru")
JA = langs.get("ja")

PRINTF_FORMATS = (
    "unitytext",
    "mo",
    "vdf",
    "po",
    "xml_table",
    "csv",
    "ini",
    "yaml",
    "json",
)
UNREAL_FORMATS = ("locres", "uetext", "uedatatable")


def _make_adapter(tmp_path: Path, format_ids: list[str] | tuple[str, ...]) -> GenericAdapter:
    proj = tmp_path / ("proj_" + "_".join(format_ids))
    src_dir = proj / "source"
    src_dir.mkdir(parents=True, exist_ok=True)
    resources = [
        {
            "id": f"r{i:02d}",
            "path": f"file_{i}.dat",
            "format": fid,
            "original": f"originals/r{i:02d}.dat",
        }
        for i, fid in enumerate(format_ids, 1)
    ]
    manifest = {
        "version": 1,
        "title": "Hook Test",
        "engine": {"id": "test", "name": "Test"},
        "game_dir": str(proj),
        "source_lang": "en",
        "resources": resources,
    }
    (src_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return GenericAdapter({"name": "Hook Test"}, proj)


def _error_codes(issues: list[dict]) -> set[str]:
    return {i["code"] for i in issues if i["level"] == markup.ERROR}


# ---- Printf semantic validation across all 9 PH_PRINTF formats -----------------------------------

@pytest.mark.parametrize("fid", PRINTF_FORMATS)
def test_printf_unindexed_swap_blocked(tmp_path, fid):
    adapter = _make_adapter(tmp_path, [fid])
    issues = markup.validate("%s dealt %d damage", "%d урона нанес %s", adapter, RU)
    assert "markup" in _error_codes(issues)
    assert any("mismatch" in i["msg"].lower() for i in issues if i["code"] == "markup")


@pytest.mark.parametrize("fid", PRINTF_FORMATS)
def test_printf_posix_positional_reordering_passes_ru_and_ja(tmp_path, fid):
    adapter = _make_adapter(tmp_path, [fid])
    issues_ru = markup.validate("%s dealt %d damage", "%2$d урона нанес %1$s", adapter, RU)
    assert "markup" not in _error_codes(issues_ru), issues_ru
    assert not markup.has_errors(issues_ru), issues_ru

    issues_ja = markup.validate("%s dealt %d damage", "%2$dのダメージを%1$sが与えた", adapter, JA)
    assert "markup" not in _error_codes(issues_ja), issues_ja
    assert not markup.has_errors(issues_ja), issues_ja


@pytest.mark.parametrize("fid", PRINTF_FORMATS)
def test_printf_mixed_positional_and_unindexed_blocked(tmp_path, fid):
    adapter = _make_adapter(tmp_path, [fid])
    issues = markup.validate("%s dealt %d damage", "%2$d урона нанес %s", adapter, RU)
    assert "markup" in _error_codes(issues)


@pytest.mark.parametrize("fid", PRINTF_FORMATS)
def test_printf_literal_percent_ignored_for_slots(tmp_path, fid):
    adapter = _make_adapter(tmp_path, [fid])
    # %% does not shift slot index of %s -> %1$s
    issues = markup.validate("100%% bonus for %s (%d pts)", "%2$d очков для %1$s (100%% бонус)", adapter, RU)
    assert not markup.has_errors(issues), issues

    # Dropping literal %% is still caught by core literal multiset check
    broken = markup.validate("100%% bonus for %s", "100% бонус для %s", adapter, RU)
    assert "markup" in _error_codes(broken)


@pytest.mark.parametrize("fid", (*PRINTF_FORMATS, "renpy"))
def test_named_printf_placeholders_protected(tmp_path, fid):
    adapter = _make_adapter(tmp_path, [fid])
    # Preserved named placeholder passes
    ok = markup.validate("Hello %(name)s!", "Γεια %(name)s!", adapter, EL)
    assert not markup.has_errors(ok), ok

    # Formatted named placeholder passes
    ok_fmt = markup.validate("Rate: %(ratio).2f", "Ποσοστό: %(ratio).2f", adapter, EL)
    assert not markup.has_errors(ok_fmt), ok_fmt

    # Reordered named placeholders pass
    ok_reorder = markup.validate("%(name)s scored %(ratio).2f", "Ποσοστό %(ratio).2f για %(name)s", adapter, EL)
    assert not markup.has_errors(ok_reorder), ok_reorder

    # Dropped named placeholder fails
    dropped = markup.validate("Hello %(name)s!", "Γεια σου!", adapter, EL)
    assert "markup" in _error_codes(dropped)

    # Translated named placeholder key fails
    translated_key = markup.validate("Hello %(name)s!", "Γεια %(όνομα)s!", adapter, EL)
    assert "markup" in _error_codes(translated_key)

    # Wrong ASCII key fails
    wrong_key = markup.validate("Hello %(name)s!", "Γεια %(user)s!", adapter, EL)
    assert "markup" in _error_codes(wrong_key)

    # Conversion type mismatch fails
    wrong_type = markup.validate("Rate: %(ratio).2f", "Ποσοστό: %(ratio)s", adapter, EL)
    assert "markup" in _error_codes(wrong_type)


def test_printf_positional_wrong_type_and_out_of_range(tmp_path):
    adapter = _make_adapter(tmp_path, ["po"])
    assert "markup" in _error_codes(markup.validate("%s dealt %d damage", "%1$d урона нанес %2$s", adapter, RU))
    assert "markup" in _error_codes(markup.validate("%s dealt %d damage", "%3$d урона нанес %1$s", adapter, RU))
    assert "markup" in _error_codes(markup.validate("%s dealt %d damage", "%0$s %2$d урона", adapter, RU))


def test_printf_prose_percent_not_matched(tmp_path):
    adapter = _make_adapter(tmp_path, ["json"])
    issues = markup.validate("100% safe and 50% discount", "100% ασφαλές και 50% έκπτωση", adapter, EL)
    assert not markup.has_errors(issues), issues


# ---- Unreal Engine plural / gender / func expressions across all 3 Unreal formats ---------------

@pytest.mark.parametrize("fid", UNREAL_FORMATS)
def test_unreal_plural_greek_and_russian_pass(tmp_path, fid):
    adapter = _make_adapter(tmp_path, [fid])
    src = "Found {Num} {Num}|plural(one=cat,other=cats)."

    tgt_el = "Βρέθηκαν {Num} {Num}|plural(one=γάτα,other=γάτες)."
    issues_el = markup.validate(src, tgt_el, adapter, EL)
    assert not markup.has_errors(issues_el), issues_el

    tgt_ru = "Найдено {Num} {Num}|plural(one=кот,few=кота,many=котов,other=котов)."
    issues_ru = markup.validate(src, tgt_ru, adapter, RU)
    assert not markup.has_errors(issues_ru), issues_ru


@pytest.mark.parametrize("fid", UNREAL_FORMATS)
def test_unreal_gender_passes(tmp_path, fid):
    adapter = _make_adapter(tmp_path, [fid])
    issues = markup.validate("{Actor}|gender(he,she)", "{Actor}|gender(он,она)", adapter, RU)
    assert not markup.has_errors(issues), issues


@pytest.mark.parametrize("fid", UNREAL_FORMATS)
def test_unreal_untranslated_plural_branches_flagged(tmp_path, fid):
    adapter = _make_adapter(tmp_path, [fid])
    src = "Found {Num} {Num}|plural(one=cat,other=cats)."
    tgt = "Βρέθηκαν {Num} {Num}|plural(one=cat,other=cats)."
    issues = markup.validate(src, tgt, adapter, EL)
    assert "untranslated" in _error_codes(issues), issues


@pytest.mark.parametrize("fid", UNREAL_FORMATS)
def test_unreal_mixed_script_inside_branch_flagged(tmp_path, fid):
    adapter = _make_adapter(tmp_path, [fid])
    src = "Found {Num} {Num}|plural(one=cat,other=cats)."
    # Latin 'a' mixed into Greek word inside plural branch
    tgt = "Βρέθηκαν {Num} {Num}|plural(one=γaτα,other=γάτες)."
    issues = markup.validate(src, tgt, adapter, EL)
    assert "script" in _error_codes(issues), issues


@pytest.mark.parametrize("fid", UNREAL_FORMATS)
def test_unreal_broken_syntax_and_mismatches_flagged(tmp_path, fid):
    adapter = _make_adapter(tmp_path, [fid])
    src = "Found {Num} {Num}|plural(one=cat,other=cats)."

    # Unclosed parenthesis
    assert "markup" in _error_codes(markup.validate(src, "Βρέθηκαν {Num} {Num}|plural(one=γάτα,other=γάτες.", adapter, EL))
    # Translated CLDR plural keys
    assert "markup" in _error_codes(markup.validate(src, "Βρέθηκαν {Num} {Num}|plural(ένα=γάτα,άλλο=γάτες).", adapter, EL))
    # Missing key=value syntax
    assert "markup" in _error_codes(markup.validate(src, "Βρέθηκαν {Num} {Num}|plural(γάτα,γάτες).", adapter, EL))
    # Missing 'other' category
    assert "markup" in _error_codes(markup.validate(src, "Βρέθηκαν {Num} {Num}|plural(one=γάτα).", adapter, EL))
    # Changed argument name {Num} -> {Count}
    assert "markup" in _error_codes(markup.validate(src, "Βρέθηκαν {Num} {Count}|plural(one=γάτα,other=γάτες).", adapter, EL))
    # Dropped standalone {Num} while keeping {Num}|plural(...)
    assert "markup" in _error_codes(markup.validate(src, "Βρέθηκαν {Num}|plural(one=γάτα,other=γάτες).", adapter, EL))
    # Invalid gender form count
    assert "markup" in _error_codes(markup.validate("{Actor}|gender(he,she)", "{Actor}|gender(он)", adapter, RU))


def test_unreal_empty_plural_suffix_allowed(tmp_path):
    adapter = _make_adapter(tmp_path, ["locres"])
    src = "Found {Num} sword{Num}|plural(one=,other=s)."
    tgt = "Βρέθηκαν {Num} {Num}|plural(one=σπαθί,other=σπαθιά)."
    assert not markup.has_errors(markup.validate(src, tgt, adapter, EL))


# ---- Multi-format aggregation, non-delegated checks, and guardrails ------------------------------

def test_multiformat_generic_adapter_runs_only_manifest_hooks(tmp_path):
    # Multi-format project with json + locres runs both printf and Unreal hooks without duplicates
    mixed = _make_adapter(tmp_path, ["json", "locres"])
    assert not markup.has_errors(
        markup.validate("Found {Num} {Num}|plural(one=cat,other=cats).",
                        "Βρέθηκαν {Num} {Num}|plural(one=γάτα,other=γάτες).", mixed, EL)
    )
    assert not markup.has_errors(
        markup.validate("%s dealt %d damage", "%2$d урона нанес %1$s", mixed, RU)
    )
    assert "markup" in _error_codes(
        markup.validate("%s dealt %d damage", "%d урона нанес %s", mixed, RU)
    )

    # Project with multiple PH_PRINTF formats does not emit duplicate issues
    multi_printf = _make_adapter(tmp_path, ["csv", "json", "po"])
    issues = markup.validate("%s dealt %d damage", "%d урона нанес %s", multi_printf, RU)
    markup_issues = [i for i in issues if i["code"] == "markup"]
    assert len(markup_issues) == 1

    # Project with bethesda_strings (non-printf) + json (printf) still runs printf hook
    mixed_non_printf = _make_adapter(tmp_path, ["bethesda_strings", "json"])
    assert "markup" in _error_codes(
        markup.validate("%s dealt %d damage", "%d урона нанес %s", mixed_non_printf, RU)
    )

    # JSON-only project has no Unreal text extractors
    json_only = _make_adapter(tmp_path, ["json"])
    assert json_only._text_extractors == ()
    assert json_only.extract_translatable("{Num}|plural(one=cat,other=cats)") == "{Num}|plural(one=cat,other=cats)"

    # Paradox-only project has no printf or Unreal validators
    paradox_only = _make_adapter(tmp_path, ["paradox_yml"])
    assert paradox_only._markup_validators == ()
    assert paradox_only._text_extractors == ()


def test_non_delegated_tokens_and_tag_balance_preserved(tmp_path):
    adapter = _make_adapter(tmp_path, ["json"])
    # Valid printf reorder, but dropped {0} -> still caught
    assert "markup" in _error_codes(
        markup.validate("{0}: %s dealt %d", "%2$d урона нанес %1$s", adapter, RU)
    )
    # Valid printf reorder, but unbalanced <i> tags -> still caught
    assert "markup" in _error_codes(
        markup.validate("<i>%s</i> dealt %d", "</i>%2$d<i> урона %1$s", adapter, RU)
    )


def test_strip_markup_backward_compatible_and_stub_adapter_works():
    rx = re.compile(r"\{[0-9]+\}|%s")
    assert markup.strip_markup("Hello {0} %s!", rx) == "Hello    !"

    class _MinimalStub:
        PROTECTED = re.compile(r"\[\d+\]")
        OPENERS = {"<i>": "i"}
        CLOSERS = {"</i>": "i"}

    assert not markup.has_errors(markup.validate("Deal [1] damage.", "Προκαλεί [1] ζημιά.", _MinimalStub(), EL))
    assert "markup" in _error_codes(markup.validate("Deal [1] damage.", "Προκαλεί ζημιά.", _MinimalStub(), EL))
    # BG3 module adapter works unchanged
    assert not markup.has_errors(markup.validate("Deal [1] damage.", "Προκαλεί [1] ζημιά.", bg3, EL))


def test_core_markup_is_format_agnostic():
    src = (Path(__file__).resolve().parent.parent / "localie" / "core" / "markup.py").read_text(encoding="utf-8").lower()
    for forbidden in ("unreal", "locres", "uetext", "uedatatable", "renpy", "gettext", "|plural", "|gender", "printf"):
        assert forbidden not in src, f"found forbidden format-specific token {forbidden!r} in localie/core/markup.py"


# ---- VDF printf masking regressions --------------------------------------------------------------

def test_vdf_reordered_valve_tokens_pass_and_printf_swap_still_fails(tmp_path):
    es = langs.get("es")
    adapter = _make_adapter(tmp_path, ["vdf"])
    vdf_fmt = formats.get("vdf")

    # Direct Format.validate_markup on reordered %gold% / %xp% and %s1 / %d
    issues_vars, _ = vdf_fmt.validate_markup("You gained %gold% gold and %xp% XP", "Ganaste %xp% XP y %gold% de oro")
    assert issues_vars == []
    issues_s1, _ = vdf_fmt.validate_markup("%s1 dealt %d damage", "%d de daño infligido por %s1")
    assert issues_s1 == []

    # End-to-end markup.validate passes with zero errors
    assert not markup.has_errors(
        markup.validate("You gained %gold% gold and %xp% XP", "Ganaste %xp% XP y %gold% de oro", adapter, es, uid="r01:k1")
    )
    assert not markup.has_errors(
        markup.validate("%s1 dealt %d damage", "%d de daño infligido por %s1", adapter, es, uid="r01:k2")
    )

    # Real printf %s/%d swap still fails with a blocking printf mismatch error
    swap_issues = markup.validate("%s dealt %d damage", "%d de daño infligido por %s", adapter, es, uid="r01:k3")
    assert "markup" in _error_codes(swap_issues)
    assert any("mismatch" in i["msg"].lower() for i in swap_issues if i["code"] == "markup")

    # Dropping a Valve token is still caught by core literal token validation
    dropped = markup.validate("You gained %gold% gold and %xp% XP", "Ganaste %xp% XP y oro", adapter, es, uid="r01:k4")
    assert "markup" in _error_codes(dropped)


# ---- Unreal nested placeholder & rich-text tag validation ----------------------------------------

@pytest.mark.parametrize("fid", UNREAL_FORMATS)
def test_unreal_nested_tokens_validated_across_cldr_categories(tmp_path, fid):
    adapter = _make_adapter(tmp_path, [fid])
    src = "{Count}|plural(one={Count} <Bold>item</>,other={Count} <Bold>items</>)"

    # Japanese (1 branch) and Russian (4 branches) with preserved nested tokens pass
    tgt_ja = "{Count}|plural(other={Count}個の<Bold>アイテム</>)"
    assert not markup.has_errors(markup.validate(src, tgt_ja, adapter, JA, uid="r01:k1"))

    tgt_ru = (
        "{Count}|plural(one={Count} <Bold>предмет</>,few={Count} <Bold>предмета</>,"
        "many={Count} <Bold>предметов</>,other={Count} <Bold>предметов</>)"
    )
    assert not markup.has_errors(markup.validate(src, tgt_ru, adapter, RU, uid="r01:k2"))

    # Dropped nested {Count} in a branch -> blocking markup error
    dropped_ph = "{Count}|plural(one={Count} <Bold>αντικείμενο</>,other=<Bold>αντικείμενα</>)"
    assert "markup" in _error_codes(markup.validate(src, dropped_ph, adapter, EL, uid="r01:k3"))

    # Dropped <Bold> and </> -> blocking markup error
    dropped_tags = "{Count}|plural(one={Count} αντικείμενο,other={Count} αντικείμενα)"
    assert "markup" in _error_codes(markup.validate(src, dropped_tags, adapter, EL, uid="r01:k4"))

    # Unbalanced <Bold> without </> -> blocking markup error
    unclosed = "{Count}|plural(one={Count} <Bold>αντικείμενο,other={Count} <Bold>αντικείμενα</>)"
    assert "markup" in _error_codes(markup.validate(src, unclosed, adapter, EL, uid="r01:k5"))

    # Reversed </> before <Bold> -> blocking markup error
    reversed_tags = "{Count}|plural(one={Count} </>αντικείμενο<Bold>,other={Count} <Bold>αντικείμενα</>)"
    assert "markup" in _error_codes(markup.validate(src, reversed_tags, adapter, EL, uid="r01:k6"))

    # Gender expression dropping nested token fails; 3-form gender preserving tokens passes
    src_g = "{Actor}|gender({Name} <Bold>won</>,{Name} <Bold>won</>)"
    ok_g = "{Actor}|gender({Name} <Bold>победил</>,{Name} <Bold>победила</>,{Name} <Bold>победило</>)"
    bad_g = "{Actor}|gender({Name} победил,{Name} <Bold>победила</>)"
    assert not markup.has_errors(markup.validate(src_g, ok_g, adapter, RU, uid="r01:g1"))
    assert "markup" in _error_codes(markup.validate(src_g, bad_g, adapter, RU, uid="r01:g2"))

    # Cardinal and ordinal nested token drops fail
    src_ord = "{Rank}|ordinal(one={Rank}st,other={Rank}th)"
    bad_ord = "{Rank}|ordinal(other=η θέση)"
    assert "markup" in _error_codes(markup.validate(src_ord, bad_ord, adapter, EL, uid="r01:o1"))


def test_unreal_nested_optional_branch_token_and_self_closing_tag(tmp_path):
    adapter = _make_adapter(tmp_path, ["locres"])
    # Source only uses {Count} in 'other', not in 'one'
    src = "{Count}|plural(one=One item,other={Count} items)"
    ok = "{Count}|plural(one=Ένα αντικείμενο,other={Count} αντικείμενα)"
    dropped_all = "{Count}|plural(one=Ένα αντικείμενο,other=Πολλά αντικείμενα)"
    assert not markup.has_errors(markup.validate(src, ok, adapter, EL, uid="r01:k1"))
    assert "markup" in _error_codes(markup.validate(src, dropped_all, adapter, EL, uid="r01:k2"))

    # Self-closing rich-text tag inside branch does not require </>
    src_img = '{Count}|plural(one={Count} <img id="coin"/> coin,other={Count} <img id="coin"/> coins)'
    ok_img = '{Count}|plural(one={Count} <img id="coin"/> νόμισμα,other={Count} <img id="coin"/> νομίσματα)'
    bad_img = "{Count}|plural(one={Count} νόμισμα,other={Count} νομίσματα)"
    assert not markup.has_errors(markup.validate(src_img, ok_img, adapter, EL, uid="r01:k3"))
    assert "markup" in _error_codes(markup.validate(src_img, bad_img, adapter, EL, uid="r01:k4"))


# ---- Multi-format unit-scoped dispatch -----------------------------------------------------------

def test_multiformat_unit_scoped_locres_and_json(tmp_path):
    # r01 = locres, r02 = json
    mixed = _make_adapter(tmp_path, ["locres", "json"])

    # Plain JSON text containing |plural is accepted on the json unit (no Unreal markup error)
    json_issues = markup.validate(
        "Use |plural in docs",
        "Χρησιμοποιήστε |plural στα έγγραφα",
        mixed,
        EL,
        allow_latin={"plural"},
        uid="r02:doc_hint",
    )
    assert not markup.has_errors(json_issues), json_issues

    # Malformed Unreal expression is rejected on the locres unit
    locres_issues = markup.validate(
        "Found {Num} {Num}|plural(one=cat,other=cats).",
        "Βρέθηκαν {Num} {Num}|plural(one=γάτα,other=γάτες.",
        mixed,
        EL,
        uid="r01:cats",
    )
    assert "markup" in _error_codes(locres_issues)

    # extract_translatable is also scoped per unit
    sample = "{Num}|plural(one=cat,other=cats)"
    assert mixed.extract_translatable(sample, uid="r02:doc_hint") == sample
    assert "cat" in mixed.extract_translatable(sample, uid="r01:cats")
    assert "|plural" not in mixed.extract_translatable(sample, uid="r01:cats")


def test_multiformat_unit_scoped_renpy_and_json(tmp_path):
    # r01 = renpy, r02 = json
    mixed = _make_adapter(tmp_path, ["renpy", "json"])

    # Ren'Py unit uses named_only=True printf validation: unindexed %s/%d is not parsed as C-printf
    renpy_unindexed = markup.validate(
        "Speed %s and %d",
        "Скорость %d и %s",
        mixed,
        RU,
        uid="r01:start:1",
    )
    assert not markup.has_errors(renpy_unindexed), renpy_unindexed

    # Ren'Py unit still validates named %(name)s placeholders
    renpy_named_bad = markup.validate(
        "Hello %(name)s!",
        "Привет %(user)s!",
        mixed,
        RU,
        uid="r01:start:2",
    )
    assert "markup" in _error_codes(renpy_named_bad)

    # JSON unit uses full printf validation: unindexed %s/%d swap is blocked
    json_swap = markup.validate(
        "%s dealt %d damage",
        "%d урона нанес %s",
        mixed,
        RU,
        uid="r02:combat",
    )
    assert "markup" in _error_codes(json_swap)


# ---- Unified text stripping in mark_kept, tasks.check, and align.signature -----------------------

def test_unified_stripping_mark_kept_and_align_signature(tmp_path):
    import math
    from localie.core import align, tasks

    adapter = _make_adapter(tmp_path, ["locres"])
    src = "{Count}|plural(one={Count} <Bold>item</>,other={Count} <Bold>items</>)"
    src_prose = "{Count}|plural(one=You have {Count} <Bold>item</>,other=You have {Count} <Bold>items</>)"

    # Echoed untranslated Unreal plural must NOT be rewritten to '=' by mark_kept
    updates = {1: {"text": src}, 2: {"text": src_prose}}
    kept = tasks.mark_kept(
        updates,
        {1: src, 2: src_prose},
        adapter,
        vocab={"item", "items"},
        uids={1: "r01:items", 2: "r01:prose"},
    )
    assert kept == 0
    assert updates[1]["text"] == src
    assert updates[2]["text"] == src_prose

    # Also without vocab when branch text has common English words
    updates_no_vocab = {1: {"text": src_prose}}
    assert tasks.mark_kept(updates_no_vocab, {1: src_prose}, adapter, uids={1: "r01:prose"}) == 0
    assert updates_no_vocab[1]["text"] == src_prose

    # align.signature with adapter extracts branch text for visible length and stems
    sig = align.signature(src, adapter.PROTECTED, stems=True, adapter=adapter, uid="r01:items")
    assert sig is not None
    assert sig.ln > math.log(8)
    assert len(sig.stems) > 0


def test_tasks_check_warns_on_kept_english_unreal_plural(tmp_path, monkeypatch):
    from localie import paths as paths_mod
    from localie.core import project as project_mod
    from localie.core import tasks

    monkeypatch.setattr(paths_mod, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(project_mod, "PROJECTS_DIR", tmp_path / "projects")

    # Build a minimal locres project with an English Unreal plural string
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    locres_fmt = formats.get("locres")
    # Build a minimal legacy (version 0) .locres binary with 1 namespace, 1 key
    from localie.formats.uefstring import pack_fstring
    import struct
    src_text = "{Count}|plural(one=one small item,other={Count} small items)"
    locres_bytes = (
        struct.pack("<I", 1)           # 1 namespace
        + pack_fstring("UI", fmt_name="locres")
        + struct.pack("<I", 1)         # 1 key
        + pack_fstring("items", fmt_name="locres")
        + struct.pack("<I", 0)         # source hash
        + pack_fstring(src_text, fmt_name="locres")
    )
    assert locres_fmt.read(locres_bytes)[0].text == src_text
    (game_dir / "Game.locres").write_bytes(locres_bytes)

    man_dir = tmp_path / "man"
    from localie.adapters import generic as generic_mod
    man_path = generic_mod.create_manifest(
        man_dir,
        game_dir,
        [{"id": "r01", "path": "Game.locres", "format": "locres", "strings": 1}],
        title="Unreal Kept Test",
        engine={"id": "unreal", "name": "Unreal"},
    )
    proj = project_mod.Project.create(
        name="Unreal Kept Test",
        game="generic",
        target_lang="Greek",
        target_code="el",
        source_path=str(man_path),
    )
    try:
        proj.import_source()
        task = tasks.claim(proj, agent="test")
        assert task is not None
        work_file = Path(task["path"]) / tasks.WORK
        # Replace line 1 with '=' (translator / model kept it unchanged)
        lines = work_file.read_text(encoding="utf-8").splitlines()
        new_lines = ["1| =" if l.startswith("1|") else l for l in lines]
        work_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

        report = tasks.check(proj, task["id"])
        assert 1 in report["warnings"], report
        assert any(w["code"] == "kept" for w in report["warnings"][1])
    finally:
        proj.close()
        from localie.core import db
        db.close_all_pools()

