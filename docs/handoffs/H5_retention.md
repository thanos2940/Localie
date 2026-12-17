# H5 — Retention: batch folders, history, builds

## Why

A project grows without limit. Measured on the Baldur's Gate 3 project: 689 batch folders, 121 MB
(`translation.txt` 34 MB, `context.json` 32 MB, `source.txt` 21 MB, `task.json` 18 MB, `BRIEF.md` 14 MB) next to
a 278 MB database. After a batch is submitted, the brief, the source copy and the context file are never read
again (the alignment check reads the database only). Every build keeps a full copy of the game file.

This handoff writes one module that measures and cleans a project's folder. The orchestrator calls it from
`tasks.submit`, the CLI (`localie clean`) and the GUI.

## Files

- **Create** `localie/core/retention.py`
- **Create** `tests/test_retention.py`
- Read only (do not change): `localie/core/tasks.py` (file-name constants `BRIEF`, `SOURCE`, `CONTEXT`, `WORK`,
  `GLOSSARY_WORK`, `TERMS`, `MANIFEST`, `SUMMARY`; `_write_workspace`), `localie/core/db.py`,
  `localie/core/project.py`, `localie/core/build.py` (`list_builds`).

A project folder looks like this (`project.folder` is a `pathlib.Path`; `project.conn` is the SQLite
connection in autocommit mode; `project.settings` is a dict):

```
<project>/localie.db            the database (plus localie.db-wal, localie.db-shm while open)
<project>/work/<task id>/       one folder per batch: BRIEF.md, context.json, source.txt, translation.txt
                                (or glossary.txt), new_terms.json, task.json, sometimes notes.md
<project>/build/<stamp>/        one folder per build (stamp like 20261116-101500, sorts by time)
<project>/backups/, logs/, source/
```

Table `tasks(id, kind, status, path, created_at, finished_at, …)`: `status` is `open`, `submitted` or
`released`; `finished_at` is an ISO time in UTC such as `2026-11-16T10:15:00+00:00` (NULL while open).
Table `history(id, unit_id, target, origin, at)`: one row per saved text of a string; `origin` is `human` for
a person's edit, anything else (`agent:…`, `review:…`, `propagated`, NULL) for a model's.

## Design

```python
"""What a project keeps on disk, and cleaning it: finished batch folders, old history rows, old builds."""
from __future__ import annotations

REBUILDABLE = ("BRIEF.md", "context.json", "source.txt")   # never read again once a batch is finished
```

Import the names from `tasks` instead of repeating the strings if that does not create an import cycle:
`retention` may import `tasks` constants lazily inside functions, but **`tasks.py` will import `retention`**, so
at module level `retention.py` must not import `localie.core.tasks`. Simplest: keep the three literal names
above in `retention.py`.

### `folder_size(path: Path) -> tuple[int, int]`

`(bytes, files)` of everything under `path`, 0, 0 when it does not exist. Files that vanish or cannot be read
while walking are skipped (catch `OSError` per file).

### `sizes(project) -> dict`

```python
{"database": <bytes of localie.db + localie.db-wal if present>,
 "work": {"bytes": …, "files": …, "folders": <task folders in work/>, "archives": <archive-*.zip files in work/>},
 "builds": {"bytes": …, "count": <folders in build/>},
 "backups": <bytes>, "logs": <bytes>, "source": <bytes>,
 "history": <rows in the history table>,
 "total": <bytes of the whole project folder>}
```

### `trim_task(folder: Path) -> int`

Deletes the `REBUILDABLE` files in one batch folder; returns the bytes freed. A missing folder or file is not
an error (returns 0 for it). Never deletes anything else. Never raises `OSError` (a file locked by another
program is left in place and not counted).

### `trim_finished(project) -> dict`

For every task with `status != 'open'`: `trim_task(project.path("work", task_id))`. The folder is always
`work/<task id>` inside the project — do **not** use the `tasks.path` column (it holds an absolute path that is
stale after a project was moved). Returns `{"folders": <folders where something was deleted>, "bytes": …}`.

### `archive_finished(project, days: int, now: datetime | None = None) -> dict`

Packs the folders of finished batches that are older than `days` days into monthly zip files and deletes the
folders.

- Candidates: tasks with `status != 'open'` and a `finished_at` earlier than `now - days` (`now` defaults to
  `datetime.now(timezone.utc)`; parse with `datetime.fromisoformat`; a `finished_at` that cannot be parsed is
  skipped; a naive time is treated as UTC), whose folder `work/<task id>` exists.
- `days <= 0` → archive nothing, return zeros (the setting 0 means "keep folders as they are").
- Zip: `work/archive-<yyyy>-<mm>.zip`, month of `finished_at`; opened in append mode
  (`zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED)`); members `<task id>/<file name>` for each file directly
  in the folder (batch folders have no sub-folders; ignore any that exist). Before adding, `trim_task` the
  folder so rebuildable files are not packed. A member name that is already in the zip is skipped, not written
  twice.
- A folder is removed (`shutil.rmtree(folder, ignore_errors=True)`) only **after** its zip file has been closed
  successfully. Group candidates by month so each zip is opened once.
- Never touches a task whose status is `open`, whatever its age.
- Returns `{"folders": <folders packed>, "bytes": <bytes of the folders removed, measured before packing>,
  "archives": <sorted list of zip file names written to>}`.

### `prune_history(conn, keep: int) -> int`

Deletes old model rows from `history`: for each `unit_id`, among rows whose `origin` is not `'human'`
(NULL counts as a model's), keep the `keep` newest (largest `id`), delete the rest. Rows with origin `'human'`
are never deleted and do not count towards `keep`. `keep <= 0` → delete nothing, return 0 (0 means "keep
everything"). One statement:

```sql
DELETE FROM history WHERE id IN (
  SELECT id FROM (
    SELECT id, row_number() OVER (PARTITION BY unit_id ORDER BY id DESC) AS rn
    FROM history WHERE coalesce(origin, '') != 'human')
  WHERE rn > ?)
```

Returns the number of rows deleted (`cursor.rowcount`). Does not open a transaction itself.

### `prune_builds(project, keep: int) -> dict`

Folders directly in `build/`, sorted by name; all but the last `keep` are removed with `shutil.rmtree`.
`keep <= 0` → nothing removed. Files directly in `build/` are left alone. Returns
`{"removed": <count>, "bytes": <bytes freed>}`.

### `clean(project, vacuum: bool = False, progress=lambda m: None, now=None) -> dict`

Runs everything with the project's settings (`project.settings.get("keep_work_days", 30)`,
`.get("keep_history", 3)`, `.get("keep_builds", 3)`):

1. `progress("Trimming finished batch folders…")`, `trim_finished`
2. `progress("Packing old batch folders…")`, `archive_finished(project, days, now)`
3. `progress("Removing old history…")`, `prune_history` inside `with db.Tx(project.conn):`
4. `progress("Removing old builds…")`, `prune_builds`
5. when `vacuum`: `progress("Compacting the database…")`, then
   `project.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")` and `project.conn.execute("VACUUM")`
   (outside any transaction).

Returns `{"before": sizes-before, "after": sizes-after, "freed": before["total"] - after["total"],
"trimmed": …, "archived": …, "history_rows": <deleted>, "builds": …}`.

## Tests (`tests/test_retention.py`)

Build a real project for the tests the same way `tests/test_runner_batch_size.py` does (its `project` fixture:
`monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")`, `make_english_pak`,
`Project.create(...)`, `p.import_source()`), **without** the runner parts. Claim batches with
`tasks.claim(project, kind="translate", agent="test", max_units=5, commands=False)`; the returned dict has
`"id"` and `"path"`. To finish a batch without translating, set it finished directly:
`project.conn.execute("UPDATE tasks SET status='submitted', finished_at=? WHERE id=?", (iso_time, task_id))`.

1. `test_trim_task_removes_only_rebuildable_files` — after a claim, the folder has `BRIEF.md`, `context.json`,
   `source.txt`, `translation.txt`, `task.json`, `new_terms.json`. `trim_task` returns a number > 0; the first
   three are gone, the last three remain; a second call returns 0; `trim_task(tmp_path / "nothing")` returns 0.
2. `test_trim_finished_leaves_open_batches_alone` — two claims, the first marked submitted: after
   `trim_finished`, the first folder has no `BRIEF.md`, the second still has it; result `folders == 1`.
3. `test_archive_packs_old_finished_batches` — three claims: A submitted with `finished_at`
   `2026-01-10T08:00:00+00:00`, B submitted `2026-03-01T08:00:00+00:00`, C left open. With
   `now = datetime(2026, 3, 15, tzinfo=timezone.utc)` and `days=30`: A's folder is gone and
   `work/archive-2026-01.zip` contains `"<A id>/translation.txt"` and `"<A id>/task.json"` but not
   `"<A id>/BRIEF.md"`; B's and C's folders still exist; result `folders == 1`,
   `archives == ["archive-2026-01.zip"]`. Calling it again returns `folders == 0`. `days=0` archives nothing.
4. `test_prune_history_keeps_people_and_the_newest` — for one unit insert history rows in this order with
   origins `agent:a`, `human`, `agent:b`, `agent:c`, `agent:d`, `None`; for a second unit one row `agent:a`.
   `prune_history(conn, 2)` returns 3; what remains for the first unit, by target text, is the `human` row and
   the two newest model rows (`agent:d` and the `None` one); the second unit keeps its row.
   `prune_history(conn, 0)` returns 0.
5. `test_prune_builds_keeps_the_newest` — create `build/20260101-000000`, `build/20260201-000000`,
   `build/20260301-000000`, each with a small file, plus a file `build/readme.txt`: `prune_builds(project, 2)`
   returns `removed == 1`, the January folder is gone, the other two and `readme.txt` remain.
6. `test_sizes_and_clean` — `sizes(project)` has the keys listed above, `work["folders"]` equals the number of
   claims, `total >= database`. Then with one old submitted batch, five history rows for one unit and four
   build folders, `clean(project, vacuum=True, now=…)` returns a dict with the keys above, `history_rows == 2`,
   `builds["removed"] == 1`, `archived["folders"] == 1`, and the project still opens:
   `project.conn.execute("SELECT count(*) FROM units").fetchone()[0] > 0`.

## Report

Files written; one line per test; anything that had to differ from this text and why.
