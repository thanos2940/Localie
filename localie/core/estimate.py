"""Pre-run token and USD cost estimation for a localization project."""
from __future__ import annotations

import math

from ..engines import api as api_engine
from . import prompts
from .project import Project

CHARS_PER_TOKEN_IN = 4.0
CHARS_PER_TOKEN_OUT = 3.5
DYNAMIC_BATCH_OVERHEAD_TOKENS = 350   # glossary hits, TM examples, and batch headers
LINE_OVERHEAD_TOKENS = 4              # numbering ("12| ") and newline per line
MIN_HISTORY_SAVED = 10


def _parse_api_models(raw: str | list[str] | None) -> list[str]:
    if raw is None:
        return []
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for item in items:
        m = str(item or "").strip()
        if api_engine.is_api(m) and m not in out:
            out.append(m)
    return out


def _historical_rates(project: Project) -> tuple[float, float, float] | None:
    """Return ``(total_in_per_saved, out_per_saved, cache_ratio)`` from historical usage, or None."""
    conn = project.conn
    for where in ("WHERE engine='api'", "WHERE cached_in > 0"):
        row = conn.execute(
            f"SELECT COALESCE(SUM(tokens_in), 0), COALESCE(SUM(cached_in), 0), "
            f"COALESCE(SUM(tokens_out), 0), COALESCE(SUM(saved), 0) FROM usage {where}"
        ).fetchone()
        if not row:
            continue
        tin, cached, tout, saved = int(row[0] or 0), int(row[1] or 0), int(row[2] or 0), int(row[3] or 0)
        if saved >= MIN_HISTORY_SAVED and (tin + cached) > 0:
            total_in = tin + cached
            return total_in / saved, tout / saved, cached / total_in
    return None


def estimate_project(project: Project, models: list[str] | str | None = None) -> dict:
    """Estimate remaining requests, input/output tokens, and per-model USD cost for ``project``."""
    conn = project.conn
    rows = conn.execute(
        "SELECT kind, COUNT(*) AS n, COALESCE(SUM(len), 0) AS chars "
        "FROM (SELECT kind, MAX(length(source)) AS len FROM units "
        "      WHERE status IN ('new', 'claimed') GROUP BY source_hash) "
        "GROUP BY kind"
    ).fetchall()

    batch_units = max(1, int(project.settings.get("batch_units") or 300))
    batch_chars = max(500, int(project.settings.get("batch_chars") or 20000))

    unique_left = 0
    chars_left = 0
    requests = 0
    for r in rows:
        n = int(r["n"] or 0)
        c = int(r["chars"] or 0)
        if n <= 0:
            continue
        unique_left += n
        chars_left += c
        requests += max(math.ceil(n / batch_units), math.ceil(c / batch_chars))

    static_chars = len(prompts._static(project, "translate"))
    static_tokens = round(static_chars / CHARS_PER_TOKEN_IN)

    dynamic_in = (
        requests * DYNAMIC_BATCH_OVERHEAD_TOKENS
        + round(chars_left / CHARS_PER_TOKEN_IN)
        + unique_left * LINE_OVERHEAD_TOKENS
    )

    if unique_left == 0:
        tokens_in = 0
        cached_in = 0
        tokens_out = 0
        basis = "none"
    else:
        hist = _historical_rates(project)
        if hist is not None:
            in_per_str, out_per_str, cache_ratio = hist
            total_in = round(unique_left * in_per_str)
            cached_in = round(total_in * cache_ratio)
            tokens_in = max(0, total_in - cached_in)
            tokens_out = round(unique_left * out_per_str)
            basis = "history"
        else:
            cached_in = max(0, requests - 1) * static_tokens
            uncached_static = static_tokens if requests > 0 else 0
            tokens_in = uncached_static + dynamic_in
            tokens_out = round(chars_left / CHARS_PER_TOKEN_OUT) + unique_left * LINE_OVERHEAD_TOKENS
            basis = "heuristic"

    model_list = _parse_api_models(
        project.settings.get("api_fallbacks", "") if models is None else models
    )
    model_estimates: list[dict] = []
    for full_model in model_list:
        try:
            provider, model_name = api_engine.parse(full_model)
        except ValueError:
            continue
        rates = api_engine.price_for(provider, model_name)
        min_cache = api_engine.cache_min_tokens(provider, model_name)
        cache_eligible = (static_tokens >= min_cache) if min_cache is not None else (static_tokens > 0)
        if basis == "heuristic" and unique_left > 0:
            if cache_eligible and requests > 1:
                model_cached_in = (requests - 1) * static_tokens
                if provider == "anthropic":
                    model_cache_write_in = static_tokens
                    model_tokens_in = dynamic_in
                else:
                    model_cache_write_in = 0
                    model_tokens_in = static_tokens + dynamic_in
            else:
                model_cached_in = 0
                model_cache_write_in = 0
                model_tokens_in = requests * static_tokens + dynamic_in
        else:
            model_tokens_in = tokens_in
            model_cached_in = cached_in
            model_cache_write_in = 0
        cost = api_engine.calculate_cost(
            provider,
            model_name,
            model_tokens_in,
            tokens_out,
            cached_in=model_cached_in,
            cache_write_in=model_cache_write_in,
        )
        model_estimates.append({
            "model": full_model,
            "provider": provider,
            "name": model_name,
            "known": rates is not None,
            "cost_usd": round(cost, 4) if cost is not None else None,
            "rates": rates,
            "cache_min_tokens": min_cache,
            "cache_eligible": cache_eligible,
            "tokens_in": model_tokens_in,
            "cached_in": model_cached_in,
            "cache_write_in": model_cache_write_in,
        })

    return {
        "unique_left": unique_left,
        "chars_left": chars_left,
        "requests": requests,
        "static_tokens": static_tokens,
        "tokens_in": tokens_in,
        "cached_in": cached_in,
        "tokens_out": tokens_out,
        "total_tokens": tokens_in + cached_in + tokens_out,
        "basis": basis,
        "prices_updated": api_engine.price_updated(),
        "models": model_estimates,
    }
