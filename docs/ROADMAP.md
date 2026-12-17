# Localie roadmap after the v0.3.0 review

`REVIEW.md` lists what was found (ids A1–I3). The six plans say how to change it:

| Plan | Covers | Findings |
|---|---|---|
| `PLAN_backend.md` | server safety, API tests, schema versions, paths, retention, search, publishing chores | E1–E7, F1–F5, I1–I3 |
| `PLAN_languages.md` | any source and target language; game rules out of the core | A1–A7, B1–B3 |
| `PLAN_quality.md` | twins, line breaks, batch size, review by risk, quality score, memory, glossary, guides | C1–C8 |
| `PLAN_engines.md` | API and local model providers, caching, batch pricing, estimate and budget | D1–D4 |
| `PLAN_extraction.md` | in-game proof, Unity, Unreal, writers that lose text, more engines, scanner | G1–G8 |
| `PLAN_gui.md` | readiness, visible pipeline, bulk work, project management, structure | H1–H5 |

`PLAN_game_folders.md` is the earlier plan, implemented in 0.2.0 and 0.3.0.

## Owner's decisions (2026-11-16) and what they change

| Decision | Effect on the plans |
|---|---|
| **Personal use for now; no licence yet.** | Stage 0.5 (licence, third-party notices, platform statement) is parked until publishing is on the table. The server checks (0.1) stay: they protect this machine too. |
| **English → Greek only for now.** | `PLAN_languages.md` is parked as a whole, except two fixes that affect Greek projects (project names in Greek letters; the alignment check keeps its Greek rule). The Greek checks, stemming and style rules stay as they are; work on other targets and other source languages waits. |
| **Command-line agents first; an API model only as a fallback** — when the CLI's safety filter refuses lines, or when every CLI model is out of quota — **and never when the user switches on "CLI only".** | `PLAN_engines.md` is re-ordered: no provider rewrite. API models are extra fallback entries (`api:<provider>:<model>`) placed after the CLI models; the runner reaches them only in those two cases. Estimates, budgets, batch APIs and the three-part cached prompt wait. |

### Working order from here

| # | Work | Handoff | State |
|---|---|---|---|
| A1 | A translation the file cannot hold is caught in its batch, and never blocks an export; line breaks are free where the format allows (G6, C2) | `handoffs/H1_storage.md` | **done** 2026-11-16 (8 tests; cost measured on Split Fiction: 0.06 s for 400 strings; the double-quote case only on a synthetic Unreal 3 file — no such game is installed here) |
| A2 | Local server answers only its own page (F1) | `handoffs/H2_server_guard.md` | **done** (8 tests, and checked over real HTTP on a spare port) |
| A3 | API fallback models for refused lines and empty quota; "CLI only" switch (D1) | `handoffs/H3_api_fallback.md` + runner wiring by the orchestrator | **done, not yet run against a real provider** (11 + 5 tests with stand-ins; no API key is installed on this machine) |
| A4 | Small fixes: Greek project names (A7), model names that no longer exist (D2), statistics counted once instead of every 2.5 s (E6) | done by the orchestrator | **done** (the glossary usage view: see A8) |
| A5 | Load the rebuilt files in the running games (extraction §0) | needs the owner at the keyboard | waiting |
| A6 | Batch size that follows the model (C3): starts at the configured size, halved after a reply that lost its place or came back more than 5% short (floor 40), a quarter more after three clean full batches, kept per model across restarts | done by the orchestrator (`runner.py`) | **done** (6 tests; not yet seen on a real run) |
| A6b | Risk-ordered review (C4): every model translation has a score (`units.risk`, 0–100) from its warnings, failed attempts, earlier re-translations and length; the review phase takes the riskiest first up to the "Share to review" setting (default 20%) and never a line without a warning sign; the Strings page has "Riskiest first" | `handoffs/H4_risk.md` + wiring by the orchestrator | **done** 2026-11-16 (7 + 5 tests, 2 runner tests). On a copy of the Baldur's Gate 3 project: 227,342 strings scored in 1.7 s; 2,703 (1.2%) show any warning sign (1,334 medium, 1,369 low, none high), so a review pass there reads 2,703 lines instead of 227,342 whatever the share. The weights are judgement values: not yet compared with real corrections. Not included: the "Estimate quality" job with a second model, and a score bonus for lines of a batch whose reply lost its place |
| A7 | Schema versions (E1): `meta.schema_version`, numbered steps, a newer database is refused. Retention (E3): brief, context and source copy are deleted when a batch is saved; `localie clean` and Settings → Storage pack old batch folders into monthly zip files, keep the last 3 model versions per string and the last 3 builds, compact the database | `handoffs/H5_retention.md` + wiring by the orchestrator | **done** 2026-11-16 (3 + 8 tests). On a copy of the Baldur's Gate 3 project `clean` took the folder from 421 MB to 275 MB (batch folders 121 → 18 MB in one zip file, database 296 → 254 MB, integrity check ok; no history rows were old enough to drop). The real project is untouched: running `localie clean` there is the owner's call |
| A7b | Jobs (F2): a finished job is forgotten after 10 minutes, keeps its newest 200 messages, and scan / quality checks / build / clean have a Stop button (they stop at their next progress message) | done by the orchestrator | **done** (4 tests). Import, export and re-scan cannot be stopped: what they leave half-done has not been checked |
| A8 | Glossary "Usage" counts every string with the term, not the first 3,000 candidates; plural forms found; "Translate those again" covers all of them (C6) | done by the orchestrator | **done** (3 tests) |

| A9 | Lines in sequence for every game (`adapters/generic/sequence.py`): sections read from the keys (counter or shared parent), ordered by the counter, shown as `# === Section ===` with their own prompt notes; big tables split into runs of sentences | done by the orchestrator | **done** 2026-11-16 (14 tests; checked on Split Fiction, MADiSON, Fabledom, Ori, Kingdom Come: Deliverance II — numbers in the README). An existing project gets its sections at the next *Re-read the game*. Speakers are still only known where the file names them |
| A10 | Detection, from a read-only scan of the 45 installed game folders: the engine's own Unreal tables are never chosen (four games had 30,000–42,000 editor strings picked as "the game"); encrypted archives are named with their count (five games showed nothing, or no reason); "no string tables of its own" and "empty folder" are said; Unity 4 is recognised (Never Alone) | done by the orchestrator | **done** (6 tests) |
| A11 | Unity scan speed: embedded fonts are cut out of their objects instead of being read byte by byte; a script's class is looked up once per game, not once per asset file; one garbage collection per scan | done by the orchestrator | **done**: Fabledom 68 → 6 s, The Mortuary Assistant 76 → 13 s, Never Alone 74 → 12 s, Ori 50 → 16 s, REVEIL 40 → 18 s, MADiSON 18 → 7 s, same strings and font verdicts |

| A12 | Unreal games without string tables of their own, in ordinary `.pak` files: the text is collected from the assets by its shape (key + string), other languages' columns are left out, and the translation is written as a new `Game.locres` in the patch pak (`archives/ueassettext.py`, `formats/uetext.py`) | done by the orchestrator | **done, not yet seen in a running game** (7 tests + the scan → export → restore test). The Beast Inside: 5,053 English texts in 4 s, story lines in order. Open questions only the game can answer: does it load the new table, and do its own fonts have Greek letters |

| A13 | The same for UE5 games: package data is read from `.utoc`/`.ucas` containers (`archives/iostore.py`, read-only, Oodle); enumeration labels (`E_DialogueName`: ids and states) are left out | done by the orchestrator | **done, not yet seen in a running game** (4 tests). Supernormal: 877 texts in 9 s (cutscene subtitles, voicemails, menus, the in-game computer; some belong to a sky plugin and are never shown). Befriended Curse: 181 texts in 2 s (notes, menus, objectives) |

Still not possible: text stored as plain strings without a key (Befriended Curse keeps its ~100 spoken lines
that way, in one blueprint) — a string table cannot reach it; the asset itself would have to be rewritten and
shipped as a patch container. Games with encrypted archives are out of scope.

The stage tables below are kept as the long-term order; items that the decisions parked are marked.

## Order of work

The order follows three rules: what can hurt a user of the published tool comes first; what other plans build
on comes before them; and measurements come before the changes they justify.

### Stage 0 — before anyone else installs it

Nothing here adds a feature. All of it is needed for the tool to be safe and honest in other hands.

| # | Work | Plan | Why now |
|---|---|---|---|
| 0.1 | Host, Origin and token checks on the local server; API tests for them | backend §1, §2 | F1: a web page can start a run or an export on a machine running Localie |
| 0.2 | Per-string fallback when a writer cannot store a translation; `unstorable`; round-trip test for every format | extraction §3a | G6: one character can block a whole export, with no pointer to it |
| 0.3 | Load the rebuilt files in the running games (MADiSON, Fabledom, Ori, Split Fiction) and record the result in the README | extraction §0 | everything written in 0.3.0 was only read back by Localie itself |
| 0.4 | Line-break rule by format | quality §2 | C2: correct subtitle translations are refused |
| 0.5 | *(parked: personal use)* Licence, third-party notices (check pyooz's terms), "Windows 10/11" in the README | backend §7 | I1, I2 |
| 0.6 | Small fixes: `zh-hans`/`zh-hant` resolve to the Chinese profile (A1), `slugify` for non-ASCII names (A7), stale model names and hints (D2), the 3,000-string cap in the glossary usage view stated in the GUI (C6), duplicate glossary term message (E7) | several | each is a few lines and removes a wrong result |

### Stage 1 — foundations

| # | Work | Plan | Unlocks |
|---|---|---|---|
| 1.1 | Schema version and numbered migrations | backend §3 | every later column and table |
| 1.2 | *(parked: English → Greek only)* Language profiles; checks on profiles; adapter hooks | languages §1–§3 | honest QA for all targets; the GUI language list |
| 1.3 | Provider interface with the three CLIs moved behind it; the overhead measurement | engines §1, step 1–2 | API providers, budgets, the grader |
| 1.4 | Relative paths; retention; cached statistics | backend §4–§6 | long-lived and movable projects |
| 1.5 | Tooling: lint, type check, CI on Windows and Linux; error logging instead of silent `except` | backend §2 | every later change is checked |

### Stage 2 — quality and cost

| # | Work | Plan |
|---|---|---|
| 2.1 | Adaptive batch size | quality §3 |
| 2.2 | Risk score and review by risk | quality §4 |
| 2.3 | OpenAI-compatible provider (covers local models), then Anthropic and Google with cached prefixes | engines steps 3–5 |
| 2.4 | Estimate before a run, budgets during it | engines §3 |
| 2.5 | Glossary and translation memory on language profiles; uncased source languages | languages §4 |
| 2.6 | Context key for identical short strings | quality §1 |
| 2.7 | Glossary changes reach old lines; consolidation of agent-proposed terms | quality §6 |

### Stage 3 — reach

| # | Work | Plan |
|---|---|---|
| 3.1 | Scan cache, layout cache, "why nothing was found" report | extraction §1.5, §4 |
| 3.2 | Unity: string-table key names, one resource per class across the game | extraction §1.1, §1.2 |
| 3.3 | GUI: setup panel, split into modules, bulk actions on strings, project management | gui §1, §3, §5, §6 |
| 3.4 | Translation memory import/export; exact matches across projects | quality §5 |
| 3.5 | Quality estimate by a second model; guide revision | quality §4, §7 |
| 3.6 | AES key patterns and the key field in the GUI; GameMaker and compiled Ren'Py | extraction §2.1, §3 |
| 3.7 | Batch APIs; pipeline view, cost display and event stream in the GUI | engines §4.2; gui §2, §5 |
| 3.8 | TextMesh Pro fallback fonts; Unreal text in cooked assets; remaining engines | extraction §1.4, §2.2, §3 |

## How the work is done

The 0.3.0 pattern worked and stays: a written task per change (what, which files, what not to touch, the
tests that must pass), Flash agents on separate files in parallel, tests run and diffs read by the
orchestrator. Three lessons from that round are now rules:

1. **A task names its acceptance test before code is written.** Three of seven agent deliveries needed a fix
   after their first test run (a regular expression that matched too much, an error message that differed
   from its own test, a docstring escape that broke the import); agents that cannot run tests need the exact
   expected output in the task.
2. **Agents cannot run commands in headless mode**, so each task is small enough to be checked by reading, and the
   orchestrator runs the suite after every delivery, not after a batch of them.
3. **Changes to shared files are made by the orchestrator** (registries, `scanner.py`, `runner.py`, the README),
   never by two agents.

Regression gates for anything that touches checks, prompts or the glossary: the Baldur's Gate 3 project
(227,000 strings) is the reference. QA counts per code before and after, a snapshot of one brief and one prompt,
and a hand look at 20 samples of every difference class, as the project notes already require.

## Decisions that are the owner's

| Decision | Needed by | Options |
|---|---|---|
| Licence | 0.5 | MIT or Apache-2.0 fit the dependencies in use; pyooz's own terms decide whether it stays a default requirement |
| API providers in the first public release, or CLIs only | 1.3 / 2.3 | CLIs only is less to support; API providers remove the need for a CLI and most of the per-call overhead |
| Twin rule (2.6): on for all projects, or new projects only | 2.6 | new only keeps the BG3 project exactly as it is |
| Which languages get hand-checked style rules | 1.2 | each needs a native reader; until then rules are written by the model and marked as such |
| Linux and macOS support | 1.5 shows the cost | the CI run on Linux lists what would have to change |

## What this roadmap does not promise

- No stage has a date. The sizes differ by more than tenfold (0.6 is an afternoon of small fixes; Unreal text in
  cooked assets is the largest single item) and nothing here was estimated in hours.
- Stage 0.3 can change stage 3: if a game refuses a rebuilt Unity file or the patched catalog, the Unity items
  move up and are redesigned around what the game accepts.
- The quality numbers in the plans' acceptance sections (review of the top 20% finds half the errors; estimates
  within a factor of 1.5) are targets to test, not results.
