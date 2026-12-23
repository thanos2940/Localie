"""Shared filesystem containment and identifier validation helpers.

All game-folder joins, single-file game settings, resource IDs, original filenames, and
Unreal patch target codes pass through this module so every workflow enforces the same
canonical root-containment boundary using ``Path.resolve()`` and ``Path.is_relative_to()``.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Sequence

_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TARGET_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_SAFE_LEAF_RE = re.compile(r"[^A-Za-z0-9._-]+")


def has_drive_prefix(text: str) -> bool:
    """Return True if ``text`` starts with a Windows drive prefix such as ``C:``."""
    return len(text) >= 2 and text[0].isascii() and text[0].isalpha() and text[1] == ":"


def resolve_contained_relative(
    root: str | Path,
    rel: str,
    *,
    allow_root: bool = False,
    label: str = "path",
) -> Path:
    """Resolve a relative path ``rel`` strictly inside ``root`` (or equal to ``root`` if ``allow_root``).

    Rejects non-strings, empty strings, null bytes, leading slashes/backslashes (including UNC
    paths), Windows drive prefixes, ``..`` traversal segments, and symlink targets that escape
    ``root``.
    """
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise ValueError(f"invalid {label}: {rel!r}")
    cleaned = rel.replace("\\", "/")
    if cleaned.startswith("/"):
        raise ValueError(f"{label} escapes allowed folder: {rel!r}")
    if has_drive_prefix(cleaned):
        raise ValueError(f"{label} escapes allowed folder: {rel!r}")
    if any(part == ".." for part in cleaned.split("/")):
        raise ValueError(f"{label} escapes allowed folder: {rel!r}")
    root_resolved = Path(root).resolve()
    target = (root_resolved / cleaned).resolve()
    if not target.is_relative_to(root_resolved) or (not allow_root and target == root_resolved):
        raise ValueError(f"{label} escapes allowed folder: {rel!r}")
    return target


def resolve_contained_path(
    roots: str | Path | Sequence[str | Path],
    candidate: str | Path,
    *,
    base_root: str | Path | None = None,
    allow_root: bool = False,
    resolve_roots: bool = True,
    label: str = "path",
) -> Path:
    """Resolve an absolute or relative ``candidate`` path and verify containment in at least one root.

    - Rejects empty values, null bytes, ``..`` traversal segments, Windows drive prefixes on POSIX,
      UNC paths (when not contained), and symlink targets that resolve outside every allowed root.
    - When ``candidate`` is relative, it is resolved against ``base_root`` (or the first root if
      ``base_root`` is omitted) after rejecting leading slashes, drive prefixes, and ``..`` segments.
    - Set ``resolve_roots=False`` when passing pre-canonicalized root paths whose final component
      must not follow a symlink (for example, a default sibling ``Localie-work`` directory).
    """
    if isinstance(roots, (str, Path)):
        root_seq = [roots]
    else:
        root_seq = list(roots)
    if not root_seq:
        raise ValueError(f"no allowed folder configured for {label}")

    if isinstance(candidate, Path):
        raw = str(candidate)
    elif isinstance(candidate, str):
        raw = candidate
    else:
        raise ValueError(f"invalid {label}")

    if not raw or "\x00" in raw:
        raise ValueError(f"invalid {label}")

    normalized = raw.replace("\\", "/")
    if any(part == ".." for part in normalized.split("/")):
        raise ValueError(f"{label} escapes allowed folder")

    if os.name != "nt" and has_drive_prefix(normalized):
        raise ValueError(f"{label} escapes allowed folder")

    canonical_roots = [Path(r).resolve() if resolve_roots else Path(r) for r in root_seq]

    cand_path = Path(raw) if os.name == "nt" else Path(normalized)
    if cand_path.is_absolute():
        target = cand_path.resolve()
    else:
        if normalized.startswith("/") or has_drive_prefix(normalized):
            raise ValueError(f"{label} escapes allowed folder")
        anchor = Path(base_root).resolve() if base_root is not None else canonical_roots[0]
        target = (anchor / normalized).resolve()

    for root in canonical_roots:
        if target.is_relative_to(root) and (allow_root or target != root):
            return target

    raise ValueError(f"{label} escapes allowed folder")


def validate_resource_id(rid: str) -> str:
    """Validate a generic project resource ID.

    Restricts resource IDs to safe identifier characters with no path separators, drive
    colons, null bytes, or ``..`` segments.
    """
    if not isinstance(rid, str) or not rid or "\x00" in rid:
        raise ValueError(f"invalid resource id: {rid!r}")
    if ".." in rid or not _RESOURCE_ID_RE.fullmatch(rid):
        raise ValueError(f"invalid resource id: {rid!r}")
    return rid


def safe_leaf_name(source_name: str) -> str:
    """Sanitize a source filename or archive member into a safe single filename component."""
    if not isinstance(source_name, str) or "\x00" in source_name:
        raise ValueError(f"invalid resource filename: {source_name!r}")
    leaf = Path(source_name.replace("\\", "/")).name
    cleaned = _SAFE_LEAF_RE.sub("_", leaf)[-80:]
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = cleaned.lstrip(".")
    return cleaned or "file"


def build_original_path(originals_dir: str | Path, rid: str, source_name: str) -> tuple[str, Path]:
    """Validate ``rid`` and build a safe ``(filename, resolved_path)`` strictly inside ``originals_dir``."""
    safe_rid = validate_resource_id(rid)
    leaf = safe_leaf_name(source_name)
    name = f"{safe_rid}__{leaf}"
    originals_resolved = Path(originals_dir).resolve()
    target = resolve_contained_relative(originals_resolved, name, allow_root=False, label="original file")
    if target.parent != originals_resolved:
        raise ValueError(f"original file escapes originals folder: {name!r}")
    return name, target


def validate_target_code(code: str) -> str:
    """Validate a target language code before interpolating it into patch archive filenames."""
    if not isinstance(code, str) or not code or "\x00" in code:
        raise ValueError(f"invalid target language code: {code!r}")
    if ".." in code or not _TARGET_CODE_RE.fullmatch(code):
        raise ValueError(f"invalid target language code: {code!r}")
    return code
