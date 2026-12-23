# Localie — notes for agents

- Translating? Use the `localie-translate` skill. Edit only the workspace text files
  (`translation.txt`, `glossary.txt`, `new_terms.json`) and drive the loop with
  `.venv\Scripts\python.exe -m localie next | check | submit`.
- Never edit `projects\*\localie.db`, `project.json`, the game files or the code while translating.
- Developing Localie: Python 3.11+, run tests with `.venv\Scripts\python.exe -m pytest tests`.
  The GUI is plain ES modules in `localie/server/static/` (no build step).
- Game-specific code lives in `localie/adapters/<game>/` (extract, classify, PROTECTED markup,
  build, install_target). Everything in `localie/core/` is game-agnostic.
- Other games (`game: "generic"`): `localie/scan/` finds a game folder's text files (engine fingerprints,
  archives, languages, font check; read-only, time-bounded); `localie/formats/` reads entries and writes
  translations back by replacing only the text spans (`detect` -> options, `read`, `write`; `opts["view"] =
  "written"` reads where translations go, e.g. PO msgstr, XLIFF target, another CSV column);
  `localie/archives/` opens containers; `adapters/generic` turns `source/manifest.json` (resources + copied
  originals) into units `<rid>:<key>`; `core/gamefolder.py` exports per install strategy (replace / archive /
  patch-pak / loose) with backups and restore. Keys must never depend on the text (a translated file must
  read back under the same keys). Plan: `docs/PLAN_game_folders.md`.
- Unity (`archives/unity.py`): an asset file is an archive of made-up members (`I2/…`, `StringTable/…`, `Mono/<Class>`,
  `UIText/…`, `TextAsset/…`); `.unitytext` members are JSON documents read by `formats/unitytext.py`, whose `detect`
  fixes the language and the text fields once (options in the manifest). Script-class layouts come from a worker
  process (`archives/unity_layouts.py`): the native generator can kill its process, never call it in-process. Keep
  UnityPy's C typetree reader off. Real-game checks: `localie auto <folder> --no-run` with `LOCALIE_PROJECTS` set to a
  scratch folder; exports only into copies.
- Work is delegated through written handoffs (`docs/handoffs/`, rules in its README); `docs/ROADMAP.md` has the
  working order and the owner's decisions (English → Greek only, CLI agents first, API models as a fallback).
- The GUI's API needs the page's token (`server/app.py` `_guard`): tests call the ASGI app directly with it
  (`tests/test_server_guard.py`). `GenericAdapter.stored_as` says what a file format would really store.
- `adapters/generic/sequence.py` groups a file's lines into sections from their keys (`Unit.group`/`order`);
  formats that know the scene set `Entry.group` themselves and are left alone. Briefs and prompts call a group
  what the adapter's `GROUP_LABEL` says ("Section"; BG3: "Conversation").
- Unreal without own `.locres`: `UnrealPak.asset_text()` collects keyed texts from the assets
  (`archives/ueassettext.py`) under a made-up member (the future `Game.locres` path); `formats/uetext.py` reads
  that JSON document and writes a new `.locres` (it also reads back what it wrote).
- The scanner never ticks Unreal's own tables (`ENGINE_TEXT`) and explains an empty result in `_why_nothing`.
  Unity: never read a Font object with `obj.read()` (one call per byte of the font; use `_font_blob`).
- Database changes are numbered steps in `core/db.py` `MIGRATIONS` (append only; `SCHEMA` stays as it is).
  `core/risk.py` scores translations (`units.risk`; rescored on submit and by QA; review claims by it).
  `core/retention.py` trims a batch folder at submit (brief, context, source copy) and cleans a project
  (`localie clean`); look for a finished batch under `work/<task id>` or in `work/archive-<yyyy-mm>.zip`.
- `core/guides.py` + `Runner._prepare`: a new project's context guide / style rules are written once by the model.
- Edit code containing `\r`/`\n` escapes with the Edit tool, not shell heredocs (they turn escapes into
  real line breaks).
- Shared helpers, use them instead of new ones: `core/atomic.py` (every file write: `atomic_write_text`,
  `staged_file`, `snapshot_file`), `core/pathguard.py` (paths from settings, manifests or the API must stay in their
  folder), `core/subprocess_supervisor.py` (every child process), `server/schemas.py` (request bodies; a bulk filter
  refuses unknown keys, so a change never widens). `jobs.start(..., project=slug)` is required.
- Plurals (`core/plurals.py`, categories in `lang/data/*.json`): a string with a plural is one unit with
  `source_plural` and `plural_forms` (JSON); `target` holds the primary form. Write both together and check every form
  with `plurals.check_forms`.
- The shared glossary (`core/workspace_glossary.py`) spans projects: pass `project=` to `glossary.usable_rows` and
  `glossary.matcher`, and `expansion=` to the `core/risk.py` functions.
- Browser tests (`tests/test_*_ui.py`) are skipped without Python's Playwright.
