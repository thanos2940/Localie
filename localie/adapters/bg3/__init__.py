"""Baldur's Gate 3 adapter: Localization/<Language>.pak <-> translation units."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

from ...core.atomic import atomic_write_bytes
from ...core.pathguard import resolve_contained_relative
from .game import (BACKUP_SUFFIX, character_names, default_work_dir, detect_game_dirs, game_paths,  # noqa: F401
                   iter_dialogs, player_ids)
from .loca import LocaEntry, LocaError, read_loca, to_xml, write_loca
from .pak import PakEntry, PakReader, RawPakEntry, write_pak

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
CLOSERS = {"</i>": "i", "</b>": "b", "</hl>": "hl", "</I>": "i", "</B>": "b", "</LSTag>": "LSTag"}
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


def _main_loca_entry(reader: PakReader) -> PakEntry:
    candidates = [e for e in reader.entries if _MAIN_LOCA.match(e.name) and "_to_" not in e.name.lower()]
    if not candidates:
        raise ValueError(f"{reader.path.name} has no Localization/<Language>/<language>.loca")
    return max(candidates, key=lambda e: e.size)


def main_loca_name(reader: PakReader) -> str:
    return _main_loca_entry(reader).name


def _source_kind(path: Path) -> str:
    with open(path, "rb") as f:  # by content, so backups (*.localie-original) and temp files work too
        magic = f.read(8)
    if magic[:4] == b"LSPK":
        return "pak"
    if magic[:4] == b"LOCA":
        return "loca"
    if magic.lstrip(b"\xef\xbb\xbf").startswith(b"<?xml") or path.suffix.lower() == ".xml":
        return "xml"
    raise ValueError(f"unsupported source file: {path.name} (expected .pak, .loca or .xml)")


def _read_xml(path: Path) -> list[LocaEntry]:
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise LocaError(f"{path.name}: malformed XML: {exc}") from exc
    entries: list[LocaEntry] = []
    for i, c in enumerate(root.iter("content")):
        uid = c.get("contentuid")
        if not uid or not uid.strip():
            raise LocaError(f"{path.name}: <content> element at index {i} is missing a valid contentuid")
        raw_version = c.get("version")
        if raw_version is None or raw_version == "":
            version = 1
        else:
            try:
                version = int(raw_version)
            except ValueError as exc:
                raise LocaError(f"{path.name}: invalid version {raw_version!r} for {uid}") from exc
            if not (0 <= version <= 0xFFFF):
                raise LocaError(f"{path.name}: version out of range for {uid}: {version}")
        entries.append(LocaEntry(uid, version, c.text or ""))
    return entries


def _apply_texts(entries: list[LocaEntry], texts: dict[str, str]) -> int:
    replaced = 0
    for e in entries:
        new = texts.get(e.uid)
        if new is not None:
            e.text = new
            replaced += 1
    return replaced


def _write_atomic(out_path: Path, data: bytes) -> None:
    atomic_write_bytes(out_path, data)


def extract(path: str | Path) -> list[LocaEntry]:
    """Strings from a .pak, a .loca, or an LSLib .xml export."""
    path = Path(path)
    kind = _source_kind(path)
    if kind == "pak":
        reader = PakReader(path)
        return read_loca(reader.read_entry(_main_loca_entry(reader)))
    if kind == "loca":
        return read_loca(path.read_bytes())
    return _read_xml(path)


def build(source_path: str | Path, out_path: str | Path, texts: dict[str, str], fast: bool = False) -> dict:
    """Write a translated copy of a .pak, .loca, or .xml source using ``texts`` (uid -> text).

    Handles, versions and entry order are kept exactly as in the source; strings
    missing from ``texts`` keep their source text. For .pak sources, other files are copied as-is.
    ``fast`` uses quicker, slightly weaker compression (for frequent automatic exports).
    """
    source_path = Path(source_path)
    out_path = Path(out_path)
    kind = _source_kind(source_path)
    if kind == "pak":
        reader = PakReader(source_path)
        main_entry = _main_loca_entry(reader)
        entries = read_loca(reader.read_entry(main_entry))
        replaced = _apply_texts(entries, texts)
        rebuilt_loca = write_loca(entries)
        files: list[tuple[str, bytes] | RawPakEntry] = [
            (main_entry.name, rebuilt_loca)
            if e is main_entry
            else RawPakEntry(name=e.name, data=reader.read_raw(e), flags=e.flags, size=e.size)
            for e in reader.entries
        ]
        write_pak(out_path, files, priority=reader.priority, fast=fast, flags=reader.flags)
        return {"entries": len(entries), "replaced": replaced, "main": main_entry.name, "files": len(files)}
    if kind == "loca":
        entries = read_loca(source_path.read_bytes())
        replaced = _apply_texts(entries, texts)
        _write_atomic(out_path, write_loca(entries))
        return {"entries": len(entries), "replaced": replaced, "main": source_path.name, "files": 1}
    entries = _read_xml(source_path)
    replaced = _apply_texts(entries, texts)
    _write_atomic(out_path, to_xml(entries).encode("utf-8"))
    return {"entries": len(entries), "replaced": replaced, "main": source_path.name, "files": 1}


def verify_build(out_path: str | Path) -> dict:
    """Cross-check a built .pak with LSLib when available."""
    from . import lslib
    if not lslib.available():
        return {}
    try:
        with open(out_path, "rb") as f:
            if f.read(4) != b"LSPK":
                return {}
    except OSError:
        return {}
    try:
        return {"lslib_files": len(lslib.list_package(out_path))}
    except Exception as exc:  # LSLib is a cross-check only
        return {"lslib_error": str(exc)[:300]}


def install_target(game_dir: Path, file_name: str) -> Path:
    """Where a built localization pak goes inside a BG3 install."""
    loc_dir = resolve_contained_relative(
        Path(game_dir),
        "Data/Localization",
        label="localization directory",
    )
    target = resolve_contained_relative(loc_dir, file_name, label="install target")
    if (loc_dir / file_name.replace("\\", "/")).is_symlink():
        raise ValueError(f"install target must not be a symlink: {file_name!r}")
    return target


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
