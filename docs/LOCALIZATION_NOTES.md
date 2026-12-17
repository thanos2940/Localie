# How games store their text, and how Localie handles it

Notes from building Localie up to version 0.4.0 (November 2026). Everything marked *measured* was run on games
installed on the development machine. Everything marked *not verified* has only been read back by Localie
itself: **no translated file has been loaded in a running game yet**, so the write side of every engine below
is correct on paper and in tests, not in play.

Contents: [1. The three questions](#1-the-three-questions) ·
[2. Rules Localie follows](#2-rules-localie-follows) ·
[3. Storage by engine](#3-storage-by-engine) ·
[4. Unreal in detail](#4-unreal-in-detail) ·
[5. Unity in detail](#5-unity-in-detail) ·
[6. Context: which lines belong together](#6-context-which-lines-belong-together) ·
[7. What a survey of 45 game folders taught](#7-what-a-survey-of-45-game-folders-taught) ·
[8. Not implemented: things to study](#8-not-implemented-things-to-study) ·
[9. Words used here](#9-words-used-here) ·
[10. Where it is in the code](#10-where-it-is-in-the-code)

---

## 1. The three questions

Every game, whatever its engine, comes down to three questions.

1. **Where is the text?** A loose file, a file inside an archive, an object inside an asset file, or a
   field inside a data table.
2. **What identifies a line?** A key the game looks up (`menu.start`, a GUID, a row number), or nothing at
   all (the line is just a string somewhere in the game's data or code).
3. **How does the game get the translated line?** Replace the file, rebuild the archive, add a file the
   game prefers over the original (a patch or a loose override), or add a table the game consults.

The third question decides how safe the work is. Adding a file is the safest (delete it to undo). Replacing
a loose file is next (keep one backup). Rebuilding an archive or an asset file is the riskiest, because the
game may check sizes, offsets or checksums that live somewhere else.

The second question decides what is *possible*. A line with a key can usually be translated without
touching the place it is stored. A line without a key can only be translated by rewriting that place.

---

## 2. Rules Localie follows

These came out of mistakes and near-mistakes; each has a reason.

| Rule | Why |
|---|---|
| **A key never depends on the text.** | A translated file must read back under the same keys, or the export cannot be checked and a re-import after a game patch loses every translation. |
| **Only the text spans change.** A format reader records where each string sits and the writer replaces those bytes only. | Re-serialising a file (parse, then dump) changes quoting, order, comments and line endings; some games are sensitive to that. |
| **Write, read back, compare, then replace.** | A writer bug is caught before the game's file is touched. |
| **The original is kept once**, as `<file>.localie-original`, and is never itself a translated file. | Restore must always be possible; a second export must not back up a translated file as "the original". |
| **A file the game changed since the project was made is not overwritten.** | A game patch means new originals; exporting old text over them breaks the game. |
| **What a format cannot hold is caught per string.** The check writes a copy in memory and reads it back (`stored_as`). | Some formats alter text when written (a quote character, a line break). One such string used to block a whole export with no pointer to it. Now it goes back to the model with the reason, and at export it keeps its original text. |
| **Never write into a real game folder in tests.** | Tests use made-up games or copies. |
| **Detection is read-only and time-bounded.** | A scan must be safe to run on any folder. |

Line breaks are a per-format rule: a subtitle cue may be re-wrapped, a text with `\n` markers that a game
uses for layout may not.

---

## 3. Storage by engine

| Engine | Where the text is | What identifies a line | How it goes back | State in Localie |
|---|---|---|---|---|
| Baldur's Gate 3 (Larian) | `.loca` tables inside `Localization/*.pak` (LSPK archives) | a handle + a version number | a rebuilt localization pak | read and written; the BG3 project (227,000 strings) was translated with it |
| Unreal Engine 4/5, with string tables | `.locres` inside `Content/Paks/*.pak` | namespace + key | an extra `~mods/Localie_<lang>_P.pak` | read and written; not verified in game |
| Unreal Engine 4/5, without string tables | inside assets (`.uasset`/`.uexp` in a `.pak`, or packages in `.utoc`/`.ucas`) | a 32-character key per text, or nothing | a *new* `.locres` in the extra pak | read; write not verified in game; keyless text not reachable |
| Unreal Engine 3 | `Localization/INT/*.int` (INI-like) | section + key | in place | read and written |
| Unity | objects inside `.assets` files and bundles (see section 5) | depends on the system: term name, table entry id, field path | the asset file is rebuilt | read and written; not verified in game |
| CryEngine (Kingdom Come: Deliverance II) | XML tables inside `Localization/*_xml.pak` (zip) | a row key, often generated | the pak is rebuilt | read and written; 200,766 strings *measured* |
| Ren'Py | `.rpy` scripts, loose or in `.rpa` | file + line identity | loose override files | read and written |
| RPG Maker MV / MZ | `data/*.json` (events, database, terms) | file + JSON path | in place | read and written |
| Paradox (Clausewitz/Jomini) | `localisation/*_l_english.yml` | key | in place | read and written |
| Bethesda | `.strings` / `.dlstrings` / `.ilstrings` | numeric id | loose override | read and written |
| Total War | `.loc` tables inside `.pack` | key | the pack is rebuilt | read and written (needs `zstandard`) |
| Source | `resource/*_english.txt` (VDF) | token | in place | read and written |
| Any | subtitles (`.srt`, `.vtt`, `.ass`), CSV/TSV, JSON, PO/MO, XLIFF, RESX, INI/`.lang`/`.properties`, YAML, XML tables | cue number, row, path, msgid | in place | read and written |
| Electron / HTML5 | JSON/JS inside `resources/app.asar` | file + path | the asar is rebuilt | read and written |

Patterns that repeat across engines:

- **A table per language** (Unreal `.locres`, Paradox `.yml`, Source `_english.txt`, gettext). The cleanest
  case: translate the source-language table.
- **One file with a column or field per language** (CSV with `en`, `de`, `fr` columns; Unity I2; The Beast
  Inside's data tables). The reader must pick the source column and the writer must put the translation in
  the *same* column, or in a column for another language the player then selects.
- **Text inside the game's data** (Unity script objects, Unreal assets, RPG Maker events). There is no table;
  the reader has to know or guess which fields are text.
- **Text in code or in pictures.** Not reachable by any file format work (see section 8).

---

## 4. Unreal in detail

Unreal is where most of the surprises were, so it gets its own section.

### 4.1 The text table (`.locres`)

A `.locres` file maps **(namespace, key)** to a display string, and stores a **hash of the source string**
next to each entry. The engine uses an entry only when that hash matches the source string held in the
asset, so a table written for another version of a line is ignored rather than shown wrongly.

Four layouts exist: legacy (no header), compact (version 1: one shared string array), optimised (version 2:
adds hashes of namespaces and keys and reference counts), and version 3 (the same with a different key hash).
Localie reads all of them and writes version 1 when it creates a table from nothing, because every engine
since 4.15 reads it.

The source hash is a CRC-32 over the string with every UTF-16 unit widened to four bytes
(`formats/uetext.py`, `source_hash`). *Not verified against a real game table yet*: it is implemented from
the engine's published source, and the in-game test of The Beast Inside or Supernormal is its first real
check.

Tables sit at `<Project>/Content/Localization/<Target>/<culture>/<Target>.locres`. `Game` is the target every
project loads by default.

### 4.2 The archive (`.pak`)

Text tables are stored inside `.pak` archives. Versions 3 to 11 differ in the footer size, how the index is
stored (a flat list up to version 9; hashed directories from version 10) and how each entry's compression is
described. Files are compressed in blocks, with zlib or Oodle. Localie decodes Oodle through the `pyooz`
package.

A game loads paks in name order and a later pak's files win. A pak whose name ends in `_P` is treated as a
patch, and paks in a `~mods` folder load last. So the translation is **one extra pak** holding only the
changed tables; the game's own paks are never touched. This is the "add a file" case from section 1.

Some paks have an encrypted index. Localie opens such a pak only when the key is supplied
(`aes.key` next to the pak); the mechanics are in section 4.6. Finding a key you do not have is out of scope.

### 4.3 The engine's own tables

Every Unreal game ships `Engine/Content/Localization/Engine/en/Engine.locres` and a few plugin tables. They
hold the *editor's* text: tens of thousands of messages about compiling, assets and settings. They are never
the game's text.

This was Localie's worst detection fault. When a game had no English table of its own, the scanner fell back
to the only English table in the archive, the engine's. The Beast Inside project made that way held 5,142
editor strings and none of the game. Engine and plugin tables are now listed but never chosen.

### 4.4 Games without a table of their own

A game released in one language, or one that manages languages itself, ships no `.locres` for its own text.
The text is inside the assets. Three sub-cases were found:

**(a) Text with a key, in an ordinary pak** (The Beast Inside, Unreal 4). A text stored in an asset is
written as: flags, a history type, **namespace**, **key**, **source string**. Keys made by the editor are 32
hexadecimal characters. That shape is distinctive enough to find without understanding the asset: look for a
length-prefixed 32-hex string and read the string after it. When the text is a plain property, a property tag
(name, type, size) sits a fixed distance before it, and the tag's name number identifies the *column*.

Only 439 of that game's 25,302 asset headers name a text property. Reading the headers first turned a
six-minute sweep of 9.7 GB into about four seconds.

The Beast Inside keeps **every language as a column of its own data tables** (`DV_MainStoryVO`,
`DV_ItemDescription`, …): 25,914 keyed texts in about eleven languages. Localie keeps the English ones
(5,053) by judging columns and single texts: accented or non-Latin letters, and the common words of English
against those of other languages.

**(b) Text with a key, in a UE5 container** (Supernormal, Befriended Curse). UE5 moves assets out of the pak
into a container: `.ucas` holds the data, `.utoc` is its table of contents. The `.utoc` lists chunks; each has
an id whose last byte is its kind (1 is a package's data, 2 is bulk data such as textures), a place and length
in an uncompressed address space, and the compressed blocks that fill that space. Reading only the package
chunks is enough: 644 MB of 5.1 GB in Befriended Curse, about 20 seconds.

In a UE5 package the header does not say whether it holds text, so every package is searched. The text
itself has the same shape as in (a).

**(c) Text without a key** (Befriended Curse's spoken lines). About 100 lines sit in one blueprint as plain
length-prefixed strings. Nothing looks them up, so no table can replace them. See section 8.

For (a) and (b) the translation is written as a **new `Game.locres`** in the extra pak, holding the Greek
under the English keys with the English source hash. The game is then played in its original language. This
depends on the game loading a table for its native language, which is the open question the first in-game
test answers.

### 4.5 Labels that must not be translated

Befriended Curse has about 750 keyed texts that are the display names of enumerations: `GirlStolenCar1`,
`Walking`, `Sit1`. They are the developers' names for states and ids. A game's scripts can compare such names
as strings, so translating them could break it. Packages whose texts are almost all single identifiers, or
whose name starts with `E_` / `ENUM_`, are left out.

### 4.6 Encrypted archives

This section explains how the encryption is *structured*. It is the same whether a pak is yours or not, and
Localie already relies on it to open an encrypted pak once you supply the key in `aes.key`. What remains to be implemented is
recovering a key you do not have.

**The cipher: AES-256 in ECB mode.** Unreal encrypts with AES-256 (`archives/ueaes.py`, `decrypt`). Two facts
about how it is applied matter more than the cipher itself:

- The key is 256 bits — 32 bytes — which is why `aes.key` wants `0x` followed by 64 hexadecimal digits
  (64 hex digits = 32 bytes).
- ECB mode: the data is cut into 16-byte blocks and each block is encrypted independently, with no chaining
  and no initialization vector. That is why the index size is rounded up to a multiple of 16 before
  decrypting (`read_size = (index_size + 15) & ~15` in `uepak.py`): AES only works on whole 16-byte blocks.
  ECB is weak for general use *because* identical plaintext blocks produce identical ciphertext blocks, which
  leaks structure; for a game archive that does not matter, and it was chosen for speed and simplicity.

**What is encrypted, and what is not.** A `.pak` has three parts: the file data, the **index** (the directory
— each file's name, offset, size and compression), and a plaintext footer at the very end. When encryption is
on:

- The footer stays in the clear — the game has to read it with no key to find the index at all. It carries an
  "encrypted index" flag and the index's offset and size.
- The index is encrypted. Without the key you can see that files exist and how big the archive is, but not
  what they are called or where each one sits.
- File data may also be encrypted per entry, but the index is the lock that stops everything: you cannot find
  a file without the directory. This is the point Localie's scanner reports and then stops at, at the moment.

**Recognising the right key without a list.** `key_fits` in `ueaes.py` decides whether a candidate key is
correct by decrypting only the **first 16 bytes** of the index and checking whether the result makes sense.
The index begins with an Unreal FString: a 4-byte length, then the string. That first string is the archive's
**mount point**, which almost always starts with `../../../` (or `/`):

- A wrong key turns those 16 bytes into noise — the length comes out as a wild number and the bytes after it
  are not a path. Rejected.
- The right key gives a small sensible length and a path starting with `../../../`. Accepted.

The sign of the length even reveals the text encoding: positive means ASCII, negative means UTF-16 (so the
check also accepts `.\0.\0/\0`, which is `../` in UTF-16). You are reading the format's own self-description
back out, and only the correct key makes it self-consistent. No key database is needed — the archive
validates a key against itself.

**Why this is the boundary.** Everything above works on a pak whose key you already have, which is exactly
what Localie does with `aes.key`. The only missing piece is the 32 bytes themselves, and the game stores them
somewhere so it can decrypt its own archives at startup. Recovering them from where the game keeps them is a
separate step not yet implemented.

---

## 5. Unity in detail

A Unity game's data is a set of serialized files (`resources.assets`, `sharedassetsN.assets`, `levelN`, and
bundles). Each holds objects; each object has a type. Text lives in five places, and Localie presents each as
a made-up member of the asset file:

| Member | What it is |
|---|---|
| `I2/…` | I2 Localization: terms with one string per language |
| `StringTable/…` | Unity's own Localization package: tables with entry ids |
| `Mono/<Class>` | fields of the game's own script classes |
| `UIText/…` | text typed straight into UI components |
| `TextAsset/…` | embedded text files (CSV, JSON, XML, plain text) |

Findings:

- **A script object cannot be read without its class layout.** Built games usually strip the layouts. They
  can be regenerated from the game's own code (`Managed/*.dll`, or `GameAssembly.dll` with
  `global-metadata.dat`). The generator is native code that can end its whole process on a class it cannot
  handle, so it runs in a **separate helper process**; a failure costs one class, not Localie.
- **The fast C reader of the library is switched off** for the same reason: a layout that does not fit an
  object crashes the process instead of raising an error.
- **Bundles are listed in a catalog with checksums** (Addressables `catalog.json`). After a bundle is rebuilt
  the checksum is blanked so the game does not reject it. *Not verified in game.*
- **A game with a localization system is translated there.** Text typed into UI components is then listed
  but not chosen, since it is usually placeholder text the system replaces at run time.
- **Reading a font through its fields costs one call per byte.** The Greek-letter check read every embedded
  font that way: 163 of 180 seconds in one profiled scan. The font file is now cut out of the object's raw
  bytes by its signature and length.
- **Hundreds of asset files point at the same few script files.** Each used to open and parse them again.
  A script's class is now looked up once per game.

Scan times after those two fixes, same results (*measured*): Fabledom 68 → 6 s, The Mortuary Assistant
76 → 13 s, Never Alone 74 → 12 s, Ori and the Blind Forest 50 → 16 s, REVEIL 40 → 18 s, MADiSON 18 → 7 s.

Old games (Unity 4) have no `UnityPlayer.dll` and no `globalgamemanagers`; `mainData` identifies them.

---

## 6. Context: which lines belong together

A line translated alone is often wrong: Greek needs the speaker's and listener's gender, the form of address,
and what "it" refers to. Two sources of context exist.

**The game's own scene data.** Baldur's Gate 3 stores every conversation as a tree (who speaks, the order,
player choices, stage directions) in `Gustav.pak` and `Shared.pak`. Localie reads those in place and batches
whole conversations in story order, with the synopsis and the speakers' genders from the glossary.

**The keys.** Other games have no scene data Localie can read, but the keys usually say which lines belong
together:

| Key shape | Example | Section |
|---|---|---|
| a counter | `Intro_Line_012`, `scene3.12`, `lines[4].text` | the key without its last number |
| a shared parent | `Dialogue/Tavern/Greeting` | the parent path |
| a table name and entry number | `-1114…962:367334789308416` | the table |

Rules that made this usable:

- **Order by the counter, not by position in the file.** Unreal tables are sorted by hash; reading order is
  in the key.
- **A menu is not a section.** At least half of a group's lines must read as sentences.
- **A whole table is not a section.** A group of more than 300 lines is cut into its runs of sentences.
- **Formats that know the scene keep it** (Ren'Py labels, RPG Maker events, subtitle files, The Beast
  Inside's data tables).
- When a batch holds only part of a section, the already translated neighbours are shown for context.

*Measured:* Split Fiction 5,361 of 13,450 lines in 782 cutscene sequences; MADiSON 368 of 828 in 45;
Fabledom 2,508 of 3,683 in 121 runs; Kingdom Come: Deliverance II 1,499 of 202,877, because its keys are
generated ids that say nothing.

What is still missing here is in section 8 (speakers, and context for games like Kingdom Come).

---

## 7. What a survey of 45 game folders taught

A read-only scan of every game folder on the machine was the most useful test of the whole project. It
found faults that no made-up test game had.

| Finding | Games | What changed |
|---|---|---|
| The engine's editor text was chosen as the game's | Befriended Curse, Dread Flats, Reflection, Supernormal, The Beast Inside | engine and plugin tables are never chosen |
| Nothing found, no reason given | Bramble, Little Nightmares III, REANIMAL | the scan says the archives are encrypted and how many |
| A little text found, most of it missing, no warning | Layers of Fear (45 subtitle lines) | the scan says most of the text is not in the list |
| "Unknown engine" | Never Alone (Unity 4) | recognised by `mainData` |
| "Unknown engine" in 0.0 s | about 15 Steam folders | they are empty leftovers; the scan says the folder is empty |
| Scans of 50–75 s | six Unity games | the font and script fixes in section 5 |

Lessons:

- **A scan that finds nothing must say why.** "No text found" with no reason reads as "the tool is broken".
- **A scan that finds something can still be wrong.** A count of strings is not evidence that they are the
  game's. The Beast Inside looked fine by numbers (5,142 strings) and was entirely wrong.
- **Look at the strings.** The fault in The Beast Inside was noticed by reading them, not by any check.
- **Launchers leave empty folders.** A third of one Steam library was folders with no game in them.

Unreal games on this machine, by what Localie can do (*measured*, 16 games):

| Situation | Games |
|---|---|
| own text tables, read | Little Nightmares, Little Nightmares II, Silent Hill 2, Split Fiction, Prime & Load: 1776, Witch's Doll |
| text in assets with keys, read | The Beast Inside, Supernormal |
| text in assets, partly with keys | Befriended Curse |
| text in assets, not yet looked at closely | Dread Flats, Reflection |
| encrypted archives, pending | Bramble, Little Nightmares III, REANIMAL, Layers of Fear |

---

## 8. Not implemented yet

Ordered roughly by how much they would change what can be translated.

### 8.1 Proof in the running game

Nothing written by Localie has been loaded in a game except Baldur's Gate 3. Each engine has its own way of
rejecting a file: a checksum in a catalog, a size in a header, a signature, a version field. Until a
translated MADiSON, Fabledom, Ori, Split Fiction, The Beast Inside and Supernormal have been started, the
write side is unproven. The three possible outcomes for the new-table games:

- Greek appears: the route works.
- Boxes appear: the font lacks Greek letters (8.4).
- English stays: the game does not load a table for its own language (8.2).

### 8.2 When a game ignores the new table

Two fallbacks, neither built:

- **Use another language's slot.** A game that ships German and has a language menu demonstrably loads its
  German text. Writing the Greek where the German is, and choosing German in the menu, needs no new
  mechanism. For a game with language *columns* in its data tables (The Beast Inside) this means writing the
  Greek into another column, which is asset rewriting (8.3).
- **Register a new culture.** A game can be told about a new language through its configuration
  (`DefaultGame.ini`: the cultures to stage, the localization paths). Whether an override of those settings
  from a patch pak is honoured depends on the game.

To study: how the engine decides which tables to load at start-up (the localization paths in the config, the
`.locmeta` file that names a target's native language, and the order in which native and translated tables
are applied).

### 8.3 Rewriting assets

Needed for every line without a key (Befriended Curse's dialogue) and for the fallback in 8.2.

What makes it hard:

- **Lengths are recorded elsewhere.** Replacing an ASCII string with a longer UTF-16 one changes the size of
  the export that holds it. The package's export table records each export's size and offset; later exports
  shift. In a UE5 package the header and the export bundles have their own offsets.
- **Strings inside compiled script are positional.** A blueprint's bytecode refers to places in itself by
  offset. A string constant in the middle of it cannot grow without re-encoding the jumps after it.
  (Befriended Curse's lines are data, not bytecode, which is the easier case.)
- **The result has to be shipped.** For Unreal 4 the changed `.uasset`/`.uexp` pair can go into the extra pak.
  For UE5 it must be a patch *container*: a new `.utoc`/`.ucas` (and an accompanying `.pak`), which means
  writing the table of contents, the chunk ids and the compressed blocks, not only reading them.

To study: the layout of a package summary, the name, import and export tables; the difference between tagged
properties (name, type and size before every value) and unversioned properties (no tags; the layout comes
from the class, which is why UE5 tools need a mappings file made from the running game); the UE5 package
header.

### 8.4 Fonts

A game can accept the translation and still show boxes. The scan checks which fonts contain Greek letters
and reports "partial" for most games: the engine's fonts usually do, the game's display fonts often do not.

Not built:

- **Unity TextMesh Pro.** A font asset is an atlas image plus a table of characters. A missing letter needs
  either a fallback font asset added to the game's fallback list, or a new atlas. Both are asset edits.
- **Unreal.** Fonts are `.ufont` files referenced by font assets, possibly with a composite font that maps
  ranges of characters to different files. Replacing a `.ufont` with one that has Greek, under the same name
  in the extra pak, is the usual approach.

To study: how a TextMesh Pro font asset stores glyphs and its fallback list; Unreal's composite fonts.

### 8.5 What the shape search misses

The search for text in Unreal assets (section 4.4) is a shortcut. It finds a text only when its key is
exactly 32 hexadecimal characters in ASCII. It misses:

- **String table assets**, whose keys are names the developer chose (`Menu_Start`), and the texts that refer
  to them by table and key instead of carrying a source string.
- **Text literals inside compiled script**, which are stored as separate string constants, not with a
  length prefix.
- **Texts with hand-written keys**, and keys stored as UTF-16.
- **Formatted and generated texts** (a text built from a pattern and arguments has a different history type
  and layout).

A real parser of properties would find all of them. That is the same knowledge as in 8.3, used for reading.
Dread Flats and Reflection have not been examined at all beyond the scan.

### 8.5a Encrypted archives

How an encrypted pak is *structured* is explained in section 4.6, and Localie uses it to open one once you
supply the key. The unimplemented part is **recovering a key you were not given**. The game holds
its own key so it can decrypt at startup; the ways to obtain it (reading it out of the program, or out of the
game's memory while it runs) are meant to be implemented. 

### 8.6 Engines the scan recognises but cannot read

| Engine | Why not yet |
|---|---|
| GameMaker (`data.win`) | one binary file of chunks; strings sit in a string chunk referenced by offset from everywhere, so a longer string means rebuilding the chunk and every reference |
| RPG Maker XP / VX / Ace (`.rxdata`, `.rvdata2`) | Ruby's object serialization; needs a reader and writer for that format |
| Ren'Py without sources (`.rpyc` only) | compiled scripts; the text is inside a serialized syntax tree |
| KiriKiri (`.xp3`) | its own archive format, often with per-game scrambling |
| WOLF RPG Editor | its own archive and data formats |
| Godot compiled translations (`.translation` in `.pck`) | a hashed table without the source strings |
| Stingray / Bitsquid | compressed bundles with hashed names |

### 8.7 Text that is not text

- **Text in pictures**: title screens, signs, hand-written notes drawn as textures. Limbo's loading screens
  are one image per language. Needs image editing, not file formats.
- **Text in code**: strings compiled into the game's program or scripts. Unity games sometimes build menus
  this way; the scan then finds almost nothing.
- **Speech without subtitles.** If a game has no subtitle text, there is nothing to translate; subtitles
  would have to be created and the game would have to show them.

### 8.8 Context that is still missing

- **Speakers.** Known only where the file names them (a CSV column, a Ren'Py character, BG3's scene data).
  Split Fiction puts the speaker in the text itself (`CC: - [Zoe] There... the glitch!`); MADiSON puts it in
  the key (`Subtitle_LucaMaxwell_…`). Neither is parsed yet. Greek needs the speaker's gender for
  first-person forms.
- **Games with generated keys** (Kingdom Come: Deliverance II): 200,000 lines and almost no sequence
  information. The order is in the game's dialogue data, which Localie does not read for that engine.
- **Identical short strings.** "Open" as a verb on a button and as an adjective on a sign share one
  translation today. The plan is a context key per use; not built.
- **Who is addressed.** Singular or plural "you", formal or familiar, is decided by the model per batch from
  the context guide. Nothing checks that it stays consistent between two characters across batches.

### 8.9 Quality and cost work that was planned and not done

- **A quality estimate by a second model**: grade a random sample against a fixed rubric and report the share
  of lines without a major error, per kind of text.
- **The risk score has not been compared with real corrections.** Its weights are judgement values. On the
  Baldur's Gate 3 project only 1.2% of strings carry any warning sign, so the score separates a small
  suspicious group from everything else and says nothing inside the 98.8%.
- **Translation memory across projects**, and import/export in the standard exchange formats.
- **Glossary changes reaching old lines automatically**; today it is a button per term.
- **Other target languages.** The checks, the stemming and the style rules are written for Greek.
- **API models**: built as a fallback, never run against a real provider.
- **Cost before a run**: an estimate and a budget. One measurement exists: a 10,930-character prompt through
  the command-line agent was billed 14,902 input tokens, about 12,000 of them the agent's own overhead.

### 8.10 Smaller engineering gaps

- Stopping an import, an export or a re-scan halfway (what they leave behind has not been checked).
- Project paths that survive moving the data folder.
- Indexed search on the Strings page (it scans every row for large projects).
- The scan does not yet count how much of a game's text is keyless, so "181 texts found" for Befriended
  Curse does not say that 100 spoken lines are missing. That number came from a one-off probe.

---

## 9. Words used here

| Word | Meaning |
|---|---|
| asset | a unit of game data: a texture, a sound, a data table, a level, a script |
| archive / container | one file holding many files (`.pak`, `.pack`, `.rpa`, `.ucas`) |
| cooked | converted from the editor's form into the form a shipped game loads; names and layouts are often stripped |
| culture | Unreal's word for a language/region (`en`, `de`, `pt-BR`) |
| key | what the game uses to look a line up |
| namespace | a group of keys in an Unreal text table |
| native language | the language the game's text was written in; in Unreal its text lives in the assets, not in a table |
| patch pak | an extra Unreal archive whose files replace same-named files in the game's own archives |
| source hash | a checksum of the original line stored next to its translation, so a translation of an outdated line is not used |
| ECB | a mode of AES where each 16-byte block is encrypted on its own, with no chaining between blocks |
| mount point | the path an archive is attached at inside the game (`../../../`); the first string in a pak's index |
| span | the exact byte range a string occupies in a file |
| string table | a file mapping keys to display strings |
| layout (type tree) | the list of a script class's fields and their types, needed to read a Unity script object |

---

## 10. Where it is in the code

| Topic | Files |
|---|---|
| finding a game's text | `localie/scan/scanner.py`, `localie/scan/engines.py`, `localie/scan/fonts.py` |
| archives | `localie/archives/` (`uepak.py`, `iostore.py`, `unity.py`, `unity_layouts.py`, `zipfmt.py`, `twpack.py`, `rpa.py`, `asar.py`, `oodle.py`) |
| Unreal text inside assets | `localie/archives/ueassettext.py`, `localie/formats/uetext.py` |
| file formats | `localie/formats/` (one module per format; `base.py` has the shared pieces) |
| a game folder as a project | `localie/adapters/generic/__init__.py` (manifest, originals, `stored_as`) |
| sections from keys | `localie/adapters/generic/sequence.py` |
| Baldur's Gate 3 | `localie/adapters/bg3/` |
| export, backups, restore | `localie/core/gamefolder.py`, `localie/core/gamefiles.py` |
| batches, checks, submit | `localie/core/tasks.py`, `localie/core/markup.py`, `localie/core/qa.py` |
| lines on the wrong row | `localie/core/align.py` |
| risk score, retention | `localie/core/risk.py`, `localie/core/retention.py` |
| the plans and the review | `docs/ROADMAP.md`, `docs/REVIEW.md`, `docs/PLAN_*.md`, `docs/handoffs/` |
