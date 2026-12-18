"""Shared pieces of the archive readers: a member list, reading one member, and (for archives that
can be rebuilt) writing a copy with some members replaced."""
from __future__ import annotations

import lzma
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path


class ArchiveError(Exception):
    """The archive is damaged, encrypted or in a variant this reader does not know."""


@dataclass
class Member:
    name: str              # path inside the archive, with '/' separators
    size: int              # uncompressed size (0 if unknown)
    stored: int = 0        # size inside the archive
    readable: bool = True
    why: str = ""          # why it cannot be read (encrypted, compression not available)


class Archive:
    kind = ""
    label = ""
    install = None          # "archive" (rebuilt with replaced members) | "patch-pak" | "loose" | None

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def members(self) -> list[Member]:
        raise NotImplementedError

    def read(self, name: str) -> bytes:
        raise NotImplementedError

    def rebuild(self, out_path: str | Path, replace: dict[str, bytes]) -> dict:
        raise ArchiveError(f"{self.label} archives cannot be rewritten")

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def norm(name: str) -> str:
    if "\x00" in name:
        raise ArchiveError(f"invalid archive member path: {name!r}")
    cleaned = name.replace("\\", "/")
    parts: list[str] = []
    for part in cleaned.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            raise ArchiveError(f"invalid archive member path: {name!r}")
        parts.append(part)
    if parts and len(parts[0]) >= 2 and parts[0][0].isascii() and parts[0][0].isalpha() and parts[0][1] == ":":
        raise ArchiveError(f"invalid archive member path: {name!r}")
    return "/".join(parts)


# ---- optional codecs ---------------------------------------------------------------------------
def zstd_decompress(data: bytes, size: int | None = None) -> bytes:
    try:
        from compression import zstd  # Python 3.14+
        return zstd.decompress(data)
    except ImportError:
        pass
    try:
        import zstandard
    except ImportError:
        raise ArchiveError("this archive uses Zstandard compression: install it with "
                           "'.venv\\Scripts\\python.exe -m pip install zstandard'") from None
    return zstandard.ZstdDecompressor().decompress(data, max_output_size=size or 0)


def has_zstd() -> bool:
    try:
        from compression import zstd  # noqa: F401
        return True
    except ImportError:
        pass
    try:
        import zstandard  # noqa: F401
        return True
    except ImportError:
        return False


def lz4_frame_decompress(data: bytes) -> bytes:
    import lz4.frame
    return lz4.frame.decompress(data)


def lzma1_decompress(data: bytes, size: int) -> bytes:
    """LZMA 'alone' data without its 8-byte size field (5 property bytes, then the stream)."""
    alone = data[:5] + struct.pack("<Q", size) + data[5:]
    return lzma.LZMADecompressor(format=lzma.FORMAT_ALONE).decompress(alone)[:size]


def inflate(data: bytes, raw: bool = False) -> bytes:
    return zlib.decompress(data, -15 if raw else zlib.MAX_WBITS)
