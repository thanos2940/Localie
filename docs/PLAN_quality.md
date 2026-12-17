# Plan: the translation flow and its quality

Findings: C1–C8 in `REVIEW.md`. Depends on `PLAN_languages.md` for the language profiles and the
per-format line-break flag.

## Goal

Fewer wrong translations reach the game, the ones that do are found without re-reading everything, and
the user can see a number that says how good a project is.

## 1. Identical text is not always the same string (C1)

Today one translation is given to every string with the same source text (`claim` skips twins, `submit` and
the editor copy the result to them).

**New rule.** Strings are twins only when they share the source text **and** a context key.

- Context key = `kind` plus, for strings up to four words, a *slot*: the first informative part of the
  unit's key or note (`menu`, `item`, `skill`, `dialogue`…, from `formats.base.informative_key` and the adapter's
  `kind`), or `-` when the game gives none.
- Long strings (five words or more) keep today's behaviour: the risk is in short labels.
- A batch shows, for a short string with twins in other slots, where else the text is used
  (`# also used as: item name ×3, menu ×1`), so the model can decide whether one word serves all.
- The copy made by propagation records which unit it came from (`units.copied_from`), so a later correction
  of the original can update its copies and QA can show the family.

Cost: more strings are translated instead of copied. Measure first (step 1): on the BG3 project, count the
strings that would no longer be twins. If it is more than about 5% of the queue, restrict the rule to
strings of one or two words.

## 2. Line breaks and other format-dependent rules (C2, C8)

- `markup.validate` receives the unit's format flags from the adapter. `free_line_breaks`: a different
  number of line breaks is a warning, not an error (subtitles, engine-wrapped UI text). Default stays strict.
- `max_length`: where the game gives a limit (a CSV "max chars" column, a known UI field), an over-long
  translation is an error with the limit in the message, and the prompt line carries `(max 12 chars)`.
- The prompt's rule about `\n` becomes conditional on the batch containing strict units.

## 3. Batch size that follows the model (C3)

The runner keeps, per model, a short record in the `meta` table: for the last 20 batches, lines sent, lines
returned, lines moved or dropped by `align.repair_reply`, fix rounds used.

- Start at 120 lines (or the user's setting if lower).
- After three clean batches in a row (all lines back, no realignment): grow by 25%, up to the setting.
- After a batch with a slip or more than 5% missing lines: halve, down to 40.
- Dialogue batches still never cut a conversation in the middle below 1.5× the size, as now.

The log says when the size changes and why. The setting `batch_units` becomes the ceiling, not the size.

## 4. Review by risk, and a score (C4)

**Risk score per translated string**, computed at submit time and stored (`units.risk`, 0–100), from signals
the code already has: QA warnings by code; alignment margin (how much better the line fits its own source than
its neighbours); length ratio outside the language's expected band; the model's batch record (section 3); a
glossary term in the source whose rendering was not found; a string kept unchanged; a propagated copy in a
different slot; "translated again" history.

**Review phase** takes strings by risk, highest first, and stops at a threshold the user sets ("review the
riskiest 20%" is the default instead of everything). The GUI's review queue for people uses the same order.

**Project score.** A new job, "Estimate quality": draw a stratified random sample (by kind, 300 strings by
default), ask a second model (a different family from the translator when one is configured) to grade each
line against its source and context on a fixed rubric — meaning, fluency, terminology, register, each
pass/minor/major with one sentence — and report the share of lines with no major error, with a confidence
interval, per kind. Stored per run so the trend is visible. Graded lines with a major error go to the review
queue. The grader's verdict is evidence, not truth: the report says which model graded and shows ten examples
of each verdict so a person can judge the grader.

## 5. Memory across projects and files (C5)

- **Export / import**: `localie tm export` and `localie glossary export` write TMX and CSV; `import` reads TMX, CSV
  and XLIFF. Imported pairs go into a table `tm(source_hash, source, target, origin, quality)` separate from
  `units`.
- **Exact matches** from the TM are applied before translation, as `status='translated', origin='tm:<name>'` with
  risk set so they are reviewed if their origin is a machine translation; fuzzy matches join the "similar lines"
  examples.
- **Series and patches**: creating a project can name an earlier project as a memory source; a re-scan after a
  patch that changed ids matches by source text and slot before queuing a string as new.
- The existing reference translation (`units.ref`) becomes one TM origin among others.

## 6. Glossary changes reach old lines (C6)

- The usage view and its "translate those again" action look at no more than 3,000 strings found by the term's
  first word. Search by the whole term (an FTS phrase query, then the matcher), page through all results, and
  show "N of M checked" until the count is complete.
- When a term's rendering changes or a term is approved, a background job lists the translated strings whose
  source has the term and whose target does not have the new rendering (the logic of the "usage" view), sets a
  `glossary` flag on them and raises their risk; the Glossary page shows "37 lines still use the old rendering"
  with one button to send them back.
- Agent-proposed terms: a term proposed by a model is `proposed` and used at once (today). Add a consolidation
  pass in the glossary phase: every 500 new proposals, the glossary agent sees them together with their example
  lines and confirms, merges or rejects. This is the manual cleanup of October 2026 (159 entries rejected) made
  routine.

## 7. Guides that learn (C7)

- After 10% and after 50% of the strings are translated, the runner offers the model the current context guide,
  the 60 most frequent glossary entries with their gender, and the speakers with the most lines, and asks for a
  revised guide. The result is saved as `context_guide.proposed.md`; the GUI shows a diff and the user accepts or
  discards it. A guide a person edited is never replaced without that step.
- The style-rules prompt is run once for each shipped language against two models, the results are read by a
  native speaker where one is available, and the good ones are shipped as `style_<code>.md` so most projects
  never need the automatic step. Until then the GUI marks automatic rules as "written by the model — read them".
- Speaker gender (C8): the guide revision also returns `speaker | gender` lines, stored in a `speakers` table that
  `_speaker_genders` reads before the glossary.

## Steps

1. Measurements on the BG3 project, read-only: how many twins differ in slot (section 1); the distribution of
   batch slips per model from the runner log (section 3); QA flag counts per code as the baseline.
2. Format flags and the line-break rule (section 2). Smallest change, removes wrong refusals at once.
3. Adaptive batch size (section 3), with the fake provider in tests playing a model that skips lines.
4. Risk score and risk-ordered review (section 4, first half). Check: on BG3, are the strings already known to
   be wrong (the "shifted" incident lines in the history table) in the top risk decile?
5. Context key for twins (section 1), guarded by a project setting, default on for new projects only.
6. TM table, import/export, exact-match pre-translation (section 5).
7. Glossary propagation job and consolidation pass (section 6).
8. Quality estimate job (section 4, second half), then guide revision (section 7).

## Acceptance

- A subtitle cue translated with a different wrapping is saved with a warning, not refused.
- With a provider that drops one line in every 150, batches settle at a size where slips stop, and the log shows
  the changes.
- Reviewing the top 20% by risk finds at least half of the errors that reviewing everything finds, measured on a
  sample where both were done.
- A term's rendering is changed and approved: within one job run, every affected line is flagged.
- The quality estimate of the same project, run twice, agrees within its stated interval.

## Risks

- The risk score can only rank what the signals see; a fluent mistranslation with correct tags and length scores
  low. The sampled estimate (section 4) is the check on that blind spot, which is why both are planned.
- A grader model shares blind spots with a translator of the same family: default to another family, and say so
  in the report when that was not possible.
- More distinct strings (section 1) and a grader (section 4) cost tokens: both report their cost through the
  estimate of `PLAN_engines.md` before they run.
