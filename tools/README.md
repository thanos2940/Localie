# External Tools & Bundled Fonts

## Bundled (`tools/fonts/`)

`tools/fonts/` contains open-source fonts (SIL Open Font License / Apache 2.0) and `catalog.json` used by Localie's font-replacement feature when a game's built-in font lacks glyphs for the target language.

## Optional Third-Party Binaries (Not Committed)

These third-party executables and DLLs are excluded from the repository (see `.gitignore`) and are optional. Localie detects them automatically when placed in the paths below (or via environment variables):

| Tool | Expected path | Env override | Purpose |
|---|---|---|---|
| **LSLib (Divine)** | `tools/lslib/Packed/Tools/Divine.exe` | — | Cross-checks rebuilt Baldur's Gate 3 `.pak` archives ([Norbyte/lslib](https://github.com/Norbyte/lslib)) |
| **retoc** | `tools/retoc/retoc.exe` | `LOCALIE_RETOC` | Builds Unreal Engine 5 IoStore (`.utoc`/`.ucas`) patch containers ([trumank/retoc](https://github.com/trumank/retoc)) |
| **AESDumpster** | `tools/aesdumpster/AESDumpster-Win64.exe` | `LOCALIE_AESDUMPSTER` | Extracts AES keys from Unreal Engine executables |
| **Oodle** | `tools/oodle/oo2core_*_win64.dll` | `LOCALIE_OODLE` | Decompresses Oodle-compressed Unreal `.pak`/`.utoc` archives when `pyooz` is absent or cannot decode a stream (only trusted Localie locations are searched) |

Run `python -m localie doctor` to see which optional tools and Python extras are currently available.
