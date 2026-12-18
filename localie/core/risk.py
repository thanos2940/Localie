"""How likely a saved translation is wrong, as one number (0-100), from what the checks already know."""
from __future__ import annotations

import json
import sqlite3
from typing import Callable

from . import langs, markup

# Chance that a string with this QA issue needs a change (judgement values, not measurements).
WEIGHTS: dict[str, float] = {
    "empty": 1.0, "shifted": 0.9, "markup": 0.8, "format": 0.8, "script": 0.7, "untranslated": 0.7,
    "blocked": 0.7, "newlines": 0.5, "batch_slip": 0.45, "align_margin": 0.4, "glossary": 0.4,
    "cross_slot": 0.35, "inconsistent": 0.35, "latin": 0.3, "length": 0.3,
    "kept": 0.25, "emphasis": 0.2, "punctuation": 0.15, "asterisks": 0.15,
}
BLOCKING_CODES = frozenset({"empty", "shifted", "markup", "format", "script", "untranslated", "blocked"})
BLOCKING_FLOOR = 70         # scores 70-100 are reserved exclusively for blocking errors
WARNING_CEILING = 65        # combined non-blocking warnings, retries, and length signals cap here
UNKNOWN_CODE = 0.3          # an issue code that is not in WEIGHTS
ATTEMPT = 0.15              # per failed batch this string was part of (at most three count)
RETRANSLATED = 0.2          # the string was translated again at least once
LENGTH_BAND = langs.DEFAULT_LENGTH_BAND  # target/source length outside this band, for sources of 20+ characters
OFF_LENGTH = 0.25
SAFE_ORIGINS = ("human",)   # a person's own text is not scored
BATCH = 20000

_TRANSLATED_SQL = "('translated','checked','reviewed')"


def _is_blocking(flag: dict) -> bool:
    code = flag.get("code")
    level = flag.get("level")
    if level == "error":
        return True
    if code in BLOCKING_CODES:
        return True
    if code == "newlines" and level != "warning":
        return True
    return False


def _length_band(lang: langs.Language | str | None) -> tuple[float, float]:
    if isinstance(lang, langs.Language):
        return lang.length_band
    if isinstance(lang, str) and lang:
        return langs.get(lang).length_band
    return LENGTH_BAND


def score(
    flags: list[dict] | None,
    source: str,
    target: str | None,
    origin: str | None = None,
    status: str = "translated",
    attempts: int = 0,
    history: int = 0,
    lang: langs.Language | str | None = None,
) -> int:
    """Risk score (0-100) for one saved translation."""
    tgt_trimmed = (target or "").strip()
    if status == "reviewed" or origin in SAFE_ORIGINS or (not tgt_trimmed and not flags):
        return 0

    flag_items = [f for f in (flags or ()) if isinstance(f, dict) and f.get("code")]
    has_blocking = any(_is_blocking(f) for f in flag_items)
    codes = {f["code"] for f in flag_items}
    probs = [WEIGHTS.get(c, UNKNOWN_CODE) for c in codes]
    probs.extend([ATTEMPT] * min(max(attempts or 0, 0), 3))
    if (history or 0) >= 2:
        probs.append(RETRANSLATED)
    src_len = len((source or "").strip())
    band = _length_band(lang)
    if src_len >= 20 and "length" not in codes:
        ratio = len(tgt_trimmed) / src_len
        if ratio < band[0] or ratio > band[1]:
            probs.append(OFF_LENGTH)

    if not probs:
        return 0
    keep = 1.0
    for x in probs:
        keep *= 1.0 - x
    raw = max(0, min(100, round(100 * (1.0 - keep))))
    if has_blocking:
        result = max(BLOCKING_FLOOR, raw)
        if status == "checked":
            result = BLOCKING_FLOOR + round((result - BLOCKING_FLOOR) / 2)
    else:
        result = min(WARNING_CEILING, raw)
        if status == "checked":
            result = round(result / 2)
    return result


def _parse_flags(raw: str | None) -> list[dict] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, list) else None


def rescore(
    conn: sqlite3.Connection,
    ids: list[int] | None = None,
    progress: Callable[[str], None] = lambda m: None,
    lang: langs.Language | str | None = None,
) -> dict[str, int]:
    """Recompute units.risk from the database inside the caller's transaction."""
    if ids is None:
        rows = conn.execute(
            f"SELECT id, source, target, origin, status, attempts, flags, risk "
            f"FROM units WHERE status IN {_TRANSLATED_SQL}"
        ).fetchall()
        history_counts = {
            r[0]: r[1]
            for r in conn.execute("SELECT unit_id, count(*) FROM history GROUP BY unit_id")
        }
    else:
        id_list = list(dict.fromkeys(ids))
        rows = []
        history_counts = {}
        for i in range(0, len(id_list), 500):
            chunk = id_list[i:i + 500]
            placeholders = ",".join("?" * len(chunk))
            rows += conn.execute(
                f"SELECT id, source, target, origin, status, attempts, flags, risk "
                f"FROM units WHERE status IN {_TRANSLATED_SQL} AND id IN ({placeholders})",
                chunk,
            ).fetchall()
            for r in conn.execute(
                f"SELECT unit_id, count(*) FROM history WHERE unit_id IN ({placeholders}) GROUP BY unit_id",
                chunk,
            ):
                history_counts[r[0]] = r[1]

    total = len(rows)
    updates: list[tuple[int, int]] = []
    risky = 0
    for i, r in enumerate(rows):
        if ids is None and i and i % BATCH == 0:
            progress(f"Scoring {i:,} / {total:,} strings…")
        new_risk = score(
            _parse_flags(r["flags"]),
            r["source"],
            r["target"],
            origin=r["origin"],
            status=r["status"],
            attempts=r["attempts"],
            history=history_counts.get(r["id"], 0),
            lang=lang,
        )
        if new_risk >= 40:
            risky += 1
        if new_risk != r["risk"]:
            updates.append((new_risk, r["id"]))

    if updates:
        conn.executemany("UPDATE units SET risk=? WHERE id=?", updates)
    if ids is None:
        conn.execute(f"UPDATE units SET risk=0 WHERE risk != 0 AND status NOT IN {_TRANSLATED_SQL}")
    return {"scored": total, "changed": len(updates), "risky": risky}


def threshold(conn: sqlite3.Connection, share: float) -> int:
    """Lowest risk a string must have to be in the riskiest ``share`` percent of translated strings."""
    if share >= 100:
        return 0
    if share <= 0:
        return 101
    total = conn.execute(f"SELECT count(*) FROM units WHERE status IN {_TRANSLATED_SQL}").fetchone()[0]
    if total == 0:
        return 0
    n = max(1, round(total * share / 100))
    row = conn.execute(
        f"SELECT risk FROM units WHERE status IN {_TRANSLATED_SQL} ORDER BY risk DESC LIMIT 1 OFFSET ?",
        (n - 1,),
    ).fetchone()
    val = int(row[0]) if row else 0
    return max(1, val)


_WAITING_SQL = "status='translated' AND coalesce(origin, '') != 'human'"   # what a review batch can take


def review_floor(conn: sqlite3.Connection, share: float) -> int:
    """Lowest risk the review phase still takes: riskiest first, until ``share`` percent of the translations
    have been looked at (by a reviewing model or a person). 101 when that share is reached."""
    if share >= 100:
        return 0
    if share <= 0:
        return 101
    total = conn.execute(f"SELECT count(*) FROM units WHERE status IN {_TRANSLATED_SQL}").fetchone()[0]
    dist = conn.execute(
        f"SELECT risk, count(*) FROM units WHERE {_WAITING_SQL} GROUP BY risk ORDER BY risk DESC"
    ).fetchall()
    waiting = sum(int(r[1]) for r in dist)
    left = round(total * share / 100) - (total - waiting)
    if left <= 0 or not waiting:
        return 101
    target = min(left, waiting)
    seen = 0
    cutoff = 0
    for r, cnt in dist:
        seen += int(cnt)
        if seen >= target:
            cutoff = int(r)
            break
    if cutoff > 0:
        return cutoff
    # a string without any warning sign is never "the riskiest": take what has one, or stop
    top = int(dist[0][0]) if dist else 0
    return 1 if top > 0 else 101


def ensure(
    conn: sqlite3.Connection,
    progress: Callable[[str], None] = lambda m: None,
    lang: langs.Language | str | None = None,
) -> bool:
    """Score a project that was translated before scores existed (once). True when it did the work."""
    from . import db

    if db.get_meta(conn, "risk_scored"):
        return False
    with db.Tx(conn):
        rescore(conn, progress=progress, lang=lang)
        db.set_meta(conn, "risk_scored", db.now())
    return True


def rescore_with_copies(
    conn: sqlite3.Connection,
    ids: list[int],
    lang: langs.Language | str | None = None,
) -> None:
    """Score these strings and the copies made from them for identical originals.

    Propagated copies that differ in ``kind`` or ``grp`` from their source unit receive a
    non-blocking ``cross_slot`` warning before rescoring.
    """
    ids = list(dict.fromkeys(ids))
    if not ids:
        return
    id_set = set(ids)
    sources_by_hash: dict[str, tuple[str, str]] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for r in conn.execute(
            f"SELECT id, source_hash, kind, grp FROM units WHERE id IN ({','.join('?' * len(chunk))})",
            chunk,
        ):
            sources_by_hash.setdefault(r["source_hash"], (r["kind"] or "", r["grp"] or ""))

    twins: list[int] = []
    flag_updates: list[tuple[str, int]] = []
    hashes = list(sources_by_hash)
    for i in range(0, len(hashes), 500):
        chunk = hashes[i:i + 500]
        for r in conn.execute(
            "SELECT id, source_hash, kind, grp, flags FROM units WHERE origin='propagated' "
            f"AND source_hash IN ({','.join('?' * len(chunk))})",
            chunk,
        ):
            if r["id"] in id_set:
                continue
            twins.append(r["id"])
            src_kind, src_grp = sources_by_hash[r["source_hash"]]
            twin_kind, twin_grp = r["kind"] or "", r["grp"] or ""
            if twin_kind != src_kind or twin_grp != src_grp:
                cur_flags = _parse_flags(r["flags"]) or []
                if not any(isinstance(f, dict) and f.get("code") == "cross_slot" for f in cur_flags):
                    cur_flags.append(markup.issue(
                        markup.WARNING,
                        "cross_slot",
                        f"propagated from a different context ({src_kind or 'other'} → {twin_kind or 'other'}) — check it fits here",
                    ))
                    flag_updates.append((json.dumps(cur_flags, ensure_ascii=False), r["id"]))
    if flag_updates:
        conn.executemany("UPDATE units SET flags=? WHERE id=?", flag_updates)
    rescore(conn, ids=ids + twins, lang=lang)


def band(risk_score: int) -> str:
    """Risk band name for a score (0-100), matching summary()."""
    if risk_score >= 70:
        return "high"
    if risk_score >= 40:
        return "medium"
    if risk_score >= 1:
        return "low"
    return "none"


def summary(conn: sqlite3.Connection) -> dict:
    """Band counts over translated strings for the GUI."""
    row = conn.execute(
        "SELECT count(*), "
        "coalesce(sum(CASE WHEN risk >= 70 THEN 1 ELSE 0 END), 0), "
        "coalesce(sum(CASE WHEN risk >= 40 AND risk < 70 THEN 1 ELSE 0 END), 0), "
        "coalesce(sum(CASE WHEN risk >= 1 AND risk < 40 THEN 1 ELSE 0 END), 0), "
        "coalesce(sum(CASE WHEN risk = 0 THEN 1 ELSE 0 END), 0) "
        f"FROM units WHERE status IN {_TRANSLATED_SQL}"
    ).fetchone()
    return {
        "total": int(row[0] or 0),
        "bands": {
            "high": int(row[1] or 0),
            "medium": int(row[2] or 0),
            "low": int(row[3] or 0),
            "none": int(row[4] or 0),
        },
    }
