"""Baldur's Gate 3 game files: where they are, and the conversation context inside them.

Everything is read in place from the game's own paks — nothing big is copied. Dialogs come
from Gustav.pak/Shared.pak as .lsj (JSON) files; speaker names come from the characters'
_merged.lsf files, converted with LSLib in a small work folder on the game's disk.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import string
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from ...paths import LSLIB_DIVINE
from .pak import PakReader

BACKUP_SUFFIX = ".localie-original"
GAME_FOLDER_NAMES = ("Baldurs Gate 3", "Baldur's Gate 3")
DIALOG_FILE = re.compile(r"^Mods/[^/]+/Story/Dialogs/(.+)\.lsj$")
CHARACTERS_FILE = re.compile(r"Characters/_merged\.lsf$")
NARRATOR = -666
CONTEXT_KEYS = ("NodeContext", "CinematicNodeContext", "InternalNodeContext")


# ---- locations -------------------------------------------------------------------------------
def game_paths(game_dir: str | Path) -> dict:
    data = Path(game_dir) / "Data"
    return {"data": data, "source": data / "Localization" / "English.pak",
            "context": [data / "Gustav.pak", data / "Shared.pak"]}


def is_game_dir(path: Path) -> bool:
    return (path / "Data" / "Localization").is_dir() and (path / "Data" / "Gustav.pak").is_file()


def detect_game_dirs() -> list[str]:
    """Common Steam/GOG/standalone locations on every drive, plus Steam's library list."""
    candidates: list[Path] = []
    for vdf in (Path(r"C:\Program Files (x86)\Steam\steamapps\libraryfolders.vdf"),
                Path(r"C:\Program Files\Steam\steamapps\libraryfolders.vdf")):
        if vdf.is_file():
            for lib in re.findall(r'"path"\s+"([^"]+)"', vdf.read_text(encoding="utf-8", errors="ignore")):
                candidates += [Path(lib.replace("\\\\", "\\")) / "steamapps" / "common" / n for n in GAME_FOLDER_NAMES]
    for letter in string.ascii_uppercase:
        root = Path(f"{letter}:\\")
        if not os.path.exists(root):
            continue
        for base in ("", "Games", "GOG Games", "SteamLibrary\\steamapps\\common", "Program Files (x86)\\Steam\\steamapps\\common",
                     "Program Files\\Steam\\steamapps\\common", "Program Files (x86)", "Program Files", "Epic Games"):
            candidates += [root / base / n for n in GAME_FOLDER_NAMES]
    seen, out = set(), []
    for c in candidates:
        key = str(c).lower()
        if key not in seen and is_game_dir(c):
            seen.add(key)
            out.append(str(c))
    return out


def default_work_dir(game_dir: str | Path) -> Path:
    """Scratch space on the game's disk (LSLib conversions, temporary files)."""
    return Path(game_dir).parent / "Localie-work"


# ---- conversations ---------------------------------------------------------------------------
@dataclass
class DialogLine:
    handle: str
    order: int
    constructor: str
    speaker_index: int
    speaker_ids: list[str]
    note: str


@dataclass
class Dialog:
    group: str
    path: str
    synopsis: str = ""
    trigger: str = ""
    category: str = ""
    lines: list[DialogLine] = field(default_factory=list)


def _v(obj, default=None):
    return obj.get("value", default) if isinstance(obj, dict) else default


def dialog_files(paks: list[str | Path]) -> Iterator[tuple[PakReader, str]]:
    """Every dialog .lsj in the given paks; a later pak with a higher priority overrides an earlier one."""
    chosen: dict[str, tuple[int, PakReader]] = {}
    for pak in paks:
        if not Path(pak).is_file():
            continue
        reader = PakReader(pak)
        for e in reader.entries:
            if DIALOG_FILE.match(e.name):
                prev = chosen.get(e.name)
                if prev is None or reader.priority >= prev[0]:
                    chosen[e.name] = (reader.priority, reader)
    for name, (_, reader) in sorted(chosen.items()):
        yield reader, name


def parse_dialog(name: str, data: bytes) -> Dialog | None:
    try:
        doc = json.loads(data)
        regions = doc["save"]["regions"]
        dlg = regions["dialog"]
    except (ValueError, KeyError, TypeError):
        return None
    editor = regions.get("editorData") or {}
    group = DIALOG_FILE.match(name).group(1)
    out = Dialog(group=group, path=name, synopsis=_v(editor.get("synopsis"), "") or "",
                 trigger=_v(editor.get("HowToTrigger"), "") or "", category=_v(dlg.get("category"), "") or "")
    speakers: dict[int, list[str]] = {}
    for block in dlg.get("speakerlist") or []:
        for sp in block.get("speaker") or []:
            try:
                speakers[int(_v(sp.get("index"), "-1"))] = [s for s in (_v(sp.get("list"), "") or "").split(";") if s]
            except ValueError:
                continue
    node_blocks = dlg.get("nodes") or []
    nodes: dict[str, dict] = {}
    roots: list[str] = []
    for block in node_blocks:
        for n in block.get("node") or []:
            uid = _v(n.get("UUID"))
            if uid:
                nodes[uid] = n
        for r in block.get("RootNodes") or []:
            if _v(r.get("RootNodes")):
                roots.append(_v(r.get("RootNodes")))
    # depth-first from the roots, in the order the writers arranged the branches
    order: list[str] = []
    seen: set[str] = set()
    stack = list(reversed(roots))
    while stack:
        uid = stack.pop()
        if uid in seen or uid not in nodes:
            continue
        seen.add(uid)
        order.append(uid)
        kids = []
        for c in nodes[uid].get("children") or []:
            for child in c.get("child") or []:
                if _v(child.get("UUID")):
                    kids.append(_v(child.get("UUID")))
        stack.extend(reversed(kids))
    order += [u for u in nodes if u not in seen]
    for idx, uid in enumerate(order):
        n = nodes[uid]
        note = ""
        for ed in n.get("editorData") or []:
            for kv in ed.get("data") or []:
                if _v(kv.get("key")) in CONTEXT_KEYS and (_v(kv.get("val")) or "").strip():
                    note = _v(kv.get("val")).strip()
                    break
        try:
            spk = int(_v(n.get("speaker"), -1))
        except (TypeError, ValueError):
            spk = -1
        for tagged in n.get("TaggedTexts") or []:
            for tt in tagged.get("TaggedText") or []:
                for texts in tt.get("TagTexts") or []:
                    for t in texts.get("TagText") or []:
                        handle = (t.get("TagText") or {}).get("handle")
                        if handle:
                            out.lines.append(DialogLine(handle, idx, _v(n.get("constructor"), "") or "", spk,
                                                        speakers.get(spk, []), note))
    return out


def iter_dialogs(paks: list[str | Path], progress: Callable[[str], None] = lambda m: None) -> Iterator[Dialog]:
    files = list(dialog_files(paks))
    for i, (reader, name) in enumerate(files):
        if i % 500 == 0:
            progress(f"Reading conversations… {i:,} / {len(files):,}")
        d = parse_dialog(name, reader.read(name))
        if d and d.lines:
            yield d


# ---- speaker names --------------------------------------------------------------------------
ROOT_TEMPLATES_FILE = re.compile(r"/RootTemplates/_merged\.lsf$")


def character_names(paks: list[str | Path], work_dir: str | Path, text_of: Callable[[str], str | None],
                    progress: Callable[[str], None] = lambda m: None) -> dict[str, str]:
    """Character id -> display name. Placed characters (Characters/_merged.lsf) name themselves or
    point to a root template (RootTemplates/_merged.lsf) that does; both are converted with LSLib."""
    work = Path(work_dir) / "characters"
    if work.exists():
        shutil.rmtree(work)
    (work / "lsf").mkdir(parents=True)
    placed: dict[str, dict] = {}
    templates: dict[str, str] = {}
    try:
        count = 0
        for pak in paks:
            if not Path(pak).is_file():
                continue
            reader = PakReader(pak)
            for e in reader.entries:
                kind = "char" if CHARACTERS_FILE.search(e.name) else "tmpl" if ROOT_TEMPLATES_FILE.search(e.name) else None
                if kind:
                    count += 1
                    (work / "lsf" / f"{kind}{count:04d}.lsf").write_bytes(reader.read(e.name))
        if not count or not LSLIB_DIVINE.is_file():
            return {}
        progress(f"Converting {count} character and template files with LSLib…")
        proc = subprocess.run(
            [str(LSLIB_DIVINE), "-g", "bg3", "-a", "convert-resources", "-s", str(work / "lsf"),
             "-d", str(work / "lsx"), "-i", "lsf", "-o", "lsx"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-2000:]
            msg = f"LSLib failed with exit code {proc.returncode}"
            if detail:
                msg = f"{msg}: {detail}"
            raise RuntimeError(msg)
        for f in sorted((work / "lsx").glob("*.lsx")):
            progress(f"Reading {f.name}…")
            for attrs in _game_objects(f):
                key = attrs.get("MapKey")
                if not key:
                    continue
                label = text_of(attrs["DisplayName"]) if attrs.get("DisplayName") else None
                if f.name.startswith("tmpl"):
                    if label and key not in templates:
                        templates[key] = label
                elif key not in placed:
                    placed[key] = {"label": label, "template": attrs.get("TemplateName"), "name": attrs.get("Name", "")}
    finally:
        shutil.rmtree(work, ignore_errors=True)
    names = {}
    for key, p in placed.items():
        names[key] = p["label"] or templates.get(p["template"] or "") or _readable(p["name"])
    return {k: v for k, v in names.items() if v}


def _game_objects(path: Path) -> Iterator[dict]:
    """Attributes of each GameObjects node, streamed (template files are large)."""
    try:
        for _, node in ET.iterparse(path, events=("end",)):
            if node.tag == "node" and node.get("id") == "GameObjects":
                yield {a.get("id"): (a.get("value") or a.get("handle") or "") for a in node.findall("attribute")}
                node.clear()
    except ET.ParseError:
        return


def _readable(internal: str) -> str:
    """'S_GLO_RefugeeCamp_FlamingFist_001' -> 'Refugee Camp Flaming Fist'."""
    parts = [p for p in internal.split("_") if p and not p.isdigit() and not (p.isupper() and len(p) <= 4)
             and p not in ("S", "Player")]
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", " ".join(parts)).strip()


def player_ids(dialogs: list[Dialog]) -> set[str]:
    """The id(s) the game uses for the player character: the speaker of most player choices."""
    from collections import Counter
    q = Counter(l.speaker_ids[0] for d in dialogs for l in d.lines if l.constructor == "TagQuestion" and l.speaker_ids)
    if not q:
        return set()
    top, n = q.most_common(1)[0]
    return {top} if n >= 0.5 * sum(q.values()) else set()
