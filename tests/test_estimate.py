"""Tests for pre-run token and USD cost estimation (localie.core.estimate)."""
from __future__ import annotations

import pytest

from localie.core import db, estimate
from localie.core.project import Project
from localie.engines import api as api_engine

from .fixtures import make_english_pak


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / "English.pak")
    p = Project.create("Estimate Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    yield p
    p.close()


def test_heuristic_estimate_and_unlisted_model(project):
    project.update_settings({
        "api_fallbacks": "api:gemini:gemini-2.5-flash, api:openai:my-local-model",
    })
    est = estimate.estimate_project(project)
    assert est["unique_left"] > 0
    assert est["chars_left"] > 0
    assert est["requests"] >= 1
    assert est["static_tokens"] > 0
    assert est["tokens_in"] > 0
    assert est["tokens_out"] > 0
    assert est["basis"] == "heuristic"
    assert est["prices_updated"] == api_engine.price_updated()
    assert len(est["models"]) == 2

    known = next(m for m in est["models"] if m["name"] == "gemini-2.5-flash")
    assert known["known"] is True
    assert known["cost_usd"] is not None and known["cost_usd"] > 0

    unknown = next(m for m in est["models"] if m["name"] == "my-local-model")
    assert unknown["known"] is False
    assert unknown["cost_usd"] is None


def test_history_estimate_stays_within_factor_of_recorded_cost(project):
    model = "api:anthropic:claude-sonnet-5-5"
    project.update_settings({"api_fallbacks": model})
    unique_left = project.stats()["unique_left"]
    assert unique_left > 0

    # Record historical API usage with known per-string token & cache ratios
    hist_saved = 20
    hist_tin = 20 * 120
    hist_cached = 20 * 300
    hist_tout = 20 * 40
    hist_cost = api_engine.calculate_cost("anthropic", "claude-sonnet-5-5", hist_tin, hist_tout, hist_cached)
    db.add_usage(
        project.conn, "api", model,
        calls=2, tokens_in=hist_tin, cached_in=hist_cached, tokens_out=hist_tout,
        cost_usd=hist_cost, saved=hist_saved,
    )

    est = estimate.estimate_project(project)
    assert est["basis"] == "history"
    expected_cost = hist_cost * (unique_left / hist_saved)
    est_cost = est["models"][0]["cost_usd"]
    assert est_cost is not None
    ratio = est_cost / expected_cost
    assert 1 / 1.5 <= ratio <= 1.5


def test_heuristic_estimate_models_static_prompt_caching_for_multi_batch(project):
    # Force multiple requests by setting a small batch_units limit
    project.update_settings({
        "batch_units": 2,
        "api_fallbacks": "api:anthropic:claude-sonnet-4-5",
    })
    est = estimate.estimate_project(project)
    assert est["basis"] == "heuristic"
    assert est["requests"] > 1
    assert est["static_tokens"] > 0
    assert est["cached_in"] == (est["requests"] - 1) * est["static_tokens"]
    expected_uncached_in = (
        est["static_tokens"]
        + est["requests"] * estimate.DYNAMIC_BATCH_OVERHEAD_TOKENS
        + round(est["chars_left"] / estimate.CHARS_PER_TOKEN_IN)
        + est["unique_left"] * estimate.LINE_OVERHEAD_TOKENS
    )
    assert est["tokens_in"] == expected_uncached_in


def test_estimate_ignores_legacy_zero_cache_cli_history(project):
    project.update_settings({
        "batch_units": 2,
        "api_fallbacks": "api:anthropic:claude-sonnet-4-5",
    })
    # Record legacy CLI usage with cached_in=0 and saved >= MIN_HISTORY_SAVED
    db.add_usage(
        project.conn, "claude", "claude-sonnet-4-5",
        calls=5, tokens_in=20000, cached_in=0, tokens_out=2000,
        cost_usd=0.0, saved=50,
    )
    est = estimate.estimate_project(project)
    # Zero-cache CLI rows must not override API cache ratios when no API history exists
    assert est["basis"] == "heuristic"
    assert est["requests"] > 1
    assert est["cached_in"] == (est["requests"] - 1) * est["static_tokens"]
def test_estimate_canonicalizes_prefixed_api_models(project):
    project.update_settings({
        "api_fallbacks": (
            "api:gemini:gemini-2.5-flash, api:gemini:models/gemini-2.5-flash, "
            "api:openai:gpt-4o-mini, api:openai:openai/gpt-4o-mini"
        ),
    })
    est = estimate.estimate_project(project)
    by_model = {m["model"]: m for m in est["models"]}
    assert by_model["api:gemini:models/gemini-2.5-flash"]["known"] is True
    assert by_model["api:gemini:models/gemini-2.5-flash"]["cost_usd"] == by_model["api:gemini:gemini-2.5-flash"]["cost_usd"]
    assert by_model["api:openai:openai/gpt-4o-mini"]["known"] is True
    assert by_model["api:openai:openai/gpt-4o-mini"]["cost_usd"] == by_model["api:openai:gpt-4o-mini"]["cost_usd"]


def test_heuristic_estimate_threshold_aware_anthropic_caching(project):
    # Ensure static_tokens sits between 1024 (Sonnet) and 4096 (Opus / Haiku 4.5)
    project.write_text("context_guide.md", "Game lore context. " * 260)
    project.update_settings({
        "batch_units": 2,
        "api_fallbacks": (
            "api:anthropic:claude-sonnet-4-5, "
            "api:anthropic:claude-opus-4-6, "
            "api:anthropic:claude-haiku-4-5"
        ),
    })
    est = estimate.estimate_project(project)
    assert est["basis"] == "heuristic"
    assert est["requests"] > 1
    assert 1024 <= est["static_tokens"] < 4096

    dynamic_in = (
        est["requests"] * estimate.DYNAMIC_BATCH_OVERHEAD_TOKENS
        + round(est["chars_left"] / estimate.CHARS_PER_TOKEN_IN)
        + est["unique_left"] * estimate.LINE_OVERHEAD_TOKENS
    )
    by_name = {m["name"]: m for m in est["models"]}

    # Sonnet 4.5 (1024 threshold): eligible -> 1.25x cache write on first request + cached reads on remaining
    sonnet = by_name["claude-sonnet-4-5"]
    assert sonnet["cache_min_tokens"] == 1024
    assert sonnet["cache_eligible"] is True
    assert sonnet["cache_write_in"] == est["static_tokens"]
    assert sonnet["cached_in"] == (est["requests"] - 1) * est["static_tokens"]
    assert sonnet["tokens_in"] == dynamic_in
    expected_sonnet = api_engine.calculate_cost(
        "anthropic",
        "claude-sonnet-4-5",
        dynamic_in,
        est["tokens_out"],
        cached_in=(est["requests"] - 1) * est["static_tokens"],
        cache_write_in=est["static_tokens"],
    )
    assert sonnet["cost_usd"] == round(expected_sonnet, 4)

    # Opus 4.6 & Haiku 4.5 (4096 threshold): ineligible -> full uncached input cost, zero cached/write tokens
    for name in ("claude-opus-4-6", "claude-haiku-4-5"):
        m = by_name[name]
        assert m["cache_min_tokens"] == 4096
        assert m["cache_eligible"] is False
        assert m["cached_in"] == 0
        assert m["cache_write_in"] == 0
        assert m["tokens_in"] == est["requests"] * est["static_tokens"] + dynamic_in
        expected_uncached = api_engine.calculate_cost(
            "anthropic",
            name,
            est["requests"] * est["static_tokens"] + dynamic_in,
            est["tokens_out"],
            cached_in=0,
            cache_write_in=0,
        )
        assert m["cost_usd"] == round(expected_uncached, 4)


def test_heuristic_estimate_single_request_has_no_cache_write_surcharge(project):
    project.conn.execute("UPDATE units SET status='done' WHERE kind != 'rules'")
    project.conn.commit()
    project.write_text("context_guide.md", "Game lore context. " * 260)
    project.update_settings({
        "batch_units": 500,
        "api_fallbacks": "api:anthropic:claude-sonnet-4-5",
    })
    est = estimate.estimate_project(project)
    assert est["requests"] == 1
    sonnet = est["models"][0]
    assert sonnet["cache_eligible"] is True
    assert sonnet["cached_in"] == 0
    assert sonnet["cache_write_in"] == 0


def test_estimate_marks_unlisted_variant_suffixes_unknown_and_keeps_snapshots_known(project):
    project.update_settings({
        "api_fallbacks": (
            "api:openai:gpt-5-pro, "
            "api:gemini:gemini-2.5-pro-preview-tts, "
            "api:openai:gpt-4o-mini-2024-07-18, "
            "api:gemini:gemini-2.5-flash-001"
        ),
    })
    est = estimate.estimate_project(project)
    by_model = {m["model"]: m for m in est["models"]}

    for unknown_model in ("api:openai:gpt-5-pro", "api:gemini:gemini-2.5-pro-preview-tts"):
        assert by_model[unknown_model]["known"] is False
        assert by_model[unknown_model]["cost_usd"] is None
        assert by_model[unknown_model]["rates"] is None

    for known_model in ("api:openai:gpt-4o-mini-2024-07-18", "api:gemini:gemini-2.5-flash-001"):
        assert by_model[known_model]["known"] is True
        assert by_model[known_model]["cost_usd"] is not None
        assert by_model[known_model]["cost_usd"] > 0


