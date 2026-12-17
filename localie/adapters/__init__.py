"""Game adapters. Each one knows how to pull strings out of a game's files,
which markup must be preserved, and how to write translations back.

``bg3`` is a module (one fixed game); ``generic`` makes an adapter object per project from the
project's manifest of detected resources (see ``adapters/generic``)."""
from __future__ import annotations

from pathlib import Path
from types import ModuleType

from . import bg3, generic

ADAPTERS: dict[str, ModuleType] = {bg3.GAME_ID: bg3, generic.GAME_ID: generic}


def get(game_id: str) -> ModuleType:
    try:
        return ADAPTERS[game_id]
    except KeyError:
        raise ValueError(f"unknown game adapter: {game_id}") from None


def for_project(config: dict, folder: Path):
    """The adapter a project uses: the module itself, or a per-project object for generic projects."""
    module = get(config["game"])
    return module.for_project(config, folder) if hasattr(module, "for_project") else module


def available() -> list[dict]:
    return [{"id": m.GAME_ID, "name": m.GAME_NAME, "source_hint": m.SOURCE_HINT} for m in ADAPTERS.values()]
