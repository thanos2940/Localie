# Plan: finding and writing back more games' text

Findings: G1–G5 in `REVIEW.md`. Earlier plan: `PLAN_game_folders.md` (implemented in 0.2.0 and 0.3.0).

## Goal

"Point Localie at a game folder" works for more games, faster, and when it cannot work the user is told
exactly what is missing and what to do.

## 0. First: prove the Unity and Unreal exports in a running game

Everything in 0.3.0 was verified by reading the written files back with Localie's own readers. No rebuilt
file has been loaded by a game. Before more is built on it:

| Game | What to check in the running game | If it fails |
|---|---|---|
| MADiSON (I2 in `resources.assets`) | menu and subtitles show the stand-in text; no crash on load | compare the rebuilt file with UnityPy's own round trip of the untouched file |
| Fabledom (string-table bundle + patched `catalog.json`) | the bundle loads with the CRC blanked | try removing the `m_Crc` check through `m_Hash`, or ship the table as a loose override |
| Ori (four `sharedassets`) | messages show; scenes load | same as MADiSON |
| Split Fiction (`~mods/Localie_el_P.pak`) | the patch pak is mounted and wins over `pakchunk0` | try the pak name/priority conventions of existing fan translations (`pakchunk9-Windows_P.pak` in `Content/Paks`) |

Use copies of the game folders, as the tests do. The result of each check goes into the README's table as
"checked in game" or "written and read back only".

## 1. Unity

### 1.1 One resource per game, not per file (G1)

Ori produces about 200 resources of one to six strings. Make the *resource* the class across the game:
`Mono/TranslatedMessageProvider` with rows that also carry the asset file (`f`), read from all files that have
the class. The archive kind becomes a "Unity game" container rooted at `<Game>_Data`; `rebuild` rewrites only
the files whose rows changed. The manifest then lists one resource per class or table, and the GUI's file list
becomes readable. Backups and restore stay per file.

### 1.2 Names for string-table keys

Read `SharedTableData` (`m_Entries: [{m_Id, m_Key}]`) from the shared bundle (`localization-assets-shared…`) and
put the key in each row's note. Keys like `UI/Build/Tooltip_Farm` are context the model uses and the
classifier reads (`_KEY_KIND`).

### 1.3 Other containers and systems

- `catalog.bin` (Addressables 2): read the binary catalog's bundle records and blank the CRC there; until then
  the scan says "this game uses a binary Addressables catalog; rebuilt bundles may be refused".
- Remote/compressed catalogs and `UnityWebRequest` CRC use: report, do not guess.
- More localization systems, each a recogniser on field names like I2 today: Lean Localization, Polyglot,
  "Localization.GetString" tables in TextAssets (CSV handled already), Yarn Spinner (`.yarn` string tables),
  Ink (`.json` story files: text is in a known structure), Naninovel, Fungus, Dialogue System for Unity
  (`DialogueDatabase`: conversations with actors and order, which map onto `group`/`order`/`speaker`).
- Dialogue-shaped data gets conversations: when rows of one object are an ordered list with a speaker-like
  field, fill `Entry.group`, `order` and `speaker` so batches follow the scene.

### 1.4 Fonts (G4)

For TextMesh Pro games whose font assets lack the target script, offer a repair on the Game files page: add a
fallback font asset built from a font file the user picks (TMP supports a fallback list on the font asset;
the dynamic atlas mode needs only the TTF bytes and the fallback reference). This is the difference between a
translation that shows and boxes. Scope it after one manual proof on a game with a `missing` verdict.

### 1.5 Speed (G3)

- Open asset files in a pool of worker processes (the layout worker already shows the pattern). Fabledom's
  40 s is mostly serial file loads.
- Cache per game folder: file path, size and mtime → member list and documents, in
  `projects/.scan-cache/<hash>.json`. The scan → "Create project" sequence reads each member twice today; with
  the cache the second read is free, and a re-scan after a patch touches only changed files.
- Layouts are cached on disk per game (keyed by the size and mtime of `GameAssembly.dll` or `Managed/`), so the
  IL2CPP metadata is parsed once, not once per process.

## 2. Unreal

### 2.1 AES keys (G2)

The finder has one pattern (eight `mov [mem], imm32`); it failed on Layers of Fear 2023, and a raw
32-byte scan of the executable found nothing either, so the key is not stored whole.

- Add the other common shapes: four `mov r64, imm64` + stores; SSE loads of two 16-byte constants;
  keys XORed with a constant (test `k ^ c` for single-byte and 32-bit `c`).
- When no key is found, say what was tried and accept the key in the GUI (a field on the scan result that
  writes `aes.key` next to the paks), instead of asking for a file by hand.
- A packed or protected executable (section names, entropy) is reported as the reason.
- Keep every test synthetic; never ship keys.

### 2.2 Text outside `.locres`

Games that are not localized through Unreal's system keep text in cooked assets: `StringTable` and `DataTable`
assets and widget blueprints, inside `.utoc/.ucas` (IoStore) on UE5. Reading means: IoStore container index
(with Oodle, which now works), the package summary and name map, and property parsing for the three asset
kinds; writing means an IoStore patch container. This is the largest item in this plan. Do it only after
section 0 shows the patch-pak path works in a real game, and start read-only (the scan reports "text found in
N data tables") to learn how many games need it.

## 3. Other engines (G5), in order of how many games they unlock

1. **GameMaker `data.win`**: the `STRG` chunk holds every string; writing needs the string pointers in the other
   chunks rebased. Read first (report and translate), write when the pointer map is verified on three games.
2. **Ren'Py `.rpyc` without sources**: the compiled files are pickled statement trees; extract `say` and `menu`
   text and write a `tl/<language>/` translation, which Ren'Py loads without touching the originals.
3. **RPG Maker XP/VX/Ace**: `.rvdata2` is Ruby Marshal; a reader/writer for the Marshal subset these files
   use, then the existing RPG Maker entry logic; `.rgss3a` archives (documented XOR scheme).
4. **Godot**: `.translation` resources inside `.pck` (compressed hash tables), and `.po/.csv` already handled.
5. **KiriKiri `.xp3` / TyranoScript `.ks`**: plain or lightly obfuscated scenario scripts.

Each is one format module plus, where needed, one archive module, in the shape the Flash agents were given for
0.3.0 (`formats/base.py` interface, synthetic tests, no shared files touched).

## 3a. Writers that cannot store a string (G6, G7, G8)

- **Per-string fallback in `gamefolder.export`.** When a written file reads back with differences, the export no
  longer stops. For each string that differs: write the file again with the source text for that string, record
  it in the export result (`not_stored: [{uid, why}]`), set a `format` flag on the unit ("this file format cannot
  hold a double quote here") so it shows in QA and in the review queue. Only a file that still does not verify
  after that is skipped, and only that file.
- **Each format says what it cannot hold.** `Format.unstorable(text, opts) -> str | None` (a reason, or None):
  tab and line break in a TSV cell, edge spaces in INI values, `"` inside a quoted `.int` value, an empty value
  where the reader drops empty entries. `markup.validate` calls it through the adapter, so the model is asked to
  fix the line in the same batch ("this file cannot hold a double quote: use « » or ' ") instead of the problem
  surfacing at export.
- **Round-trip test for every format** (`tests/test_format_roundtrip.py`): the adversarial check used in the
  review (ten awkward strings into every entry of a sample per format, write, read back) becomes a parametrised
  test. A string either reads back exactly or `unstorable` names the reason; nothing may differ silently. Add
  binary fixtures for `locres`, MO, Bethesda strings and Total War `.loc`, which the review did not exercise.
- **Baldur's Gate 3 reader:** an index by name in `PakReader`; Zstandard entries through the installed decoder;
  check LSLib's exit code and report its last output line when the conversion fails.

## 4. Scanner

- **Explain "nothing found".** The report gets a `tried` list: per engine rule, what was looked for and what was
  missing (a reader not installed, an encrypted index, a layout that could not be generated, zero prose
  strings). The CLI prints it with `--why`; the GUI shows it under "Found but not readable".
- **Confidence per resource.** `prose`, `strings` and `language` exist; add a single `confidence` so the GUI can
  sort and `auto` can refuse to start on a weak guess without `--all`.
- **Source language other than English**: `scan(source_lang=None)` picks the language with the most text among the
  languages found and says so; today English is assumed unless given.
- **Parallel walk and reads** for loose candidates on big installs (a thread pool is enough: the work is I/O).

## Steps

1. Section 0, in running games. Everything else depends on what it shows.
2. Per-string fallback, `unstorable`, and the round-trip test (3a). Small, and it removes a way for one
   character to block a whole export.
3. Scan cache and layout cache (1.5), explain-why report (4). They make every later item cheaper to develop.
4. String-table key names (1.2), game-wide Unity resources (1.1).
5. AES patterns and the GUI key field (2.1).
6. GameMaker read support, Ren'Py `.rpyc` (3.1, 3.2).
7. TMP fallback fonts (1.4).
8. Unreal assets, read-only first (2.2); the remaining engines (3.3–3.5).

## Acceptance

- The README table says, per engine, "checked in game" with the game's name, or "not yet".
- A second scan of an unchanged Unity game takes under 3 s.
- Ori shows one resource for its message providers; export still restores byte-identical files.
- For a game where nothing is found, `localie scan --why` names the missing piece.

## Risks

- Section 0 may show that a rebuilt Unity file or the patched catalog is refused by a game; the fallback routes
  are in the table, and the README must say plainly which games are confirmed.
- Reading keys from executables and unpacking protected archives is the user's responsibility for games they
  own; Localie reads what is on the user's disk and ships no keys. Say this in the README.
