# Plan: data, server and tooling

Findings: E1–E6, F1–F5, I1–I3 in `REVIEW.md`.

## Goal

A project can be moved, upgraded and kept for years without growing without bound; the local server only
does what the person at the keyboard asked; and a change that breaks something is caught before release.

## 1. Server safety (F1) — first, before publishing

Localie's server can write into game folders and start paid model runs. It listens on `127.0.0.1` only, but it
does not check who is asking.

- **Host check.** A middleware refuses any request whose `Host` header is not `127.0.0.1:<port>` or
  `localhost:<port>` (this closes DNS rebinding).
- **Origin check.** For every method other than GET/HEAD: when an `Origin` header is present it must be the
  server's own origin; otherwise 403.
- **Session token.** On start the server makes a random token, puts it in the page it serves (`index.html`, a
  `<meta>` tag) and requires it in an `X-Localie-Token` header on every `/api/` call; `app.js`'s `api()` adds it. A
  page from another site cannot read the token, so it cannot call the API even with a request that needs no
  preflight. The CLI does not use HTTP, so nothing else changes.
- **Bodies.** Every state-changing endpoint requires `Content-Type: application/json` even when its body is empty
  (today eight endpoints take `Body(default={})`).
- Pin `fastapi>=0.130` in `requirements.txt` after confirming the first version that refuses a JSON body sent as
  `text/plain` (0.143 does; 0.115 was not tested).
- Tests: foreign Host → 400; foreign Origin → 403; missing token → 403; the GUI's own calls pass.

## 2. API tests and tooling (F3, F4, I3)

- `tests/test_api.py` with FastAPI's test client (`httpx` in the dev requirements) on a temp projects folder:
  create a project from a file and from a scan, list and search strings, save a string, run QA, build, start and
  stop the runner with the fake provider, every job type to completion, and the safety cases of section 1.
- `USER_ERRORS` loses `KeyError`; a missing JSON field becomes an explicit `ValueError("missing: name")` through a
  small `need(body, "name")` helper.
- `pyproject.toml`: `ruff` (the rules the code already follows: line length 120, imports sorted) and `pyright` in
  basic mode on `localie/core` and `localie/engines`; a GitHub Actions workflow that runs both and the tests on
  Windows and Linux (Linux run tells which Windows-only assumptions exist, see I2).
- Broad `except Exception` blocks (44): each either names the exceptions it expects or logs the error at debug
  level through one `localie.log` helper; `LOCALIE_DEBUG=1` writes them to `projects/<slug>/logs/debug.log` and,
  for scans, to a "details" section of the scan report (this is how "Unity game yields nothing" becomes
  explainable, F5).
- Split the five longest functions when they are next touched, not as a goal in itself.

## 3. Schema versions and migrations (E1)

- `meta('schema_version')`. `db.init` runs numbered migration functions from the stored version to the current
  one inside one transaction, and refuses to open a database with a higher version ("made by a newer Localie").
- Before a migration that rewrites data, copy `localie.db` to `backups/localie-v<old>.db`.
- The three existing add-column entries become migrations 1–3; a fresh database is created at the current
  version.

Planned schema changes from the other plans, so they land as one migration each rather than piecemeal:
`units.risk`, `units.copied_from`, `units.slot` (quality); `tm` and `speakers` tables (quality);
`usage.cached_in`, `usage.cost` (engines); `issues(unit_id, code, level, msg)` replacing the JSON in
`units.flags` (E5, below).

## 4. Paths that survive a move (E2)

- Store paths relative to the project folder wherever the target is inside it: `tasks.path` becomes
  `work/<task id>` and is resolved on read; the manifest path in `project.json` likewise. A migration rewrites
  existing rows whose path starts with the current project folder.
- `move-data` then needs no rewriting. Add a test: create a project with an open task, move the data folder,
  `check` and `submit` the task.
- Paths outside the project (the game folder, the original pak) stay absolute, and `Project` reports a clear
  "the game folder moved" state instead of failing inside an export.

## 5. Retention (E3, F2)

Measured on the BG3 project: 689 task folders (4,098 files, 127 MB) and a 292 MB database.

- **Workspaces.** When a task is submitted, keep `task.json`, the final work file and the report; delete the
  brief, the source copy and the context file (they can be rebuilt). After 30 days (setting), pack a submitted
  task's remaining files into `work/archive-<yyyy-mm>.zip`. `align.batch_rows` needs only the database, so QA is
  unaffected (confirm in the test).
- **History.** Keep every human edit; for agent rows keep the last three per string.
- **Builds.** Keep the last three build folders (setting).
- **Jobs.** Keep a job's result for 10 minutes after it is first read, cap messages at the last 200, and add
  cancel: the job's progress callback raises `Cancelled` when asked (scan, import, QA and export already call it
  often enough to stop within a second or two).
- A "Storage" block on the Settings page shows the sizes and a "Clean up now" button; `localie clean` does the same.

## 6. Search and counts (E4, E5, E6)

- **Search** uses the `units_fts` index when the query has a word of three letters or more (`MATCH`, prefix
  queries, then the same filters); it falls back to `LIKE` for shorter queries and for the uid field. For CJK
  sources the trigram index of `PLAN_languages.md` serves the same purpose.
- **Paging** by key (`WHERE id > ? ORDER BY id LIMIT ?`) instead of `OFFSET`; the total count is computed once per
  search and cached for the filter.
- **Issues table** replaces `flags LIKE '%"code": "x"%'`: `issues(unit_id, code, level, msg)` with an index on
  `(code, unit_id)`. QA writes it in bulk; the per-code counts on the QA page become one `GROUP BY`.
- **Statistics.** `Project.stats()` is cached per project and invalidated when a task is submitted or a string
  is saved (a counter in `meta`); the sidebar asks for names only, the home page for cached stats, and the
  runner status call (polled every 2.5 s by the Agents page) reads the cached numbers instead of counting
  every string each time.
- **Glossary edits (E7).** A duplicate term is reported as "this term already exists" with a link to it.

## 7. Publishing chores (I1, I2)

- Add the licence the owner chooses; add `tools/lslib/LICENSE` (LSLib's own) and a `THIRD_PARTY.md` listing LSLib,
  UnityPy, TypeTreeGeneratorAPI, pyooz and their licences. **Check before publishing:** pyooz wraps the `ooz`
  decoder; its licence terms decide whether it can be a default requirement or must stay an optional install the
  user chooses.
- State "Windows 10/11" in the README. The Linux CI run of section 2 lists what would need changing (paths in
  messages, `run.bat`, the file dialog); doing it is a separate decision.
- `localie --version`; a `CHANGELOG.md` started at 0.3.0.

## Steps

1. Server safety (section 1) and the API tests that cover it (section 2, first item). Blocks publishing.
2. Licence and third-party notices (section 7). Blocks publishing.
3. Schema versioning (section 3) — before any plan adds a column.
4. Relative paths (section 4), retention (section 5).
5. Tooling and CI; error logging (section 2).
6. Search, issues table, cached stats (section 6).

## Acceptance

- A request from another origin, or without the token, changes nothing and gets 403; the GUI works as before.
- A database from 0.3.0 opens in the new version, is migrated once with a backup, and an older build refuses it
  with a clear message.
- After `move-data`, an open batch can be checked and submitted.
- After clean-up the BG3 project's `work` folder is under 20 MB and QA gives the same counts as before.
- Searching a word in 227,000 strings returns in under 200 ms (measure before and after).

## Risks

- The token breaks anything that calls the API from outside the page (none is known; say so in the changelog).
- Deleting workspace files is not reversible: the first release only *packs* them into the monthly zip, and
  deletes nothing but the rebuildable files.
