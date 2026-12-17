# H1 — What a game file can hold: storage check, export fallback, free line breaks

Read `README.md` in this folder first and follow its rules. Findings G6 and C2 in `docs/REVIEW.md`.

## Why

1. Some file formats cannot store every text. Verified: an Unreal 3 `.int` quoted value turns `"` into `'`; a
   tab-separated table turns a tab into a space; INI values lose spaces at the edges. Today `gamefolder.export`
   reads each written file back and, if any translation differs, raises
   `"<file>: N strings did not survive writing; the game was not touched"` — one string stops the export of the
   whole game, and the message does not name it.
2. A different number of line breaks is a blocking error for every format, but subtitle cues may be re-wrapped.

## Files

- `localie/formats/base.py` — one new class attribute
- `localie/formats/subtitles.py` — set that attribute
- `localie/adapters/generic/__init__.py` — two new methods on `GenericAdapter`
- `localie/core/markup.py` — one new parameter of `validate`
- `localie/core/tasks.py` — only inside `check`
- `localie/core/qa.py` — `CODES`, `RETRANSLATE`, `run`
- `localie/core/gamefolder.py` — only inside `export`, plus one small helper
- `tests/test_storage.py` — new

Do not touch `server/app.py`, `server/runner.py`, `core/prompts.py` or any other file.

## Design

### 1. `formats/base.py`

In `class Format`, next to `install = "replace"`:

```python
    free_line_breaks = False             # True: a translation may have a different number of line breaks
```

In `formats/subtitles.py`, `SubtitleFormat` sets `free_line_breaks = True`.

### 2. `adapters/generic/__init__.py`, class `GenericAdapter`

In `__init__`, after `self.manifest` is loaded:

```python
        self._free_breaks = {r["id"] for r in self.manifest.get("resources", [])
                             if formats.get(r["format"]).free_line_breaks}
```

New methods:

```python
    def free_line_breaks(self, uid: str) -> bool:
        """May this string's translation have a different number of line breaks than its source?"""
        return uid.split(":", 1)[0] in self._free_breaks

    def stored_as(self, texts: dict[str, str]) -> dict[str, str | None]:
        """What the game's file would hold for these translations, for the ones it cannot hold exactly.

        ``texts``: unit uid -> translation. Each resource that has one of these uids is written (a copy in
        memory, from its original) with them and read back. Returns uid -> the text read back, for every uid
        whose text came back different; ``None`` when the entry is no longer there. An empty dict means every
        text can be stored as written."""
```

Implementation of `stored_as`:
- `base = self.manifest_path.parent`.
- For each resource `r` in `self.manifest["resources"]`: `prefix = r["id"] + ":"`;
  `own = {uid[len(prefix):]: t for uid, t in texts.items() if uid.startswith(prefix)}`; skip when empty.
- `fmt = formats.get(r["format"])`; `opts = dict(r.get("options") or {})`.
- `new = fmt.write(self._resource_data(base, r), own, opts)`;
  `back = {e.key: e.text for e in fmt.read(new, {**opts, "view": "written"})}`.
- For each `key, text` in `own`: if `back.get(key) != text`: `out[prefix + key] = back.get(key)`.
- If `fmt.write` or `fmt.read` raises `ValueError`, `KeyError`, `UnicodeError` or `struct.error` (import `struct`),
  every uid of that resource goes into the result with `None`.
- Compare texts after normalising `\r\n` to `\n` on both sides (readers return `\n`).

### 3. `core/markup.py`

`validate(source, target, adapter, lang, kind="", allow_latin=None, vocab=None, strict_breaks: bool = True)`.
Where the line-break count is compared today (`if src_breaks != tgt_breaks:` → `issue(ERROR, "newlines", …)`):
with `strict_breaks=False` the same message is issued as `WARNING` instead of `ERROR`. Nothing else changes.
Add to the docstring: "``strict_breaks``: False for formats whose text may be re-wrapped (subtitles)."

### 4. `core/tasks.py`, function `check` (translate and review tasks only; the glossary branch is untouched)

- Before the loop over `items`: `free = getattr(project.adapter, "free_line_breaks", None)`.
- Both calls of `markup.validate` in the loop get `strict_breaks=not (free and free(u["uid"]))`.
- After the loop and **before** `_check_alignment(project, report, items, units)`:

```python
    stored_as = getattr(project.adapter, "stored_as", None)
    if stored_as:
        pending = {units[items[n]]["uid"]: n for n, line in report["lines"].items()
                   if n not in report["errors"] and not line.get("kept") and items[n] in units}
        texts = {uid: report["lines"][n]["text"] for uid, n in pending.items()}
        for uid, stored in (stored_as(texts) if texts else {}).items():
            n = pending[uid]
            report["errors"][n] = [markup.issue(markup.ERROR, "format", _format_msg(stored))]
            report["done"] -= 1
```

- New module-level helper next to `_useful_note`:

```python
def _format_msg(stored: str | None) -> str:
    """Why the game's file cannot take a translation as it is written."""
    if stored is None:
        return "the game's file format cannot hold this text (the entry would be lost)"
    return ("the game's file format cannot hold this text as written; it would be stored as “"
            + escape(stored)[:120] + "” — rewrite it without the characters that change")
```

  (`escape` is the function at the top of `tasks.py`.)

### 5. `core/qa.py`

- `CODES` gets `"format": "The game's file cannot hold this text as written"` (place it after `"newlines"`).
- `RETRANSLATE` gets `"format"` appended.
- In `run`: the `SELECT` also selects `uid`. `free = getattr(project.adapter, "free_line_breaks", None)`; the
  `markup.validate` call gets `strict_breaks=not (free and free(r["uid"]))`.
- After the per-row loop and before the alignment step (`for uid, issue in alignment(...)`):

```python
    stored_as = getattr(project.adapter, "stored_as", None)
    if stored_as:
        progress("Checking that the game's files can hold every translation…")
        by_uid = {r["uid"]: r["id"] for r in rows if r["target"].strip() != r["source"].strip()}
        differ = stored_as({r["uid"]: r["target"] for r in rows if r["uid"] in by_uid})
        for uid, stored in differ.items():
            flags[by_uid[uid]].append(markup.issue(markup.ERROR, "format", tasks_format_msg(stored)))
```

  `qa.py` must not import `tasks` (circular: `tasks` does not import `qa`, but keep `qa` free of it). So put the
  message text in **`markup.py`** instead: add `def format_issue(stored: str | None) -> dict` to `markup.py` that
  returns `issue(ERROR, "format", <the message above>)` (escape line breaks in `stored` with
  `stored.replace("\n", "\\n")`), and use `markup.format_issue(stored)` in both `tasks.check` and `qa.run`.
  Then `_format_msg` in `tasks.py` is not needed: do not add it.

### 6. `core/gamefolder.py`, function `export`

Today, inside `for (install, rel), res in _targets(p).items():`

```python
        new = {r["id"]: p.adapter.translated_bytes(r, base, texts) for r in res}
        # verify every resource reads back with its translations before touching the game
        for r in res:
            opts = {**(r.get("options") or {}), "view": "written"}
            back = {f"{r['id']}:{e.key}": e.text for e in formats.get(r["format"]).read(new[r["id"]], opts)}
            bad = [u for u, t in texts.items() if u.startswith(r["id"] + ":") and back.get(u) not in (t, None)]
            if bad:
                raise RuntimeError(f"{rel}: {len(bad)} strings did not survive writing; the game was not touched")
```

Replace the verification loop by a per-string fallback:

```python
        new = {}
        for r in res:
            data, lost = _write_resource(p, r, base, texts)
            new[r["id"]] = data
            not_stored.update(lost)
```

with, before the outer loop, `not_stored: dict[str, str | None] = {}`, and a new module-level helper:

```python
def _write_resource(p: Project, r: dict, base: Path, texts: dict[str, str]) -> tuple[bytes, dict]:
    """A resource's bytes with its translations, and the strings the file format could not hold
    (uid -> what it would have stored). Those keep their original text; if the file still does not read
    back right without them, the whole resource stays in its original language."""
```

Logic of `_write_resource`:
1. `own = {u: t for u, t in texts.items() if u.startswith(r["id"] + ":")}`. If empty: return the original bytes
   (`p.adapter.translated_bytes(r, base, {})`) and `{}`.
2. `lost = p.adapter.stored_as(own)`.
3. If `lost` is empty: return `p.adapter.translated_bytes(r, base, own), {}`.
4. `keep = {u: t for u, t in own.items() if u not in lost}`. If `p.adapter.stored_as(keep)` is not empty (the file
   still does not hold what is left): return `p.adapter.translated_bytes(r, base, {})` and
   `{u: None for u in own}`.
5. Otherwise return `p.adapter.translated_bytes(r, base, keep), lost`.

After the outer loop, before `info = {...}`:

```python
    if not_stored:
        problems.append(f"{len(not_stored)} strings could not be stored as written in the game's file format; "
                        f"they were left in the original language (see Quality checks: “{FORMAT_LABEL}”)")
        _flag_not_stored(p, not_stored)
```

- `FORMAT_LABEL = "The game's file cannot hold this text as written"` as a module constant (same words as
  `qa.CODES["format"]`; do not import `qa` here).
- `_flag_not_stored(p, not_stored)`: in one `db.Tx(p.conn)`, for each uid read the unit's `flags` (JSON list or
  NULL), append `markup.format_issue(stored)` unless an issue with code `"format"` is already there, and write it
  back (`UPDATE units SET flags=? WHERE uid=?`). Import `markup` from `.` (`from . import db, markup`).
- `info` gets `"not_stored": sorted(not_stored)[:500]`.

Everything else in `export` (backups, the archive branch's own byte-for-byte check, restore) stays as it is.

## Tests — `tests/test_storage.py`

Use the temp-projects fixture pattern of `tests/test_gamefolder.py`
(`monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")`). Build projects without the
scanner, straight through `gamefolder.create_project(name, "Greek", "el", str(game_dir), [resource], "Test",
{"id": "unknown", "name": "Test"})` where `resource` is a dict
`{"id": "r01", "path": <relative path>, "format": <id>, "options": fmt.detect(data, path, "en"), "language": "en",
"install": "replace", "strings": <n>}`. Open the project with `Project(tmp_path / "projects" / res["slug"])` and
close it in a `finally`.

Fixture game A (Unreal 3 style), file `Localization/INT/Core.int`, written as UTF-16 with BOM
(`text.encode("utf-16")`):

```
[Errors]
Bad="Something went wrong here"
Worse="It is very bad today"
```

Fixture game B (subtitles), file `Movies/intro_EN.srt`, UTF-8 with CRLF line ends:

```
1
00:00:01,000 --> 00:00:03,000
I never wanted
any of this.

2
00:00:04,000 --> 00:00:06,000
Leave me alone.
```

Tests and expected results:

1. `test_validate_strict_breaks`: with a tiny stand-in adapter object (attributes `PROTECTED = re.compile(r"(?!x)x")`,
   `OPENERS = {}`, `CLOSERS = {}`) and `langs.get("el", "Greek")`:
   `markup.validate("a line\nsecond", "μία γραμμή μόνο", adapter, lang)` contains an issue with code `newlines` and
   level `error`; the same call with `strict_breaks=False` contains code `newlines` with level `warning` and no
   issue of level `error`.
2. `test_stored_as_reports_changed_text` (game A): `p.adapter.stored_as({"r01:Errors/Bad": 'Κάτι "πήγε" στραβά',
   "r01:Errors/Worse": "Είναι πολύ άσχημα"})` equals `{"r01:Errors/Bad": "Κάτι 'πήγε' στραβά"}`.
   (Check the keys the reader gives with `formats.get("ini").read(...)` logic: section `Errors`, key `Bad` →
   `Errors/Bad`.)
3. `test_free_line_breaks_by_format`: game B's adapter: `free_line_breaks("r01:c0001")` is True; game A's:
   `free_line_breaks("r01:Errors/Bad")` is False.
4. `test_check_flags_text_the_file_cannot_hold` (game A): `info = tasks.claim(p)`; find the line numbers from
   `tasks._manifest(Path(info["path"]))["sources"]`; `tasks.apply_lines(info["path"], "translate", {n_bad:
   {"text": 'Κάτι "πήγε" στραβά εδώ'}, n_worse: {"text": "Είναι πολύ άσχημα σήμερα"}})`; `report = tasks.check(p,
   info["id"])`: `report["errors"][n_bad]` has an issue with code `format` whose message contains `'πήγε'`
   (with the single quotes); `n_worse` is not in `report["errors"]`.
5. `test_check_allows_rewrapped_subtitles` (game B): claim; translate cue 1 (two lines in the source) as the
   single line `"Δεν ήθελα ποτέ τίποτα από όλα αυτά."` and cue 2 as `"Άσε με ήσυχο."`; `tasks.check`: no entry in
   `report["errors"]`; the first cue's number is in `report["warnings"]` with code `newlines`.
6. `test_export_keeps_going_and_names_what_was_lost` (game A): set translations straight in the database
   (`UPDATE units SET target=?, status='translated', origin='test' WHERE uid=?`) — `r01:Errors/Bad` →
   `'Κάτι "πήγε" στραβά εδώ'`, `r01:Errors/Worse` → `"Είναι πολύ άσχημα σήμερα"`; `out = gamefolder.export(p)` does
   not raise; the game's file, decoded as UTF-16, contains `Είναι πολύ άσχημα σήμερα` and still contains
   `Something went wrong here`; `out["not_stored"] == ["r01:Errors/Bad"]`; one of `out["problems"]` contains
   `"1 strings could not be stored"`; the unit `r01:Errors/Bad` has a flag with code `format` in the database;
   a backup `Core.int.localie-original` exists next to the file.
7. `test_export_unchanged_when_everything_fits` (game A, both translations without double quotes):
   `out["not_stored"] == []`, `out["problems"] == []`, both Greek texts are in the file.
8. `test_qa_reports_format` (game A, translations as in test 6): `qa.run(p)`: the summary's `by_code` has
   `"format": 1`.

## Report

As the README says, plus: the exact key names the INI reader gave for game A (in case they are not
`Errors/Bad` and `Errors/Worse`), and whether any caller of `markup.validate` other than `tasks.check` and
`qa.run` needs `strict_breaks` (the orchestrator will wire `server/app.py`).
