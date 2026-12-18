"""Baldur's Gate 3 adapter: Localization/<Language>.pak <-> translation units."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

from ...core.markup import ERROR, WARNING, issue
from .game import (BACKUP_SUFFIX, character_names, default_work_dir, detect_game_dirs, game_paths,  # noqa: F401
                   iter_dialogs, player_ids)
from .loca import LocaEntry, read_loca, to_xml, write_loca
from .pak import PakReader, write_pak

GAME_ID = "bg3"
GAME_NAME = "Baldur's Gate 3"
SOURCE_HINT = r"<BG3 install>\Data\Localization\English.pak"

# Markup that must survive translation untouched. The words *between* an
# <LSTag ...> and </LSTag> are translated; the tag itself (with its Tooltip id) is not.
PROTECTED = re.compile(
    r"<LSTag\b[^>]*>|</LSTag>|</?(?:i|b|hl|B|I)>|<[Bb][Rr]\s*/?>|\[\d+\]"
    r"|\[[A-Za-z][A-Za-z0-9]*_[\w-]+\]"   # game variables / input icons: [GEN_PlayerName_<uuid>], [IE_CameraCenter]
    r"|\[(?:\d+_)?[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\]"  # values filled in by the game: [<uuid>] gold
)
# How the protected markup is explained to translators (used in prompts and briefs).
MARKUP_HELP = (
    "Keep every tag and placeholder exactly as written: <LSTag …> and </LSTag> (translate only the words "
    "between them and decline them to fit the sentence), <i> </i> <b> </b> <br>, number slots like [1], and "
    "game variables in square brackets like [GEN_PlayerName_…], [IE_CameraCenter] or a bare id such as "
    "[463b0f43-5410-412d-aba3-875cf81c38ca] (the game puts a value there, e.g. an amount of gold). Skill-check labels "
    "like [PERSUASION] are ordinary words and are translated."
)
OPENERS = {"<i>": "i", "<b>": "b", "<hl>": "hl", "<I>": "i", "<B>": "b"}
CLOSERS = {"</i>": "i", "</b>": "b", "</hl>": "hl", "</I>": "i", "</B>": "b"}
HIGHLIGHT = PROTECTED.pattern
NOTE_LABEL = "stage note"
PROMPT_NOTE_LABEL = "stage note"

KIND_NOTES = {
    "name": "Item, spell, location and UI names. Short, idiomatic, consistent with the glossary. "
            "Capitalise like a title only where the target language does so; no final full stop.",
    "rules": "Game-mechanics text. Precise and consistent wording; every <LSTag> term is a game "
             "keyword — translate the words inside the tag using the glossary, declined to fit the sentence. "
             "[1], [2] are numbers/values filled in by the game: keep them exactly.",
    "description": "Item lore, journal and codex text. Written register, consistent tense.",
    "dialogue": "Spoken lines. Natural spoken language for the speaker's personality; keep the "
                "address form (singular/plural, familiar/formal) consistent between the same characters.",
    "narration": "The narrator (the Dungeon Master voice) speaking to the player in the second person, "
                 "wrapped in *asterisks*. Keep the asterisks and the narrator's literary tone.",
    "book": "Whole in-game texts (books, letters, notes). Keep <br> line breaks where they are; keep the "
            "author's voice and the document's register.",
}

PROMPT_EXTRAS = {
    "brief_markup": (
        "Keep markup exactly: `<LSTag …>` … `</LSTag>` (translate only the words between them and decline "
        "them to fit the sentence), `<i>` `</i>` `<b>` `</b>` `<br>` and `[1]`-style placeholders."
    ),
    "brief_format_extra": (
        "- When a line must change for a **female player character** (adjectives/participles about the "
        "player), first try a wording that works for any gender. If impossible, write the masculine form "
        "on `N|` and add the feminine form on a line `N.f| …` directly below it.\n"
    ),
    "translate_format_extra": (
        "- When a line must change for a female player character (adjectives/participles about the player), "
        "first try a wording that works for any gender. Only if impossible, give the masculine on `N|` and add "
        "the feminine on a line `N.f| …` right after it.\n"
    ),
    "glossary_mechanics": "D&D/game mechanics",
    "glossary_rules": "D&D/game rules",
}

_LSTAG = re.compile(r"<LSTag\b([^>]*)>(.*?)</LSTag>")
_LSTAG_ATTR = re.compile(r'(\w+)="([^"]*)"')
_LSTAG_TYPES = {"Spell": "spell", "Status": "mechanic", "Passive": "mechanic"}


def balanced(toks: list[str]) -> bool:
    """Stack-check BG3 emphasis tags and <LSTag> pairs."""
    stack = []
    for t in toks:
        if t.startswith("<LSTag") and not t.endswith("/>"):
            stack.append("LSTag")
        elif t == "</LSTag>":
            if not stack or stack.pop() != "LSTag":
                return False
        elif t in OPENERS:
            stack.append(OPENERS[t])
        elif t in CLOSERS:
            if not stack or stack.pop() != CLOSERS[t]:
                return False
    return not stack


def validate_extra(source: str, target: str) -> list[dict]:
    """BG3-specific checks: non-empty <LSTag> elements and *narration* asterisks."""
    out: list[dict] = []
    for inner in re.findall(r"<LSTag\b[^>]*[^/]>(.*?)</LSTag>", target or ""):
        if not inner.strip():
            out.append(issue(ERROR, "markup", "an <LSTag> has no words inside it"))
            break
    s, t = (source or "").strip(), (target or "").strip()
    if s.startswith("*") and s.endswith("*") and not (t.startswith("*") and t.endswith("*")):
        out.append(issue(WARNING, "asterisks", "source is *narration* wrapped in asterisks; keep them"))
    return out


def glossary_keywords(source: str) -> list[tuple[str, str, str]]:
    """Game keywords marked with <LSTag> tooltips: ``[(keyword_id, words, term_type), ...]``."""
    if "<LSTag" not in (source or ""):
        return []
    out: list[tuple[str, str, str]] = []
    for attrs, inner in _LSTAG.findall(source):
        words = PROTECTED.sub(" ", inner).strip()
        a = dict(_LSTAG_ATTR.findall(attrs))
        tid = (a.get("Tooltip") or a.get("Tootip") or a.get("Type") or words).strip()
        ttype = _LSTAG_TYPES.get(a.get("Type", ""), "mechanic")
        out.append((tid, words, ttype))
    return out

# In-world words the game writes in lowercase like ordinary nouns, so frequency statistics alone
# would miss them. They are proposed as glossary candidates only if they occur in the text.
GLOSSARY_SEEDS = {
    **dict.fromkeys(["human", "elf", "high elf", "wood elf", "drow", "half-elf", "half-orc", "halfling", "dwarf",
                     "duergar", "gnome", "deep gnome", "tiefling", "githyanki", "githzerai", "gith", "dragonborn"], "creature"),
    **dict.fromkeys(["barbarian", "bard", "cleric", "druid", "fighter", "monk", "paladin", "ranger", "rogue",
                     "sorcerer", "warlock", "wizard"], "other"),
    **dict.fromkeys(["tadpole", "illithid", "mind flayer", "nautiloid", "ceremorphosis", "elder brain",
                     "intellect devourer", "goblin", "gnoll", "ogre", "owlbear", "harpy", "hag", "imp", "devil",
                     "demon", "cambion", "lich", "vampire spawn", "undead", "ghoul", "myconid", "kuo-toa",
                     "hook horror", "mephit", "spectator", "beholder", "shadow curse", "cultist",
                     "githyanki egg"], "creature"),
    **dict.fromkeys(["cantrip", "spell slot", "concentration", "ritual", "inspiration", "short rest", "long rest",
                     "camp supplies", "hit dice", "bonus action", "reaction", "saving throw", "skill check",
                     "ability check", "proficiency", "expertise", "sneak attack", "wild shape", "ki point",
                     "sorcery point", "channel divinity", "lay on hands", "rage", "action surge"], "mechanic"),
    **dict.fromkeys(["gold", "scroll", "potion", "elixir", "camp", "waypoint"], "item"),
}

_MAIN_LOCA = re.compile(r"^Localization/[^/]+/[^/]+\.loca$", re.I)
_DEV = re.compile(
    r"^\s*\|.*\|\s*(<br>)?\s*$"                      # | MoveTo Combat <br>NarrativeArch_Start v5 |
    r"|^%%%"                                         # %%% Empty
    r"|^\s*(\[[A-Z_ ]+\])+\s*$"                      # [DRUID][RANGER]
    r"|(<br>|\s)\s*\(?(v|var|ver)\s?\d+\)?\s*$"      # Effort v8 / Laughter<br>v2 / Hurt<br>var2
    r"|<br>\s*\(\w*Speed\)\s*$"                      # Cupio, Virtus<br>(VeryFastSpeed)
    r"|^(CombatVocals|VO_|TODO|PLACEHOLDER|AiHint)",
    re.I,
)
# Checked on the visible text only (tags and [variables] removed):
_IDENT = re.compile(r"\b[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+\b"  # Weight_Small, ARCHDRUID_KAGHA, ACT1_GOB_Festivities
                    r"|^\s*[A-Z]{10,}\s*$")                    # IGNOREVANDALISE
# Short labels without sentence punctuation that contain code-style words: "PanelSelect Open Inventory".
_DEV_SHORT = re.compile(r"\b[A-Z][a-z]+[A-Z][a-z]+\w*\b|\b[A-Za-z]+\d+\b")
_FIRST_SECOND_PERSON = re.compile(r"\b(I|I'm|I'll|I've|I'd|me|my|mine|we|we're|us|our|you|you're|your|yours)\b", re.I)


def main_loca_name(reader: PakReader) -> str:
    candidates = [e for e in reader.entries if _MAIN_LOCA.match(e.name) and "_to_" not in e.name.lower()]
    if not candidates:
        raise ValueError(f"{reader.path.name} has no Localization/<Language>/<language>.loca")
    return max(candidates, key=lambda e: e.size).name


def extract(path: str | Path) -> list[LocaEntry]:
    """Strings from a .pak, a .loca, or an LSLib .xml export."""
    path = Path(path)
    with open(path, "rb") as f:  # by content, so backups (*.localie-original) and temp files work too
        magic = f.read(5)
    if magic[:4] == b"LSPK":
        reader = PakReader(path)
        return read_loca(reader.read(main_loca_name(reader)))
    if magic[:4] == b"LOCA":
        return read_loca(path.read_bytes())
    if magic.lstrip(b"\xef\xbb\xbf").startswith(b"<?xml") or path.suffix.lower() == ".xml":
        root = ET.parse(path).getroot()
        return [LocaEntry(c.get("contentuid"), int(c.get("version") or 1), c.text or "")
                for c in root.iter("content")]
    raise ValueError(f"unsupported source file: {path.name} (expected .pak, .loca or .xml)")


def build(source_path: str | Path, out_path: str | Path, texts: dict[str, str], fast: bool = False) -> dict:
    """Write a copy of the source pak whose main .loca uses ``texts`` (uid -> text).

    Handles, versions and entry order are kept exactly as in the source; strings
    missing from ``texts`` keep their source text. Other files are copied as-is.
    ``fast`` uses quicker, slightly weaker compression (for frequent automatic exports).
    """
    reader = PakReader(source_path)
    main = main_loca_name(reader)
    entries = read_loca(reader.read(main))
    replaced = 0
    for e in entries:
        new = texts.get(e.uid)
        if new is not None:
            e.text = new
            replaced += 1
    files = [(name, write_loca(entries) if name == main else reader.read(name)) for name in reader.names()]
    write_pak(out_path, files, priority=reader.priority, fast=fast, flags=reader.flags)
    return {"entries": len(entries), "replaced": replaced, "main": main, "files": len(files)}


def verify_build(out_path: str | Path) -> dict:
    """Cross-check a built .pak with LSLib when available."""
    from . import lslib
    if not lslib.available():
        return {}
    try:
        return {"lslib_files": len(lslib.list_package(out_path))}
    except Exception as exc:  # LSLib is a cross-check only
        return {"lslib_error": str(exc)[:300]}


def install_target(game_dir: Path, file_name: str) -> Path:
    """Where a built localization pak goes inside a BG3 install."""
    return Path(game_dir) / "Data" / "Localization" / file_name


def export_xml(entries: list[LocaEntry], out_path: str | Path) -> None:
    Path(out_path).write_text(to_xml(entries), encoding="utf-8")


def classify(text: str) -> str:
    """Rough string type, used for batching and style hints."""
    t = text.strip()
    if not t:
        return "empty"
    plain = PROTECTED.sub(" ", t)
    if not re.search(r"[^\W\d_]", plain):
        return "empty"
    visible = PROTECTED.sub("", t)
    if _DEV.search(t) or _IDENT.search(visible):
        return "dev"
    label_words = re.findall(r"[^\W\d_][\w'’]*", visible)
    if (len(label_words) <= 8 and not re.search(r"[.!?…]", visible) and _DEV_SHORT.search(visible)
            and all(w[0].isupper() for w in label_words)):
        return "dev"
    if len(t) > 500 or t.count("<br>") >= 2:
        return "book"
    if t.startswith("*") and t.rstrip(".!?\"'").endswith("*"):
        return "narration"
    if "<LSTag" in t or re.search(r"\[\d+\]", t):
        return "rules"
    words = plain.split()
    if len(words) <= 6 and not re.search(r"[.!?…:]$", t.rstrip("\"' ")):
        return "name"
    if _FIRST_SECOND_PERSON.search(plain) or re.search(r"[!?]", plain) or t.startswith(("\"", "'", "-", "—")):
        return "dialogue"
    return "description"
