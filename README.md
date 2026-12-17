# Localie

Context-aware game translation with AI agents. Localie extracts a game's text, has agents
(Antigravity, Claude Code, Gemini CLI) translate it batch by batch with the game's context,
a shared glossary and translation memory, checks every line automatically, and writes the
result back into the game's own file format.

Give it a **game folder** and it finds the game's localization files by itself — loose files and files
inside the game's archives — reads them, and starts a project. Baldur's Gate 3 has a dedicated adapter
(conversations, speakers, LSLib checks); other games go through the generic file-format readers below.

### What it can read and write back

| Engine / game family | Where the text is | Written back as |
|---|---|---|
| Baldur's Gate 3 | `Data\Localization\English.pak` (LSPK v18) | the pak, in place (dedicated adapter) |
| CryEngine — Kingdom Come 1/2 | `Localization\<Language>_xml.pak` (ZIP with XML tables) | the archive rebuilt |
| Unity (Mono and IL2CPP) | inside `.assets` files and asset bundles: I2 Localization, Unity Localization string tables, per-language fields of script objects, text typed into UI components, TextAssets | the asset file or bundle rebuilt (Addressables checksums switched off in `catalog.json`) |
| Unreal Engine 4/5 | `.locres` in `Content\Paks\*.pak` (v3–v11, Oodle, AES with a key) or loose | a `~mods\Localie_<lang>_P.pak` patch / in place |
| Source (Half-Life 2, Portal, L4D) | `resource\*_english.txt`, `closecaption_english.txt` | in place |
| Electron / NW.js / HTML5 | JSON inside `resources\app.asar` | the asar rebuilt |
| Any | subtitles `.srt` / `.vtt` / `.ass`, nested YAML | in place |
| Unreal Engine 3 | `Localization\INT\*.int` | in place |
| Total War (Warhammer I–III, 3K, Troy) | `data\local_en.pack` → `text\db\*.loc` | the pack rebuilt (needs `zstandard`, see below) |
| Paradox (HOI4, Stellaris, CK3, EU4) | `localisation\<language>\*_l_<language>.yml` | in place |
| Bethesda (Skyrim, Enderal, Fallout 4) | `Data\Strings\*.STRINGS/.DLSTRINGS/.ILSTRINGS` (loose or in `.bsa/.ba2`) | loose files in `Data\Strings` |
| Ren'Py | `game\*.rpy` (loose or in `.rpa`) | the scripts, loose |
| RPG Maker MV / MZ | `www\data\*.json` / `data\*.json` (events, choices, database, terms) | in place |
| Godot, Unity loose files, indies | CSV/TSV, JSON, PO/MO, XLIFF, RESX, INI/`.lang`/`.properties`, XML string tables | in place |

Found but not readable yet (the scan says so and why): GameMaker `data.win`, RPG Maker XP/VX/Ace, compiled
Ren'Py `.rpyc` without sources, KiriKiri, Unreal text that exists only inside cooked assets.

Unreal paks with an AES-encrypted index: Localie looks for the key in the game's own program. When it is not
there in a form it recognises, put the key (`0x` + 64 hex digits) in a file `aes.key` next to the pak.

The scan says why when it finds nothing or only part of the text: the archives are encrypted (and how many), the
game has no string tables of its own (an Unreal game released in one language keeps its text inside its
assets), the folder is empty. Unreal's own tables (`Engine/…/Engine.locres`, tens of thousands of editor
messages) are listed but never chosen as the game's text.

**Unreal games without string tables.** Some games keep their text inside their data files (often one column
per language) and ship no `.locres` of their own. Localie collects the text from the assets of an ordinary
`.pak` (only the original language's lines), and the translation goes back as a new `Game.locres` in the extra
patch pak — no game file is changed. Play in the game's original language to see it. This relies on the game
loading the new table; check it in the running game after the first export. UE5 games are read from their
`.utoc`/`.ucas` containers the same way. Not reachable: lines a game stores as plain strings without a key
(they stay in the original language), and the display names of enumerations, which are left alone on purpose.

**Lines in sequence.** For games other than Baldur's Gate 3 there is no scene data to read, but the keys
usually say which lines belong together: `Intro_Line_012`, `scene3.12`, `lines[4].text`, or one parent such as
`Dialogue/Tavern/…`. Lines whose keys form such a run are translated as one *section*, in the order of their
counters, with the already translated lines around them shown when a batch holds only part of one. A menu or
an item list is not a section (most of its lines are labels), and a table of thousands of entries is split
into its runs of sentences. Ren'Py, RPG Maker and subtitle files bring their own scenes. Measured on installed
games: Split Fiction 5,361 of 13,450 lines in 782 cutscene sequences; MADiSON 368 of 828 in 45; Kingdom Come:
Deliverance II 1,499 of 202,877 (its keys are generated ids, which say nothing).

Unity: the layout of a game's script classes is read from the game's own code (`Managed\*.dll` or
`GameAssembly.dll` + `global-metadata.dat`) in a separate helper process, so a class the reader cannot handle
never takes Localie down. Unity fonts are checked too (TrueType data and TextMesh Pro character tables).

`.venv\Scripts\python.exe -m localie doctor` lists what is installed (engine readers, agent CLIs) and what to
install for what is missing.

The scan also checks whether the game's fonts contain the target language's letters (TrueType/OpenType
fonts, loose or inside archives) and notices text already in the target language (an official or fan
translation), which you can use as the reference translation.

## Start

Double-click `run.bat` (first run creates `.venv` and installs the requirements), or:

```bat
.venv\Scripts\python.exe -m localie gui
```

The GUI opens at <http://127.0.0.1:8765/>.

### One command

```bat
.venv\Scripts\python.exe -m localie auto "D:\Games\Some Game" --lang el --export
```

scans the folder, takes the game's own text in the source language, creates the project and translates until
done (Ctrl+C stops; run it again to continue — it finds the existing project). `--no-run` stops after the
project is made, `--all` takes every readable file, `--engine/--model/--fallback/--lanes` choose the agent.
In the GUI the same is *New project → Find the localization files → Create & start translating*.

Before the first batch of a new project the agent writes two things once, from a sample of the game's own
text: the **context guide** (setting, tone, characters and how they speak, terminology) and, for target
languages Localie has no rules for, the **style rules**. Every batch starts with both; edit them on
*Context & style* at any time.

## Workflow

1. **New project** — *From a game folder*: pick the install folder and *Find the localization
   files*. Localie recognises the engine, lists the text files it found (source language ticked,
   other languages only noted, unreadable ones explained), warns when the fonts lack your
   language's letters, and copies the chosen files into the project. *From a localization file*:
   pick one file (for BG3, `English.pak` from an unmodified install; for other games any supported
   text file) and, optionally, an existing translation as a *reference*. Localie refuses a
   "source" that is already in the target language. Without the GUI:
   `.venv\Scripts\python.exe -m localie scan "<game folder>"`.
2. **Context & style** — a starter BG3 context guide and Greek style rules are filled in;
   edit them. Every agent batch includes both.
3. **Glossary** — *Find candidates in the source* collects game terms (the `<LSTag>` tooltips)
   and recurring names. Run a **Glossary** task so an agent proposes translations with type and
   gender, then approve them. Agents add new terms while translating, too (names and fixed game
   terms only: a single everyday word is not taken, and a rejected term stays rejected).
   The glossary is used with judgment, not by string matching: a term applies where a line uses
   the word in that sense. **Used as** says which sense that is for words that also mean something
   else ("Load" — the menu command, not "a heavy load"; "Lady" — a noblewoman's title, while a
   goddess is «Κυρά»). Prompts mark such terms "only as …" and tell the model to translate other
   uses by context; everyday uses ("hold on") are not even shown, and the quality check only
   insists on these terms inside game tags. A term's *Usage* view lists where it is used and can
   send the lines that don't use its (corrected) rendering back to be translated again.
4. **Translate** — on *Agents & tasks*, start **continuous translation** with Antigravity
   (default model `gemini-3.8-flash-low`), Claude Code or Gemini CLI. It works through glossary
   candidates, translation and review (your choice, in that order) until everything is done or
   you press Stop:
   - **One request per batch.** Instructions, game context, style rules, the batch's glossary
     terms, similar earlier translations and the lines go into a single prompt (static part first,
     so the CLIs can cache it); the model answers with `N| translation` lines. No tool calls, no
     file reading — far fewer tokens than an agent editing files. Only missing or broken lines
     are asked again; review batches return only the lines that change.
   - **Quota-aware.** When a model's quota or rate limit is hit, the runner reads the reset time
     from the error when it can (otherwise backs off 10 → 20 → 40 → 60 min), switches to your
     fallback models meanwhile, waits, and resumes by itself. *Try again now* skips the wait.
   - **Nothing is lost.** Each answer is written to the batch's files immediately; interrupted
     batches resume with only their missing lines; the runner's on/off state, pauses, usage and
     log are saved, and an enabled runner restarts when Localie starts. Strings a model fails
     3 times are left for you (*Strings → Needs a person*) instead of burning quota.
   - **API models as a fallback.** The command-line agents do the work. In *Settings* you can list API
     models (`api:gemini:<model>`, `api:anthropic:<model>`, `api:openai:<model>` for any OpenAI-compatible
     server) that take over in two cases only: every agent model is out of quota, or the agent's safety filter
     refused lines (those lines are sent to the API model as they are). Keys are read from `GEMINI_API_KEY`,
     `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or from `"keys"` in `localie.json`. Tick *CLI only* to never call an API.
   - **What the game's file cannot hold.** Some formats change text when it is written (an Unreal 3 `.int`
     value cannot hold a double quote). Such a line is sent back to the model in the same batch with the
     reason; at export, a string that still does not fit keeps its original text and is listed, and the rest
     of the game is exported.
   - **Usage** per model and day, tokens per string, speed and an ETA are shown live.

   Without the GUI: `.venv\Scripts\python.exe -m localie run` (same runner, Ctrl+C to stop).
5. **Game files & export** — set the game folder (found automatically). Localie keeps the
   original `English.pak` as `English.pak.localie-original` next to the game's file (never a
   translated file — it checks), reads the source from there, and writes translations straight
   into the game: by hand, after translation batches (at most every N minutes), or on a timer,
   plus once when continuous translation stops. If the game is running, the export waits. After
   a game patch the next export notices the new original, refreshes the backup and re-imports.
   *Read conversations from the game* links every dialogue line to its scene in Gustav.pak and
   Shared.pak — read in place, nothing large is copied — so batches follow whole conversations
   in story order with the synopsis, the speaker (and their gender from the glossary), player
   choices, the narrator and the writers' stage notes.
   For other games the page lists every file and how it goes back: loose files are replaced in place
   (original kept once as `<file>.localie-original`), archives are rebuilt, Unreal text goes into an
   extra patch pak, Ren'Py/Bethesda files become loose overrides. Each file is written, read back and
   checked before it replaces the game's copy; a file the game changed since the project was made (a
   patch) is never overwritten — *Re-read the game* picks up the new originals and re-imports. *Put the
   originals back* undoes everything. Set the game to its original language to see the translation.
   Project data can live on another disk: `.venv\Scripts\python.exe -m localie move-data S:\Localie\projects`.
6. **Review** — *Quality checks* re-validates everything (tags, untranslated words, glossary
   use, Greek punctuation, length, inconsistent translations of the same text) and finds
   **translations that sit on the wrong line**: a model that skips a line in a long batch but
   keeps counting puts every later answer one or more lines off, and those answers pass every
   other check. Each translation is compared with its own line and its neighbours (length,
   punctuation, questions, numbers, names, tags and, when there is one, the old reference
   translation), with weights learned from the project's own translations. *Translate again*
   sends such lines (or lines with broken tags / untranslated text) back to the queue; the old
   text stays in the history, and the new batch shows the already translated lines around each
   one so the conversation still reads right. While translating, a reply that came back short
   (or long) is checked the same way and its answers are put back on their own lines.
   Every model translation carries a **risk score** (0–100) from its warnings, failed attempts, earlier
   re-translations and length. A **Review** task sends the riskiest lines first to a second agent and stops
   at the *Share to review* in Settings (20% by default; lines without any warning sign are never taken;
   100 reviews everything). *Strings → Riskiest first* is the same queue for you. Approve lines yourself in
   *Strings*.
7. **Build** — writes a new `English.pak` copy, verifies it (and cross-checks it with
   LSLib), and can copy it into the game with a one-time backup of the original.

After a game patch, *Re-import source* keeps every translation whose English did not change
and re-queues the ones that did.

**Disk space.** A saved batch keeps its work file and its record; the brief and the context it was built
from are deleted at once. *Settings → Storage* (or `.venv\Scripts\python.exe -m localie clean`) shows what the
project holds, packs batch folders older than 30 days into one zip file per month (`work\archive-2026-11.zip`),
keeps the last three model versions of each string (your own edits always) and the last three builds, and
compacts the database. Translations and the backups of game files are never removed.

## Chat agents

Open this folder in Antigravity or Claude Code and type `/localie-translate` (skill in
`.agent/skills` and `.claude/skills`). The agent then uses the CLI:

```bat
.venv\Scripts\python.exe -m localie next [--glossary | --review | --kind dialogue]
.venv\Scripts\python.exe -m localie check
.venv\Scripts\python.exe -m localie submit
.venv\Scripts\python.exe -m localie status
```

## Layout

- `localie/adapters/bg3/` — pak and .loca reader/writer, string classification, LSLib wrapper
- `localie/adapters/generic/` — projects made from a scan: a manifest of resources, originals copied into the project
- `localie/formats/` — file formats (read entries, write translations back changing nothing else)
- `localie/archives/` — ZIP, Total War pack, Unreal pak (+ patch-pak writer, Oodle, AES), Unity assets and bundles,
  Electron asar, Ren'Py rpa, Godot pck, Bethesda bsa/ba2
- `localie/core/guides.py` — the context guide and style rules a new project gets written once by the agent
- `localie/scan/` — finding a game's localization files: engines, languages, fonts
- `localie/core/gamefolder.py` — generic projects: export into the game (with backups) and restore
- `localie/core/` — project database, glossary, batching/briefs, validation, QA, build
- `localie/server/` — FastAPI app, agent runner, the web GUI (`static/`)
- `localie/defaults/` — starter context guide (BG3) and style rules (Greek)
- `projects/<name>/` — one folder per project: `localie.db`, guides, `work/` batches, `build/`
- `tools/lslib/` — LSLib (Norbyte) ExportTool, used for cross-checks and game-data unpacking

## Where this is going

`docs/REVIEW.md` is the code review of version 0.3.0 (what is solid, what is not, with evidence);
`docs/ROADMAP.md` orders the work that follows from it, and the `docs/PLAN_*.md` files describe each part.

## Tests

```bat
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest tests
```
