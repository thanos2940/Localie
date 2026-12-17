# Plan: the GUI

Findings: H1–H5, A5, B3, D2, E6 in `REVIEW.md`. All of `app.js` was read for the review; the GUI was not
opened in a browser, so nothing here is about layout, contrast or keyboard use. Step 1 below is that check.

## Goal

A person can run a whole project from the GUI without the command line, fix a systematic mistake in one
action, and always see what the tool is doing and what it costs.

## 1. First run and readiness (H4)

- A **Setup** panel on the home page from `doctor_report()` (already a function): Python, readers, agent CLIs or
  API keys, with the install command and a "Copy" button for anything missing. Shown open until everything the
  user's first project needs is there.
- The scan result lists **what this game needs** next to the report's notes ("this game's text is
  Oodle-compressed: decoder installed ✓"), from the scan's `tried` list (`PLAN_extraction.md`).
- The target-language picker lists every language profile (`PLAN_languages.md`), searchable; the source
  language is shown and can be changed before the scan.

## 2. One-click run, visible steps

"Create & start translating" exists. Make its steps visible on the Agents page as a short pipeline with a
state each: *terms collected → context guide written → style rules ready → glossary → translation → review →
export*. Each step links to where its result can be read or changed (the guide's page, the glossary). The
prepare step's log lines exist; this turns them into state.

Before the run starts, show the **estimate** (requests, tokens, cost, hours) and the **budget** fields
(`PLAN_engines.md`); while it runs, show cost so far and per 1,000 strings.

## 3. Bulk work on strings (H1)

- **Select**: checkboxes per row, "select all N matching this search".
- **Actions on the selection**: approve; send back to the queue; skip; set a note; find and replace in the
  translation (with a preview of every change and the validation result of each, applied in one transaction with
  a history row per string).
- **Filters kept in the address** (the page already reads some from it): every filter and the page, so Back and
  a shared link return to the same view.
- **Review queue**: a mode of the Strings page ordered by risk (`PLAN_quality.md`), with the keys that exist
  (Ctrl+Enter approve and next) plus `J`/`K` to move and `R` to send back; the editor shows the difference
  between the previous and current translation when the string has history.

## 4. Markup and languages in the editor (B3)

- Highlighting uses the project's own protected pattern, sent once in `/api/p/<slug>` as a regular-expression
  source (`HIGHLIGHT` in `PLAN_languages.md`), not the BG3 pattern compiled into `app.js`.
- Labels that say "Greek", "EN" or "Feminine variant" come from the project (the feminine field is shown only
  when the adapter has that feature).
- Right-to-left targets: `dir="auto"` on translation cells and the editor.

## 5. Structure (H3, E6)

`app.js` is one 1,158-line module. Split by page into ES modules in `static/` (`core.js` for `h`, `api`, `toast`,
`runJob`, routing; one file per page), still with no build step. Replace the per-page timers with one
server-sent-events stream (`/api/events`: runner state, job progress, counts) so open pages update at once and
an idle page costs nothing; keep polling as the fallback when the stream drops.

## 6. Storage, safety, data

- **Project management (H2)**: rename, duplicate (same source, another target language: reuses the scan and the
  manifest), archive (zip the project folder) and delete, on the Settings page and as `localie project …`
  commands. Delete asks for the project's name to be typed, stops its runner first, and offers "put the
  originals back into the game" when an export is installed.
- Model fields take their choices from the provider's model list (`PLAN_engines.md`) instead of typed names with
  out-of-date hints (D2).
- Game-specific wording (H5) comes from the adapter: the feminine-variant field, "stage notes" and the glossary
  help text are shown only for projects whose adapter declares them.
- The Context & style page shows who wrote each guide (a person, or the model and when) and a "proposed
  revision" diff when one is waiting (`PLAN_quality.md` section 7).
- Settings → **Storage**: sizes and "Clean up now" (`PLAN_backend.md`).
- Every destructive button (restore originals, reset, send back N strings) names what it will change and how
  many strings or files are affected before it runs.
- Import and export of TMX/CSV for translations and the glossary (`PLAN_quality.md`) on the Glossary and
  Strings pages.

## Steps

1. Open every page in a browser against a test project and the BG3 project: check keyboard access (tab order,
   focus after a save, Escape closes dialogs), contrast, and behaviour at narrow widths; add what is found to
   `REVIEW.md` section H.
2. Split into modules with no behaviour change (section 5, first half); a smoke test opens every page against a
   test project with a headless browser and fails on any console error.
3. Token and safety changes from `PLAN_backend.md` (the `api()` helper).
4. Setup panel and language picker (section 1); highlighting from the project (section 4).
5. Bulk actions and filters in the address (section 3).
6. Pipeline view, estimate and cost (section 2); events stream (section 5, second half).
7. Review queue by risk; storage block; import/export.

## Acceptance

- A new user with nothing installed is told what to install on the home page and can copy the commands.
- Replacing a wrong rendering in 300 translations is one search, one preview, one click, and can be undone from
  the history.
- Every page opens in the smoke test with no console error; Back returns to the same search.
- A Unity or Unreal project's placeholders are highlighted in the editor.
