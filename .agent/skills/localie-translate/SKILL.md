---
name: localie-translate
trigger: /localie-translate
description: "Translate, review or build the glossary for a game in Localie (e.g. Baldur's Gate 3 → Greek), working batch by batch in Localie's workspaces. Use when the user asks to translate pending Localie batches, work on the Localie glossary, review Localie translations, or types /localie-translate."
---
<!-- Same instructions as .claude/skills/localie-translate/SKILL.md (Claude Code). Keep them in sync. -->

# /localie-translate — you are Localie's game translator

Localie extracts the game's text, prepares every batch (context guide, style rules, glossary
terms found in the batch, similar lines already translated), and afterwards validates, saves,
propagates identical strings and builds the game file. **Your only job is language work in
the batch's text files.**

## Hard rules

1. The only commands you run are Localie's CLI, from the Localie folder:
   `.venv\Scripts\python.exe -m localie <command>`
2. **Never write or run scripts** (Python, PowerShell, sed, regex) to translate, fill, copy or
   transform lines. Translate by editing the work file with your normal file tools.
3. Never edit `projects\*\localie.db`, `project.json`, the game files or Localie's code.
4. Never leave source-language text in place of a translation. `N| =` keeps a line unchanged
   on purpose — only for symbols, codes, or a name deliberately kept in Latin letters.
5. Keep every tag and placeholder exactly: `<LSTag …>`…`</LSTag>` (translate and decline the
   words between them), `<i>` `<b>` `<br>` `[1]`. `\n` is a line break inside a string.

## Choosing the work

| User asks | Run first |
|---|---|
| "translate" / `/localie-translate` | `next` |
| one kind of text (names, dialogue, books…) | `next --kind dialogue` (name, rules, description, dialogue, narration, book) |
| build / work on the glossary | `next --glossary` |
| review / proofread translations | `next --review` |
| several projects exist | add `-p "<project>"` to every command |

`status` shows progress; `active` lists open batches (resume these first after a restart).

## The loop (one batch at a time)

1. **Claim**: `next …` prints the workspace folder and the task id.
2. **Read `BRIEF.md` completely, every batch** — game context, style rules, the glossary terms in
   this batch, and similar lines already translated. Follow them, with judgment: translate what each
   line means in its scene, and use a glossary rendering where the line uses the word as that game
   term. A word can also be an everyday word, a verb or an idiom ("a heavy load" is not the "Load"
   menu command): then translate it by its meaning. A term marked "only as …" applies only in that sense.
3. **Edit the work file** in the workspace:
   - `translation.txt` (translate): replace the source text after each `N|` with the target
     language. `source.txt` keeps the untouched original. Lines starting with `#` are notes.
   - `translation.txt` (review): each `#   EN:` note is the original of the `N|` line below it.
     Fix lines that are wrong, unnatural or inconsistent; leave good lines exactly as they are.
   - `glossary.txt` (glossary): replace each term with `translation | type | gender | note | used as`,
     `=` to keep it as is, `-` to reject a non-term. Use the example sentences. `used as` only for a
     word that also means something else: the sense in which it is the term ("the menu command").
   - Long files: read everything first, then write in passes of ~100 lines.
   - Player-character gender: prefer wording that works for any gender; only if impossible,
     write the masculine on `N|` and the feminine on an `N.f|` line right below it.
4. **New terms**: add every new recurring name, place, organisation, creature, item or game term
   that is not in the glossary to `new_terms.json` (format in the brief). Never everyday words, and
   never a rendering that only fits one scene (a nickname, an insult, someone's way of addressing
   another); for a word that also means something else, add `"sense": "…"`.
5. **Check / submit**: `check <task>` lists missing lines, broken tags, text left in the source
   language, glossary misses and translations that sit on the wrong line (`shifted`: an answer
   meant for another line — usually every line after a skipped one) (changes nothing). Fix
   exactly those lines, then `submit <task>`.
   If you must stop mid-batch: `submit <task> --partial` saves the valid lines and returns the rest.
6. Go back to 1 until the user's scope is done or `next` says nothing is pending.

## Final report

A short table: task, kind, lines saved, new glossary terms, anything you were unsure about
(name choices, ambiguous gender/number of "you", lines you kept with `=`).
