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

