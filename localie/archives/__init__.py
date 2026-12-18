"""Game archives Localie can look inside: ZIP (CryEngine/Kingdom Come .pak, .pk3), Total War .pack,
Unreal .pak, Ren'Py .rpa, Godot .pck, Bethesda .bsa/.ba2. BG3's LSPK paks stay with the BG3 adapter."""
from __future__ import annotations

import struct
from pathlib import Path

from .asar import AsarArchive, looks_like_asar
from .base import (Archive, ArchiveCorruptError, ArchiveError, ArchiveMissingCodecError,  # noqa: F401
                   ArchiveMissingCompanionError, ArchiveUnsupportedVersionError, BoundedReader, Member,
                   has_lz4, has_zstd)
from .bethesda import Ba2Archive, BsaArchive
from .godot import GodotPack
from .iostore import MAGIC as IOSTORE_MAGIC  # noqa: F401
from .iostore import IoStoreArchive, write_patch_iostore  # noqa: F401
from .rpa import RenpyArchive
from .twpack import TotalWarPack
from .uepak import MAGIC as UE_MAGIC
from .uepak import UnrealPak, write_patch_pak  # noqa: F401
from .unity import UnityAssets, looks_like_unity
from .zipfmt import ZipArchive

KINDS = {"zip": ZipArchive, "tw_pack": TotalWarPack, "ue_pak": UnrealPak, "ue_iostore": IoStoreArchive,
         "rpa": RenpyArchive, "godot_pck": GodotPack, "bsa": BsaArchive, "ba2": Ba2Archive, "unity": UnityAssets,
         "asar": AsarArchive}
EXTENSIONS = (".pak", ".pack", ".zip", ".pk3", ".pk4", ".rpa", ".pck", ".bsa", ".ba2", ".obb", ".dat", ".asar")


def _sniff_file(path: Path, f, size: int) -> str | None:
    """Detect the archive kind from an already-open binary file handle."""
    head = f.read(16)
    if head == IOSTORE_MAGIC:
        return "ue_iostore"
    if head[:4] == b"PK\x03\x04":
        return "zip"
    if head[:4] in (b"PFH4", b"PFH5"):
        return "tw_pack"
    if head[:4] == b"RPA-":
        return "rpa"
    if head[:4] == b"GDPC":
        return "godot_pck"
    if head[:4] == b"BSA\0":
        return "bsa"
    if head[:4] == b"BTDX":
        return "ba2"
    if head[:4] == b"LSPK":
        return "lspk"
    if looks_like_unity(path, head):
        return "unity"
    if path.suffix.lower() == ".asar":
        if looks_like_asar(head, size):
            return "asar"
    if size >= 44:
        f.seek(max(0, size - 300))
        tail = f.read()
        for fsize, moff in ((221, 17), (222, 17), (189, 17), (61, 17), (45, 1), (44, 0)):
            p = len(tail) - fsize + moff
            if p >= 0 and struct.unpack_from("<I", tail, p)[0] == UE_MAGIC:
                return "ue_pak"
        if b"PK\x05\x06" in tail[-100:]:
            return "zip"
    return None


def sniff(path: str | Path) -> str | None:
    """The archive kind of a file from its bytes, or None ('lspk' for Larian paks)."""
    path = Path(path)
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            return _sniff_file(path, f, size)
    except OSError:
        return None


def sniff_and_open(path: str | Path, *, skip: tuple[str, ...] | set[str] | frozenset[str] = (),
                   **kw) -> tuple[str | None, Archive | None]:
    """Sniff and open an archive in a single file open. Returns ``(kind, archive)``.

    Returns ``(kind, None)`` if the file is unreadable, not a supported archive, or ``kind`` is in ``skip``.
    On ``ArchiveError``, attaches ``exc.kind = kind`` before re-raising.
    """
    path = Path(path)
    try:
        size = path.stat().st_size
        f = open(path, "rb")
    except OSError:
        return None, None

    close_here = True
    kind: str | None = None
    try:
        kind = _sniff_file(path, f, size)
        if kind is None or kind in skip or kind not in KINDS:
            return kind, None
        cls = KINDS[kind]
        if kind == "zip":
            # ZipArchive takes ownership of the open handle and closes it on close() or error.
            close_here = False
            return kind, cls(path, _file=f)
        if kind in ("ue_pak", "ue_iostore"):
            return kind, cls(path, _file=f, **kw)
        if kind == "unity":
            f.close()
            close_here = False
            return kind, cls(path)
        return kind, cls(path, _file=f)
    except ArchiveError as exc:
        exc.kind = kind
        raise
    except OSError:
        return kind, None
    finally:
        if close_here:
            f.close()


def open_archive(path: str | Path, kind: str | None = None, **kw) -> Archive:
    if kind is None:
        detected, ar = sniff_and_open(path, **kw)
        if ar is None:
            raise ArchiveError(f"{Path(path).name}: not an archive Localie can open")
        return ar
    if kind not in KINDS:
        raise ArchiveError(f"{Path(path).name}: not an archive Localie can open")
    cls = KINDS[kind]
    return cls(path, **kw) if kind in ("ue_pak", "ue_iostore") else cls(path)
