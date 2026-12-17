# Handoffs

A handoff is the written task an implementing agent receives. One file per task, `H<number>_<name>.md`:
why, which files, the design down to signatures, the edge cases, the tests with their expected results, and
what to report back. The orchestrator writes it, the agent implements it, the orchestrator runs the tests
and reads the diff. `ROADMAP.md` lists which handoff belongs to which piece of work.

## Rules for every handoff

You are writing code for Localie (`P:\Projects\Localie`), a Python 3.11+ tool that extracts game text, has it
translated, and writes it back into the game's own files. Read `CLAUDE.md` in the project root first.

- **You cannot run commands.** This session has no shell: never call a command, terminal or shell tool, not
  even to list files or run tests (the whole run is killed if you do). Use only your file viewing, search and
  editing tools. The orchestrator runs the tests afterwards, so check your code by reading it against the
  handoff's expected results.
- Touch ONLY the files the handoff lists under "Files". If you find that another file must change, do not
  change it: say so in your report, with the exact lines.
- Standard library only unless the handoff names a package.
- Match the existing code: a module docstring in plain words, `from __future__ import annotations`, type hints,
  lines up to 120 columns, small functions, no dead code, no `print()`.
- Keep existing behaviour for everything the handoff does not mention. Existing tests must still pass.
- Create and edit files with your file-editing tools (never heredocs: they turn `\r`/`\n` escapes in code into
  real line breaks).
- Tests are pytest functions with fixtures built inside the test (no real game files, no network). Every test
  the handoff lists must exist, with the expected result it states.
- If something is impossible or ambiguous, take the conservative reading, finish the rest, and say so.
- **Report** (short, at the end): files written or changed; for each test, what it checks; anything you could
  not do; any doubt about the design.
