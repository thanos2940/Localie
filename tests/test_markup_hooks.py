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
