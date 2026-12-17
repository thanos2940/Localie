"""File formats games keep their text in. Each format reads entries (key, text, context) from a file's
bytes and writes translations back into the same bytes, changing nothing else."""
from __future__ import annotations

import re

from .base import Entry, Format, FormatError  # noqa: F401
from .bethesda import BethesdaStringsFormat
from .csvtable import CsvFormat
from .gettext import MoFormat, PoFormat
from .inifile import IniFormat
from .jsonfile import JsonFormat
from .locres import LocresFormat
from .paradox import ParadoxFormat
from .renpy import RenpyFormat
from .rpgmaker import RpgMakerFormat
from .subtitles import SubtitleFormat
from .twloc import TotalWarLocFormat
from .uedatatable import UnrealDataTableFormat
from .uetext import UnrealAssetTextFormat
from .unitytext import UnityTextFormat
from .vdf import VdfFormat
from .xmltable import XmlTableFormat
from .yamlfile import YamlFormat

# most specific first: when two formats score the same, the earlier one wins
FORMATS: dict[str, Format] = {f.id: f for f in (
    UnityTextFormat(), UnrealAssetTextFormat(), UnrealDataTableFormat(), LocresFormat(), TotalWarLocFormat(),
    BethesdaStringsFormat(), MoFormat(), RpgMakerFormat(), ParadoxFormat(),
    VdfFormat(), SubtitleFormat(), RenpyFormat(), PoFormat(), XmlTableFormat(), CsvFormat(), IniFormat(), YamlFormat(),
    JsonFormat(),
)}


def get(format_id: str) -> Format:
    try:
        return FORMATS[format_id]
    except KeyError:
        raise ValueError(f"unknown file format: {format_id}") from None


def candidates(name: str, head: bytes) -> list[tuple[float, Format]]:
    """Formats that might read this file, best first."""
    out = []
    for i, f in enumerate(FORMATS.values()):
        try:
            score = f.sniff(name, head)
        except Exception:
            score = 0.0
        if score > 0:
            out.append((score, -i, f))
    out.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [(s, f) for s, _, f in out]


def best(name: str, head: bytes, min_score: float = 0.3) -> Format | None:
    found = candidates(name, head)
    return found[0][1] if found and found[0][0] >= min_score else None


def protected_pattern(format_ids) -> re.Pattern:
    """One regex for the markup of all the given formats (a project may mix several)."""
    parts: list[str] = []
    for fid in format_ids:
        for p in get(fid).placeholders:
            if p not in parts:
                parts.append(p)
    return re.compile("|".join(f"(?:{p})" for p in parts) or r"(?!x)x")


def markup_help(format_ids) -> str:
    helps = []
    for fid in format_ids:
        h = get(fid).markup_help
        if h and h not in helps:
            helps.append(h)
    return " ".join(helps) or "Keep every tag and placeholder exactly as written."
