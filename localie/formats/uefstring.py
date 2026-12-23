"""Shared Unreal Engine ``FString`` binary reader and writer with strict NUL and length validation."""
from __future__ import annotations

import struct

from .base import BinaryReader, FormatError

_MAX_INT32 = 0x7FFFFFFF


def read_fstring(
    r: BinaryReader,
    what: str = "FString",
    *,
    max_units: int | None = None,
    ascii_encoding: str = "latin-1",
    errors: str = "replace",
) -> str:
    """Read a length-prefixed, NUL-terminated Unreal ``FString`` from ``r``.

    Positive lengths denote narrow (1-byte unit) strings ending in ``b"\\x00"``;
    negative lengths denote UTF-16-LE (2-byte unit) strings ending in ``b"\\x00\\x00"``.
    """
    start = r.pos
    n = r.unpack_one("<i", f"{what} length")
    if n == 0:
        return ""
    if n < 0:
        units = -n
        if max_units is not None and units > max_units:
            r.fail(f"UTF-16 {what} length {units} exceeds maximum {max_units}", offset=start)
        raw = r.read_bytes(units * 2, f"UTF-16 {what}")
        if raw[-2:] != b"\x00\x00":
            r.fail(f"unterminated UTF-16 {what} (missing NUL terminator)", offset=start)
        try:
            return raw[:-2].decode("utf-16-le", errors)
        except UnicodeDecodeError as exc:
            r.fail(f"invalid UTF-16 {what}: {exc}", offset=start)
    if max_units is not None and n > max_units:
        r.fail(f"{what} length {n} exceeds maximum {max_units}", offset=start)
    raw = r.read_bytes(n, what)
    if raw[-1:] != b"\x00":
        r.fail(f"unterminated {what} (missing NUL terminator)", offset=start)
    try:
        return raw[:-1].decode(ascii_encoding, errors)
    except UnicodeDecodeError as exc:
        r.fail(f"invalid {what}: {exc}", offset=start)


def pack_fstring(
    text: str,
    *,
    max_units: int | None = None,
    fmt_name: str = "FString",
) -> bytes:
    """Pack ``text`` as an Unreal ``FString``, rejecting embedded NULs and oversized unit counts."""
    if "\x00" in text:
        raise FormatError(f"{fmt_name}: text contains embedded NUL byte")
    if not text:
        return struct.pack("<i", 0)
    try:
        raw = text.encode("ascii")
        units = len(raw) + 1
        if units > _MAX_INT32 or (max_units is not None and units > max_units):
            limit = max_units if max_units is not None else _MAX_INT32
            raise FormatError(f"{fmt_name}: FString length {units} exceeds maximum {limit}")
        return struct.pack("<i", units) + raw + b"\x00"
    except UnicodeEncodeError:
        try:
            raw = text.encode("utf-16-le")
        except UnicodeEncodeError as exc:
            raise FormatError(f"{fmt_name}: cannot encode FString as UTF-16-LE ({exc})") from None
        units = len(raw) // 2 + 1
        if units > _MAX_INT32 or (max_units is not None and units > max_units):
            limit = max_units if max_units is not None else _MAX_INT32
            raise FormatError(f"{fmt_name}: FString UTF-16 length {units} exceeds maximum {limit}")
        return struct.pack("<i", -units) + raw + b"\x00\x00"
