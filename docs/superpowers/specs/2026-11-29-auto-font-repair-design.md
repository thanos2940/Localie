# Auto Font Detection & Repair (Design Spec)

**Date:** 2026-11-29  
**Status:** Approved

## Intent & Why

Games frequently fail to render Greek translations cleanly for two reasons:
1. Embedded fonts lack Greek glyphs (showing empty boxes `□`).
2. Unity TextMeshPro (TMP) dynamic font atlases run out of free texture space on a single page (`m_IsMultiAtlasTexturesEnabled == false`) and spill into mismatched fallback fonts (e.g., REVEIL's `BergenSans-Regular SDF` actually has 100% Greek coverage in its embedded `.otf`, but its 1024×1024 atlas fills up and falls back to `[Partial Font] NotoSans-Russian`, corrupting `Α → τ`, `Ε → ц`, and leaving `ξ`/`Μ` as `□`).

Localie should detect and resolve font compatibility automatically once per project during the Runner's one-time preparation step (before translation batches start), using the AI agent to pick the stylistically closest Greek-compatible font from Localie's bundled catalog when replacement or fallback is needed.

## Approaches Considered

1. **Per-font detection & patching across Unreal, loose fonts, and Unity/TMP** *(chosen)* — Fixes every supported engine using Localie's `.localie-original` backup/restore model, preserves original Greek-capable fonts via multi-atlas repair, and matches distinct styles per game (UI, mono/terminal, serif titles, handwritten notes).
2. **Single global fallback only for Unity** — Simpler, but collapses distinct typography styles into one fallback font.
3. **Runtime BepInEx mod-loader hook** — Avoids rebuilding `.assets` files, but depends on fragile Unity-version-specific C# mod loaders.

## Architecture & Components

### 1. Expanded Bundled Greek Font Catalog (`tools/fonts/`)
- Add static OFL Google Fonts with 100% Greek coverage (`greek_coverage: 1.0`, no `fvar` variable-font tables):
  - Bold/regular sans (`NotoSans-Bold.ttf`, `Roboto-Bold.ttf`, `OpenSans-Regular.ttf`, `OpenSans-Bold.ttf`)
  - Condensed sans (`RobotoCondensed-Regular.ttf`, `RobotoCondensed-Bold.ttf`)
  - Bold monospace (`RobotoMono-Bold.ttf`)
  - Geometric sci-fi/tech (`Jura-Bold.ttf`)
  - Bold serif (`EBGaramond-Bold.ttf`)
  - Bold rounded sans (`Comfortaa-Bold.ttf`)
- Update `fontfix.match_heuristic` with style/weight rules for these additions.

### 2. Unity & TextMeshPro Scanning and Patching (`localie/archives/unity.py`, `localie/core/fontfix.py`)
- Fix `_font_blob()` via `_font_blob_span()` to validate SFNT headers (`00010000`, `OTTO`, `true`, `ttcf`) at 4-byte-aligned offsets so embedded `.otf` fonts are parsed accurately and `patch_font_raw()` can splice replacement bytes cleanly with 4-byte padding.
- Deduplicate `UnityAssets` object iteration (`_unique_objects()`).
- Add `UnityAssets.font_inventory()` and `UnityAssets.patch_fonts()` (integrated into `UnityAssets.rebuild(..., font_patches=...)`).
- `fontfix.scan_project_fonts()` scans Unreal `.pak`, loose font files, and Unity `.assets`/bundles (reading from `.localie-original` backups when present), detecting:
  - `replace_font`: Unity `Font` objects lacking target-script glyphs (resetting any linked dynamic `TMP_FontAsset` glyph/character tables when replaced).
  - `tmp_multi_atlas`: Dynamic `TMP_FontAsset` objects whose source font already covers the target script (`>= 90%`) but whose single-page atlas is nearly full (`m_IsMultiAtlasTexturesEnabled` enabled while keeping the original font).
  - `tmp_global_fallback`: Static `TMP_FontAsset` objects lacking target-script glyphs, wired through `TMP_Settings.m_fallbackFontAssets` to a dynamic fallback `TMP_FontAsset` backed by an AI-matched catalog font.

### 3. One-Time Automatic AI Font Prep (`localie/server/runner.py`)
- Add `auto_fonts: True` to `DEFAULT_CONFIG` and `Runner._prepare_fonts()` inside `Runner._prepare()`, running once right after `guides.missing()` and before `self.ready.set()`.
- Uses the Runner's configured AI engine, model, and fallbacks (falling back to `match_heuristic` when no CLI/API is available).
- Persists completion in project metadata (`fonts_prepared`) and never overwrites already-saved manual or prior replacements.

### 4. Export, Restore, and GUI (`localie/core/gamefolder.py`, `localie/server/static/js/build.js`)
- `gamefolder.export()` merges text and font patches in a single `UnityAssets.rebuild()` when they share an asset file, and rebuilds font-only Unity files with `.localie-original` backups and Addressables CRC patching.
- `gamefolder.restore()` restores all backed-up Unity font files alongside text files, catalogs, and loose fonts.
- `build.js` displays Unity font entries, multi-atlas repairs, and TMP global fallback choices in the Fonts card while preserving extra Unity metadata fields on save.

## Non-Goals & Constraints
- No external runtime mod loaders.
- Never replace an original font that already supports Greek cleanly when enabling `multi-atlas` resolves the overflow.
- Do not fabricate synthetic Unity object IDs if a game has no `TMP_Settings` / fallback `TMP_FontAsset` to wire into.
- Never call `obj.read()` on Unity `Font` objects; keep `TypeTreeHelper.read_typetree_boost = False`.
