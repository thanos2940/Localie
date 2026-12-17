"""The two guides every batch prompt starts with, written once by the model for a new project.

``context_guide.md`` says what the game is: setting, tone, who the characters are and how they speak. A
project made from a game folder starts with an empty template; here the model fills it in from a varied
sample of the game's own text (and what it knows of the game, if it recognises the title).
``style_rules.md`` says how to write the target language in a game. Localie ships rules for some
languages; for the others the model writes them, following the same outline.

Both are plain files the user can edit afterwards; nothing here overwrites a guide a person wrote.
"""
from __future__ import annotations

import re

from ..paths import DEFAULTS_DIR
from .project import Project

LABEL = {"context": "context guide", "style": "style rules"}
FILES = {"context": "context_guide.md", "style": "style_rules.md"}
TEMPLATE_MARK = "_Describe the game"                 # adapters/generic.context_guide's placeholder text
DEFAULT_STYLE_MARK = "localie:default-style"
MIN_CHARS = 200
_SAMPLE = (("dialogue", 60, 220), ("narration", 12, 300), ("description", 36, 260), ("rules", 14, 220), ("name", 50, 60),
           ("book", 4, 700))


def missing(project: Project) -> list[str]:
    """Which guides the model should write: ``context`` and/or ``style``."""
    out = []
    context = project.read_text(FILES["context"]).strip()
    if not context or TEMPLATE_MARK in context:
        out.append("context")
    style = project.read_text(FILES["style"]).strip()
    if not style or DEFAULT_STYLE_MARK in style:
        out.append("style")
    return out


def sample(project: Project) -> list[str]:
    """A varied sample of the source text: some of every kind, spread over the whole game, longest first."""
    lines: list[str] = []
    for kind, count, width in _SAMPLE:
        rows = project.conn.execute(
            "SELECT source, speaker FROM units WHERE kind=? AND length(source) > 3 "
            "ORDER BY (id * 7919) % 104729 LIMIT ?", (kind, count * 4)).fetchall()
        seen: set[str] = set()
        picked = []
        for r in sorted(rows, key=lambda r: -len(r["source"])):
            text = re.sub(r"\s+", " ", r["source"]).strip()
            if text.lower() not in seen:
                seen.add(text.lower())
                picked.append((r["speaker"] or "", text[:width]))
            if len(picked) >= count:
                break
        if picked:
            lines.append(f"### {kind}")
            lines += [f"- {speaker + ': ' if speaker else ''}{text}" for speaker, text in picked]
    return lines


def prompt(project: Project, what: str) -> str:
    c = project.config
    src, lang = c.get("source_lang", "English"), c["target_lang"]
    game = project.adapter.GAME_NAME
    if what == "context":
        total = project.conn.execute("SELECT COUNT(*) FROM units").fetchone()[0]
        return (
            f"You are preparing the translation of the video game \"{game}\" from {src} into {lang}. Below is a sample "
            f"of its text ({total:,} strings in all). Write the context guide that every translator of this game will "
            "read before each batch.\n\n"
            "Do not use tools and do not open or write files. Answer with the guide only, in English, as Markdown, "
            "350 words at most, with exactly these sections:\n"
            "## Setting and tone\nGenre, world, era, mood; who the player is; how the game speaks to the player "
            "(narrator, UI voice).\n"
            "## Characters\nThe characters that appear in the sample: who they are, their gender when the text shows it, "
            "how each one speaks (formal, rough, childish, archaic…), who is familiar or polite with whom.\n"
            "## Terminology\nRecurring game terms and names a translator must keep consistent, and what each one is.\n"
            "## Keep as written\nOnly things that must stay exactly as they are: codes, file or key names, brand names, "
            "words of an invented language. Do not list characters' or places' names here (the style rules and the "
            "glossary decide how names are written) and do not propose translations of terms.\n\n"
            "Use what you know about this game only if you are sure it is this game; otherwise rely on the sample alone. "
            "State only what the sample or that knowledge supports: leave a section short rather than guess.\n\n"
            "## Sample of the game's text\n" + "\n".join(sample(project)) + "\n")
    outline = (DEFAULTS_DIR / "style_default.md").read_text(encoding="utf-8") if (DEFAULTS_DIR / "style_default.md").is_file() else ""
    outline = "\n".join(line for line in outline.splitlines() if not line.startswith("<!--"))
    return (
        f"You are a senior game localizer and editor for {lang}. Write the style rules that translators will follow when "
        f"translating video games from {src} into {lang}.\n\n"
        "Do not use tools and do not open or write files. Answer with the rules only, in English, as a Markdown list of "
        "10 to 14 bullet points, each starting with a bold topic, 450 words at most.\n\n"
        f"The general rules below are the outline. Rewrite each one for {lang}: name the real choices of the language "
        "(which form of address menus use; how the familiar and polite second person work; grammatical gender and how "
        "to stay neutral about the player; cases or agreement that glossary terms must follow; the correct quotation "
        "marks, question and exclamation marks, decimal separator and spacing; capitalisation of titles; how foreign "
        f"names are written), give two or three short examples of typical {src} expressions with their natural {lang} "
        f"rendering, and add what is specific to {lang} (script, diacritics, common calques to avoid). Leave out a "
        "rule that does not apply.\n\n## General rules\n" + outline + "\n")


def clean(text: str) -> str:
    """The model's answer as the file's content: no code fence, no preamble before the first heading or bullet."""
    t = (text or "").strip()
    fence = re.match(r"^```[a-zA-Z]*\n(.*?)\n```\s*$", t, re.S)
    if fence:
        t = fence.group(1).strip()
    m = re.search(r"^(#{1,3} |[-*] )", t, re.M)
    return t[m.start():].strip() if m else t


def save(project: Project, what: str, text: str) -> bool:
    """Write the guide if the answer looks like one. Returns whether it was written."""
    body = clean(text)
    if len(body) < MIN_CHARS or what not in missing(project):
        return False
    (project.folder / FILES[what]).write_text(body + "\n", encoding="utf-8")
    project.set_guide_status(what, "customized")
    return True
