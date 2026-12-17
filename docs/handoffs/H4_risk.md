# H4 — Risk score per translated string

## Why

The review phase reads every translated string in story order, which costs as much as translating again.
Most strings are fine. Localie already knows which ones are more likely wrong (QA warnings, earlier failed
attempts, lines translated again, odd length). This handoff turns those signals into one number per string,
`units.risk` (0–100), so that review — by a model or a person — can start with the riskiest.

The column exists already: `units.risk INTEGER NOT NULL DEFAULT 0`, index `ix_units_risk(status, risk)`
(`localie/core/db.py`, migration 4). The orchestrator wires the score into submit, QA, claim and the GUI; you
write the module and its tests.

## Files

- **Create** `localie/core/risk.py`
- **Create** `tests/test_risk.py`
- Read only (do not change): `localie/core/db.py`, `localie/core/qa.py` (the issue codes in `CODES`),
  `localie/core/markup.py` (`issue()`), `localie/core/project.py`, `tests/test_runner_batch_size.py` (for the
  project fixture pattern).

## Design

```python
"""How likely a saved translation is wrong, as one number (0-100), from what the checks already know."""
from __future__ import annotations

import json
import sqlite3

# Chance that a string with this QA issue needs a change (judgement values, not measurements).
WEIGHTS: dict[str, float] = {
    "empty": 1.0, "shifted": 0.9, "markup": 0.8, "format": 0.8, "script": 0.7, "untranslated": 0.7,
    "blocked": 0.6, "newlines": 0.5, "glossary": 0.4, "inconsistent": 0.35, "latin": 0.3, "length": 0.3,
    "kept": 0.25, "emphasis": 0.2, "punctuation": 0.15, "asterisks": 0.15,
}
UNKNOWN_CODE = 0.3          # an issue code that is not in WEIGHTS
ATTEMPT = 0.15              # per failed batch this string was part of (at most three count)
RETRANSLATED = 0.2          # the string was translated again at least once
LENGTH_BAND = (0.5, 2.6)    # target/source length outside this band, for sources of 20+ characters
OFF_LENGTH = 0.25
SAFE_ORIGINS = ("human",)   # a person's own text is not scored
BATCH = 20000
```

### `score(flags, source, target, origin=None, status="translated", attempts=0, history=0) -> int`

Pure function, no database.

- `flags`: list of issue dicts (`{"level", "code", "msg"}`), or `None`.
- Returns `0` when `status == "reviewed"`, when `origin in SAFE_ORIGINS`, or when `target` is empty/None
  **and** there are no flags (nothing to judge).
- Otherwise collect a list of probabilities:
  - one per **distinct** code in `flags`: `WEIGHTS.get(code, UNKNOWN_CODE)`;
  - `ATTEMPT` once for each failed attempt, counting at most 3 (`min(attempts, 3)` entries);
  - `RETRANSLATED` once when `history >= 2` (`history` = number of rows the string has in the `history` table:
    the first translation is one row, so two rows mean it was written again);
  - `OFF_LENGTH` once when `len(source.strip()) >= 20`, the code `"length"` is **not** among the flags, and
    `len(target.strip()) / len(source.strip())` is below `LENGTH_BAND[0]` or above `LENGTH_BAND[1]`.
- Combine them as independent chances: `p = 1 - product(1 - x for x in list)`; return `round(100 * p)` as an
  `int` between 0 and 100. An empty list gives 0.
- A string with `status == "checked"` (a model already reviewed it) has its result halved (`round(result / 2)`).

Worked values, which the tests assert exactly:

| input | result |
|---|---|
| no flags, source `"Hello there, traveller."`, target `"Γεια σου, ταξιδιώτη."` | 0 |
| flags `[glossary]` | 40 |
| flags `[glossary, glossary]` (same code twice) | 40 |
| flags `[glossary, length]` → 1 − 0.6·0.7 = 0.58 | 58 |
| flags `[shifted]` | 90 |
| flags `[empty]` | 100 |
| flags `[{"code": "something-new"}]` | 30 |
| no flags, `attempts=2` → 1 − 0.85² = 0.2775 | 28 |
| no flags, `attempts=9` (three count) → 1 − 0.85³ = 0.385875 | 39 |
| no flags, `history=2` | 20 |
| no flags, `history=1` | 0 |
| no flags, source 40 characters, target 10 characters | 25 |
| flags `[length]`, source 40 characters, target 10 characters (not counted twice) | 30 |
| no flags, source `"OK"`, target 30 characters (short source: no length signal) | 0 |
| flags `[shifted]`, `origin="human"` | 0 |
| flags `[shifted]`, `status="reviewed"` | 0 |
| flags `[shifted]`, `status="checked"` | 45 |

### `rescore(conn, ids=None, progress=lambda m: None) -> dict`

Recomputes `units.risk` from the database.

- Rows: `SELECT id, source, target, origin, status, attempts, flags FROM units WHERE status IN
  ('translated','checked','reviewed')`; with `ids` (a list of unit ids) only those, read in chunks of 500 ids
  (`WHERE id IN (?,?,…)`) because SQLite limits the number of parameters.
- History counts: one query `SELECT unit_id, count(*) FROM history GROUP BY unit_id` when `ids` is None; with
  `ids`, the same query restricted to each chunk.
- `flags` is a JSON list or NULL; a value that is not valid JSON counts as no flags.
- Write only rows whose value changes: read the current `risk` in the same SELECT (add the column to it) and
  collect `(new, id)` pairs; `conn.executemany("UPDATE units SET risk=? WHERE id=?", pairs)`.
- Strings that are **not** translated keep whatever they have, except that with `ids=None` the function ends
  with `UPDATE units SET risk=0 WHERE risk != 0 AND status NOT IN ('translated','checked','reviewed')`.
- Do **not** open a transaction: the caller does (the connection is in autocommit mode; callers use
  `with db.Tx(conn):`). Do not call `commit()`.
- Call `progress(f"Scoring {done:,} / {total:,} strings…")` every `BATCH` rows when `ids` is None.
- Returns `{"scored": <rows looked at>, "changed": <rows written>, "risky": <rows whose new risk is >= 40>}`.

### `threshold(conn, share: float) -> int`

The lowest risk a string must have to be in the riskiest `share` percent of the translated strings.

- `share >= 100` → `0` (everything). `share <= 0` → `101` (nothing).
- `total = SELECT count(*) FROM units WHERE status IN ('translated','checked','reviewed')`; `total == 0` → `0`.
- `n = max(1, round(total * share / 100))`; the value is the risk of the n-th riskiest string:
  `SELECT risk FROM units WHERE status IN ('translated','checked','reviewed') ORDER BY risk DESC LIMIT 1 OFFSET n-1`.
- Never return less than `1` for `share < 100`: when the n-th string has risk 0, return `1` (strings without
  any signal are not "the riskiest", however large the share).

### `summary(conn) -> dict`

For the GUI: `{"total": N, "bands": {"high": a, "medium": b, "low": c, "none": d}}` over translated strings
(status in the three above), where high is `risk >= 70`, medium `40–69`, low `1–39`, none `0`. One SQL query
with `sum(CASE …)`; all values are ints (0 when the table is empty, never None).

## Tests (`tests/test_risk.py`)

Use a database without a project for speed: `conn = db.connect(tmp_path / "t.db"); db.init(conn)`, and insert
units with
`INSERT INTO units(uid, source, source_hash, kind, target, status, origin, attempts, flags) VALUES (…)`
(`source_hash` can be any text, e.g. the uid). Flags are stored with `json.dumps([...])`.

1. `test_score_table` — every row of the table above, asserted with `==`.
2. `test_rescore_writes_only_what_changed` — four units: (a) translated, flags `[shifted]`; (b) translated, no
   flags; (c) status `new` with `risk` set to 50 by hand; (d) translated, `origin='human'`, flags `[markup]`.
   After `rescore(conn)`: a=90, b=0, c=0, d=0; the result is `{"scored": 3, "changed": 1, "risky": 1}`.
   A second `rescore(conn)` returns `changed == 0`.
3. `test_rescore_counts_history` — one translated unit with two rows in `history`
   (`INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)`): risk becomes 20.
4. `test_rescore_some_ids` — two flagged units; `rescore(conn, ids=[first_id])` changes only the first, and
   leaves a `new` unit's hand-set risk of 50 untouched.
5. `test_rescore_survives_bad_flags` — a unit whose `flags` is the text `not json`: risk 0, no exception.
6. `test_threshold` — ten translated units with risks 90, 80, 70, 60, 50, 40, 30, 0, 0, 0 (set with UPDATE):
   `threshold(conn, 20) == 80`, `threshold(conn, 50) == 50`, `threshold(conn, 90) == 1`,
   `threshold(conn, 100) == 0`, `threshold(conn, 0) == 101`; on an empty database `threshold(conn, 20) == 0`.
7. `test_summary` — the same ten units: `{"total": 10, "bands": {"high": 3, "medium": 3, "low": 1, "none": 3}}`;
   on an empty database every number is 0.

## Report

Files written; one line per test; any value in the table you computed differently and why.
