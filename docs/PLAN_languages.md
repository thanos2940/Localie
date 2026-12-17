# Plan: any source language, any target language

> **Parked (owner's decision, 2026-11-16):** only English → Greek matters for now. Nothing in this plan is
> scheduled except the fix for project names written in Greek letters (A7). It stays here as the design to
> return to when a second language pair is wanted.

Findings: A1–A7, B1–B3 in `REVIEW.md`.

## Goal

Localie's checks, glossary and translation memory work for the language pair of the project, whatever it
is, and the core holds no rule that belongs to one game or one language. Today they assume an English
source and have real target checks for six languages.

## Design

### 1. Language profiles (`localie/core/langs.py` → package `localie/lang/`)

One `Language` object describes a language in either role. Fields:

| Field | Used for | Example |
|---|---|---|
| `code`, `name`, `aliases` | lookup; `zh-hans`, `zh-hant`, `zh` resolve to profiles that share a script | `pt-br` falls back to `pt` |
| `script` | "is this text in the language" for non-Latin scripts | Greek, Cyrillic, Han, Kana, Hangul, Arabic, Hebrew, Thai, Devanagari |
| `stopwords` (about 150 words) | the same question for Latin-script languages, and source-language detection | French `le la les de et que…` |
| `tokenize(text)` | words for vocabulary, TM similarity and glossary matching; CJK and Thai use character bigrams | |
| `stem(word)` | glossary "is the term used" check | suffix lists per language; default: fold case and accents, compare a prefix |
| `cased` | whether capital letters mean "name" (false for CJK, Arabic, Hebrew, Thai, Georgian) | |
| `question_marks`, `quotes`, `punctuation_checks` | QA and the alignment signals | Greek `;`, Spanish `¿ ¡`, French space before `: ; ! ?`, German `„ “` |
| `expansion` | expected length ratio against English, for the length warnings | `ja` 0.5, `de` 1.3, `el` 1.2 |
| `plural_forms(word)` | glossary matcher (English `-s/-es/-ies` today) | per language, default none |

Profiles are data files (`localie/lang/data/<code>.json`) plus a few functions, so adding a language is
adding a file. Ship: en, fr, de, es, it, pt, pt-br, pl, cs, nl, sv, da, no, fi, hu, ro, tr, el, ru, uk, bg,
sr, ja, ko, zh-hans, zh-hant, ar, he, th, vi, id. Stop-word lists come from the `_STOP` table already in
`formats/language.py` (extended), which then imports them from here: one source for both.

`Project` gets `source_lang_code` in `project.json` (the scanner already knows it; old projects default to
`en`) and exposes `project.src` and `project.lang`.

### 2. Checks that use the profiles (`core/markup.py`)

- **Untranslated, any target.** Replace the Latin/non-Latin split by one rule: after removing markup and
  glossary keep-original terms, score the text with the source profile and the target profile
  (script hits, else stop-word hits per word). Error when the text scores as source language and not as
  target; warning for a mixed line (three or more consecutive source-language words that are also in the
  source string). This is what catches `Ouvrez the door and take the key.`
- **"Kept as is"** (`looks_like_english`) becomes `looks_like_source(text, project.src, vocab)`.
- **Length** uses `target.expansion / source.expansion` instead of fixed 2.2 / 2.8 / 0.35.
- **Punctuation** checks come from the profile; the Greek one moves there unchanged.
- **Mixed scripts** stays, for any target with a `script`.
- **Alignment check** (`core/align.py`): the question-mark set comes from the target profile instead of
  `code == "el"`; for an uncased target the "capitalised names" signal is left out of the features; the built-in
  weights are re-learned from more than one language pair once a second large project exists (until then a
  project's own weights replace them after 3,000 lines, as now).

### 3. Game rules leave the core (B1–B3)

The adapter interface gains optional hooks; `core` calls them and has no game names in it.

| Hook on the adapter | Replaces | BG3 | Generic |
|---|---|---|---|
| `validate_extra(source, target) -> issues` | `<LSTag>` emptiness, `*narration*` asterisks in `markup.validate` | both rules | none (per format: see below) |
| `balanced(tokens) -> bool` | `_balanced`'s `LSTag` branch | LSTag aware | style tags only |
| `KIND_NOTES` (required) | the BG3 text in `tasks.KIND_NOTES` | its own | exists already |
| `PROMPT_EXTRAS: dict` | the five `game == "bg3"` branches in `tasks._brief` and `prompts._static` (feminine variant rule, markup rule, "D&D terminology") | provides them | empty |
| `glossary_keywords(source) -> [(id, words, type)]` | the `<LSTag>` mining in `glossary.bootstrap` | LSTag tooltips | none; later: Unreal `<RichText>` styles, Paradox `$KEY$` |
| `verify_build(path)` | the LSLib import in `core/build.py` | LSLib | none |
| `HIGHLIGHT` (regex source) | the BG3-only `TOKEN` in `app.js` (served in `/api/p/<slug>`) | its `PROTECTED` | the project's `PROTECTED` |

`Format` gets two flags the generic adapter passes on per unit: `free_line_breaks` (subtitles, and any format
whose engine wraps text: the line-break count is then a warning, fixing C2) and `max_length(key)` (C8, where a
format knows it).

### 4. Glossary and translation memory for any source language (A3, A4)

- `Matcher` and `bootstrap` take the source profile: tokens from `src.tokenize`, plural variants from
  `src.plural_forms`, stop words from `src.stopwords`.
- Candidate mining has two strategies. *Cased* languages: today's capital-letter runs. *Uncased* languages
  (Japanese, Chinese, Korean, Thai, Arabic): recurring n-grams that appear inside `name`-kind strings and
  again inside longer strings, plus katakana runs for Japanese; the frequency filters stay.
- `check_terms` uses `target.stem` and `target.stopwords` (the Greek list moves to `el.json`).
- `similar_examples` builds its FTS query from `src.tokenize` (the FTS table already uses `unicode61`; for CJK
  add a second FTS table with the `trigram` tokenizer, built on import for projects whose source is uncased).
- Labels: `EN:` in work files and prompts becomes the source language's code in capitals.

### 5. GUI and names (A5, A7)

- `/api/meta` lists every shipped profile, most used first; "Other…" stays for the rest.
- `slugify` transliterates with `unicodedata` (NFKD, then a small Greek/Cyrillic table) and, if nothing is left,
  uses `project-<4 hex of the name's hash>`.

## Steps

1. `localie/lang/` with the profile class, loader and data for the six existing languages plus `en`; `core/langs.py`
   keeps its names as thin wrappers so nothing else changes yet. Tests: every current langs test passes unchanged.
2. Add the other profiles (data only). Test per language: a native sample scores as that language, an English
   sample does not; `zh-hans`/`zh-hant`/`zh` resolve.
3. `markup.validate` on profiles (section 2). Regression gate: run QA on the Baldur's Gate 3 project before and
   after; the set of flagged strings may only change for codes `untranslated`, `latin`, `length`, and each
   difference class is looked at by hand (20 samples) before the change is kept.
4. Adapter hooks (section 3), one hook per commit; BG3 output must be byte-identical in prompts and briefs
   (snapshot test of a brief and a prompt before the change).
5. Glossary and TM on profiles (section 4). Test projects: a Japanese → English fixture (RPG Maker JSON) must
   produce candidates and examples; Greek results on the BG3 project must not change.
6. GUI list, `slugify`, source-language field in `project.json` and in the new-project form.

## Acceptance

- `Ouvrez the door and take the key.` → error `untranslated`; a correct Japanese line → no length warning.
- `grep -n "bg3\|LSTag\|English" localie/core` finds only comments and the `en` profile.
- A Japanese → English project gets glossary candidates and similar-line examples.
- BG3 prompts, briefs and QA counts are unchanged except for the reviewed differences of step 3.

## Risks and open decisions

- Stop-word detection is weak on very short strings ("OK", "Menu"): keep the rule "three words or more" and
  never flag a line whose words are all names or glossary keep-original terms.
- Uncased-language glossary mining will be noisier than the English one. It ships behind the same "candidate"
  status as today, so a person or the glossary agent filters it.
- **Decision for the owner:** which languages get hand-written style rules like `style_el.md` (the automatic
  ones are untested), and whether Greek stays the default target in the GUI.
