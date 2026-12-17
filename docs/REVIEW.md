# Localie code review (v0.3.0, November 2026)

This is the review of the whole application, done after the v0.3.0 extraction work. Each finding has an
id that the plans in this folder refer to (`ROADMAP.md` lists them in order of work).

## What was read

| Read in full | Tested instead of read | Not reviewed |
|---|---|---|
| `core/`: `db`, `project`, `tasks`, `prompts`, `markup`, `langs`, `qa`, `build`, `glossary`, `align`, `gamefiles`, `gamefolder`, `context`, `guides` | The text format readers (`csvtable`, `jsonfile`/`jsonspan`, `gettext` PO, `xmltable`/`xmlspan`, `paradox`, `inifile`, `renpy`, `rpgmaker`, `subtitles`, `vdf`, `yamlfile`): an adversarial round trip — every entry translated into ten awkward strings (quotes, backslashes, line breaks, separators, markup characters, edge spaces, empty), written, read back — on 16 sample files | The binary formats `locres`, `gettext` MO, `bethesda`, `twloc` (covered only by the existing tests) |
| `server/`: `runner`, `jobs`, `app`, `static/app.js` (all pages); `cli.py`, `paths.py` | | `server/static/style.css`, `index.html`: the GUI was not opened in a browser, so layout, contrast and keyboard use are unchecked |
| `scan/scanner.py`, `scan/engines.py`; `archives/unity.py`, `unity_layouts.py`, `uepak.py`, `oodle.py`; `adapters/generic`, `adapters/bg3` (`__init__`, `pak`, `loca`, `game`); `formats/base.py`, `unitytext.py` | | `scan/fonts.py` beyond its first 50 lines; the archive readers for ZIP, Total War, Ren'Py, Godot, Bethesda; `adapters/bg3/lslib.py` |

The modules written by the Flash agents in v0.3.0 (`asar`, `ueaes`, the `auto` and `doctor` commands) were
reviewed through their diffs to existing files and their test results, not line by line.

Findings marked **verified** were reproduced with a script or on the real project data; the others come
from reading the code.

## What is in good shape

- The task pipeline is transactional and resumable: a batch is claimed in one transaction, every reply is
  written to the workspace at once, `submit(partial=True)` saves the valid lines and returns the rest.
- The runner handles quota, rate limits, sign-in failures and safety refusals as separate cases, with
  pauses that survive a restart.
- Writers change only text spans; every export is verified by reading the result back before the game's
  file is replaced, and every replaced file has a one-time backup.
- The GUI builds the page with DOM nodes and text nodes only (no `innerHTML`), so game text cannot inject
  markup.
- 172 tests, 15 files; the suite runs in about 15 seconds.

## Findings

Severity: **High** = wrong results or a risk for people who install the published tool; **Medium** = costs
money, time or quality; **Low** = polish.

### A. Languages

| Id | Sev. | Finding | Where |
|---|---|---|---|
| A1 | High | Only six target languages have a check for "is this text in the target language": `el`, `ru`, `uk`, `ja`, `zh`, `ko`. `zh-hans` and `zh-hant`, the codes the scanner uses, get none, nor do `bg`, `sr`, `ar`, `he`, `th`. **Verified.** | `core/langs.py` `LANGUAGES`, `get` |
| A2 | High | For every Latin-script target (French, German, Spanish, Polish…) the only untranslated check is "identical to the source and longer than two words". A half-translated line (`Ouvrez the door and take the key.`) passes with no issue. **Verified.** | `core/markup.py` `validate` |
| A3 | High | The source language is assumed to be English: `looks_like_english` and `_ENGLISH_COMMON`, the vocabulary regex `[a-z]`, translation-memory word matching `[A-Za-z]{3,}`, the glossary tokenizer (Latin letters only), glossary candidates found by capital letters, English plural rules, the `EN:` labels in work files and prompts. A Japanese → English project gets no glossary candidates, no similar-line examples and wrong "kept as is" decisions. | `core/langs.py`, `project.py` `vocab`, `tasks.py` `_plain_words`, `glossary.py` `_TOKEN`, `bootstrap`, `_singulars`, `prompts.py` `_line_block` |
| A4 | Medium | Greek-only logic runs for every target: the Greek stop-word list in `check_terms`, stemming only by Greek suffixes (other inflected languages get exact-prefix matching, so "glossary term not used" warnings will be noisy), the QA label "Latin and Greek letters mixed", the `;` question mark switched on by `code == "el"` in the alignment check. The alignment check's "capitalised names" signal carries no information for targets without capital letters, and its built-in weights were learned from one English → Greek project. | `core/glossary.py` `check_terms`, `langs.py` `stem`, `qa.py` `CODES`, `align.py` `_greek_q`, `align_default.json` |
| A5 | Medium | The GUI offers 17 target languages and no French, German, Spanish, Italian, Portuguese, Polish or Arabic (they need "Other…" and a typed code). | `server/app.py` `TARGET_LANGUAGES` |
| A6 | Low | Length warnings use one ratio for all languages: a correct Japanese translation of an English sentence is flagged "much shorter than the source". **Verified.** | `core/markup.py` `validate` |
| A7 | Low | A project name without ASCII letters becomes the folder `project` (`Μάντισον — Ελληνικά` → `project`), so the second such project fails with "already exists". **Verified.** | `core/project.py` `slugify` |

### B. Baldur's Gate 3 logic inside the game-agnostic core

| Id | Sev. | Finding | Where |
|---|---|---|---|
| B1 | Medium | `markup.validate` knows `<LSTag>`, treats `*…*` as narration and lists BG3's emphasis tags by name. For other games the asterisk rule can fire on ordinary text. | `core/markup.py` |
| B2 | Medium | The default notes per kind of text describe BG3 ("the Dungeon Master voice", "`<LSTag>` term"); briefs and prompts branch on `config["game"] == "bg3"` in five places; the glossary instructions tell every game's model to "use established terminology for D&D". | `core/tasks.py` `KIND_NOTES`, `_brief`, `claim_glossary`; `core/prompts.py` `_static` |
| B3 | Low | Glossary mining reads `<LSTag Tooltip=…>` in core; the build step imports the BG3 LSLib wrapper; the GUI highlights only BG3 markup, so placeholders of other games are not highlighted in the editor. | `core/glossary.py` `bootstrap`, `core/build.py`, `static/app.js` `TOKEN` |

### C. Translation flow and quality

| Id | Sev. | Finding | Where |
|---|---|---|---|
| C1 | High | A translation is copied to every other string with the same source text, whatever its context. Short labels ("Open", "Back", "Light", "Charge") are one word in English and several in most target languages (verb or adjective, gender, case). The only signal the model gets is "this text is used N× in the game". | `core/tasks.py` `submit`, `claim` (dedup by `source_hash`); `server/app.py` `save_unit` |
| C2 | High | A different number of line breaks is a blocking error for every format. The subtitle format is written to accept re-wrapped cues, and UI text is often wrapped by the engine, so correct translations are refused and retried. **Verified** for a subtitle cue. | `core/markup.py` `validate` |
| C3 | Medium | A batch holds up to 300 lines or 20,000 characters whatever the model. This size is why replies "lose their place" (the incident that `align.py` was written for). Nothing lowers the size for a model that skips lines, or raises it for one that never does. | `core/project.py` `DEFAULT_SETTINGS`, `server/runner.py` |
| C4 | Medium | Review is all-or-nothing: the review phase re-reads every translated string once, at about the cost of translating it. There is no selection by risk (flags, long lines, lines with glossary terms, low-confidence models) and no independent score that says how good a project is. | `core/tasks.py` `claim(kind="review")`, `server/runner.py` |
| C5 | Medium | Translation memory is per project and fuzzy-only: no reuse of exact matches from another project or an imported file, no TMX/CSV import or export of translations or glossary. A second game of a series, or a patch that reorders ids, starts from zero. | `core/tasks.py` `similar_examples` |
| C6 | Medium | A glossary change does not reach lines already translated unless someone opens the term's usage view; a new approved rendering leaves old lines inconsistent, and QA reports each as a separate warning. The usage view itself looks at no more than 3,000 strings found by the term's first word, so for a term starting with a common word ("Lord of…") the list, and the "translate those again" action built on it, is incomplete without saying so. | `core/glossary.py`, `core/qa.py`, `server/app.py` `glossary_usage`, `glossary_requeue` |
| C7 | Medium | The context guide is written once from one sample and never revisited, although the model knows far more about the game after translating it (speakers, relationships, recurring terms). The style-rules prompt has not been run against a model yet. | `core/guides.py` |
| C8 | Low | No support for length limits from the game (a button that holds 12 characters), and speaker gender is known only when the speaker's name is a glossary entry. | `core/tasks.py` `_speaker_genders` |

### D. Engines and cost

| Id | Sev. | Finding | Where |
|---|---|---|---|
| D1 | High | Translation runs only through three command-line agents (Antigravity, Claude Code, Gemini CLI). A user without one of them cannot translate. One call measured in this review: a 10,930-character prompt was billed as 14,902 input tokens, so about 12,000 tokens per call were the CLI's own overhead (one measurement, `gemini-3.8-flash-low`). There is no control over prompt caching, no structured output, no batch pricing. | `server/runner.py` `build_command`, `call_model` |
| D2 | Medium | Model names are fixed in the default settings (`gemini-3.8-flash-low`, fallback `claude-sonnet-4-6`). The fallback is no longer in the list `agy models` prints (it lists `claude-sonnet-5-5-*`). The GUI repeats old names as hints in five places (`claude-sonnet-4-6`, `gemini-3.1-pro-high`, `gemini-2.5-pro`). | `core/project.py` `DEFAULT_SETTINGS`; `static/app.js` `agentsPage`, `settings` |
| D3 | Medium | No estimate before a run and no ceiling during it: a 200,000-string project starts with no statement of expected tokens, and nothing stops a run at a daily or project budget. | `server/runner.py` |
| D4 | Low | `_pick` opens the project (config, adapter, manifest) to read the default model on every loop of every lane. | `server/runner.py` `_default_model`, `_default_fallbacks` |

### E. Data

| Id | Sev. | Finding | Where |
|---|---|---|---|
| E1 | Medium | The database has no schema version. Changes are a list of "add this column if missing"; an older Localie opening a newer database is not detected. | `core/db.py` `MIGRATIONS`, `init` |
| E2 | Medium | Absolute paths are stored in the database and in files: `tasks.path`, `project.json` `source_path`, the manifest's `game_dir`. `move-data` copies the project folders and deletes the old ones, but does not rewrite `tasks.path`, so open batches then point at a folder that is gone (from reading the code; not run). | `core/tasks.py` `claim`, `cli.py` `cmd_move_data` |
| E3 | Medium | Nothing is ever removed. The Baldur's Gate 3 project holds 689 task folders (4,098 files, 127 MB) and a 292 MB database. **Verified.** Finished workspaces, old builds, history rows and job results have no retention. | `core/tasks.py`, `core/build.py`, `server/jobs.py` |
| E4 | Medium | String search scans the table (`source LIKE '%q%'`, `fold(target) LIKE`) although a full-text index exists and is kept up to date; pages use `OFFSET` and count all matches each time. On 227,000 strings every search and page is a full scan. | `server/app.py` `units` |
| E5 | Low | QA flags are JSON text searched with `LIKE '%"code": "x"%'`, which depends on how `json.dumps` spaces its output. | `core/qa.py` `send_back`, `server/app.py` `units` |
| E6 | Medium | Full statistics (about ten counting queries over every string) are computed far more often than they change: for every project on each page navigation, because the sidebar reloads the project list, and every 2.5 seconds for as long as the Agents page is open, because the runner status call includes them. On the 227,000-string project that is a constant load while translating. | `server/app.py` `list_projects`, `runner_info`; `static/app.js` `renderSidebar`, `agentsPage` |
| E7 | Low | Editing a glossary term into one that already exists fails with the database's raw uniqueness error (HTTP 500). | `server/app.py` `glossary_edit`, `glossary_add` |

### F. Server and safety

| Id | Sev. | Finding | Where |
|---|---|---|---|
| F1 | High | The local server does not check who is calling. A request with a foreign `Host` and `Origin` header reached the handler (**verified** in process). Endpoints whose body is optional (start or stop the runner, export into the game, restore, build, QA, the file dialog) accept a POST with no body, which a web page can send to `127.0.0.1:8765` without a preflight. Endpoints that need a JSON body refused `text/plain` under FastAPI 0.143 (**verified**); `requirements.txt` allows versions from 0.115, which were not checked. No exploit was attempted. | `server/app.py` |
| F2 | Medium | Background jobs are kept in memory for ever with all their progress messages; a scan result with thousands of resources stays until Localie closes. Jobs cannot be cancelled. | `server/jobs.py` |
| F3 | Medium | `KeyError` is reported as a user error (HTTP 400 with the key as the message), which hides programming mistakes. | `server/app.py` `USER_ERRORS` |
| F4 | Medium | No test calls the HTTP API; `qa.py` and `build.py` are only tested through other modules. There is no linter, type check or CI configuration. | `tests/` |
| F5 | Low | 44 broad `except Exception` blocks, 11 of them in `archives/unity.py`; most drop the error without a trace. When a Unity game yields nothing there is no way to see why. | `archives/unity.py`, `scan/scanner.py`, `server/runner.py` |

### G. Extraction

| Id | Sev. | Finding | Where |
|---|---|---|---|
| G1 | Medium | Unity: one resource per asset file. Ori gives about 200 resources of one to six strings; an export backs up and rewrites each file. String-table keys are numeric ids because the shared table that names them is not read, so translators get no key hints. Addressables catalogs in the binary format (`catalog.bin`) are not handled. No rebuilt asset has been loaded by a running game yet. | `archives/unity.py`, `scan/scanner.py` `_unity_pass` |
| G2 | Medium | Unreal: the AES key finder knows one instruction pattern and found nothing in Layers of Fear 2023. Text that exists only in cooked assets (data tables, string tables, blueprints inside `.utoc/.ucas`) is not read. | `archives/ueaes.py`, `archives/uepak.py` |
| G3 | Medium | The scan is single-threaded and starts from nothing each time: Fabledom takes 40 s and Ori 32 s, mostly opening Unity files one after another. Results are not cached between the scan and project creation, which reads the same members again. | `scan/scanner.py` |
| G4 | Low | Fonts are reported but nothing can be done about a missing script: the user is told the text will show as boxes. | `scan/scanner.py` `_fonts` |
| G5 | Low | Still unreadable: GameMaker `data.win`, RPG Maker XP/VX/Ace, compiled Ren'Py without sources, KiriKiri, Godot compiled translations. | `scan/scanner.py` `_unreadable` |
| G6 | High | One string that a writer cannot store exactly stops the whole export. `export` reads each written file back and, if any translation differs, raises "N strings did not survive writing; the game was not touched" for everything, without naming the strings. Three writers change text on purpose or by nature (**verified** by the round-trip test): Unreal 3 `.int` turns `"` into `'` inside a quoted value, tab-separated tables turn a tab or line break into a space, INI and `.properties` drop spaces at the edges. A double quote in one translation therefore blocks exporting an Unreal 3 game. | `core/gamefolder.py` `export`; `formats/inifile.py`, `csvtable.py` |
| G7 | Low | An empty translation makes the entry disappear when the written file is read again (11 of 16 formats, **verified**), and in subtitle files it shifts the keys of every later cue. Validation refuses empty translations, so this needs a forced save in the editor to happen. | most of `formats/` |
| G8 | Low | Baldur's Gate 3 reader: looking up a file in a pak is a linear search per read; Zstandard-compressed entries are refused although the decoder is now installed; LSLib's exit code is ignored when converting character files, so a failed conversion looks like "no speaker names". | `adapters/bg3/pak.py` `entry`, `read`; `game.py` `character_names` |

### H. GUI

| Id | Sev. | Finding | Where |
|---|---|---|---|
| H1 | Medium | No bulk work on strings: no "approve all on this page", no find-and-replace across translations, no "send these back" for a search result. (The Glossary page has selection and bulk actions; the Strings page has none.) With 200,000 strings, fixing one systematic mistake means the glossary usage view or one string at a time. | `static/app.js` `strings` |
| H2 | Medium | A project cannot be deleted, renamed, duplicated or archived from the GUI or the CLI; the only way is the file system. There is no HTTP endpoint for it. | `server/app.py`, `static/app.js` `settings` |
| H3 | Low | One 1,158-line module; pages poll on timers (Agents: every 2.5 s and 8 s); search filters changed on the page are not written back to the address, so Back loses them. | `static/app.js` |
| H4 | Low | The GUI does not show what `doctor` knows (missing readers for the game being scanned are only in scan notes), nor token cost per project. The Context & style page does not say when a guide was written by the model, and offers no way to see what changed. | `static/app.js` `renderTools`, `context` |
| H5 | Low | Texts written for Baldur's Gate 3 are shown for every game: "scans the source for tooltip terms" (Glossary), "stage notes" (Settings), the feminine-variant field in the string editor. | `static/app.js` |

### I. Publishing

| Id | Sev. | Finding |
|---|---|---|
| I1 | High | No licence file. `tools/lslib` ships third-party binaries without their licence text next to them. |
| I2 | Medium | Windows only in practice (`run.bat`, `.venv\Scripts` paths in messages, `CREATE_NO_WINDOW`, `tkinter` dialogs); nothing says so, and nothing was run elsewhere. |
| I3 | Low | No `TODO`/`FIXME` markers are left in the code. The longest functions are `yamlfile._parse_scalar` (154 lines), `glossary.bootstrap` (148), `scanner.scan` (141), `cli.cmd_auto` (120), `runner._batch` (101). |
