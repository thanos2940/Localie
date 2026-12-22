"""Oodle decompression through the open-source ``pyooz`` package or a trusted Windows DLL.

Localie decodes Oodle streams using the ``pyooz`` package (import name ``ooz``) when installed.
Alternatively, a user-managed ``oo2core_*_win64.dll`` can be used when placed in ``tools/oodle/``
or configured via the ``LOCALIE_OODLE`` environment variable. Scanned game folders are never
searched for DLLs.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path

from ..paths import ROOT
from .base import ArchiveCorruptError, ArchiveMissingCodecError

INSTALL_HINT = (
    "Oodle-compressed: install the decoder once with '.venv\\Scripts\\python.exe -m pip install pyooz', "
    "or place a trusted oo2core_*_win64.dll in tools/oodle/ or set LOCALIE_OODLE"
)

_LIB = None
_TRIED: set[str] = set()
_ooz = None


def _is_windows() -> bool:
    return os.name == "nt"


def _get_ooz():
    global _ooz
    if _ooz is not None:
        return _ooz if _ooz is not False else None
    try:
        import ooz
        _ooz = ooz
        return _ooz
    except Exception:
        _ooz = False
        return None


def find() -> Path | None:
    candidates: list[Path] = []
    if os.environ.get("LOCALIE_OODLE"):
        candidates.append(Path(os.environ["LOCALIE_OODLE"]))
    tools_dir = ROOT / "tools" / "oodle"
    if tools_dir.is_dir():
        candidates += sorted(tools_dir.glob("oo2core_*_win64.dll"), reverse=True)
    return next((c for c in candidates if c.is_file()), None)


def _load():
    global _LIB
    if _LIB is not None:
        return _LIB
    dll = find()
    if dll is None or str(dll) in _TRIED or not _is_windows():
        return None
    _TRIED.add(str(dll))
    try:
        lib = ctypes.WinDLL(str(dll))
        fn = lib.OodleLZ_Decompress
        fn.restype = ctypes.c_ssize_t
        fn.argtypes = [ctypes.c_char_p, ctypes.c_ssize_t, ctypes.c_char_p, ctypes.c_ssize_t, ctypes.c_int, ctypes.c_int,
                       ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                       ctypes.c_ssize_t, ctypes.c_int]
        _LIB = fn
    except (OSError, AttributeError):
        return None
    return _LIB


def _decompress_dll(fn, data: bytes, size: int) -> bytes:
    if size < 0:
        raise ArchiveCorruptError("Oodle could not decompress this data")
    out = ctypes.create_string_buffer(size)
    try:
        n = fn(data, len(data), out, size, 1, 0, 0, None, 0, None, None, None, 0, 3)
    except Exception as exc:
        raise ArchiveCorruptError("Oodle could not decompress this data") from exc
    if n != size:
        raise ArchiveCorruptError("Oodle could not decompress this data")
    return out.raw


def backend() -> str | None:
    if _get_ooz() is not None:
        return "pyooz"
    if _load() is not None:
        return "dll"
    return None


def available() -> bool:
    return backend() is not None


def decompress(data: bytes, size: int) -> bytes:
    if size < 0:
        raise ArchiveCorruptError("Oodle could not decompress this data")
    ooz = _get_ooz()
    if ooz is not None:
        try:
            out = ooz.decompress(data, size)
            if isinstance(out, (bytes, bytearray, memoryview)) and len(out) == size:
                return bytes(out)
        except Exception:
            pass
        fn = _load()
        if fn is not None:
            return _decompress_dll(fn, data, size)
        raise ArchiveCorruptError("Oodle could not decompress this data")

    fn = _load()
    if fn is not None:
        return _decompress_dll(fn, data, size)
    raise ArchiveMissingCodecError(INSTALL_HINT)
