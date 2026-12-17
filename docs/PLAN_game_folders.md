# Plan: projects from a game folder

**Status (2026-10-18): implemented** (v0.2.0). Verified on real installs (read-only scans; exports only into
copies): Kingdom Come Deliverance II (≈203k strings, Greek fan mod matched as reference, build + export into a
copied pak + byte-identical restore), Total War Warhammer III (pack index read; text needs `zstandard`), Silent
Hill 2 Remake and Split Fiction (UE5 v11 paks listed; text Oodle-compressed → reported), Prime & Load (loose
UE4 locres), Unity games (detected, explained), BG3 (routed to its adapter). Deviations from the plan below:
Ren'Py scripts are translated in place (loose `.rpy`) instead of `tl/` files; RPG Maker and Ren'Py keys are
positions, not text hashes; patch paks use the legacy v8 index layout.

**Goal (user, 2026-10-18):** "Give it game folders and it should try to detect the localization files and possibly
extract them to start the translation process without me having to dig out the localization files, if they exist."
Localie should be a general game-localization tool, not a BG3-only one.

## 1. Where we start

- A project is **one source file** + one target language. `Project.import_source` calls `adapter.extract(path)` ->
  entries `(uid, version, text)`; `adapter.build(source, out, texts)` writes the translated file; `classify(text)`
  sorts strings; `PROTECTED`/`OPENERS`/`CLOSERS`/`MARKUP_HELP` drive markup validation and prompts;
  `install_target`, `game_paths`, `detect_game_dirs` support the "Game files & export" page.
- The adapter is a **module** (`adapters.get(game_id)`); only `bg3` exists. Everything in `core/` (batching, prompts,
  glossary, TM, QA, alignment, the runner) is already game-agnostic apart from a few BG3 words in notes.

## 2. What we add

```
game folder ──scan──> scan report ──choose──> project (adapter "generic")
                       │ engine, title          │ manifest of resources (file or archive member + format)
                       │ resources + languages  │ originals copied into the project
                       │ support level, fonts   │ import -> translate (unchanged core) -> build -> export
```

### 2.1 Packages
- `localie/formats/` — one module per file format. Interface (`base.py`):
  `sniff(name, head) -> score`, `read(data, opts) -> list[Entry(key, text, note, kind, group, order)]`,
  `write(data, texts: {key: text}, opts) -> bytes` (format-preserving: only the texts change), `placeholders`
  (regex of markup that must survive), `options` (e.g. CSV column, encoding, newline style).
- `localie/archives/` — containers: `list() -> [Member(name, size)]`, `read(name) -> bytes`, and a writer per
  install strategy. ZIP (CryEngine/KCD `.pak`, `.pk3`), Total War `.pack` (PFH4/PFH5, LZMA entries), Unreal `.pak`
  (v3–v11, unencrypted index; zlib/stored entries; patch-pak writer), Ren'Py `.rpa`, Bethesda `.bsa` (read).
  BG3's LSPK stays in `adapters/bg3`.
- `localie/scan/` — `engines.py` (fingerprints), `scanner.py` (bounded walk, candidates, archive look-inside),
  `language.py` (language from path tokens and from text), `fonts.py` (TTF/OTF cmap: does the game's font have the
  target script?), `report.py` (the JSON the GUI shows).
- `localie/adapters/generic/` — a per-project adapter **instance** (same attributes as a module adapter): reads the
  manifest, extracts every resource, builds and exports them. `adapters.for_project(config, folder)` returns the
  bg3 module or a generic instance; `Project.__init__` uses it.

### 2.2 Formats in v1 (read + write)
| Format | Typical games | Notes |
|---|---|---|
| CSV/TSV tables | 7 Days to Die, Godot CSV, many Unity/indie games, Mount & Blade (`key|text`) | header row with language columns; pick the source column, write it back (or another column) |
| JSON | indie/Unity StreamingAssets, i18next, web-based games | nested keys flattened to `a.b.c`; indentation/escaping kept |
| Paradox `.yml` | Hearts of Iron IV, Stellaris, CK3, EU4 | `l_english:` + `KEY:0 "text"`; BOM kept; `$VAR$`, `§Y`, `£icon£`, `[Scope.Get]` protected |
| gettext `.po/.pot` | Godot, many indies | msgid/msgstr, plurals, comments as context |
| XLIFF 1.2 / 2.0, `.resx` | engines exporting standard formats, .NET games | notes/comments as context |
| INI-like (`.ini`, UE3 `.int`, `.lang`, `.properties`, `.cfg`) | Unreal Engine 3 (Localization/INT), Java games, Minecraft-likes | UTF-16 handled; sections kept |
| XML tables | Kingdom Come 1/2 (`<Row><Cell>id</Cell><Cell>orig</Cell><Cell>text</Cell>`), Excel-2003 XML, `<string name>` style | |
| Bethesda `.STRINGS/.DLSTRINGS/.ILSTRINGS` | Skyrim, Enderal, Fallout 4 | binary, simple; written as loose files that override the BSA |
| Unreal `.locres` (v0–v3) | UE4/UE5 games | inside paks; installed as a `_P.pak` patch (nothing of the game is overwritten) |
| Total War `.loc` | Warhammer I–III, Three Kingdoms, Troy | inside `local_en.pack` |
| Ren'Py `.rpy` | Ren'Py visual novels | dialogue + menus; installed the Ren'Py way: `game/tl/<language>/` |
| RPG Maker MV/MZ data JSON | RPG Maker MV/MZ games | event text (401/405), choices (102), database names/descriptions, System terms |

### 2.3 Detected but not readable yet (clear message, no dead end)
Unity asset bundles / `.assets` (Unity Localization, I2), Unreal paks with an encrypted index or Oodle-compressed
text (unless the user points to an `oo2core` DLL), IoStore-only text, Godot `.pck` compiled translations, Ren'Py
`.rpyc` without sources, GameMaker `data.win`, RPG Maker VX/Ace (`.rvdata2`), proprietary engines (Stingray,
Anvil, Quantic Dream). The report names the engine, where the text probably is, and why it cannot be read.

### 2.4 Scanner
1. **Engine fingerprints**: Unity (`*_Data/`, `UnityPlayer.dll`), Unreal (`Content/Paks`, `*.utoc`, `Engine/`; UE3
   `Localization/INT`, `.upk`), CryEngine (`Localization/*_xml.pak`, `Engine/`, zip paks), Larian (`Data/*.pak` LSPK ->
   BG3 adapter), Paradox (`localisation/`, `.yml` with `l_english`), Bethesda (`Data/*.esm`, `Strings/`, `.bsa`),
   Total War (`data/*.pack` PFH), Ren'Py (`game/*.rpy|rpa`, `renpy/`), RPG Maker MV/MZ (`www/data/System.json`,
   `data/System.json` + `js/rmmz_core.js`), Godot (`.pck`, `.translation`), GameMaker (`data.win`), Mount & Blade
   (`languages/`, `module.ini`), Source (`resource/*_english.txt`).
2. **Candidates**: files whose path or name says localization (`localization`, `localisation`, `lang`, `i18n`,
   `l10n`, `strings`, `text`, language names/codes such as `english`, `en`, `en-US`, `INT`, `l_english`) and whose
   content a format recognises; then archives the engine uses for text (opened read-only, index only).
   Skipped: binaries, media, files over a size limit, folders like `Engine/Binaries`, `_CommonRedist`, `MonoBleedingEdge`.
3. **Languages**: per resource from path tokens, then confirmed from the text (script + stop words for the common
   source languages). Resources that are the same file in several languages (`English_xml.pak` / `German_xml.pak`,
   `local_en.pack` / `local_fr.pack`) form a **language set**; the source language (English by default) is picked
   automatically.
4. **Support level** per resource: `ready` · `in-archive` (readable inside an archive) · `detected` (with the reason)
   · plus counts (strings, characters) for the readable ones.
5. **Fonts**: loose `.ttf/.otf/.ttc` and fonts inside zip archives are checked for the target script ("the game's
   fonts have no Greek letters: text will show as boxes unless a font with Greek is added").
6. Bounded: time and file limits, read-only, never follows symlinks out of the folder.

### 2.5 Projects from a scan
- `project.json`: `game: "generic"`, `engine`, `game_dir`, and `source_path` = `source/manifest.json` inside the
  project. The manifest lists each resource: `id` (`r01`…), `format`, `path` (relative to the game folder),
  `member` (inside an archive), `container` (archive type), `options`, `language`, `sha1`, `install` strategy.
- The original bytes of each resource are copied to `source/originals/` (small: only the text files), so the
  project does not depend on the game staying unpatched. A re-scan after a patch compares hashes and re-imports
  (the core keeps translations of unchanged text).
- Unit uid = `<resource id>:<key>`. `Entry.note` (CSV context column, PO comments, XLIFF notes, the key when it says
  something, e.g. `menu.options.volume`) goes to `units.context`; `Entry.group/order` (Ren'Py labels, RPG Maker
  events) to `units.grp/ord`, so conversations stay together in batches like BG3 dialogs.
- `classify` (generic): format hint (`kind` from the reader, e.g. RPG Maker database names), key words (`name`,
  `title`, `desc`, `tooltip`, `dialog`, `tutorial`, `button`, `menu`) and the text shape.
- `PROTECTED` (generic) = the union of the placeholder patterns of the project's formats: `{0}` `{name}` `{{x}}`,
  printf `%s %d %1$s %.2f`, rich-text tags `<color=…>` `</color>` `<b>` `<br>` `<sprite …>`, Ren'Py `[var]` `{i}` `{w}`,
  Paradox `$KEY$` `§Y…§!` `£icon£` `[Root.GetName]`, RPG Maker `\V[1]` `\N[1]` `\C[2]` `\I[64]` `\.` `\|` `\!`, Unreal
  `{Arg}` and `<Style>…</>`, BBCode `[b]`, `\n` escapes (the readers turn escaped newlines into real ones and back).

### 2.6 Build, export, install
`build` writes every translated resource to `build/<stamp>/files/…` plus a manifest pointing at them (so the
existing verify-by-re-extract step works unchanged). Export into the game, per install strategy:
- `replace` — the file is overwritten in place; the original kept once as `<file>.localie-original`.
- `archive` — zip / `.pack` / `.rpa` rebuilt with the translated members (other members copied byte for byte);
  original archive kept as `.localie-original`.
- `patch-pak` — Unreal: a new `<pak>_P.pak` with the translated `.locres` files; nothing of the game changes;
  restore = delete it.
- `loose` — Bethesda: `Data/Strings/*.STRINGS` written loose (they override the BSA); restore = delete.
- `renpy-tl` — Ren'Py: `game/tl/<language>/localie.rpy` + a small file that selects the language; restore = delete.
The game keeps showing its source language setting (e.g. English) with the translated text, like the BG3 project.
Exports are atomic (temp file + replace), verified by re-reading, and wait while the game holds the file open.

### 2.7 GUI and CLI
- New project → **From a game folder** (default) or **From a localization file**. Folder: Browse → *Scan* (job with
  progress) → engine, title, resources grouped by language set with counts and support badges, font warning →
  source language preselected → *Create project & import*. BG3 folders go to the BG3 adapter.
- "Game files & export" for generic projects: resource list (original kept, exported, changed in the game),
  *Export to the game*, *Put the originals back*, *Re-scan the game folder*.
- CLI: `python -m localie scan <folder> [--json] [--lang el]`.

## 3. Safety
Scanning is read-only. Nothing is written into a game folder except by *Export*/*Install*, always with a backup of
anything replaced (or as an extra file that is simply deleted to undo). A translated file is never taken as the
original (the existing language check). Tests never touch real game folders; validation on real installs is
read-only (scan + import into a throwaway projects folder on S:).

## 4. Tests
Synthetic fixtures per format (read -> write with translations -> read back = translations, untouched bytes stay
untouched), per archive (round trip), scanner trees per engine (Unity, UE4/5 with a synthetic pak, KCD-style zip,
Paradox, Ren'Py, RPG Maker, Bethesda, Total War), generic project end to end (scan -> create -> import -> translate
with the fake agent -> build -> export into a temp "game" -> restore).

## 5. Validation on this machine (read-only)
Kingdom Come Deliverance II (zip + XML tables), Total War Warhammer III (`local_en.pack`, `.loc`), Silent Hill 2
Remake / Split Fiction (UE5 v11 paks, Oodle -> must be reported clearly), BG3 (routes to its adapter), Unity games
(Fabledom, Pummel Party, Unruly Heroes, We Were Here, Phasmophobia -> detected, explained).

## 6. Order of work
1. formats base + text formats + tests; 2. binary formats, Ren'Py, RPG Maker; 3. archives; 4. scanner + fonts +
CLI; 5. generic adapter + project/build/export integration; 6. GUI; 7. real-game validation, README, CLAUDE.md.

## 7. Later
Unity (UnityPy: Localization string tables, I2 sources, TextAssets; Addressables CRC), Oodle through a user-supplied
`oo2core` DLL, AES keys for encrypted paks, Godot `.pck`/`.translation`, `.rpyc` sources, GameMaker, RPG Maker
VX/Ace, mod-folder installs (Paradox `localisation/replace`, Total War mod packs).
